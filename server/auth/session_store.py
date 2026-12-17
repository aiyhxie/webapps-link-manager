"""
会话存储：会话记录、OAuth state、跨域跳转凭证 jti、应急通道失败计数、
邮箱验证码记录、发信配额计数。

设计要点：
- 复用项目现有的 AtomicJSONStore（原子写入 + 自动备份 + 跨进程文件锁），
  不引入 SQLite。多 worker 部署下 flock 仍然正确。
- 时间统一为 UTC 秒级整数，避免时区与字符串比较带来的歧义。
- 过期判定一律用**严格大于**：空闲时长等于 604800 秒仍然有效，
  当前时间等于绝对过期时间仍然有效。这条边界口径在需求里是明确的。
- 活跃时间 5 分钟节流：300 秒内的重复请求不落盘，避免每个请求都全量重写文件。
  按几十人规模，正常使用下每人每 5 分钟最多一次写入。用户数到数百人时
  应换成 SQLite，这是本实现有意接受的容量上界。

容器结构（auth_sessions.json）：
{
  "sessions":  { "<sid>": {user_id, name, email, domain, kind, stage,
                           account_kind, created_at, last_seen_at, expires_at} },
  "grant_tokens": { "<jti>": {project_key, applicant_id, approver_id,
                              expires_at, used} },
  "states":    { "<state>": {return_to, redirect_uri, expires_at, used} },
  "handoffs":  { "<jti>": {user_id, expires_at, used} },
  "emergency_failures": { "<account>": {count, first_at, blocked_until} },
  "email_codes": { "<user_id>": {code_hmac, expires_at, attempts,
                                 blocked_until, sent_at} },
  "send_quota": { "day": "YYYY-MM-DD", "total": 0,
                  "per_email": {"<user_id>": 0},
                  "per_ip": {"<ip>": {"hour": 0, "count": 0}} }
}

`email_codes` 的键是邮箱派生的 `user_id`，不是邮箱本身：这个文件在服务器上
是一份普通 JSON，用 `user_id` 做键意味着即便被人 `cat` 了也不会拿到一批可用的
邮箱地址。记录里存的是验证码的 HMAC 摘要，明文只存在于发出去的那封邮件里。

`send_quota` 是唯一带「自然日语义」的容器：日期变化时重置 `total` 与
`per_email`，`per_ip` 按小时桶重置。计数落盘而非放内存，是因为需求要求进程
重启后配额不清零 —— 内存计数在一天里重启几次就等于没有上限。
"""
import hmac
import json
import logging
import secrets
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

_server_dir = Path(__file__).parent.parent.resolve()
if str(_server_dir) not in sys.path:
    sys.path.insert(0, str(_server_dir))

import config
import audit
from atomic_store import AtomicJSONStore

logger = logging.getLogger("webapps.auth.session_store")

DOMAIN_ADMIN = "admin"
DOMAIN_PREVIEW = "preview"
VALID_DOMAINS = (DOMAIN_ADMIN, DOMAIN_PREVIEW)

KIND_EMAIL = "email"
KIND_EMERGENCY = "emergency"

# 飞书时期写入的 kind 取值。身份提供方换成邮箱之后不再产生这个值，但盘上可能
# 还留着旧会话记录。保留常量并在读取时归一成 KIND_EMAIL —— 让老会话平滑失效
# （它们的 user_id 是 ou_ 开头的，查不到档案，自然按未认证处理），
# 而不是在读取时抛异常把服务搞挂。
KIND_FEISHU_LEGACY = "feishu"

# 会话阶段。profile_pending 是「邮箱已验证但还没填姓名与部门」的半登录态，
# 它只能访问资料完善接口，其余一律 403（需求 3.2）。
STAGE_ACTIVE = "active"
STAGE_PROFILE_PENDING = "profile_pending"
VALID_STAGES = (STAGE_ACTIVE, STAGE_PROFILE_PENDING)

_EMPTY = {
    "sessions": {},
    "states": {},
    "handoffs": {},
    "emergency_failures": {},
    "email_codes": {},
    "send_quota": {},
    "grant_tokens": {},
}

_store = AtomicJSONStore(config.AUTH_SESSIONS_FILE, empty_default=_EMPTY)


def _now() -> int:
    return int(time.time())


def _day_key(now: Optional[int] = None) -> str:
    """
    发信配额的「自然日」标识，按**本地时区**取日期。

    刻意不用 UTC：运维看的是本地日历，「今天还能发几封」这句话里的今天必须
    和人脑里的今天一致，否则每天早上 8 点（东八区）配额突然清零，排查时会
    以为是 bug。
    """
    current = _now() if now is None else now
    return time.strftime("%Y-%m-%d", time.localtime(current))


