"""
账号生命周期：账号类型、有效期、停用、姓名与部门。

从 user_directory.py 里拆出来的一层。那个模块现在同时管着用户档案与管理员
名单，再把有效期、停用、资料完善塞进去会变成一个什么都做的模块。切分线是：
- accounts.py       —— 账号本身的状态（能不能用、什么时候到期、叫什么）
- user_directory.py —— 管理员名单与展示名解析

两者读写 metadata.json 里的同一个 `_system_users_` 容器，这是刻意的：项目列表
接口本来就要 load 一次 metadata，同一次读取就能拿到负责人姓名与账号状态。

## 账号有效期的规则

两类账号的差别只剩「天数不同」，续期行为完全一致：

| 账号类型 | 有效期天数 | 续期方式 | 到期后 |
|----------|-----------|----------|--------|
| internal | 可配，默认 30 天 | 每天首次访问自动续满 | 当前会话立即失效，重新验证邮箱即恢复 |
| external | 可配，默认 7 天  | 每天首次访问自动续满 | 同上，且会通知管理员 |

天数由管理员在后台配置（`system_config.py`），上限 30 天。

### 「到期」与「停用」是两种不同的状态

这两者以前合成一件事（都让账号彻底不可用，只能等管理员处理），现在分开：

- **到期**：闲置太久，登录状态失效。**允许重新用邮箱验证码登录**，登录即续满。
  它约束的是「必须周期性地重新证明这个邮箱还在你手上」，不是封禁。
- **停用**：超管的主动动作。连验证码都收不到，只有超管能解除。

之所以要分开：到期是所有人都会遇到的正常状态（外部账号默认 7 天，请两周假
回来就过期了），如果它需要管理员干预才能恢复，那么每一次正常的闲置都会变成
一张工单。而停用是针对具体某个人的处置，必须挡死。

代价要说清楚：外部账号从此变成「只要邮箱还能收信就能回来」，而外包离场后我们
控制不了他的邮箱。所以外部账号的到期恢复会给超管发一封通知邮件，让这件事在
可见范围内发生 —— 真要清退，用「停用」，那才是不可自助绕过的那一档。

### 「访问即登录」

续期锚点是**任一成功的已认证请求**，不是「输了一次验证码」。这一点是本模块
最容易搞错的地方，而搞错的后果很具体：会话 Cookie 自己有 7 天滑动窗口，所以
一个天天在用的人可能一个月都不会再输验证码。若只在验证码校验时续期，他的账号
有效期得不到任何延长，最后会在正常使用中途突然 401。

所以由 `auth/identity.py` 在每个请求解析身份时调 `touch_activity()`。

### 为什么精确到天，以 0 点为界

到期时间对齐到本地时区的 0 点：`到期戳 = (最后活跃日 + N 天) 的当地 0 点`。
TTL=7、最后活跃日 8/19 → 到期戳是 8/26 00:00，也就是 8/25 23:59 仍可用，
连续 7 天没来才失效。

两个好处：一是「剩余 3 天」这类提示不再取决于当初登录的时分秒，同一天登录的
人到期日相同，可解释；二是配合下面的写入节流，每个账号每天最多写一次档案。

用本地时区而不是 UTC 算 0 点：UTC 的 0 点是北京时间早上 8 点，会出现「早上
上班时账号刚好失效」这种毫无道理的现象。

### 写入频次

档案里多存一个 `last_active_day`（`"2026-08-19"`）。同一天的后续请求只做一次
字符串比较就返回，不读锁、不写文件。metadata.json 是整文件原子写，每请求都写
会让它成为全站的写入热点。
"""
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_server_dir = Path(__file__).parent.resolve()
if str(_server_dir) not in sys.path:
    sys.path.insert(0, str(_server_dir))

import config
import metadata
import system_config
import user_directory
from auth.email_code import (
    KIND_EXTERNAL,
    KIND_INTERNAL,
    account_kind_for,
    is_valid_email,
    normalize_email,
    user_id_for,
)

NAME_MAX = 32
DEPARTMENT_MAX = 64

