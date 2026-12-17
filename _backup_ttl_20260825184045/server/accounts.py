"""
账号生命周期：账号类型、有效期、停用、姓名与部门。

从 user_directory.py 里拆出来的一层。那个模块现在同时管着用户档案与管理员
名单，再把有效期、停用、资料完善塞进去会变成一个什么都做的模块。切分线是：
- accounts.py       —— 账号本身的状态（能不能用、什么时候到期、叫什么）
- user_directory.py —— 管理员名单与展示名解析

两者读写 metadata.json 里的同一个 `_system_users_` 容器，这是刻意的：项目列表
接口本来就要 load 一次 metadata，同一次读取就能拿到负责人姓名与账号状态。

## 账号有效期的规则（需求 2.2 ~ 2.4）

| 账号类型 | 首次登录 | 再次登录 | 到期后 |
|----------|----------|----------|--------|
| internal | +30 天   | **重设为 +30 天**（自动续期）| 拒绝登录，再登录即恢复 |
| external | +7 天    | **保持不变**（不续期）      | 拒绝登录，需管理员手动延期 |

外部账号不续期是这套设计的核心价值：外包离场之后账号会自己失效，不依赖任何
人记得去清理。内部账号自动续期则是为了零摩擦 —— 员工只要还在用就一直有效。

## 时间字段的两种格式

`account_expires_at` 用 UTC 秒级整数，其余时间字段沿用既有的 ISO 字符串。
不强行统一是因为用途不同：前者要参与大小比较（和会话存储保持一致的口径），
后者是给人看的。混用带来的风险由字段名后缀区分（`_at` 结尾的整数 vs ISO 串
在本模块里各自集中处理）。
"""
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_server_dir = Path(__file__).parent.resolve()
if str(_server_dir) not in sys.path:
    sys.path.insert(0, str(_server_dir))

import config
import metadata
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

# 拒绝文案。到期与停用刻意用同一句：对使用者来说下一步动作一样（找管理员），
# 而区分开来会让「这个账号存在但被停用了」变成可探测的信息。
MSG_UNUSABLE = "账号已过期，请联系管理员"


def _now() -> int:
    return int(time.time())


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _ttl_days(account_kind: str) -> int:
    return (config.ACCOUNT_TTL_INTERNAL_DAYS if account_kind == KIND_INTERNAL
            else config.ACCOUNT_TTL_EXTERNAL_DAYS)