def _hour_key(now: Optional[int] = None) -> int:
    """
    IP 配额的小时桶标识，取「时间戳整除 3600」这个绝对桶号。

    用绝对桶号而不是 0~23 的本地小时数，是为了让桶号单调递增：0~23 会在跨日
    时回绕，回绕后旧记录的 hour 可能与当前小时相等，于是昨天同一钟点的计数被
    当成本小时的继续累加。整除 3600 不存在这个问题，且整小时偏移的时区下桶
    边界与本地钟点边界仍然重合。
    """
    current = _now() if now is None else now
    return current // 3600


def _container(data: Dict[str, Any], name: str) -> Dict[str, Any]:
    """取容器，缺失时就地补上——兼容早期写入的不完整文件。"""
    if not isinstance(data.get(name), dict):
        data[name] = {}
    return data[name]


# ── 会话 ─────────────────────────────────────────────────────────────────────

def _is_expired(record: Dict[str, Any], now: Optional[int] = None) -> bool:
    """
    过期判定。两个条件任一命中即过期：
    - 空闲时长严格大于 SESSION_IDLE_MAX
    - 当前时间严格大于绝对过期时间
    """
    current = _now() if now is None else now
    last_seen = record.get("last_seen_at")
    expires_at = record.get("expires_at")
    if not isinstance(last_seen, int) or not isinstance(expires_at, int):
        return True                      # 字段缺失或类型不对，按过期处理
    if current - last_seen > config.SESSION_IDLE_MAX:
        return True
    if current > expires_at:
        return True
    return False


def create_session(user_id: str, name: str, domain: str,
                   kind: str = KIND_EMAIL,
                   ttl: Optional[int] = None,
                   *,
                   email: str = "",
                   account_kind: str = "",
                   stage: str = STAGE_ACTIVE,
                   account_expires_at: int = 0) -> str:
    """
    创建会话并返回会话标识（256 位熵）。

    last_seen_at 与 created_at 一并设为当前时间，保证新建会话立刻能通过
    过期检查（否则 last_seen_at 缺省为 0 会被当成早已过期）。

    ttl 为 None 时用默认的绝对上限；应急通道传入固定的 60 分钟，
    且该有效期不会被 touch() 续期。

    **会话绝对过期时间取「会话上限」与「账号到期时间」的较早者**（需求 2.6）。
    不这么做的话会出现「账号已经过期但会话还活着」：外部账号 7 天到期，而会话
    上限是 30 天，于是外包在账号失效后还能再用 23 天 —— 7 天有效期这个设计的
    全部意义就没了。`account_expires_at` 传 0 表示不设账号上限（应急通道、
    以及迁移前没有该字段的老账号）。

    额外字段做成 keyword-only：现有调用点都是 `create_session(uid, name, domain)`
    的位置参数写法，把新字段放在 `*` 之后可以保证不会有人不小心把 email 传进
    kind 的位置。
    """
    if domain not in VALID_DOMAINS:
        raise ValueError(f"domain 必须是 {VALID_DOMAINS} 之一")
    if stage not in VALID_STAGES:
        raise ValueError(f"stage 必须是 {VALID_STAGES} 之一")
    session_id = secrets.token_urlsafe(32)          # 32 字节 = 256 位熵
    now = _now()
    lifetime = config.SESSION_ABSOLUTE_MAX if ttl is None else ttl
    expires_at = now + lifetime
    if isinstance(account_expires_at, int) and account_expires_at > 0:
        expires_at = min(expires_at, account_expires_at)
    with _store.transaction() as data:
        _container(data, "sessions")[session_id] = {
            "user_id": user_id,
            "name": name,
            "email": email,
            "domain": domain,
            "kind": kind,
            "stage": stage,
            "account_kind": account_kind,
            "created_at": now,
            "last_seen_at": now,
            "expires_at": expires_at,
        }
    return session_id


def get_valid_session(session_id: str, domain: str) -> Optional[Dict[str, Any]]:
    """
    取一条有效会话。以下情况返回 None：
    - 标识为空或不存在
    - 已过期（同时把过期记录删掉）
    - 会话所属域与请求域不一致（两域会话互不通用，且不刷新活跃时间）
    """
    if not session_id:
        return None
    data = _store.load()
    record = _container(data, "sessions").get(session_id)
    if not isinstance(record, dict):
        return None
    if record.get("domain") != domain:
        return None
    if _is_expired(record):
        delete_session(session_id)
        return None
    return _normalized_session(record)