# 拒绝文案。到期与停用对外仍然用同一句：区分开来会让「这个账号存在但被停用了」
# 变成可探测的信息。内部靠 status_of() 返回的状态码区分，那个值不出现在响应里。
MSG_UNUSABLE = "账号已过期，请联系管理员"

# 账号状态。做成常量而不是布尔组合，是因为「可用 / 到期 / 停用」三态里，
# 到期与停用现在走的是完全不同的恢复路径，用 bool 表达迟早会有调用点把
# 两者混起来判断。
STATUS_OK = "ok"
STATUS_EXPIRED = "expired"
STATUS_DISABLED = "disabled"


def _now() -> int:
    return int(time.time())


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _ttl_days(account_kind: str) -> int:
    """有效期天数。真相来源是运行期配置，`.env` 只是它的初始默认值。"""
    return system_config.account_ttl_days(account_kind)


# ── 日精度的时间换算 ─────────────────────────────────────────────────────────
#
# 全部用本地时区。理由见模块头：UTC 的 0 点是北京时间早上 8 点。

def _today(now: Optional[int] = None) -> date:
    return date.fromtimestamp(_now() if now is None else now)


def _day_key(now: Optional[int] = None) -> str:
    """当天的字符串标识，用于「今天是否已续过期」的比较。"""
    return _today(now).isoformat()


def _midnight_epoch(day: date) -> int:
    """某一天当地 0 点的时间戳。"""
    return int(datetime.combine(day, datetime.min.time()).timestamp())


def _parse_day(raw: Any) -> Optional[date]:
    """
    把 `"2026-08-19"` 或 ISO 时间串的日期部分解析成 date，失败返回 None。

    容忍两种形态是为了让重算逻辑能用 `last_login_at`（ISO 串）兜底 ——
    老档案没有 `last_active_day` 字段。
    """
    if not isinstance(raw, str) or len(raw) < 10:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _expiry_after(days: int, anchor_day: date) -> int:
    """锚定日 + days 天的当地 0 点。锚定日当天算第一天，故当天仍可用。"""
    return _midnight_epoch(anchor_day + timedelta(days=days))


def _anchor_day(record: Dict[str, Any],
                fallback: Optional[date] = None) -> Optional[date]:
    """
    该档案的续期锚定日 —— 也就是最后活跃日。改配置后的批量重算以它为基准。

    老档案没有 `last_active_day`，退回最后登录 / 首次登录的日期，
    因此不需要单独跑一次数据迁移。
    """
    parsed = _parse_day(record.get("last_active_day"))
    if parsed is not None:
        return parsed
    for field in ("last_login_at", "first_login_at"):
        parsed = _parse_day(record.get(field))
        if parsed is not None:
            return parsed
    return fallback


# ── 登录时的建档与续期 ───────────────────────────────────────────────────────

def ensure_on_login(email: str, ip: str = "") -> Dict[str, Any]:
    """
    验证码校验通过后写档案并按规则处理有效期，返回档案副本。

    整个「读档案 → 判类型 → 决定到期时间 → 写回」在一个事务里完成，避免两个
    并发登录各自读到「无档案」而都按首次登录写入 —— 那会让外部账号的 7 天被
    重置成又一个 7 天。

    `account_kind` 每次登录都按当前配置重新判定而不是沿用档案里的旧值：
    `INTERNAL_EMAIL_DOMAINS` 改了之后（比如公司换域名），已有账号应该跟着
    改类型，而不是永远停在第一次登录时的判定上。

    两类账号都续期，只是天数不同。外部账号原来是「首次定 7 天、之后不续」，
    改成一视同仁的滑动窗口 —— 不会误伤天天在用的人。

    **已过期的账号在这里被恢复**：有效期无条件按今天重设。这是「到期不是封禁」
    的落点。前置门控是 `can_login()`（只拦停用），而不是 `is_usable()` ——
    用后者会把过期账号挡在发码那一步，自助恢复就无从发生。

    返回值里带一个 `reactivated` 标记（**不落盘**，只在返回的副本上），
    告诉调用方这次登录把一个已过期的账号救了回来，据此决定要不要通知超管。
    """
    normalized = normalize_email(email)
    if not is_valid_email(normalized):
        raise ValueError("邮箱格式非法")

    uid = user_id_for(normalized)
    kind = account_kind_for(normalized)
    now = _now()
    stamp = _now_iso()
    today = _today(now)

    with metadata._store.transaction() as meta:
        users = user_directory._bucket(meta, user_directory.USERS_KEY)
        record = users.get(uid)
        if not isinstance(record, dict):
            record = {"first_login_at": stamp}

        # 在改动任何字段之前判定，否则续期完就看不出他原本是过期的了
        was_expired = status_of(record, now) == STATUS_EXPIRED
        previous_active = record.get("last_active_day", "")

        record["email"] = normalized
        record["account_kind"] = kind
        record["last_login_at"] = stamp
        record["last_active_at"] = stamp
        record["last_active_day"] = today.isoformat()
        record.setdefault("first_login_at", stamp)
        record.setdefault("name", "")
        record.setdefault("department", "")
        record.setdefault("disabled", False)
        record["account_expires_at"] = _expiry_after(_ttl_days(kind), today)

        if ip:
            record["last_login_ip"] = ip

        users[uid] = record
        result = dict(record)

    result["reactivated"] = was_expired
    result["previousActiveDay"] = previous_active
    return result


