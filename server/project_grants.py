"""
项目级访问授权。

系统上公网之后，「已登录」不再等于「能看内容」：外部协作方能看到项目列表
（标题、负责人、更新时间），但打开任何一个项目的内容都需要一条 approved 的
授权记录。

## 判定式（Property 3）

```
has_access(p, a) == a.stage == "active" and (
    a.is_admin
    or (p.owner_id != "" and p.owner_id == a.user_id)
    or (GRANT_SCOPE == "external" and a.account_kind == "internal")
    or (grant(p, a).status == "approved" and not grant_expired(p, a))
)
```

第三条是 `GRANT_SCOPE` 的取舍：默认 `external` 表示授权检查只对外部账号生效，
内部员工默认可读全部项目。44 个项目 × 95 名内部员工逐项目审批不具备可运营性，
而内部员工的准入已经由「必须持有公司邮箱且能收到验证码」把住了。改成 `all`
即对所有非管理员非负责人的账号生效，代码路径已经支持 —— 但切换之前必须先把
存量项目的负责人指定完，否则内部员工会集体失去读权限。

## 存储位置

`metadata.json` 顶层键 `_system_grants_`，结构：

```json
{ "<project_key>": { "<user_id>": {
      status, email, requested_at, decided_at, decided_by, channel,
      expires_at, request_count_day, request_count } } }
```

放 metadata 而不是单独文件：项目列表接口本来就要 `load_metadata()`，同一次
读取就能算出每个项目的 `hasAccess`，省掉一次文件读。审批令牌 jti 反过来放
`auth_sessions.json` —— 那是短命且写得频繁的数据，不该把项目元数据卷进备份
轮转。这个划分与会话数据的处理是同一条原则。

## 授权绑定项目而非版本

记录的键是项目标识，因此项目升级新版本后既有授权继续有效（需求 6.6）。
这是刻意的：授权表达的是「这个人可以看这个项目」，不是「可以看这一版」。
"""
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_server_dir = Path(__file__).parent.resolve()
if str(_server_dir) not in sys.path:
    sys.path.insert(0, str(_server_dir))

import accounts
import metadata
import system_config
import user_directory
from permissions import Actor, can_manage_grants, owner_of

GRANTS_KEY = "_system_grants_"

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_REVOKED = "revoked"
VALID_STATUSES = (STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED, STATUS_REVOKED)

CHANNEL_EMAIL = "email"
CHANNEL_ADMIN = "admin"

# 单个项目的授权记录上限（需求 6.10）。500 远高于任何真实场景的协作方数量，
# 它存在的意义是给「有人写脚本刷申请」设一个天花板，避免 metadata.json 被撑大。
GRANTS_PER_PROJECT_MAX = 500

# 同一用户对同一项目每日重新申请的次数上限（需求 7.12）。
# 被拒之后允许重申（可能是审批人点错了），但不能变成骚扰审批人的工具。
REQUESTS_PER_DAY_MAX = 3