def _expiry_from(account_kind: str, now: Optional[int] = None) -> int:
    current = _now() if now is None else now
    return current + _ttl_days(account_kind) * 86400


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

    注意本函数**不检查账号是否可用** —— 那是 `is_usable()` 的职责，且必须在
    调用本函数之前完成。反过来的话，一个已过期的账号只要再登录一次就会被
    本函数续期，等于有效期形同虚设。
    """
    normalized = normalize_email(email)
    if not is_valid_email(normalized):
        raise ValueError("邮箱格式非法")

    uid = user_id_for(normalized)
    kind = account_kind_for(normalized)
    now = _now()
    stamp = _now_iso()

    with metadata._store.transaction() as meta:
        users = user_directory._bucket(meta, user_directory.USERS_KEY)
        record = users.get(uid)
        if not isinstance(record, dict):
            record = {"first_login_at": stamp}

        record["email"] = normalized
        record["account_kind"] = kind
        record["last_login_at"] = stamp
        record.setdefault("first_login_at", stamp)
        record.setdefault("name", "")
        record.setdefault("department", "")
        record.setdefault("disabled", False)

        previous = record.get("account_expires_at")
        if kind == KIND_INTERNAL or not isinstance(previous, int) or previous <= 0:
            # 内部账号每次登录都续；外部账号只在没有有效期记录时（首次登录）设一次
            record["account_expires_at"] = _expiry_from(kind, now)

        if ip:
            record["last_login_ip"] = ip

        users[uid] = record
        return dict(record)


# ── 可用性判定 ───────────────────────────────────────────────────────────────

def is_usable(profile: Optional[Dict[str, Any]],
              now: Optional[int] = None) -> Tuple[bool, str]:
    """
    账号是否可用，返回 (是否可用, 拒绝文案)。

    档案为 None 视为**可用**：这是新用户第一次登录的情形，此时还没有任何档案，
    不能因此拒绝他发验证码。真正的准入门槛是「能收到发往该地址的邮件」。

    到期判定用严格大于：到期时间戳当秒仍然有效，下一秒失效（需求 2.5、
    Property 8），与会话存储的口径一致。
    """
    if profile is None:
        return True, ""
    if profile.get("disabled") is True:
        return False, MSG_UNUSABLE
    expires_at = profile.get("account_expires_at")
    if not isinstance(expires_at, int) or expires_at <= 0:
        # 字段缺失按可用处理：迁移前的老档案没有这个字段，不该因此把人挡在外面
        return True, ""
    current = _now() if now is None else now
    if current > expires_at:
        return False, MSG_UNUSABLE
    return True, ""


def is_usable_email(email: str) -> Tuple[bool, str]:
    """
    按邮箱判定可用性。这是给 `email_code.request_code()` / `verify_code()` 的
    `account_check` 钩子用的适配器 —— 那两个函数只认邮箱，不该知道档案结构。
    """
    normalized = normalize_email(email)
    if not is_valid_email(normalized):
        return False, MSG_UNUSABLE
    return is_usable(get_profile_by_email(normalized))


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


# ── 延期与停用 ───────────────────────────────────────────────────────────────

def extend(user_id: str) -> Tuple[bool, str, int, int]:
    """
    按账号类型重新计算有效期。返回 (是否成功, 提示, 状态码, 新的到期时间戳)。

    延期同时解除停用：管理员点「延期」的意图就是让这个人能再用，如果还得再点
    一次「启用」，多半会漏掉第二步然后以为系统坏了。
    """
    if not user_id:
        return False, "缺少用户标识", 400, 0
    now = _now()
    with metadata._store.transaction() as meta:
        users = user_directory._bucket(meta, user_directory.USERS_KEY)
        record = users.get(user_id)
        if not isinstance(record, dict):
            return False, "账号不存在", 404, 0
        kind = record.get("account_kind") or account_kind_for(record.get("email", ""))
        expires_at = _expiry_from(kind, now)
        record["account_expires_at"] = expires_at
        record["disabled"] = False
        return True, f"已延期至 {_ttl_days(kind)} 天后", 200, expires_at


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
                return False, "必须保留至少一名可用的超级管理员", 400

        record["disabled"] = True
        return True, "已停用", 200


def enable(user_id: str) -> Tuple[bool, str, int]:
    """
    解除停用，但**不改动到期时间**。

    与 extend() 分开是刻意的：管理员可能只想撤销一次误操作，而不是给对方
    重新发 7 天。已过期的账号单独启用之后仍然登不进去，这是正确的行为。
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

def _public(user_id: str, record: Dict[str, Any], admins: Dict[str, Any],
            now: int) -> Dict[str, Any]:
    expires_at = record.get("account_expires_at")
    expires_at = expires_at if isinstance(expires_at, int) else 0
    admin_record = admins.get(user_id)
    level = (admin_record or {}).get("level", "") if isinstance(admin_record, dict) else ""
    usable, _reason = is_usable(record, now)
    return {
        "userId": user_id,
        "email": record.get("email", ""),
        "name": record.get("name", ""),
        "department": record.get("department", ""),
        "accountKind": record.get("account_kind", KIND_EXTERNAL),
        "accountExpiresAt": expires_at,
        # 剩余天数向上取整：还剩 0.4 天显示「剩余 1 天」比「剩余 0 天」准确
        "daysRemaining": max(0, -(-(expires_at - now) // 86400)) if expires_at else 0,
        "disabled": record.get("disabled") is True,
        "usable": usable,
        "profileComplete": not needs_profile(record),
        "isAdmin": bool(admin_record),
        "adminLevel": level,
        "firstLoginAt": record.get("first_login_at", ""),
        "lastLoginAt": record.get("last_login_at", ""),
    }


def list_accounts() -> List[Dict[str, Any]]:
    """
    全部账号，按「不可用的排前面，其次剩余天数升序」排。

    这个排序是为了让管理员一眼看到需要处理的人 —— 按姓名字典序排的话，快到期
    的账号会散落在列表各处，而那正是唯一需要动作的一批。
    """
    meta = metadata.load_metadata()
    users = user_directory._bucket(meta, user_directory.USERS_KEY)
    admins = user_directory._bucket(meta, user_directory.ADMIN_LIST_KEY)
    now = _now()
    out = [
        _public(uid, record, admins, now)
        for uid, record in users.items()
        if isinstance(record, dict)
    ]
    return sorted(out, key=lambda x: (x["usable"], x["daysRemaining"], x["name"]))


def count_accounts() -> int:
    return len(user_directory._bucket(metadata.load_metadata(),
                                      user_directory.USERS_KEY))