def touch_activity(user_id: str, now: Optional[int] = None,
                   profile: Optional[Dict[str, Any]] = None) -> Optional[int]:
    """
    「访问即登录」的续期入口：每天首次活跃时把有效期续满，返回新的到期时间戳。
    当天已经续过（或无需续）时返回 None 且**不产生任何文件写入**。

    由 `auth/identity.py` 在每个已认证请求上调用，因此快路径必须极轻：一次
    字符串比较就返回。metadata.json 是整文件原子写，每请求都进事务会让它变成
    全站的写入热点。

    `profile` 是调用方已经读到的档案。传进来是为了省掉一次整文件读 ——
    `atomic_store.load()` 不做缓存，而身份解析本来就已经为可用性判定读过一遍
    了，不复用等于每个请求把 metadata.json 读两次。

    调用方必须已经确认账号可用。这里仍然重复判一次到期与停用，理由与
    `ensure_on_login()` 相同 —— 一个已过期的账号若能靠「访问」续期，有效期
    就完全失效了。多一道判断的代价可以忽略，漏掉它的代价是整个机制作废。
    """
    if not user_id:
        return None
    current = _now() if now is None else now
    today_key = _day_key(current)

    # 快路径。绝大多数请求在这里就返回了。
    if profile is None:
        profile = user_directory.get_user(user_id)
    if not isinstance(profile, dict) or profile.get("last_active_day") == today_key:
        return None

    with metadata._store.transaction() as meta:
        users = user_directory._bucket(meta, user_directory.USERS_KEY)
        record = users.get(user_id)
        if not isinstance(record, dict):
            return None
        # 事务内二次确认：两个并发请求可能同时通过上面的快路径
        if record.get("last_active_day") == today_key:
            return None
        if record.get("disabled") is True:
            return None
        expires_at = record.get("account_expires_at")
        if isinstance(expires_at, int) and expires_at > 0 and current >= expires_at:
            return None

        # 账号类型依当前内部域名策略重新判定，避免域名规则调整后档案长期
        # 停留在旧分类。当前请求的授权判断也会动态读取该规则，见
        # project_grants / pending_uploads；这里负责把展示与有效期随之收敛。
        kind = account_kind_for(record.get("email", ""))
        record["account_kind"] = kind
        renewed = _expiry_after(_ttl_days(kind), _today(current))
        record["last_active_day"] = today_key
        record["last_active_at"] = _now_iso()
        record["account_expires_at"] = renewed
        return renewed


# ── 可用性判定 ───────────────────────────────────────────────────────────────