# 批量直接授权的单次上限（需求 8.5）
BATCH_MAX = 100


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _bucket(meta: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(meta.get(GRANTS_KEY), dict):
        meta[GRANTS_KEY] = {}
    return meta[GRANTS_KEY]


def _project_bucket(meta: Dict[str, Any], project_key: str) -> Dict[str, Any]:
    grants = _bucket(meta)
    if not isinstance(grants.get(project_key), dict):
        grants[project_key] = {}
    return grants[project_key]


# ── 读取 ─────────────────────────────────────────────────────────────────────

def get_grant(project_key: str, user_id: str) -> Optional[Dict[str, Any]]:
    """取一条授权记录的副本；不存在返回 None。"""
    if not project_key or not user_id:
        return None
    grants = _bucket(metadata.load_metadata()).get(project_key)
    if not isinstance(grants, dict):
        return None
    record = grants.get(user_id)
    return dict(record) if isinstance(record, dict) else None


def _is_expired(record: Dict[str, Any], now: Optional[int] = None) -> bool:
    """
    授权是否已过到期时间。`expires_at` 为 0 或缺失表示永不过期。

    到期判定用严格大于，与账号和会话的口径保持一致 —— 三处用同一条边界规则，
    才不会出现「账号还有效但授权刚好差一秒」这种解释不清的现象。
    """
    expires_at = record.get("expires_at")
    if not isinstance(expires_at, int) or expires_at <= 0:
        return False
    import time
    current = int(time.time()) if now is None else now
    return current > expires_at


def is_effective(record: Optional[Dict[str, Any]]) -> bool:
    """记录是否构成有效授权：状态为 approved 且未过期。"""
    if not isinstance(record, dict):
        return False
    if record.get("status") != STATUS_APPROVED:
        return False
    return not _is_expired(record)


# ── 判定 ─────────────────────────────────────────────────────────────────────

def _scope_exempt(actor: Actor) -> bool:
    """
    当前授权范围下该操作者是否豁免项目授权检查。

    只有 `external` 范围下的内部邮箱账号豁免。按邮箱实时判定而不是盲信会话
    档案中的旧 `account_kind`，所以管理员移除内部域名后，现有会话的下一次
    内容访问就会收紧；管理员与负责人仍走各自的早期放行分支。
    """
    if system_config.grant_scope() != "external":
        return False
    return system_config.is_internal_email(actor.email)


def has_access(project_meta: Optional[Dict[str, Any]],
               actor: Optional[Actor],
               project_key: str = "") -> bool:
    """
    是否可访问该项目的内容。

    来源 IP 不参与判定（Property 4）—— 这个模块里根本没有 IP 这个概念。

    `project_key` 允许为空：管理员、负责人、豁免账号这三条分支都不需要查授权表，
    此时省掉一次 metadata 读取。只有落到最后一条分支才必须有 key。
    """
    if actor is None or not actor.user_id or not actor.is_active:
        return False
    if actor.is_admin:
        return True
    owner_id = owner_of(project_meta)
    if owner_id and owner_id == actor.user_id:
        return True
    if _scope_exempt(actor):
        return True
    if not project_key:
        return False
    return is_effective(get_grant(project_key, actor.user_id))


# ── 审批人解析 ───────────────────────────────────────────────────────────────

def approvers_for(project_meta: Optional[Dict[str, Any]]) -> List[str]:
    """
    该项目的审批人 user_id 列表（需求 7.2）。

    优先项目负责人；负责人不存在、账号已停用或已过期时，退回到**全部可用的
    管理员**。后者是存量项目的必要兜底：它们的 `owner_id` 为空，没有可发的
    对象，而「没人能审批」等于外部协作方永远拿不到授权。

    过滤掉不可用的账号是刻意的：把审批邮件发给一个已停用的负责人，等于申请
    进了黑洞 —— 申请人看到「等待审批」，而实际上没有任何人会收到。
    """
    owner_id = owner_of(project_meta)
    if owner_id:
        profile = accounts.get_profile(owner_id)
        usable, _reason = accounts.is_usable(profile)
        if profile and usable and profile.get("email"):
            return [owner_id]

    out = []
    for entry in user_directory.list_admins():
        uid = entry.get("userId", "")
        profile = accounts.get_profile(uid)
        usable, _reason = accounts.is_usable(profile)
        if profile and usable and profile.get("email"):
            out.append(uid)
    return out


def approver_display(project_meta: Optional[Dict[str, Any]]) -> str:
    """
    授权提示弹窗里的审批人称谓。

    多名管理员兜底时不逐个列名 —— 那会把管理员名单暴露给任何一个外部协作方。
    「管理员」足够说明「谁能批」，又不泄露具体是哪些人。
    """
    owner_id = owner_of(project_meta)
    if owner_id:
        profile = accounts.get_profile(owner_id)
        usable, _reason = accounts.is_usable(profile)
        if profile and usable:
            return user_directory.get_display_name(owner_id)
    return "管理员"


def access_denial(project_meta: Optional[Dict[str, Any]],
                  project_key: str, actor: Optional[Actor]) -> Dict[str, Any]:
    """
    无授权时给前端的结构化拒绝信息（需求 6.11）。

    只包含渲染提示与申请入口所需的最小信息：项目标题、审批人称谓、当前申请
    状态。刻意不含审批人邮箱与管理员名单。
    """
    record = get_grant(project_key, actor.user_id) if actor else None
    status = (record or {}).get("status", "")
    title = (project_meta or {}).get("title") or (
        project_key[5:] if project_key.startswith("file:") else project_key)
    return {
        "projectKey": project_key,
        "projectTitle": title,
        "approverName": approver_display(project_meta),
        "requestStatus": status,
        "canRequest": status != STATUS_PENDING,
    }


# ── 申请与审批 ───────────────────────────────────────────────────────────────

def create_request(project_key: str, actor: Actor,
                   approver_ids: List[str]) -> Tuple[bool, str, int]:
    """
    创建一条 pending 授权申请。返回 (是否新建, 提示, 建议状态码)。

    返回 False 且状态码 200 表示「已有待审批的申请」—— 这不是错误，前端要据此
    展示等待状态而不是报错（需求 7.11）。调用方只在返回 True 时才发审批邮件，
    否则同一个人连点五次会给审批人发五封信。

    每日重申计数与写入在同一事务内完成，避免并发绕过 3 次上限。
    """
    if not project_key:
        return False, "缺少项目标识", 400
    if actor is None or not actor.user_id or not actor.is_active:
        return False, "请先登录并完善资料", 403
    if not approver_ids:
        # 没有任何可用审批人时不留下 pending 记录：那会让申请人卡在「等待审批」
        # 状态里再也发不出第二次申请（需求 7.3）
        return False, "系统尚未配置审批人，请联系管理员", 503

    today = _today()
    with metadata._store.transaction() as meta:
        grants = _project_bucket(meta, project_key)
        record = grants.get(actor.user_id)

        if isinstance(record, dict):
            if record.get("status") == STATUS_PENDING:
                return False, "申请已提交，等待审批", 200
            if is_effective(record):
                return False, "你已有该项目的访问权限", 200
            count = record.get("request_count")
            count = count if isinstance(count, int) else 0
            if record.get("request_count_day") != today:
                count = 0
            if count >= REQUESTS_PER_DAY_MAX:
                return False, f"今日申请次数已达上限（{REQUESTS_PER_DAY_MAX} 次）", 429
            new_count = count + 1
        else:
            if len(grants) >= GRANTS_PER_PROJECT_MAX:
                return False, "该项目的授权记录已达上限，请联系管理员", 400
            new_count = 1

        grants[actor.user_id] = {
            "status": STATUS_PENDING,
            "email": actor.email,
            "requested_at": _now_iso(),
            "decided_at": "",
            "decided_by": "",
            "channel": CHANNEL_EMAIL,
            "expires_at": 0,
            "request_count_day": today,
            "request_count": new_count,
            "approver_ids": list(approver_ids),
        }
        return True, "申请已发送，等待审批", 200


def decide(project_key: str, applicant_id: str, approver_id: str,
           approve: bool, channel: str = CHANNEL_EMAIL) -> Tuple[bool, str, int]:
    """
    审批一条申请。返回 (是否成功, 提示, 建议状态码)。

    只有 pending 记录可被审批。已经批过或撤销过的记录再次审批返回失败 ——
    审批链接是一次性的，但令牌消费与状态更新是两步，这里再挡一次可以保证
    「审批人连点两下同意」不会产生第二条审计。
    """
    if not project_key or not applicant_id:
        return False, "缺少参数", 400
    with metadata._store.transaction() as meta:
        grants = _project_bucket(meta, project_key)
        record = grants.get(applicant_id)
        if not isinstance(record, dict):
            return False, "申请记录不存在", 404
        if record.get("status") != STATUS_PENDING:
            return False, "该申请已被处理", 409
        record["status"] = STATUS_APPROVED if approve else STATUS_REJECTED
        record["decided_at"] = _now_iso()
        record["decided_by"] = approver_id
        record["channel"] = channel
        return True, ("已授予访问权限" if approve else "已拒绝该申请"), 200


def admin_grant(project_key: str, user_id: str,
                operator: Actor) -> Tuple[bool, str, int]:
    """
    直接授予访问权，不走邮件审批（需求 8.3）。

    目标必须已存在于用户档案：授权的主体是账号，给一个没登录过的邮箱授权无从
    落地 —— 那个人登录后派生出的 user_id 才是真正的主键。
    """
    if not project_key or not user_id:
        return False, "缺少参数", 400
    if accounts.get_profile(user_id) is None:
        return False, "该用户尚未登录过本系统，请让他先登录一次", 400
    with metadata._store.transaction() as meta:
        grants = _project_bucket(meta, project_key)
        existing = grants.get(user_id)
        if not isinstance(existing, dict) and len(grants) >= GRANTS_PER_PROJECT_MAX:
            return False, "该项目的授权记录已达上限", 400
        base = existing if isinstance(existing, dict) else {}
        profile = accounts.get_profile(user_id) or {}
        grants[user_id] = {
            "status": STATUS_APPROVED,
            "email": profile.get("email", base.get("email", "")),
            "requested_at": base.get("requested_at") or _now_iso(),
            "decided_at": _now_iso(),
            "decided_by": operator.user_id if operator else "",
            "channel": CHANNEL_ADMIN,
            "expires_at": base.get("expires_at", 0) if isinstance(
                base.get("expires_at"), int) else 0,
            "request_count_day": base.get("request_count_day", ""),
            "request_count": base.get("request_count", 0),
            # 保留原申请的审批人快照：这条记录若来自一次邮件申请，收到过申请的
            # 审批人不该因为运维随后直接授权就失去对这条记录的可见性。
            "approver_ids": _approver_snapshot(base),
        }
        return True, "已授予访问权限", 200


def revoke(project_key: str, user_id: str,
           operator: Optional[Actor]) -> Tuple[bool, str, int]:
    """
    撤销授权。状态置为 revoked 而不是删除记录。

    保留记录是为了留痕：谁申请过、谁批过、谁撤销的，删掉之后这些全部消失，
    而「为什么这个人上周还能看现在看不了」是运维时必然会被问到的问题。
    副作用是记录会累积，由 GRANTS_PER_PROJECT_MAX 兜住上限。
    """
    if not project_key or not user_id:
        return False, "缺少参数", 400
    with metadata._store.transaction() as meta:
        grants = _project_bucket(meta, project_key)
        record = grants.get(user_id)
        if not isinstance(record, dict):
            return False, "授权记录不存在", 404
        record["status"] = STATUS_REVOKED
        record["decided_at"] = _now_iso()
        record["decided_by"] = operator.user_id if operator else ""
        record["channel"] = CHANNEL_ADMIN
        return True, "已撤销访问权限", 200


# ── 列表与清理 ───────────────────────────────────────────────────────────────

def _public(project_key: str, user_id: str,
            record: Dict[str, Any]) -> Dict[str, Any]:
    profile = accounts.get_profile(user_id) or {}
    return {
        "projectKey": project_key,
        "userId": user_id,
        "email": record.get("email") or profile.get("email", ""),
        "name": profile.get("name") or record.get("email", "") or user_id,
        "department": profile.get("department", ""),
        "accountKind": profile.get("account_kind", ""),
        "status": record.get("status", ""),
        "effective": is_effective(record),
        "requestedAt": record.get("requested_at", ""),
        "decidedAt": record.get("decided_at", ""),
        "decidedBy": user_directory.get_display_name(
            record.get("decided_by", "")) if record.get("decided_by") else "",
        "channel": record.get("channel", ""),
        "expiresAt": record.get("expires_at", 0),
    }


def list_by_project(project_key: str,
                    actor: Optional[Actor] = None) -> List[Dict[str, Any]]:
    """
    某项目的全部授权记录，pending 排最前（那是需要动作的一批）。

    传入 actor 时每条记录多带一个 `canDecide`：当前操作者能否处理这条待审批
    申请。前端据此决定按钮是「前往处理」还是「查看」，真正的校验仍在服务端
    签发处理链接时再做一次，这个字段只是展示用。
    """
    meta = metadata.load_metadata()
    grants = _bucket(meta).get(project_key)
    if not isinstance(grants, dict):
        return []
    project_meta = meta.get(project_key) or {}
    out = []
    for uid, rec in grants.items():
        if not isinstance(rec, dict):
            continue
        entry = _public(project_key, uid, rec)
        if actor is not None:
            entry["canDecide"] = can_decide(actor, project_meta, rec)
            # 撤销沿用原规则（管理员或项目负责人），与 DELETE /api/grants 的校验一致
            entry["canRevoke"] = can_manage_grants(actor, project_meta)
        out.append(entry)
    return sorted(out, key=lambda x: (x["status"] != STATUS_PENDING,
                                      not x["effective"], x["name"]))


def list_by_user(user_id: str,
                 actor: Optional[Actor] = None) -> List[Dict[str, Any]]:
    """某用户被授权的全部项目。传入 actor 时同样附带 canDecide / canRevoke。"""
    if not user_id:
        return []
    meta = metadata.load_metadata()
    out = []
    for project_key, grants in _bucket(meta).items():
        if not isinstance(grants, dict):
            continue
        record = grants.get(user_id)
        if isinstance(record, dict):
            entry = _public(project_key, user_id, record)
            project_meta = meta.get(project_key) or {}
            entry["projectTitle"] = project_meta.get("title") or (
                project_key[5:] if project_key.startswith("file:") else project_key)
            if actor is not None:
                entry["canDecide"] = can_decide(actor, project_meta, record)
                entry["canRevoke"] = can_manage_grants(actor, project_meta)
            out.append(entry)
    return sorted(out, key=lambda x: (x["status"] != STATUS_PENDING,
                                      x.get("projectTitle", "")))


def pending_count() -> int:
    """待审批总数，供导航栏红点用。"""
    total = 0
    for grants in _bucket(metadata.load_metadata()).values():
        if isinstance(grants, dict):
            total += sum(1 for r in grants.values()
                         if isinstance(r, dict) and r.get("status") == STATUS_PENDING)
    return total


def pending_summary() -> List[Dict[str, Any]]:
    """
    全站待审批与已生效的授权总览，`GET /api/grants` 不带参数时返回。

    做成「按项目聚合」而不是平铺全部记录：44 个项目 × 潜在几十个协作方会让
    一次响应变得很大，而管理界面的首屏只需要知道「哪些项目有待办」。
    点进某个项目再用 `?project=` 拿明细。
    """
    meta = metadata.load_metadata()
    out = []
    for project_key, grants in _bucket(meta).items():
        if not isinstance(grants, dict) or not grants:
            continue
        records = [r for r in grants.values() if isinstance(r, dict)]
        project_meta = meta.get(project_key) or {}
        out.append({
            "projectKey": project_key,
            "projectTitle": project_meta.get("title") or (
                project_key[5:] if project_key.startswith("file:") else project_key),
            "ownerName": user_directory.get_display_name(
                owner_of(project_meta)) if owner_of(project_meta) else "",
            "pending": sum(1 for r in records if r.get("status") == STATUS_PENDING),
            "approved": sum(1 for r in records if is_effective(r)),
            "total": len(records),
        })
    return sorted(out, key=lambda x: (-x["pending"], -x["approved"],
                                      x["projectTitle"]))


# ── 审批人范围与站内处理权限 ─────────────────────────────────────────────────
#
# 角色口径（「运维」即超级管理员）：
# - 运维：可查看全部授权记录，可处理全部尚未处理的申请。
# - 管理员：可查看全部授权记录；只能处理自己作为审批人收到的申请。
# - 项目负责人 / 其他收到过申请的审批人：只能查看与自己有关的项目，
#   并处理自己收到的申请。
#
# 「处理资格」跟随当前角色而不是只看创建申请时的快照：快照里的人若已不再是
# 管理员或负责人，就不应继续替这个项目做决定；反过来，项目换了新负责人，新
# 负责人应当能处理该项目尚未处理的申请。

def _approver_snapshot(record: Any) -> List[str]:
    """申请创建时记录的审批人 user_id 列表；缺失或格式不对一律视为空。"""
    ids = record.get("approver_ids") if isinstance(record, dict) else None
    if not isinstance(ids, list):
        return []
    return [i for i in ids if isinstance(i, str) and i]


def _is_request_record(record: Any) -> bool:
    """这条记录是否来自一次访问申请（而不是运维直接授权）。"""
    if not isinstance(record, dict):
        return False
    return bool(_approver_snapshot(record)) or record.get("channel") == CHANNEL_EMAIL


def can_view_project(actor: Optional[Actor], project_meta: Optional[Dict[str, Any]],
                     records: Optional[Dict[str, Any]]) -> bool:
    """能否查看该项目的授权记录：管理员、当前负责人，或曾被列为审批人。"""
    if actor is None or not actor.user_id or not actor.is_active:
        return False
    if actor.is_admin:
        return True
    owner_id = owner_of(project_meta)
    if owner_id and owner_id == actor.user_id:
        return True
    if not isinstance(records, dict):
        return False
    return any(actor.user_id in _approver_snapshot(rec) for rec in records.values())


def can_decide(actor: Optional[Actor], project_meta: Optional[Dict[str, Any]],
               record: Optional[Dict[str, Any]]) -> bool:
    """能否处理这条申请：仅限 pending；运维、当前负责人、或被列为审批人的管理员。"""
    if actor is None or not actor.user_id or not actor.is_active:
        return False
    if not isinstance(record, dict) or record.get("status") != STATUS_PENDING:
        return False
    if actor.is_super:
        return True
    owner_id = owner_of(project_meta)
    if owner_id and owner_id == actor.user_id:
        return True
    return actor.is_admin and actor.user_id in _approver_snapshot(record)


def has_inbox(actor: Optional[Actor], meta: Optional[Dict[str, Any]] = None) -> bool:
    """
    是否应当显示「访问授权」入口：管理员，或收到过访问申请的人。

    「收到过」指：被列为某条申请的审批人，或是已有申请的项目的当前负责人。
    """
    if actor is None or not actor.user_id or not actor.is_active:
        return False
    if actor.is_admin:
        return True
    meta = meta if meta is not None else metadata.load_metadata()
    for project_key, grants in _bucket(meta).items():
        if not isinstance(grants, dict) or not grants:
            continue
        if actor.user_id in {i for rec in grants.values()
                             for i in _approver_snapshot(rec)}:
            return True
        if (owner_of(meta.get(project_key)) == actor.user_id
                and any(_is_request_record(rec) for rec in grants.values())):
            return True
    return False


def pending_count_for(actor: Optional[Actor], meta: Optional[Dict[str, Any]] = None) -> int:
    """当前操作者「自己能处理」的待审批数，供导航栏红点使用。"""
    if actor is None or not actor.user_id or not actor.is_active:
        return 0
    meta = meta if meta is not None else metadata.load_metadata()
    total = 0
    for project_key, grants in _bucket(meta).items():
        if not isinstance(grants, dict):
            continue
        project_meta = meta.get(project_key) or {}
        total += sum(1 for rec in grants.values()
                     if can_decide(actor, project_meta, rec))
    return total


def summary_for(actor: Optional[Actor]) -> List[Dict[str, Any]]:
    """
    当前操作者可见的授权总览，按项目聚合。

    管理员与运维看全部项目；其余审批人只看与自己有关的项目。`myPending` 是其中
    当前操作者自己能处理的待审批数，前端据此区分「前往处理」与「查看」。
    """
    meta = metadata.load_metadata()
    out = []
    for project_key, grants in _bucket(meta).items():
        if not isinstance(grants, dict) or not grants:
            continue
        project_meta = meta.get(project_key) or {}
        if not can_view_project(actor, project_meta, grants):
            continue
        records = [r for r in grants.values() if isinstance(r, dict)]
        out.append({
            "projectKey": project_key,
            "projectTitle": project_meta.get("title") or (
                project_key[5:] if project_key.startswith("file:") else project_key),
            "ownerName": user_directory.get_display_name(
                owner_of(project_meta)) if owner_of(project_meta) else "",
            "pending": sum(1 for r in records if r.get("status") == STATUS_PENDING),
            "myPending": sum(1 for r in records
                             if can_decide(actor, project_meta, r)),
            "approved": sum(1 for r in records if is_effective(r)),
            "total": len(records),
        })
    return sorted(out, key=lambda x: (-x["myPending"], -x["pending"],
                                      -x["approved"], x["projectTitle"]))


def records_of(project_key: str,
               meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """某项目的原始授权记录（只读副本）。"""
    meta = meta if meta is not None else metadata.load_metadata()
    grants = _bucket(meta).get(project_key)
    return dict(grants) if isinstance(grants, dict) else {}


def drop_project(project_key: str) -> int:
    """
    项目被删除时清理它的全部授权记录（需求 6.7），返回清掉的条数。

    不清理的后果是脏数据会一直留着，而且如果日后有新项目复用了同一个标识
    （`allocate_unique_project_name()` 保证不会，但不该依赖另一个模块的性质），
    旧授权会凭空生效。
    """
    if not project_key:
        return 0
    with metadata._store.transaction() as meta:
        grants = _bucket(meta)
        record = grants.pop(project_key, None)
        return len(record) if isinstance(record, dict) else 0