def _normalized_session(record: Dict[str, Any]) -> Dict[str, Any]:
    """
    返回会话副本，并补齐/归一新增字段。

    存在的意义是让**迁移前写入的老会话记录**能被新代码安全读取：那些记录没有
    `stage` / `account_kind` / `email`，也可能带着 `kind="feishu"`。缺 `stage`
    时补 `active` 而不是 `profile_pending` —— 老会话的主人当年已经登录过了，
    把他们打回资料完善页是无谓的打扰；真正拦住他们的是 `user_id` 查不到档案。
    """
    out = dict(record)
    if out.get("kind") == KIND_FEISHU_LEGACY:
        out["kind"] = KIND_EMAIL
    if out.get("stage") not in VALID_STAGES:
        out["stage"] = STAGE_ACTIVE
    out.setdefault("email", "")
    out.setdefault("account_kind", "")
    return out


def promote_session_stage(session_id: str) -> bool:
    """
    把会话从 profile_pending 提升为 active。资料完善成功后调用。

    只改阶段、不重建会话：重建会换掉 Cookie 值，而此刻用户正停在资料完善页上，
    多一次 Set-Cookie 往返只会增加出错的机会（需求 3.5 要求无需重新登录）。
    """
    if not session_id:
        return False
    with _store.transaction() as data:
        record = _container(data, "sessions").get(session_id)
        if not isinstance(record, dict):
            return False
        record["stage"] = STAGE_ACTIVE
        return True


def touch(session_id: str) -> None:
    """
    刷新活跃时间，5 分钟节流。

    应急通道会话（kind=emergency）有固定有效期，不做续期——这里只更新
    last_seen_at，不动 expires_at，所以对它天然安全。
    """
    now = _now()
    data = _store.load()
    record = _container(data, "sessions").get(session_id)
    if not record:
        return
    last_seen = record.get("last_seen_at", 0)
    if isinstance(last_seen, int) and now - last_seen <= config.SESSION_TOUCH_INTERVAL:
        return                                       # 节流窗口内，不落盘
    with _store.transaction() as tx:
        tx_record = _container(tx, "sessions").get(session_id)
        if tx_record is not None:
            tx_record["last_seen_at"] = now


def delete_session(session_id: str) -> bool:
    """
    删除会话，幂等：记录不存在时同样返回成功语义（False 仅表示原本不存在）。
    只删指定标识这一条，不影响同一用户在另一个域的会话。
    """
    if not session_id:
        return False
    with _store.transaction() as data:
        sessions = _container(data, "sessions")
        return sessions.pop(session_id, None) is not None


def count_sessions() -> int:
    return len(_container(_store.load(), "sessions"))


# ── OAuth state ──────────────────────────────────────────────────────────────

def create_state(return_to: str, redirect_uri: str) -> str:
    """创建 OAuth state（128 位熵），记录回跳路径与本次使用的回调地址。"""
    state = secrets.token_urlsafe(16)               # 16 字节 = 128 位熵
    with _store.transaction() as data:
        _container(data, "states")[state] = {
            "return_to": return_to,
            "redirect_uri": redirect_uri,
            "expires_at": _now() + config.OAUTH_STATE_TTL,
            "used": False,
        }
    return state


def consume_state(state: str) -> Optional[Dict[str, Any]]:
    """
    一次性消费 state：存在、未过期、未使用才返回记录，并在同一个事务里
    标记为已使用。先标记再让调用方去换令牌，避免并发重放。

    四种失败（缺失 / 无记录 / 已过期 / 已使用）统一返回 None，
    调用方一律按 400 处理，不区分原因。
    """
    if not state:
        return None
    with _store.transaction() as data:
        record = _container(data, "states").get(state)
        if not record or record.get("used"):
            return None
        expires_at = record.get("expires_at")
        if not isinstance(expires_at, int) or _now() > expires_at:
            return None
        record["used"] = True
        return dict(record)


# ── 跨域跳转凭证 jti ─────────────────────────────────────────────────────────

def register_handoff(user_id: str) -> str:
    """登记一个跳转凭证 jti，返回该 jti。签名部分由 signing 模块负责。"""
    jti = secrets.token_urlsafe(16)
    with _store.transaction() as data:
        _container(data, "handoffs")[jti] = {
            "user_id": user_id,
            "expires_at": _now() + config.HANDOFF_TTL,
            "used": False,
        }
    return jti


def consume_handoff(jti: str, user_id: str) -> bool:
    """
    一次性消费跳转凭证。要求存在、未过期、未使用，且 user_id 与登记时一致
    （凭证 payload 可被读取但不可伪造，这里再比一次防止张冠李戴）。
    """
    if not jti:
        return False
    with _store.transaction() as data:
        record = _container(data, "handoffs").get(jti)
        if not record or record.get("used"):
            return False
        expires_at = record.get("expires_at")
        if not isinstance(expires_at, int) or _now() > expires_at:
            return False
        if record.get("user_id") != user_id:
            return False
        record["used"] = True
        return True