def status_of(profile: Optional[Dict[str, Any]],
              now: Optional[int] = None) -> str:
    """
    账号状态：`STATUS_OK` / `STATUS_EXPIRED` / `STATUS_DISABLED`。

    档案为 None 视为 OK：这是新用户第一次登录的情形，此时还没有任何档案，
    不能因此拒绝他发验证码。真正的准入门槛是「能收到发往该地址的邮件」。

    停用优先于到期：两者同时成立时按停用报，因为它决定了恢复路径 ——
    停用的账号不该因为「反正也过期了」就走上自助恢复那条路。

    到期戳恒为某天的当地 0 点，判定用「到点即失效」（`now >= expires_at`）而不是
    严格大于。0 点整那一刻就该属于新的一天，而「到期日 8/26」在界面上的含义
    应当是 8/26 已经不能用了。
    """
    if profile is None:
        return STATUS_OK
    if profile.get("disabled") is True:
        return STATUS_DISABLED
    expires_at = profile.get("account_expires_at")
    if not isinstance(expires_at, int) or expires_at <= 0:
        # 字段缺失按可用处理：迁移前的老档案没有这个字段，不该因此把人挡在外面
        return STATUS_OK
    current = _now() if now is None else now
    return STATUS_EXPIRED if current >= expires_at else STATUS_OK


def is_usable(profile: Optional[Dict[str, Any]],
              now: Optional[int] = None) -> Tuple[bool, str]:
    """
    该账号此刻能否**持有一个有效会话**，返回 (是否可用, 拒绝文案)。

    到期与停用在这里一样是不可用：过期账号的现有会话必须立即失效，否则
    「闲置 N 天就要重新验证邮箱」这条约束根本不成立。它与 `can_login()` 的
    差别正是这套设计的关键 —— 到期的人会被踢回登录页，然后能自己走回来。
    """
    if status_of(profile, now) == STATUS_OK:
        return True, ""
    return False, MSG_UNUSABLE


def can_login(profile: Optional[Dict[str, Any]],
              now: Optional[int] = None) -> Tuple[bool, str]:
    """
    该账号能否**重新用邮箱验证码登录**，返回 (是否允许, 拒绝文案)。

    只拦停用，不拦到期。到期是正常的闲置结果，重新证明一次邮箱所有权即可
    恢复；停用是超管针对具体某人的处置，必须挡死，连验证码都不发。

    注意这个函数**只管发码与验码这一步**。恢复本身发生在
    `ensure_on_login()`：那里无条件把有效期按今天续满。
    """
    if status_of(profile, now) == STATUS_DISABLED:
        return False, MSG_UNUSABLE
    return True, ""


# 这里刻意**不提供** `is_usable_email()`。它曾经存在，且正是当初被接到发码
# 门控上的那个函数 —— 名字看起来就像「该传给 account_check 的东西」，一接上
# 过期账号就再也收不到验证码。删掉它，把唯一的按邮箱判定入口留成
# `can_login_email`，这个坑就不可能被重新踩一次。


def can_login_email(email: str) -> Tuple[bool, str]:
    """
    按邮箱判定能否登录。这是给 `email_code.request_code()` / `verify_code()` 的
    `account_check` 钩子用的适配器 —— 那两个函数只认邮箱，不该知道档案结构。
    """
    normalized = normalize_email(email)
    if not is_valid_email(normalized):
        return False, MSG_UNUSABLE
    return can_login(get_profile_by_email(normalized))


def get_profile(user_id: str) -> Optional[Dict[str, Any]]:
    return user_directory.get_user(user_id)


def get_profile_by_email(email: str) -> Optional[Dict[str, Any]]:
    normalized = normalize_email(email)
    if not normalized:
        return None
    return user_directory.get_user(user_id_for(normalized))


def needs_profile(profile: Optional[Dict[str, Any]]) -> bool:
    """
    是否还需要完善姓名与部门（需求 3.1）。

    两者缺任一都算未完成 —— 只有姓名没有部门的档案在「按负责人分组」的界面里
    一样是残缺的。
    """
    if not profile:
        return True
    return not str(profile.get("name") or "").strip() or \
        not str(profile.get("department") or "").strip()


# ── 资料完善 ─────────────────────────────────────────────────────────────────

def validate_profile(name: str, department: str) -> Tuple[bool, str]:
    """姓名 1~32 字符、部门 1~64 字符，去空白后判定，不得全为空白（需求 3.3）。"""
    clean_name = str(name or "").strip()
    clean_dept = str(department or "").strip()
    if not clean_name:
        return False, "请填写姓名"
    if len(clean_name) > NAME_MAX:
        return False, f"姓名不能超过 {NAME_MAX} 个字符"
    if not clean_dept:
        return False, "请填写部门"
    if len(clean_dept) > DEPARTMENT_MAX:
        return False, f"部门不能超过 {DEPARTMENT_MAX} 个字符"
    return True, ""


