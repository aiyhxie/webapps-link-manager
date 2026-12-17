"""
Structured audit log for WebApps Link Manager.

功能说明：
- 以 JSON Lines 格式（logs/audit.jsonl，一行一条）记录六类审计事件：
    project    : 项目、上传审核与访问授权工作流
    login      : 登录、退出、验证码与认证失败
    register   : 首次完成资料并注册为可用账号
    admin      : 已验证超级管理员对管理员名单的增删改
    management : 系统配置、普通账号管理与运行安全事件
    access     : IP 的项目级访问（只记项目入口，不记静态资源/子页面）
- 支持按关键字(q)、操作者(actor: IP 或管理员姓名)、类别(category) 查询
- 追加写入使用线程锁保护；文件过大时自动滚动，仅保留最近 MAX_ENTRIES 条

每条记录结构：
{
  "time":       "2026-07-04T15:03:52",   # 本地时间 ISO
  "category":   "project|login|register|admin|management|access",
  "action":     "删除项目",               # 中文动作名
  "actor_id":   "u151897cc..." | "emergency:admin" | "anonymous",
  "actor_name": "谢勇华",                 # 展示名
  "actor_email":"xieyonghua@tojoy.com",   # 供人工排查（actor_id 是摘要，看不出是谁）
  "actor":      "谢勇华" | "192.168.1.10", # 兼容字段，取 actor_name，空则取 IP
  "ip":         "192.168.1.10",           # 始终记录来源 IP
  "target":     "项目标题或对象",          # 涉及的项目/管理员
  "detail":     ""                        # 补充信息（可空）
}

关于 actor_id 的引入（改造前只有 actor）：
原来的 actor 是「管理员姓名或 IP」的混合语义，没有稳定主键 —— 同一个人换网络
就变成另一个 actor，改了名字也追不回来。现在 actor_id 是邮箱派生的稳定标识；
actor 字段保留并取 actor_name，这样既有的按 actor 查询与日志页展示不用改。

历史记录里没有 actor_id / actor_name / actor_email，读取时按空字符串补齐，
不丢弃、不报错。同理，按 actor_id 精确筛选时缺该字段的历史记录被排除在结果外
—— 它们没有可比较的主键，硬凑进去只会给出错误的归属。
"""
import json
import re
import threading
from datetime import datetime
from typing import List, Dict, Any, Optional

from config import DATA_DIR

_LOG_DIR = DATA_DIR / "logs"
_LOG_DIR.mkdir(parents=True, exist_ok=True)
AUDIT_FILE = _LOG_DIR / "audit.jsonl"

# Keep at most this many entries; trim oldest when the file grows beyond it.
MAX_ENTRIES = 5000
# Only pay the trim cost once the file exceeds this size (bytes).
_TRIM_TRIGGER_BYTES = 2 * 1024 * 1024  # ~2MB

_lock = threading.Lock()

VALID_CATEGORIES = ("project", "login", "register", "admin", "management", "access")

FIELD_MAX = 64
# 邮箱按 SMTP 信封上限留 254，与 email_code.EMAIL_MAX_LENGTH 一致；
# 它比其它字段长得多，所以单独一个上限而不是共用 FIELD_MAX。
EMAIL_MAX = 254
ANONYMOUS_ACTOR_ID = "anonymous"
EMERGENCY_PREFIX = "emergency:"

# 凭据脱敏：即使调用方不小心把这些值拼进了 action/target/detail，也不落盘。
# 兜底而非主防线 —— 主防线是各调用点本来就不传凭据。
#
# 注意最后一条「长随机串」同时覆盖了会话标识、审批令牌（b64u.b64u 形态的两段
# 都超过 40 字符）与 SMTP 授权码。验证码只有 6 位数字，正则挡不住它，只能靠
# 调用点不传 —— email_code 里的审计明确不带明文，测试对此有断言。
_SECRET_PATTERNS = (
    re.compile(r"\b[ut]-[A-Za-z0-9_\-]{20,}\b"),        # 历史遗留的飞书 token 形态
    re.compile(r"\bcli_[A-Za-z0-9]{10,}\b"),            # 历史遗留的 App ID 形态
    re.compile(r"\b[A-Za-z0-9_\-]{40,}\b"),             # 长随机串：会话标识、令牌等
)


def _redact(text: str) -> str:
    """把疑似凭据的片段替换成固定掩码。"""
    out = str(text or "")
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub("***", out)
    return out


def _clip(value: Any) -> str:
    return str(value or "")[:FIELD_MAX]


def log(category: str, action: str, actor: str = "", ip: str = "",
        target: str = "", detail: str = "",
        actor_id: str = "", actor_name: str = "",
        actor_email: Optional[str] = None) -> None:
    """
    追加一条审计记录（线程安全）。

    actor_id / actor_name 未显式传入时尽量回填。actor_email 为 None 时按
    actor_id 回填；显式传入空字符串则禁止回填，供包含邮箱的认证流程保留脱敏。

    actor_email 的用途是人工排查：actor_id 是邮箱的 sha256 摘要，看到
    `u151897cc...` 无法判断是谁，而事故复盘时「这条是谁干的」是第一个问题。
    """
    resolved_name = actor_name or actor or ""
    resolved_id = actor_id or ""
    resolved_email = actor_email if actor_email is not None else ""
    if actor_email is None and resolved_id:
        # 由 user_id 反查邮箱。放在这里而不是要求每个调用点都传，是因为调用点
        # 有几十处，漏一处就是一条查不到人的记录。查不到（应急通道、匿名）
        # 时留空，不报错。
        try:
            import user_directory
            resolved_email = user_directory.get_email(resolved_id) or ""
        except Exception:
            resolved_email = ""
    entry = {
        "time": datetime.now().isoformat(timespec="seconds"),
        "category": category,
        "action": _redact(action),
        "actor_id": _clip(resolved_id),
        "actor_name": _clip(resolved_name),
        "actor_email": str(resolved_email or "")[:EMAIL_MAX],
        # 兼容字段：保持既有查询与日志页可用
        "actor": _clip(resolved_name or ip or ""),
        "ip": ip or "",
        "target": _redact(_clip(target) if len(str(target or "")) <= FIELD_MAX else target),
        "detail": _redact(detail or ""),
    }
    line = json.dumps(entry, ensure_ascii=False)
    with _lock:
        try:
            with AUDIT_FILE.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
            _maybe_trim_locked()
        except OSError:
            pass  # never let logging break the request