# ── 授权审批令牌 jti ─────────────────────────────────────────────────────────

def register_grant_token(project_key: str, applicant_id: str,
                         approver_id: str, ttl: Optional[int] = None,
                         kind: str = "grant") -> str:
    """
    登记一个授权审批令牌的 jti，返回该 jti。签名部分由 signing 模块负责。

    落库的意义只有一个：让令牌**只能被消费一次**。签名本身保证了不可伪造，
    但签名是无状态的 —— 同一个签名串重放一百次都验得过。审批是有副作用的
    动作，必须有一份「用过了」的记录（需求 7.7）。

    同时记下项目与申请人，`consume_grant_token()` 会再比一次。令牌 payload
    是可读的（只是不可伪造），比一次能挡住「拿 A 项目的令牌去批 B 项目」
    这种张冠李戴 —— 虽然签名已经覆盖了这些字段，多一道校验的成本是零。
    """
    jti = secrets.token_urlsafe(16)
    lifetime = config.GRANT_TOKEN_TTL if ttl is None else ttl
    with _store.transaction() as data:
        _container(data, "grant_tokens")[jti] = {
            "kind": kind,
            "project_key": project_key,
            "applicant_id": applicant_id,
            "approver_id": approver_id,
            "expires_at": _now() + lifetime,
            "used": False,
        }
    return jti


def peek_grant_token(jti: str) -> Optional[Dict[str, Any]]:
    """
    只读地取令牌记录，**不消费**。

    审批确认页（GET）用它渲染「这是谁申请哪个项目」，绝不能在这一步标记已用 ——
    企业邮箱安全网关会自动预取邮件里的链接，一旦 GET 就消费掉，审批人真正点开
    时会看到「链接已失效」，而实际上没人做过任何决定（Property 12）。
    """
    if not jti:
        return None
    record = _container(_store.load(), "grant_tokens").get(jti)
    if not isinstance(record, dict):
        return None
    if record.get("used"):
        return None
    expires_at = record.get("expires_at")
    if not isinstance(expires_at, int) or _now() > expires_at:
        return None
    return dict(record)


def consume_grant_token(jti: str, project_key: str = "",
                        applicant_id: str = "",
                        kind: str = "grant") -> Optional[Dict[str, Any]]:
    """
    一次性消费审批令牌，返回记录副本；失败返回 None。

    要求存在、未过期、未使用，且（传了的话）项目与申请人与登记时一致。
    「判断 + 标记」在同一事务内，因此审批人连点两次「同意」只会生效一次。
    """
    if not jti:
        return None
    with _store.transaction() as data:
        record = _container(data, "grant_tokens").get(jti)
        if not isinstance(record, dict) or record.get("used"):
            return None
        expires_at = record.get("expires_at")
        if not isinstance(expires_at, int) or _now() > expires_at:
            return None
        if project_key and record.get("project_key") != project_key:
            return None
        if applicant_id and record.get("applicant_id") != applicant_id:
            return None
        # kind 不匹配即拒绝：防止拿一张「上传审核」令牌去消费「项目授权」，
        # 两者的 payload 结构相同，只靠签名区分不了用途。
        # 缺 kind 的旧令牌按 grant 处理（改造前只有这一种）。
        if (record.get("kind") or "grant") != kind:
            return None
        record["used"] = True
        return dict(record)


# ── 应急通道失败计数（15 分钟滑动窗口）──────────────────────────────────────

def emergency_is_blocked(account: str) -> Tuple[bool, int]:
    """返回 (是否处于封禁中, 剩余秒数)。"""
    data = _store.load()
    record = _container(data, "emergency_failures").get(account)
    if not record:
        return False, 0
    blocked_until = record.get("blocked_until")
    if isinstance(blocked_until, int):
        remaining = blocked_until - _now()
        if remaining > 0:
            return True, remaining
    return False, 0


def emergency_record_failure(account: str, window: int = 900,
                             threshold: int = 5) -> None:
    """
    记录一次登录失败。滑动窗口内累计达到阈值则封禁同样长度的时间。
    窗口外的旧失败自动作废（不是简单累加，避免一天下来凑满 5 次被误封）。
    """
    now = _now()
    with _store.transaction() as data:
        failures = _container(data, "emergency_failures")
        record = failures.get(account) or {}
        first_at = record.get("first_at")
        count = record.get("count", 0)
        if not isinstance(first_at, int) or now - first_at > window:
            first_at, count = now, 0     # 窗口已过，重新起算
        count += 1
        record.update({"count": count, "first_at": first_at})
        if count >= threshold:
            record["blocked_until"] = now + window
        failures[account] = record