def set_profile(user_id: str, name: str,
                department: str) -> Tuple[bool, str, int]:
    """
    写入姓名与部门。返回 (是否成功, 提示, 建议状态码)。

    状态码由本函数给出而不是让路由层判断，理由同 user_directory.remove_admin()：
    校验规则和它对应的 HTTP 语义放在一起维护，才不会在某次改动后走偏。
    """
    if not user_id:
        return False, "缺少用户标识", 400
    ok, message = validate_profile(name, department)
    if not ok:
        return False, message, 400
    with metadata._store.transaction() as meta:
        users = user_directory._bucket(meta, user_directory.USERS_KEY)
        record = users.get(user_id)
        if not isinstance(record, dict):
            return False, "账号不存在", 404
        record["name"] = str(name).strip()[:NAME_MAX]
        record["department"] = str(department).strip()[:DEPARTMENT_MAX]
        return True, "已保存", 200


# ── 停用与启用 ───────────────────────────────────────────────────────────────
#
# 这里刻意**没有**「手工延期」。到期的账号自己重新验证一次邮箱就能恢复，
# 管理员不需要（也不应该）代替他做这件事：那只会把每一次正常的闲置变成一张
# 工单。真正需要拦人的时候用「停用」—— 那一档不可自助绕过。


# ── 有效期配置变更后的批量重算 ───────────────────────────────────────────────

def _recompute(record: Dict[str, Any], today: date,
               ttl: Dict[str, int]) -> Optional[int]:
    """按新天数算出该档案应有的到期戳；无法确定锚定日时返回 None。"""
    kind = record.get("account_kind") or account_kind_for(record.get("email", ""))
    days = ttl["internalDays"] if kind == KIND_INTERNAL else ttl["externalDays"]
    anchor = _anchor_day(record)
    if anchor is None:
        return None
    # 锚定日晚于今天（改过系统时间之类的异常数据）按今天处理，避免算出
    # 一个未来很远的到期日
    return _expiry_after(days, min(anchor, today))


def ttl_change_impact(internal_days: int, external_days: int,
                      now: Optional[int] = None) -> Dict[str, Any]:
    """
    预演一次有效期配置变更：有多少个当前可用的账号会立即失效。

    存在的理由是这个操作的破坏力不对称 —— 把 30 天改成 7 天，一批一周没登录
    的人会在保存的瞬间被锁在外面，而操作者在界面上只输了一个数字，看不到
    这个后果。缩短有效期是合理需求，所以不禁止，只是让它必须被看见。

    纯读，不写任何东西。
    """
    current = _now() if now is None else now
    today = _today(current)
    ttl = {"internalDays": int(internal_days), "externalDays": int(external_days)}
    meta = metadata.load_metadata()
    users = user_directory._bucket(meta, user_directory.USERS_KEY)

    affected = []
    for uid, record in users.items():
        if not isinstance(record, dict):
            continue
        usable, _reason = is_usable(record, current)
        if not usable:
            continue                      # 本来就用不了的不算「被这次改动影响」
        renewed = _recompute(record, today, ttl)
        if renewed is None or current < renewed:
            continue
        affected.append({
            "userId": uid,
            "email": record.get("email", ""),
            "name": record.get("name", ""),
            "accountKind": record.get("account_kind", KIND_EXTERNAL),
        })
    affected.sort(key=lambda x: (x["accountKind"], x["email"]))
    return {"affected": len(affected), "samples": affected[:10]}


