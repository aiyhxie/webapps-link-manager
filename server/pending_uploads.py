"""
外部账号上传新项目的审核队列（隔离区）。

## 为什么要隔离区，而不是「先申请许可再上传」

许可式的做法里，超管批准的是「某人想上传点什么」—— 他不知道内容是什么，
这种盲批和不批的区别很小，安全价值几乎为零。隔离区让超管审的是**具体产物**：
文件已经在服务器上了，但没进 `webapps/`、没有访问链接、项目列表里看不见，
批准之后才发布。用户也只需要操作一遍。

## 磁盘布局

    pending_uploads/<id>/payload.html      或 payload.zip
    pending_uploads/<id>/                  批准或拒绝后整个目录删除

隔离区**刻意放在 WEBAPPS_DIR 之外**：那个目录下的内容会被 /files/ 直接对外
提供，未审内容落进去就等于已发布。

## 记录存放

`metadata.json` 顶层键 `_system_pending_uploads_`，与 `_system_grants_` 同一
条原则：写频率低、需要长期保存、且项目列表接口本来就会加载 metadata。

## 发布时的原子性

批准时**不做文件搬移**，而是把隔离区里的字节重新喂给 `file_manager.upload_file()`
/ `extract_zip()` 走一遍正常上传路径。

这是刻意的选择：那两个函数已经处理好唯一命名分配、标题提取、路径穿越校验、
元数据写入，且线上跑了很久。自己写一个「移动文件 + 写元数据」的例程意味着
要重新实现这些，还要自己保证两步不会只成功一半。重放上传天然满足原子性 ——
失败就是什么都没发布，记录仍是待审状态，可以再点一次。
"""
import hashlib
import io
import secrets
import shutil
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_server_dir = Path(__file__).parent.resolve()
if str(_server_dir) not in sys.path:
    sys.path.insert(0, str(_server_dir))

import config
import file_manager
import metadata
import system_config
import user_directory
from permissions import Actor

PENDING_KEY = "_system_pending_uploads_"

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_EXPIRED = "expired"

CHANNEL_EMAIL = "email"
CHANNEL_ADMIN = "admin"
CHANNEL_SYSTEM = "system"

KIND_HTML = "html"
KIND_ZIP = "zip"

# 审批页上展示的 ZIP 内文件清单上限。一个几千文件的包会把页面撑爆，
# 而超管看前几十个就够判断这是不是个正常原型了。
ZIP_LISTING_MAX = 40


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _now_ts() -> int:
    import time
    return int(time.time())