def emergency_clear_failures(account: str) -> None:
    """登录成功后清零该账号的失败计数与封禁状态。"""
    with _store.transaction() as data:
        _container(data, "emergency_failures").pop(account, None)


# ── 邮箱验证码记录 ───────────────────────────────────────────────────────────

def get_email_code(user_id: str) -> Optional[Dict[str, Any]]:
    """
    取一条验证码记录的副本；不存在返回 None。

    这里**不做过期判定**，与 `get_valid_session()` 的风格刻意不同：验证码记录
    里的 `blocked_until` 与 `sent_at` 在码本身过期之后仍然有意义（封禁要继续、
    冷却要继续），过期判定属于调用方（`email_code.verify_code()`）的语义。
    """
    if not user_id:
        return None
    record = _container(_store.load(), "email_codes").get(user_id)
    return dict(record) if isinstance(record, dict) else None


def save_email_code(user_id: str, code_hmac: str, expires_at: int) -> None:
    """
    写入新签发的验证码摘要与过期时间。

    三个字段的处置各不相同，都是刻意的：
    - `attempts` 归零：新码给新的尝试预算，否则上一个码错了两次会连累新码。
    - `blocked_until` **保留**：否则「连错 5 次被封 15 分钟」只要重新发一次码
      就能解除，那道限流等于不存在。
    - `sent_at` **保留**：冷却计时的基准是「上一次真的发出去」的时刻，本函数
      在发信之前就被调用，此时还没有新的发送时刻可写。

    调用方必须在发信成功后再调 `mark_email_code_sent()`。
    """
    with _store.transaction() as data:
        codes = _container(data, "email_codes")
        previous = codes.get(user_id) or {}
        blocked_until = previous.get("blocked_until")
        sent_at = previous.get("sent_at")
        codes[user_id] = {
            "code_hmac": code_hmac,
            "expires_at": int(expires_at),
            "attempts": 0,
            "blocked_until": blocked_until if isinstance(blocked_until, int) else 0,
            "sent_at": sent_at if isinstance(sent_at, int) else 0,
        }


def mark_email_code_sent(user_id: str, sent_at: Optional[int] = None) -> None:
    """
    标记验证码已成功发出，刷新冷却计时基准。

    发信失败时绝不调用本函数：`sent_at` 不动，用户马上重试就不会被冷却挡住
    （需求 4.11）—— 失败的那次不该占用他 60 秒。
    """
    stamp = _now() if sent_at is None else int(sent_at)
    with _store.transaction() as data:
        record = _container(data, "email_codes").get(user_id)
        if record is not None:
            record["sent_at"] = stamp


def clear_email_code(user_id: str) -> None:
    """删除验证码记录。校验成功后调用，避免同一个码留在盘上等着被再试一次。"""
    if not user_id:
        return
    with _store.transaction() as data:
        _container(data, "email_codes").pop(user_id, None)


# 验证码消费的三种结果。刻意只有三种而不是「无记录/已过期/摘要不符」各一种：
# 调用方拿不到区分，也就没法把「这个邮箱有没有待验证的码」当探测手段用
# （需求 1.11）。
CODE_OK = "ok"
CODE_BLOCKED = "blocked"
CODE_INVALID = "invalid"


def consume_email_code(user_id: str, code_hmac: str,
                       now: Optional[int] = None) -> Tuple[str, int]:
    """
    一次性消费验证码。返回 (结果, 建议的重试等待秒数)。

    整个「判封禁 → 判过期 → 比摘要 → 删记录 / 累计失败」在**同一个事务**内
    完成，这是 Property 6 的全部依据：两个请求拿着同一个正确的码并发进来时，
    第二个进来时记录已经被删掉，只会得到 CODE_INVALID。如果拆成先读后写，
    两者都会读到有效记录、都签发会话，一个码就换出了两个身份。

    成功即删除记录，因此失败计数与封禁状态一并清零（需求 1.10）——
    不需要额外一次写。

    摘要比较用 `hmac.compare_digest()`：普通的 `==` 会在第一个不同字节处短路，
    逐字节计时就能把摘要试出来（需求 1.12）。

    封禁期内即使摘要正确也拒绝（需求 1.9）：判封禁排在比摘要之前，所以
    「猜中了但正在封禁」和「没猜中」对调用方是同一个结果。
    """
    current = _now() if now is None else now
    if not user_id or not code_hmac:
        return CODE_INVALID, 0

    with _store.transaction() as data:
        codes = _container(data, "email_codes")
        record = codes.get(user_id)
        if not isinstance(record, dict):
            # 没有待验证的记录。不累计失败 —— 否则任何人都能拿别人的邮箱
            # 反复提交，把对方的尝试预算耗光。
            return CODE_INVALID, 0

        blocked_until = record.get("blocked_until")
        if isinstance(blocked_until, int) and blocked_until > current:
            return CODE_BLOCKED, blocked_until - current

        stored = record.get("code_hmac")
        expires_at = record.get("expires_at")
        # 严格大于才算过期：距签发正好 EMAIL_CODE_TTL 秒仍然有效（需求 1.6）
        expired = not isinstance(expires_at, int) or current > expires_at
        matched = (
            isinstance(stored, str) and bool(stored)
            and hmac.compare_digest(stored, code_hmac)
        )

        if matched and not expired:
            del codes[user_id]
            return CODE_OK, 0

        attempts = record.get("attempts")
        attempts = (attempts if isinstance(attempts, int) else 0) + 1
        record["attempts"] = attempts
        if attempts >= config.EMAIL_CODE_MAX_ATTEMPTS:
            record["blocked_until"] = current + config.EMAIL_CODE_BLOCK_WINDOW
            return CODE_BLOCKED, config.EMAIL_CODE_BLOCK_WINDOW
        return CODE_INVALID, 0