def reclassify_accounts_and_apply_ttl(now: Optional[int] = None) -> Dict[str, int]:
    """Reclassify all accounts under the current domain policy and recalculate TTL.

    域名策略属于访问边界；保存后不能只等用户下次验证码登录才更新档案，否则
    管理列表会继续显示旧账号类型和旧到期日。真实访问决策不依赖这次批量写入
    （project_grants / pending_uploads 会按邮箱动态判定），因此即使极端情况下
    进程在此之后中断也保持安全侧收敛。
    """
    current = _now() if now is None else now
    today = _today(current)
    ttl = system_config.get_account_ttl()
    reclassified = 0
    recalculated = 0
    with metadata._store.transaction() as meta:
        users = user_directory._bucket(meta, user_directory.USERS_KEY)
        for record in users.values():
            if not isinstance(record, dict):
                continue
            kind = account_kind_for(record.get("email", ""))
            if record.get("account_kind") != kind:
                record["account_kind"] = kind
                reclassified += 1
            renewed = _recompute(record, today, ttl)
            if renewed is not None and record.get("account_expires_at") != renewed:
                record["account_expires_at"] = renewed
                recalculated += 1
    return {"reclassified": reclassified, "recalculated": recalculated}


def apply_ttl(internal_days: int, external_days: int,
              now: Optional[int] = None) -> int:
    """
    用新天数重算全部账号的到期时间，返回被改动的档案数。

    为什么要立即重算，而不是等各人下次访问时自然生效：不重算的话，账号列表里
    显示的到期日会在改完配置后继续按旧天数展示，直到本人再来一次 —— 超管刚
    改完设置去核对，看到的是一片旧数据，只能得出「设置没生效」的结论。

    一个事务内完成。遍历的是用户档案（当前规模百人级），一次全量写入。
    """
    current = _now() if now is None else now
    today = _today(current)
    ttl = {"internalDays": int(internal_days), "externalDays": int(external_days)}
    changed = 0
    with metadata._store.transaction() as meta:
        users = user_directory._bucket(meta, user_directory.USERS_KEY)
        for record in users.values():
            if not isinstance(record, dict):
                continue
            renewed = _recompute(record, today, ttl)
            if renewed is None or record.get("account_expires_at") == renewed:
                continue
            record["account_expires_at"] = renewed
            changed += 1
    return changed


def disable(user_id: str, operator_id: str) -> Tuple[bool, str, int]:
    """
    停用账号。返回 (是否成功, 提示, 状态码)。

    两条守卫，理由与 user_directory.remove_admin() 一致：
    - 不能停用自己 —— 一次误点就把自己锁在外面，只能走应急通道捞回来。
    - 不能把超级管理员数量降为 0 —— 那会让整个系统再也没人能维护名单与授权。

    「判断 + 写入」在同一个事务里，否则两名超管同时停用对方时可能双双成功。
    """
    if not user_id:
        return False, "缺少用户标识", 400
    if user_id == operator_id:
        return False, "不能停用自己", 400
    with metadata._store.transaction() as meta:
        users = user_directory._bucket(meta, user_directory.USERS_KEY)
        record = users.get(user_id)
        if not isinstance(record, dict):
            return False, "账号不存在", 404

        admins = user_directory._bucket(meta, user_directory.ADMIN_LIST_KEY)
        target_admin = admins.get(user_id)
        if isinstance(target_admin, dict) and \
                target_admin.get("level") == user_directory.LEVEL_SUPER:
            remaining = sum(
                1 for uid, r in admins.items()
                if isinstance(r, dict)
                and r.get("level") == user_directory.LEVEL_SUPER
                and uid != user_id
                and users.get(uid, {}).get("disabled") is not True
            )
            if remaining < 1:
                return False, "必须保留至少一名可用的运维", 400

        record["disabled"] = True
        return True, "已停用", 200


def enable(user_id: str) -> Tuple[bool, str, int]:
    """
    解除停用，但**不改动到期时间**。

    不顺手把有效期也续上是刻意的：启用的语义是「撤销停用这个处置」，而有效期
    该由本人重新登录一次来续 —— 那是他自己的事，管理员代做没有意义。一个既
    被停用又已过期的账号在启用后仍需重新验证邮箱，这条路现在是通的。
    """
    if not user_id:
        return False, "缺少用户标识", 400
    with metadata._store.transaction() as meta:
        users = user_directory._bucket(meta, user_directory.USERS_KEY)
        record = users.get(user_id)
        if not isinstance(record, dict):
            return False, "账号不存在", 404
        record["disabled"] = False
        return True, "已启用", 200