def _bucket(meta: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(meta.get(PENDING_KEY), dict):
        meta[PENDING_KEY] = {}
    return meta[PENDING_KEY]


def _dir_for(pending_id: str) -> Path:
    return config.PENDING_UPLOADS_DIR / pending_id


def _payload_path(pending_id: str, kind: str) -> Path:
    return _dir_for(pending_id) / f"payload.{'zip' if kind == KIND_ZIP else 'html'}"


# ── 是否需要审核 ─────────────────────────────────────────────────────────────

def requires_review(actor: Optional[Actor]) -> bool:
    """
    该操作者上传新项目是否需要走审核。

    管理员一律豁免：一个用外部邮箱的超管不该被自己定的规则挡住，而且他本来
    就是审批人，让他审自己的上传是个死循环。邮箱类型按当前设置中心域名规则
    实时求值，收紧域名规则后旧会话的下一次上传也不会继续沿用旧分类。
    """
    if not system_config.external_upload_review_enabled():
        return False
    if actor is None or not actor.user_id:
        return True          # 身份不明时按最严处理
    if actor.is_admin:
        return False
    return not system_config.is_internal_email(actor.email)


# ── 创建待审记录 ─────────────────────────────────────────────────────────────

def _describe_payload(kind: str, data: bytes,
                      original_name: str) -> Dict[str, Any]:
    """
    从上传内容里提取供审批人判断的信息，不做任何发布动作。

    ZIP 只列文件名不解压：解压是有代价的操作（zip bomb、路径穿越），
    而那些校验已经在 extract_zip() 里做过了 —— 在审批前重复一遍没有收益。
    """
    info: Dict[str, Any] = {"title": "", "description": "", "entries": []}
    if kind == KIND_HTML:
        title, description = file_manager.extract_html_title_description(data)
        info["title"] = title or Path(original_name).stem
        info["description"] = description or ""
        return info

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = [n for n in zf.namelist() if not n.endswith("/")]
        info["entries"] = names[:ZIP_LISTING_MAX]
        info["entry_count"] = len(names)
        info["title"] = Path(original_name).stem
    except zipfile.BadZipFile:
        info["title"] = Path(original_name).stem
        info["invalid"] = True
    return info


def create(actor: Actor, data: bytes, original_name: str, kind: str,
           uploader_ip: str = "") -> Tuple[bool, str, int, str]:
    """
    把上传内容存进隔离区并登记待审。

    返回 (是否成功, 提示, 建议状态码, pending_id)。

    先写盘再登记：反过来的话，登记成功而写盘失败会留下一条指向不存在文件的
    记录，审批时才发现 —— 而那时审批人已经被叫来了。写盘先行则失败时什么
    痕迹都不留。
    """
    if kind not in (KIND_HTML, KIND_ZIP):
        return False, "只支持 HTML 或 ZIP 文件", 400, ""
    if not data:
        return False, "文件内容为空", 400, ""

    sweep_expired()
    policy = system_config.get_runtime_policy()
    queue_limit = int(policy["pendingUploadMaxPerUser"])
    review_ttl_days = int(policy["pendingUploadTtlDays"])

    mine = [r for r in list_by_user(actor.user_id)
            if r.get("status") == STATUS_PENDING]
    if len(mine) >= queue_limit:
        return (False,
                f"你已有 {len(mine)} 个项目在等待审核，"
                f"请等管理员处理后再上传（上限 {queue_limit} 个）",
                429, "")

    pending_id = secrets.token_urlsafe(12)
    target_dir = _dir_for(pending_id)
    payload = _payload_path(pending_id, kind)
    try:
        target_dir.mkdir(parents=True, exist_ok=False)
        payload.write_bytes(data)
    except OSError as e:
        shutil.rmtree(target_dir, ignore_errors=True)
        return False, f"暂存失败：{type(e).__name__}", 500, ""

    described = _describe_payload(kind, data, original_name)
    now = _now_ts()
    record = {
        "uploader_id": actor.user_id,
        "uploader_email": actor.email,
        "uploader_name": actor.display,
        "uploader_department": actor.department,
        "uploader_ip": uploader_ip,
        "original_name": original_name,
        "kind": kind,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "title": described.get("title", ""),
        "description": described.get("description", ""),
        "entries": described.get("entries", []),
        "entry_count": described.get("entry_count", 0),
        "invalid_zip": bool(described.get("invalid")),
        "created_at": _now_iso(),
        # 待审规则变更只影响之后的新上传。把创建时的 TTL 和绝对到期点一并
        # 固定下来，邮件令牌、确认页和过期文案都据此读取，避免半途中出现
        # 「页面说 3 天、链接却 7 天」的相互矛盾。
        "review_ttl_days": review_ttl_days,
        "expires_at": now + review_ttl_days * 86400,
        "status": STATUS_PENDING,
        "decided_at": "",
        "decided_by": "",
        "decided_channel": "",
        "reject_reason": "",
        "published_keys": [],
    }
    with metadata._store.transaction() as meta:
        _bucket(meta)[pending_id] = record
    return True, "已提交，等待管理员审核后发布", 200, pending_id


# ── 读取 ─────────────────────────────────────────────────────────────────────

def get(pending_id: str) -> Optional[Dict[str, Any]]:
    if not pending_id:
        return None
    record = _bucket(metadata.load_metadata()).get(pending_id)
    return dict(record) if isinstance(record, dict) else None


def review_ttl_days(record: Optional[Dict[str, Any]]) -> int:
    """Return the TTL frozen with a pending record, with a safe legacy fallback."""
    if isinstance(record, dict):
        raw = record.get("review_ttl_days")
        if (isinstance(raw, int) and not isinstance(raw, bool)
                and system_config.PENDING_UPLOAD_TTL_MIN <= raw
                <= system_config.PENDING_UPLOAD_TTL_MAX):
            return raw
    # 升级前的记录没有 snapshot，但它们的绝对 expires_at 仍是权威；这里只为
    # 旧记录的展示和自动拒绝说明提供一个兼容的天数标签。
    return system_config.pending_upload_ttl_days()


def payload_bytes(pending_id: str) -> Optional[bytes]:
    """取隔离区里的原始字节。仅供审批预览与发布重放使用。"""
    record = get(pending_id)
    if not record:
        return None
    path = _payload_path(pending_id, record.get("kind", KIND_HTML))
    try:
        return path.read_bytes()
    except OSError:
        return None


def _public(pending_id: str, record: Dict[str, Any],
            now: Optional[int] = None) -> Dict[str, Any]:
    current = _now_ts() if now is None else now
    expires_at = record.get("expires_at")
    expires_at = expires_at if isinstance(expires_at, int) else 0
    return {
        "pendingId": pending_id,
        "uploaderId": record.get("uploader_id", ""),
        "uploaderName": record.get("uploader_name", ""),
        "uploaderEmail": record.get("uploader_email", ""),
        "uploaderDepartment": record.get("uploader_department", ""),
        "originalName": record.get("original_name", ""),
        "kind": record.get("kind", ""),
        "size": record.get("size", 0),
        "sha256": record.get("sha256", ""),
        "title": record.get("title", ""),
        "description": record.get("description", ""),
        "entries": record.get("entries", []),
        "entryCount": record.get("entry_count", 0),
        "invalidZip": bool(record.get("invalid_zip")),
        "status": record.get("status", ""),
        "createdAt": record.get("created_at", ""),
        "expiresAt": expires_at,
        "daysRemaining": max(0, -(-(expires_at - current) // 86400)) if expires_at else 0,
        "decidedAt": record.get("decided_at", ""),
        "decidedBy": user_directory.get_display_name(record["decided_by"])
                     if record.get("decided_by") else "",
        "decidedChannel": record.get("decided_channel", ""),
        "rejectReason": record.get("reject_reason", ""),
        "publishedKeys": record.get("published_keys", []),
    }


def list_all(status: str = "") -> List[Dict[str, Any]]:
    """全部待审记录，pending 排最前（那是需要动作的一批）。"""
    records = _bucket(metadata.load_metadata())
    now = _now_ts()
    out = [_public(pid, r, now) for pid, r in records.items()
           if isinstance(r, dict) and (not status or r.get("status") == status)]
    return sorted(out, key=lambda x: (x["status"] != STATUS_PENDING,
                                      x["createdAt"]), reverse=False)


def list_by_user(user_id: str) -> List[Dict[str, Any]]:
    if not user_id:
        return []
    records = _bucket(metadata.load_metadata())
    return [dict(r) for r in records.values()
            if isinstance(r, dict) and r.get("uploader_id") == user_id]


def pending_count() -> int:
    return sum(1 for r in _bucket(metadata.load_metadata()).values()
               if isinstance(r, dict) and r.get("status") == STATUS_PENDING)


# ── 审批 ─────────────────────────────────────────────────────────────────────

def _discard_files(pending_id: str) -> None:
    shutil.rmtree(_dir_for(pending_id), ignore_errors=True)


def _claim(pending_id: str) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """
    在一个事务里把记录标成「处理中」，防止两名超管同时批准同一条。

    没有这一步的话，两次并发批准会各自重放一遍上传，产出两个同名项目
    （唯一命名分配会给出 foo.html 和 foo1.html），而记录里只留下一条。
    """
    with metadata._store.transaction() as meta:
        record = _bucket(meta).get(pending_id)
        if not isinstance(record, dict):
            return False, "记录不存在", None
        if record.get("status") != STATUS_PENDING:
            return False, "该上传已被处理", None
        record["status"] = "processing"
        return True, "", dict(record)


def _release(pending_id: str) -> None:
    """处理失败时把「处理中」退回待审，让审批人可以重试。"""
    with metadata._store.transaction() as meta:
        record = _bucket(meta).get(pending_id)
        if isinstance(record, dict) and record.get("status") == "processing":
            record["status"] = STATUS_PENDING


def approve(pending_id: str, approver_id: str,
            channel: str = CHANNEL_ADMIN) -> Tuple[bool, str, int, List[str]]:
    """
    批准并发布。返回 (是否成功, 提示, 状态码, 新建的项目标识列表)。

    发布走的是重放正常上传路径，因此唯一命名分配、标题提取、产品线识别、
    路径穿越校验全部与普通上传一致 —— 不存在「审核通道的项目和正常通道的
    项目结构不一样」这种隐患。

    项目负责人记为**上传者本人**，不是审批人：他才是这个原型的作者，
    后续版本更新也该由他来做。
    """
    ok, message, record = _claim(pending_id)
    if not ok:
        return False, message, 404 if "不存在" in message else 409, []

    data = payload_bytes(pending_id)
    if data is None:
        # 文件不见了（人为清理、磁盘故障）。记录标成已拒绝并说明原因，
        # 不要退回待审 —— 退回去审批人只会再撞一次同样的错。
        with metadata._store.transaction() as meta:
            r = _bucket(meta).get(pending_id)
            if isinstance(r, dict):
                r["status"] = STATUS_REJECTED
                r["decided_at"] = _now_iso()
                r["decided_by"] = approver_id
                r["decided_channel"] = CHANNEL_SYSTEM
                r["reject_reason"] = "隔离区文件已丢失，无法发布"
        return False, "隔离区文件已丢失，无法发布", 410, []

    uploader_id = record.get("uploader_id", "")
    uploader_name = record.get("uploader_name", "")
    uploader_ip = record.get("uploader_ip", "")
    original_name = record.get("original_name", "")

    try:
        if record.get("kind") == KIND_ZIP:
            success, msg, keys = file_manager.extract_zip(
                data, uploader_ip, uploader_id, uploader_name)
            keys = keys or []
        else:
            import re
            safe_name = re.sub(r'[^\w\s\u4e00-\u9fff.\-()（）]', '',
                               original_name).strip()
            if not safe_name.lower().endswith(".html"):
                safe_name += ".html"
            success, msg, key = file_manager.upload_file(
                data, safe_name, uploader_ip, uploader_id, uploader_name)
            keys = [key] if success and key else []
    except Exception as e:
        _release(pending_id)
        return False, f"发布失败：{type(e).__name__}", 500, []

    if not success:
        _release(pending_id)
        return False, msg or "发布失败", 400, []

    with metadata._store.transaction() as meta:
        r = _bucket(meta).get(pending_id)
        if isinstance(r, dict):
            r["status"] = STATUS_APPROVED
            r["decided_at"] = _now_iso()
            r["decided_by"] = approver_id
            r["decided_channel"] = channel
            r["published_keys"] = keys
    _discard_files(pending_id)
    return True, msg or "已发布", 200, keys


def reject(pending_id: str, approver_id: str, reason: str = "",
           channel: str = CHANNEL_ADMIN) -> Tuple[bool, str, int]:
    """拒绝并删除隔离区文件。"""
    with metadata._store.transaction() as meta:
        record = _bucket(meta).get(pending_id)
        if not isinstance(record, dict):
            return False, "记录不存在", 404
        if record.get("status") not in (STATUS_PENDING, "processing"):
            return False, "该上传已被处理", 409
        record["status"] = STATUS_REJECTED
        record["decided_at"] = _now_iso()
        record["decided_by"] = approver_id
        record["decided_channel"] = channel
        record["reject_reason"] = str(reason or "")[:200]
    _discard_files(pending_id)
    return True, "已拒绝并删除该上传", 200


# ── 过期自动拒绝 ─────────────────────────────────────────────────────────────

def sweep_expired() -> List[Dict[str, Any]]:
    """
    把超时未处理的记录自动拒绝，返回被处理的记录（供调用方发通知邮件）。

    没有定时任务，所以采用惰性清理：应用启动时扫一次，创建新待审与读取列表
    时各扫一次。这与会话存储、发信配额的做法一致 —— 本项目里所有过期语义都
    靠「按需比对时间」实现，不依赖后台线程，多 worker 下也不会重复执行。
    """
    now = _now_ts()
    swept: List[Dict[str, Any]] = []
    with metadata._store.transaction() as meta:
        records = _bucket(meta)
        for pid, record in records.items():
            if not isinstance(record, dict):
                continue
            if record.get("status") not in (STATUS_PENDING, "processing"):
                continue
            expires_at = record.get("expires_at")
            if not isinstance(expires_at, int) or now <= expires_at:
                continue
            record["status"] = STATUS_EXPIRED
            record["decided_at"] = _now_iso()
            record["decided_by"] = ""
            record["decided_channel"] = CHANNEL_SYSTEM
            record["reject_reason"] = (
                f"超过 {review_ttl_days(record)} 天未审核，已自动拒绝")
            snapshot = dict(record)
            snapshot["pending_id"] = pid
            swept.append(snapshot)
    for record in swept:
        _discard_files(record["pending_id"])
    return swept


def orphan_dirs() -> List[str]:
    """
    隔离区里没有对应记录的目录。

    这种孤儿目录来自「写盘成功但登记失败」的极窄窗口，或人为操作。
    它们不会被任何流程读取，但会占磁盘，所以启动时一并清理。
    """
    if not config.PENDING_UPLOADS_DIR.exists():
        return []
    known = set(_bucket(metadata.load_metadata()).keys())
    return [p.name for p in config.PENDING_UPLOADS_DIR.iterdir()
            if p.is_dir() and p.name not in known]


def bootstrap() -> Dict[str, int]:
    """启动时调用：自动拒绝过期记录、清理孤儿目录。返回统计。"""
    config.PENDING_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    swept = sweep_expired()
    orphans = orphan_dirs()
    for name in orphans:
        shutil.rmtree(config.PENDING_UPLOADS_DIR / name, ignore_errors=True)
    return {"expired": len(swept), "orphans": len(orphans),
            "pending": pending_count()}