# ── 发信配额计数 ─────────────────────────────────────────────────────────────

def _normalized_quota_containers(quota: Dict[str, Any]) -> None:
    """补齐 send_quota 的子容器，兼容加入多账号之前写下的旧数据。"""
    if not isinstance(quota.get("total"), int):
        quota["total"] = 0
    for key in ("per_email", "per_ip", "per_account", "account_state"):
        if not isinstance(quota.get(key), dict):
            quota[key] = {}


def _normalized_quota(data: Dict[str, Any], now: int) -> Dict[str, Any]:
    """
    取 `send_quota` 容器并就地完成自然日切换与字段修复。

    切换写成「日期不等就整体重置」而不是「每天定时清理」：本项目没有定时任务，
    任何依赖后台线程的方案在多 worker 下都会重复执行。按需比对日期是无状态的，
    进程怎么重启都得到同一个结果。
    """
    quota = data.get("send_quota")
    if not isinstance(quota, dict):
        quota = {}
        data["send_quota"] = quota

    day = _day_key(now)
    if quota.get("day") != day:
        # 自然日切换：配额与账号停用状态一起归零。
        # 「当日停用」的语义就是到当天结束，所以这里必须把 account_state 也清掉，
        # 否则昨天被 163 限住的账号今天还是用不了。
        quota.clear()
        quota.update({"day": day, "total": 0, "per_email": {}, "per_ip": {},
                      "per_account": {}, "account_state": {}})
        return quota

    _normalized_quota_containers(quota)
    return quota


def _ip_count(quota: Dict[str, Any], ip: str, hour: int) -> int:
    """取某个 IP 在当前小时桶内的计数；桶号不匹配视为 0。"""
    record = quota.get("per_ip", {}).get(ip)
    if not isinstance(record, dict) or record.get("hour") != hour:
        return 0
    count = record.get("count")
    return count if isinstance(count, int) else 0


def send_quota_counts(user_id: str, ip: str = "",
                      now: Optional[int] = None) -> Tuple[int, int, int]:
    """
    只读地取三项配额的当前用量：(全站今日总数, 该邮箱今日数, 该 IP 本小时数)。

    读路径不落盘：日期或小时已经翻篇时，这里按「归零后的值」返回，真正的重置
    留给下一次 `record_send()` 或 `bootstrap()`。少一次写就少一次全量重写文件，
    而发码请求里每一次检查都会走这条路。
    """
    current = _now() if now is None else now
    data = _store.load()
    quota = data.get("send_quota")
    if not isinstance(quota, dict) or quota.get("day") != _day_key(current):
        return 0, 0, 0

    total = quota.get("total")
    per_email = quota.get("per_email") if isinstance(quota.get("per_email"), dict) else {}
    email_count = per_email.get(user_id)
    return (
        total if isinstance(total, int) else 0,
        email_count if isinstance(email_count, int) else 0,
        _ip_count(quota, ip, _hour_key(current)) if ip else 0,
    )


def account_usage(account_user: str, now: Optional[int] = None) -> int:
    """某个发件账号今日已发出的封数。日期已翻篇时返回 0。"""
    current = _now() if now is None else now
    quota = _store.load().get("send_quota")
    if not isinstance(quota, dict) or quota.get("day") != _day_key(current):
        return 0
    per_account = quota.get("per_account")
    if not isinstance(per_account, dict):
        return 0
    count = per_account.get(account_user)
    return count if isinstance(count, int) else 0