# ── 列表 ─────────────────────────────────────────────────────────────────────

def _days_remaining(expires_at: int, now: int) -> int:
    """还能用几天。到期戳为 0（不限）时返回 0，由前端按「不限」渲染。"""
    if not expires_at:
        return 0
    return max(0, (date.fromtimestamp(expires_at) - _today(now)).days)


def _public(user_id: str, record: Dict[str, Any], admins: Dict[str, Any],
            now: int, include_admin_role: bool = False) -> Dict[str, Any]:
    expires_at = record.get("account_expires_at")
    expires_at = expires_at if isinstance(expires_at, int) else 0
    admin_record = admins.get(user_id)
    level = (admin_record or {}).get("level", "") if isinstance(admin_record, dict) else ""
    usable, _reason = is_usable(record, now)
    public = {
        "userId": user_id,
        "email": record.get("email", ""),
        "name": record.get("name", ""),
        "department": record.get("department", ""),
        "accountKind": record.get("account_kind", KIND_EXTERNAL),
        "accountExpiresAt": expires_at,
        # 到期戳恒为某天 0 点，所以「还能用几天」就是两个日期的整天差：
        # 到期日 8/26、今天 8/25 → 1（今天还能用完）；今天 8/26 → 0（已失效）。
        "daysRemaining": _days_remaining(expires_at, now),
        "disabled": record.get("disabled") is True,
        "usable": usable,
        # 三态明说，前端才能把「已过期（本人重新登录即恢复）」与「已停用
        # （只有管理员能解除）」区分开 —— 这两者的下一步动作完全不同。
        "status": status_of(record, now),
        "profileComplete": not needs_profile(record),
        "firstLoginAt": record.get("first_login_at", ""),
        "lastLoginAt": record.get("last_login_at", ""),
        # 「最后活跃」比「最后登录」更能反映账号是否还在用：会话有 7 天滑动
        # 窗口，天天在用的人也可能很久不再输一次验证码。
        "lastActiveAt": record.get("last_active_at", "") or record.get("last_login_at", ""),
        "lastActiveDay": record.get("last_active_day", ""),
    }
    # 管理员名单和角色属于超级管理员专属信息；普通管理员可管理账号，
    # 但不能据此枚举或识别管理员。
    if include_admin_role:
        public["isAdmin"] = bool(admin_record)
        public["adminLevel"] = level
    return public


def get_account(user_id: str,
                include_admin_role: bool = False) -> Optional[Dict[str, Any]]:
    """单个账号的安全公开视图；角色字段仅在运维请求时返回。"""
    if not user_id:
        return None
    meta = metadata.load_metadata()
    users = user_directory._bucket(meta, user_directory.USERS_KEY)
    record = users.get(user_id)
    if not isinstance(record, dict):
        return None
    admins = user_directory._bucket(meta, user_directory.ADMIN_LIST_KEY)
    return _public(user_id, record, admins, _now(), include_admin_role)


def list_accounts(include_admin_role: bool = False) -> List[Dict[str, Any]]:
    """Return all accounts ordered by most recent activity first.

    同一活跃时间以姓名、用户标识作稳定次级排序；缺失 `last_active_at` 的历史
    档案已在 `_public()` 回退为最后验证码登录时间，两个时间都没有的记录自然
    排到最后。前端只过滤、不二次排序，因此 API 顺序就是账号管理的默认顺序。
    """
    meta = metadata.load_metadata()
    users = user_directory._bucket(meta, user_directory.USERS_KEY)
    admins = user_directory._bucket(meta, user_directory.ADMIN_LIST_KEY)
    now = _now()
    out = [
        _public(uid, record, admins, now, include_admin_role)
        for uid, record in users.items()
        if isinstance(record, dict)
    ]
    # Python 排序稳定：先建立可预期的同时间顺序，再按 ISO 时间倒序排主键。
    out.sort(key=lambda x: (str(x["name"]).casefold(), str(x["userId"])))
    return sorted(out, key=lambda x: str(x["lastActiveAt"]), reverse=True)


def count_accounts() -> int:
    return len(user_directory._bucket(metadata.load_metadata(),
                                      user_directory.USERS_KEY))