def _maybe_trim_locked() -> None:
    """Trim the file to the most recent MAX_ENTRIES if it grew too large.
    Caller must hold _lock."""
    try:
        if not AUDIT_FILE.exists() or AUDIT_FILE.stat().st_size <= _TRIM_TRIGGER_BYTES:
            return
        lines = AUDIT_FILE.read_text(encoding="utf-8").splitlines()
        if len(lines) > MAX_ENTRIES:
            keep = lines[-MAX_ENTRIES:]
            AUDIT_FILE.write_text("\n".join(keep) + "\n", encoding="utf-8")
    except OSError:
        pass


def _load_all() -> List[Dict[str, Any]]:
    """
    Load all entries (oldest first). Tolerates malformed lines.

    历史记录缺少 actor_id / actor_name 时补空字符串 —— 既不丢记录也不报错，
    这样改造前的日志在新界面上依然完整可读（需求 10.8）。
    """
    if not AUDIT_FILE.exists():
        return []
    out = []
    try:
        for line in AUDIT_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict):
                entry.setdefault("actor_id", "")
                entry.setdefault("actor_name", entry.get("actor", ""))
                entry.setdefault("actor_email", "")
                entry.setdefault("ip", "")
            out.append(entry)
    except OSError:
        return []
    return out


# Event-type classification (增/删/改/登录访问), derived from the `action`
# field for filtering purposes. Distinct from `category`
# (project/login/register/admin/management/access), which groups records by
# subject matter, not by the kind of operation.
_ACTION_TYPE_KEYWORDS = [
    # 顺序即优先级：先匹配到的胜出。「撤销访问权限」含「撤销」也含「权限」，
    # 归入 delete 而不是 update —— 从使用者的角度它是「收回」而非「调整」。
    ("delete", ["删除", "撤销", "移除", "停用"]),
    ("create", ["新建", "创建", "添加", "上传", "授予", "批准", "申请", "注册"]),
    ("update", ["编辑", "设置密码", "清除密码", "恢复版本", "修改密码", "更新",
                "延期", "启用", "完善资料", "拒绝"]),
    ("access", ["登录", "退出", "查看项目", "发码", "验证码", "访问被拒"]),
]

ACTION_TYPES = ("create", "delete", "update", "access")


def classify_action_type(action: str) -> str:
    """Classify an action string into create/delete/update/access."""
    for action_type, keywords in _ACTION_TYPE_KEYWORDS:
        if any(kw in action for kw in keywords):
            return action_type
    return "other"


def query(q: str = "", actor: str = "", ip: str = "", category: str = "",
          action_type: str = "", page: int = 1, page_size: int = 100,
          actor_id: str = "") -> Dict[str, Any]:
    """Return matching entries, newest first, paginated.

    - q: case-insensitive substring match across action/target/detail/actor/ip
    - actor: case-insensitive substring match against the actor field only
    - ip: case-insensitive substring match against the ip field only
    - category: exact match against one of VALID_CATEGORIES
    - action_type: exact match against one of ACTION_TYPES (see classify_action_type)
    - page/page_size: 1-indexed pagination

    Returns {"logs": [...], "total": N, "page": P, "pageSize": S}
    """
    entries = _load_all()
    q = (q or "").strip().lower()
    actor = (actor or "").strip().lower()
    ip = (ip or "").strip().lower()
    category = (category or "").strip()
    action_type = (action_type or "").strip()
    actor_id_filter = (actor_id or "").strip()

    def matches(e: Dict[str, Any]) -> bool:
        if category and e.get("category") != category:
            return False
        if action_type and classify_action_type(e.get("action", "")) != action_type:
            return False
        # actor_id 是精确匹配、区分大小写、不做子串匹配；缺该字段的历史记录
        # 被排除在结果之外（需求 10.9）
        if actor_id_filter and e.get("actor_id", "") != actor_id_filter:
            return False
        if actor and actor not in str(e.get("actor", "")).lower():
            return False
        if ip and ip not in str(e.get("ip", "")).lower():
            return False
        if q:
            hay = " ".join(str(e.get(k, "")) for k in
                           ("action", "target", "detail", "actor", "actor_id",
                            "actor_name", "actor_email", "ip", "category")).lower()
            if q not in hay:
                return False
        return True

    filtered = [e for e in entries if matches(e)]
    filtered.reverse()  # newest first

    total = len(filtered)
    page = max(1, page)
    page_size = max(1, min(page_size, 500))
    start = (page - 1) * page_size
    page_items = filtered[start:start + page_size]

    return {"logs": page_items, "total": total, "page": page, "pageSize": page_size}