def account_bench_remaining(account_user: str,
                            now: Optional[int] = None) -> Tuple[int, str]:
    """
    该账号还要停用多少秒，以及原因。返回 (剩余秒数, 原因)；未停用则 (0, "")。

    「当日停用」用 -1 表示剩余时间不确定（到当天结束），调用方只需判断非 0。
    """
    current = _now() if now is None else now
    quota = _store.load().get("send_quota")
    if not isinstance(quota, dict) or quota.get("day") != _day_key(current):
        return 0, ""
    state = quota.get("account_state")
    if not isinstance(state, dict):
        return 0, ""
    record = state.get(account_user)
    if not isinstance(record, dict):
        return 0, ""
    if record.get("scope") == "today":
        return -1, str(record.get("reason", ""))
    until = record.get("until")
    if isinstance(until, int) and until > current:
        return until - current, str(record.get("reason", ""))
    return 0, ""


def bench_account(account_user: str, scope: str, reason: str = "",
                  cooldown: int = 0, now: Optional[int] = None) -> None:
    """
    把某个发件账号标记为暂时不可用。

    scope 取 "cooldown"（停用 cooldown 秒）或 "today"（停用到当天结束）。
    状态与配额同容器，因此自然日切换时会一并清零 —— 这正是「当日停用」
    该有的行为，不需要额外的定时清理。
    """
    if not account_user:
        return
    current = _now() if now is None else now
    with _store.transaction() as data:
        quota = _normalized_quota(data, current)
        record: Dict[str, Any] = {"scope": scope, "reason": reason[:120],
                                  "at": current}
        if scope != "today":
            record["until"] = current + max(1, cooldown)
        quota["account_state"][account_user] = record


def clear_account_bench(account_user: str) -> None:
    """解除停用。发信成功后调用，让偶发故障不至于把账号一直挂着。"""
    if not account_user:
        return
    with _store.transaction() as data:
        quota = _normalized_quota(data, _now())
        quota["account_state"].pop(account_user, None)


def clear_current_account_bench_only(account_user: str,
                                     now: Optional[int] = None) -> bool:
    """
    仅清除指定帐号在当前自然日已有的停用标记。

    这是超级管理员手动重新认证成功后的定点恢复操作。它不调用
    _normalized_quota()，因此不会触发跨日配额重置，也绝不改动 total、
    per_email、per_ip 或 per_account。日期不一致时交给正常发码路径处理。
    """
    if not account_user:
        return False
    current = _now() if now is None else now
    with _store.transaction() as data:
        quota = data.get("send_quota")
        if not isinstance(quota, dict) or quota.get("day") != _day_key(current):
            return False
        state = quota.get("account_state")
        if not isinstance(state, dict) or account_user not in state:
            return False
        del state[account_user]
        return True


def account_states(now: Optional[int] = None) -> Dict[str, Any]:
    """全部账号的今日用量与停用状态，供运维脚本与状态接口展示。"""
    current = _now() if now is None else now
    quota = _store.load().get("send_quota")
    if not isinstance(quota, dict) or quota.get("day") != _day_key(current):
        return {"day": _day_key(current), "total": 0,
                "per_account": {}, "account_state": {}}
    return {
        "day": quota.get("day", ""),
        "total": quota.get("total", 0),
        "per_account": dict(quota.get("per_account") or {}),
        "account_state": dict(quota.get("account_state") or {}),
    }


def record_send(user_id: str, ip: str = "", now: Optional[int] = None,
                account_user: str = "") -> None:
    """
    把一次**已经成功**的发信计入配额：全站总量、单邮箱、单 IP、单发件账号。

    读-改-写全程在一个事务里：两个请求同时通过配额检查时，如果各自读到 9 再各
    自写 10，日配额 10 就被发出 11 封。事务里重新读一遍是唯一能保证计数不丢的
    做法，代价是发码路径上多一次文件锁 —— 相对于一次 SMTP 往返可以忽略。
    """
    current = _now() if now is None else now
    hour = _hour_key(current)
    with _store.transaction() as data:
        quota = _normalized_quota(data, current)
        quota["total"] = quota.get("total", 0) + 1

        per_email = quota["per_email"]
        previous = per_email.get(user_id)
        per_email[user_id] = (previous if isinstance(previous, int) else 0) + 1

        if ip:
            per_ip = quota["per_ip"]
            record = per_ip.get(ip)
            if not isinstance(record, dict) or record.get("hour") != hour:
                record = {"hour": hour, "count": 0}
            record["count"] = record.get("count", 0) + 1
            per_ip[ip] = record
        if account_user:
            per_account = quota["per_account"]
            current_count = per_account.get(account_user)
            per_account[account_user] = (
                current_count if isinstance(current_count, int) else 0) + 1


# ── 启动引导与清理 ───────────────────────────────────────────────────────────

def bootstrap() -> Dict[str, int]:
    """
    进程启动时调用：检测存储文件状态、清理全部过期记录、原子写回。

    文件损坏时的降级路径：AtomicJSONStore.load() 会先尝试从备份恢复，
    无可用备份则退回空集合。两种情况都写一条审计记录，但**不终止启动**——
    会话丢了让大家重新扫码即可，让服务起不来的代价更大。

    返回各容器清理前后的数量，供启动日志输出。
    """
    path: Path = config.AUTH_SESSIONS_FILE
    corrupted = False
    if path.exists():
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            corrupted = True

    now = _now()
    stats = {"sessions_kept": 0, "sessions_dropped": 0,
             "states_dropped": 0, "handoffs_dropped": 0,
             "email_codes_dropped": 0, "send_quota_reset": 0,
             "grant_tokens_dropped": 0}

    with _store.transaction() as data:
        sessions = _container(data, "sessions")
        for sid in list(sessions.keys()):
            if _is_expired(sessions[sid], now):
                del sessions[sid]
                stats["sessions_dropped"] += 1
        stats["sessions_kept"] = len(sessions)

        states = _container(data, "states")
        for key in list(states.keys()):
            record = states[key]
            expires_at = record.get("expires_at")
            if record.get("used") or not isinstance(expires_at, int) or now > expires_at:
                del states[key]
                stats["states_dropped"] += 1

        handoffs = _container(data, "handoffs")
        for key in list(handoffs.keys()):
            record = handoffs[key]
            expires_at = record.get("expires_at")
            if record.get("used") or not isinstance(expires_at, int) or now > expires_at:
                del handoffs[key]
                stats["handoffs_dropped"] += 1

        # 审批令牌：已用或已过期即删。7 天的有效期意味着这个容器平时只有个位数
        # 条目，但审批邮件发出去后无人处理是常态，不清理会一直累积。
        grant_tokens = _container(data, "grant_tokens")
        for key in list(grant_tokens.keys()):
            record = grant_tokens[key]
            expires_at = record.get("expires_at") if isinstance(record, dict) else None
            if (not isinstance(record, dict) or record.get("used")
                    or not isinstance(expires_at, int) or now > expires_at):
                del grant_tokens[key]
                stats["grant_tokens_dropped"] += 1

        failures = _container(data, "emergency_failures")
        for key in list(failures.keys()):
            blocked_until = failures[key].get("blocked_until")
            first_at = failures[key].get("first_at")
            newest = max(
                blocked_until if isinstance(blocked_until, int) else 0,
                first_at if isinstance(first_at, int) else 0,
            )
            if newest and now - newest > 900:
                del failures[key]

        # 验证码记录：码过期**且**封禁已解除才删。只看 expires_at 会给出一条
        # 绕过路径 —— 连错 5 次被封的人只要等 10 分钟让码过期，记录就被清掉，
        # 15 分钟的封禁跟着一起消失。
        codes = _container(data, "email_codes")
        for key in list(codes.keys()):
            record = codes[key]
            expires_at = record.get("expires_at")
            blocked_until = record.get("blocked_until")
            code_dead = not isinstance(expires_at, int) or now > expires_at
            block_over = not isinstance(blocked_until, int) or now > blocked_until
            if code_dead and block_over:
                del codes[key]
                stats["email_codes_dropped"] += 1

        # 发信配额：跨日则整体重置；同日只清掉过期的 IP 小时桶，
        # 避免 per_ip 随访问过的 IP 数量无限膨胀。
        quota = data.get("send_quota")
        if isinstance(quota, dict) and quota:
            if quota.get("day") != _day_key(now):
                _normalized_quota(data, now)
                stats["send_quota_reset"] = 1
            else:
                per_ip = quota.get("per_ip")
                if isinstance(per_ip, dict):
                    hour = _hour_key(now)
                    for key in list(per_ip.keys()):
                        record = per_ip[key]
                        if not isinstance(record, dict) or record.get("hour") != hour:
                            del per_ip[key]

    if corrupted:
        recovered = stats["sessions_kept"] > 0
        detail = ("已从备份恢复会话记录" if recovered
                  else "无可用备份，以空会话集合启动，全部用户需重新登录")
        logger.warning(f"会话存储文件损坏：{detail}")
        try:
            audit.log("management", "会话存储降级", actor="system", ip="",
                      target=path.name, detail=detail)
        except Exception:
            pass                          # 审计写失败不能影响启动

    return stats
