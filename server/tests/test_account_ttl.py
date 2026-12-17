"""
账号有效期：可配置天数、日精度 0 点边界、访问即续期、每天只写一次。

每条用例对应一条明确的行为约定，改坏了会直接体现为「谁能登录」的变化，
所以它们是这套身份体系里最值得锁住的一批断言。
"""
import re
import time
from datetime import date, datetime, timedelta

import pytest

import config


def _midnight(day: date) -> int:
    return int(datetime.combine(day, datetime.min.time()).timestamp())


@pytest.fixture
def env(sandbox, monkeypatch):
    """一个可登录的最小系统：SMTP 打桩，内部域名固定，首登即超管。"""
    monkeypatch.setattr(config, "INTERNAL_EMAIL_DOMAINS", ["tojoy.com"])
    monkeypatch.setattr(config, "BOOTSTRAP_SUPER_ADMIN_EMAILS", ("boss@tojoy.com",))
    monkeypatch.setattr(config, "EMAIL_CODE_COOLDOWN", 0)
    monkeypatch.setattr(config, "ACCOUNT_TTL_INTERNAL_DAYS", 30)
    monkeypatch.setattr(config, "ACCOUNT_TTL_EXTERNAL_DAYS", 7)
    monkeypatch.setattr(config, "CSRF_CHECK_ORIGIN", False)
    monkeypatch.setattr(config, "WEBAPPS_DIR", sandbox / "webapps")
    monkeypatch.setattr(config, "PENDING_UPLOADS_DIR", sandbox / "pending_uploads")
    for name in ("webapps", "versions", "logs", "pending_uploads"):
        (sandbox / name).mkdir(exist_ok=True)

    import audit
    monkeypatch.setattr(audit, "AUDIT_FILE", sandbox / "logs" / "audit.jsonl")

    import mailer
    sent = []
    monkeypatch.setattr(mailer, "_sender",
                        lambda to, message, account=None: sent.append((to, message)))

    import app as app_mod
    flask_app = app_mod.create_app()
    flask_app.config["TESTING"] = True
    return flask_app, sent


def _decode(message) -> str:
    """把 MIME 邮件的纯文本部分取出来，供断言检查内容。"""
    try:
        return message.get_payload()[0].get_payload(decode=True).decode()
    except Exception:
        return ""


def _login(flask_app, sent, email, name="某人"):
    c = flask_app.test_client()
    c.post("/auth/email/code", json={"email": email})
    text = sent[-1][1].get_payload()[0].get_payload(decode=True).decode()
    code = re.findall(r"\b\d{6}\b", text)[0]
    c.post("/auth/email/verify", json={"email": email, "code": code})
    c.post("/auth/profile", json={"name": name, "department": "测试部"})
    return c


# ── 日精度与 0 点边界 ────────────────────────────────────────────────────────

def test_expiry_lands_on_local_midnight(env):
    """到期时刻必须是某天的当地 0 点，与登录的时分秒无关。"""
    flask_app, sent = env
    _login(flask_app, sent, "ext@vendor.com", "外部甲")

    import accounts
    from auth import email_code
    profile = accounts.get_profile(email_code.user_id_for("ext@vendor.com"))
    expires_at = profile["account_expires_at"]

    moment = datetime.fromtimestamp(expires_at)
    assert (moment.hour, moment.minute, moment.second) == (0, 0, 0), moment
    # 外部默认 7 天：今天 + 7 天的 0 点
    assert expires_at == _midnight(date.today() + timedelta(days=7))


def test_boundary_usable_until_midnight(env):
    """0 点前一秒仍可用，0 点整即失效 —— 到期日当天已经不能用。"""
    flask_app, sent = env
    _login(flask_app, sent, "ext@vendor.com", "外部甲")

    import accounts
    from auth import email_code
    profile = accounts.get_profile(email_code.user_id_for("ext@vendor.com"))
    expires_at = profile["account_expires_at"]

    assert accounts.is_usable(profile, expires_at - 1)[0] is True
    assert accounts.is_usable(profile, expires_at)[0] is False
    assert accounts.is_usable(profile, expires_at + 1)[0] is False


def test_days_remaining_is_whole_days(env):
    """剩余天数是整天差：默认外部 7 天，登录当天就该显示 7。"""
    flask_app, sent = env
    boss = _login(flask_app, sent, "boss@tojoy.com", "超管")
    _login(flask_app, sent, "ext@vendor.com", "外部甲")

    rows = boss.get("/api/accounts").get_json()["data"]
    by_email = {r["email"]: r for r in rows}
    assert by_email["ext@vendor.com"]["daysRemaining"] == 7
    assert by_email["boss@tojoy.com"]["daysRemaining"] == 30


# ── 访问即续期（自动登录）───────────────────────────────────────────────────

def test_access_renews_without_re_login(env):
    """
    核心行为：不重新输验证码，仅靠已认证请求就把有效期续满。

    构造方式是把档案的活跃日回拨 3 天并同步缩短到期日（模拟三天前登录过、
    之后没来），然后发一个普通请求。
    """
    flask_app, sent = env
    c = _login(flask_app, sent, "ext@vendor.com", "外部甲")

    import accounts
    import metadata
    import user_directory
    from auth import email_code
    uid = email_code.user_id_for("ext@vendor.com")

    three_days_ago = date.today() - timedelta(days=3)
    with metadata._store.transaction() as meta:
        record = user_directory._bucket(meta, user_directory.USERS_KEY)[uid]
        record["last_active_day"] = three_days_ago.isoformat()
        record["account_expires_at"] = _midnight(three_days_ago + timedelta(days=7))

    stale = accounts.get_profile(uid)["account_expires_at"]
    assert c.get("/api/me").status_code == 200          # 一次普通访问

    renewed = accounts.get_profile(uid)["account_expires_at"]
    assert renewed > stale, "访问之后有效期没有被续上"
    assert renewed == _midnight(date.today() + timedelta(days=7))
    assert accounts.get_profile(uid)["last_active_day"] == date.today().isoformat()


def test_second_request_same_day_writes_nothing(env):
    """
    当天第一次访问续期，其余访问不得再写档案文件。

    用 mtime 判断：metadata.json 是整文件原子写，每请求都写会让它成为
    全站写入热点，这正是要避免的。
    """
    flask_app, sent = env
    c = _login(flask_app, sent, "ext@vendor.com", "外部甲")
    c.get("/api/me")                                   # 确保当天已续过

    meta_file = config.METADATA_FILE
    before = meta_file.stat().st_mtime_ns
    time.sleep(0.01)
    for _ in range(5):
        assert c.get("/api/me").status_code == 200
    assert meta_file.stat().st_mtime_ns == before, "同一天的重复访问仍在写档案"


def test_expired_account_not_renewed_by_access(env):
    """已过期的账号不能靠访问把自己救回来，否则有效期完全形同虚设。"""
    flask_app, sent = env
    _login(flask_app, sent, "ext@vendor.com", "外部甲")

    import accounts
    import metadata
    import user_directory
    from auth import email_code
    uid = email_code.user_id_for("ext@vendor.com")

    with metadata._store.transaction() as meta:
        record = user_directory._bucket(meta, user_directory.USERS_KEY)[uid]
        record["last_active_day"] = (date.today() - timedelta(days=30)).isoformat()
        record["account_expires_at"] = _midnight(date.today() - timedelta(days=1))

    assert accounts.touch_activity(uid) is None
    profile = accounts.get_profile(uid)
    assert profile["account_expires_at"] == _midnight(date.today() - timedelta(days=1))
    assert accounts.is_usable(profile)[0] is False


def test_disabled_account_not_renewed(env):
    """停用的账号同样不续期。"""
    flask_app, sent = env
    _login(flask_app, sent, "boss@tojoy.com", "超管")
    _login(flask_app, sent, "ext@vendor.com", "外部甲")

    import accounts
    from auth import email_code
    uid = email_code.user_id_for("ext@vendor.com")
    accounts.disable(uid, "u" + "a" * 31)

    import metadata
    import user_directory
    with metadata._store.transaction() as meta:
        user_directory._bucket(meta, user_directory.USERS_KEY)[uid][
            "last_active_day"] = (date.today() - timedelta(days=2)).isoformat()

    assert accounts.touch_activity(uid) is None


# ── 可配置天数 ───────────────────────────────────────────────────────────────

def test_ttl_settings_super_admin_only(env):
    """有效期设置只对超管开放。"""
    flask_app, sent = env
    _login(flask_app, sent, "boss@tojoy.com", "超管")
    staff = _login(flask_app, sent, "staff@tojoy.com", "普通员工")

    assert staff.get("/api/settings/account-ttl").status_code == 403
    assert staff.put("/api/settings/account-ttl",
                     json={"internalDays": 10, "externalDays": 3}).status_code == 403


def test_ttl_capped_at_30_days(env):
    """上限 30 天、下限 1 天，越界一律拒绝且不改动现有配置。"""
    flask_app, sent = env
    boss = _login(flask_app, sent, "boss@tojoy.com", "超管")

    for payload in ({"internalDays": 31, "externalDays": 7},
                    {"internalDays": 30, "externalDays": 0},
                    {"internalDays": 30, "externalDays": 365},
                    {"internalDays": "abc", "externalDays": 7},
                    {"internalDays": 1.5, "externalDays": 7}):
        r = boss.put("/api/settings/account-ttl", json=payload)
        assert r.status_code == 400, (payload, r.get_json())

    import system_config
    assert system_config.get_account_ttl() == {"internalDays": 30, "externalDays": 7}


def test_ttl_change_takes_effect_immediately(env):
    """改完配置立即生效：新登录按新天数，已有账号的到期日同步重算。"""
    flask_app, sent = env
    boss = _login(flask_app, sent, "boss@tojoy.com", "超管")
    _login(flask_app, sent, "ext@vendor.com", "外部甲")

    r = boss.put("/api/settings/account-ttl",
                 json={"internalDays": 14, "externalDays": 3})
    assert r.status_code == 200, r.get_json()

    import accounts
    from auth import email_code
    ext = accounts.get_profile(email_code.user_id_for("ext@vendor.com"))
    boss_profile = accounts.get_profile(email_code.user_id_for("boss@tojoy.com"))
    assert ext["account_expires_at"] == _midnight(date.today() + timedelta(days=3))
    assert boss_profile["account_expires_at"] == _midnight(
        date.today() + timedelta(days=14))

    # 配置持久化，不依赖 .env
    import system_config
    assert system_config.get_account_ttl() == {"internalDays": 14, "externalDays": 3}


def test_ttl_config_overrides_env(env, monkeypatch):
    """metadata 里的配置优先于 .env，改 .env 不再影响已配置过的部署。"""
    import system_config
    system_config.set_account_ttl(20, 5)
    monkeypatch.setattr(config, "ACCOUNT_TTL_INTERNAL_DAYS", 30)
    monkeypatch.setattr(config, "ACCOUNT_TTL_EXTERNAL_DAYS", 7)
    assert system_config.get_account_ttl() == {"internalDays": 20, "externalDays": 5}


def test_env_default_clamped_to_max(env, monkeypatch):
    """.env 里写了超过上限的值也要被收进区间，否则上限对老部署不生效。"""
    import system_config
    monkeypatch.setattr(config, "ACCOUNT_TTL_INTERNAL_DAYS", 90)
    assert system_config.env_defaults()["internalDays"] == system_config.TTL_MAX


# ── 缩短有效期的影响预演 ─────────────────────────────────────────────────────

def test_impact_preview_counts_accounts_that_would_expire(env):
    """
    缩短天数前能看到「有多少人会立刻失效」。

    构造：一个 5 天前活跃过的外部账号。当前 7 天配置下他仍可用；
    改成 3 天后他就该出现在影响列表里。
    """
    flask_app, sent = env
    boss = _login(flask_app, sent, "boss@tojoy.com", "超管")
    _login(flask_app, sent, "idle@vendor.com", "外部乙")

    import metadata
    import user_directory
    from auth import email_code
    uid = email_code.user_id_for("idle@vendor.com")
    five_days_ago = date.today() - timedelta(days=5)
    with metadata._store.transaction() as meta:
        record = user_directory._bucket(meta, user_directory.USERS_KEY)[uid]
        record["last_active_day"] = five_days_ago.isoformat()
        record["account_expires_at"] = _midnight(five_days_ago + timedelta(days=7))

    probe = boss.get("/api/settings/account-ttl"
                     "?internalDays=30&externalDays=3").get_json()["data"]
    assert probe["impact"]["affected"] == 1
    assert probe["impact"]["samples"][0]["email"] == "idle@vendor.com"

    # 不缩短则无人受影响
    same = boss.get("/api/settings/account-ttl"
                    "?internalDays=30&externalDays=7").get_json()["data"]
    assert same["impact"]["affected"] == 0


# ── 到期是可自助恢复的，停用不是 ────────────────────────────────────────────

def _expire(uid, days_idle=30):
    """把某账号改成「久未活跃且已过期」。"""
    import metadata
    import user_directory
    with metadata._store.transaction() as meta:
        record = user_directory._bucket(meta, user_directory.USERS_KEY)[uid]
        record["last_active_day"] = (date.today() - timedelta(days=days_idle)).isoformat()
        record["account_expires_at"] = _midnight(date.today() - timedelta(days=1))


def test_expired_account_can_log_in_again(env):
    """
    到期不是封禁：过期账号能收到验证码、能登录，登录即续满。

    这是「取消手工延期」的前提 —— 若这条不成立，账号一过期就再也回不来。
    """
    flask_app, sent = env
    _login(flask_app, sent, "ext@vendor.com", "外部甲")

    import accounts
    from auth import email_code
    uid = email_code.user_id_for("ext@vendor.com")
    _expire(uid)
    assert accounts.is_usable(accounts.get_profile(uid))[0] is False

    sent.clear()
    fresh = _login(flask_app, sent, "ext@vendor.com", "外部甲")
    assert any("ext@vendor.com" in to for to, _msg in sent), "过期账号没收到验证码"
    assert fresh.get("/api/me").status_code == 200, "过期账号重新登录后仍进不来"

    profile = accounts.get_profile(uid)
    assert profile["account_expires_at"] == _midnight(date.today() + timedelta(days=7))
    assert accounts.is_usable(profile)[0] is True


def test_expired_session_is_rejected_before_relogin(env):
    """
    过期后**现有会话**必须立刻失效，否则「闲置就要重新验证邮箱」不成立。
    """
    flask_app, sent = env
    c = _login(flask_app, sent, "ext@vendor.com", "外部甲")

    from auth import email_code
    _expire(email_code.user_id_for("ext@vendor.com"))
    assert c.get("/api/me").status_code == 401


def test_disabled_account_still_cannot_log_in(env):
    """
    停用仍然是硬拦：连验证码都不发，与「未注册地址」的响应完全一致。
    这一档是取消延期之后唯一的清退手段，不能被自助恢复绕过。
    """
    flask_app, sent = env
    _login(flask_app, sent, "boss@tojoy.com", "超管")
    _login(flask_app, sent, "gone@vendor.com", "已离场")

    import accounts
    from auth import email_code
    uid = email_code.user_id_for("gone@vendor.com")
    accounts.disable(uid, "u" + "a" * 31)

    c = flask_app.test_client()
    sent.clear()
    blocked = c.post("/auth/email/code", json={"email": "gone@vendor.com"})
    assert len(sent) == 0, "停用账号仍然收到了验证码"

    unknown = c.post("/auth/email/code", json={"email": "nobody@vendor.com"})
    assert blocked.status_code == unknown.status_code
    assert blocked.get_json()["message"] == unknown.get_json()["message"]


def test_disabled_and_expired_recovers_after_enable(env):
    """
    既停用又过期的账号：超管点「启用」之后，本人重新登录即可恢复。
    启用本身不改到期时间，恢复由那次登录完成。
    """
    flask_app, sent = env
    boss = _login(flask_app, sent, "boss@tojoy.com", "超管")
    _login(flask_app, sent, "back@vendor.com", "回归者")

    import accounts
    from auth import email_code
    uid = email_code.user_id_for("back@vendor.com")
    _expire(uid)
    accounts.disable(uid, "u" + "a" * 31)

    assert boss.post(f"/api/accounts/{uid}/enable").status_code == 200
    # 启用不动到期时间
    assert accounts.is_usable(accounts.get_profile(uid))[0] is False

    revived = _login(flask_app, sent, "back@vendor.com", "回归者")
    assert revived.get("/api/me").status_code == 200


def test_external_reactivation_notifies_super_admins(env):
    """
    外部账号自助恢复要通知超管 —— 这是「到期可自助恢复」的补偿控制：
    离场人员的邮箱不在我们掌控内，这件事必须可见。
    """
    flask_app, sent = env
    _login(flask_app, sent, "boss@tojoy.com", "超管")
    _login(flask_app, sent, "ext@vendor.com", "外部甲")

    from auth import email_code
    _expire(email_code.user_id_for("ext@vendor.com"))

    sent.clear()
    _login(flask_app, sent, "ext@vendor.com", "外部甲")
    notices = [to for to, msg in sent
               if "重新登录" in str(msg.get("Subject", ""))
               or "重新登录" in _decode(msg)]
    assert any("boss@tojoy.com" in to for to in notices), \
        f"超管没收到外部账号恢复通知，实际收件：{[t for t, _ in sent]}"


def test_internal_reactivation_does_not_notify(env):
    """
    内部员工休假回来触发恢复是正常的事，不发通知 ——
    否则真正需要注意的那几封会被淹没，SMTP 日配额也与验证码共享。
    """
    flask_app, sent = env
    _login(flask_app, sent, "boss@tojoy.com", "超管")
    _login(flask_app, sent, "staff@tojoy.com", "内部员工")

    from auth import email_code
    _expire(email_code.user_id_for("staff@tojoy.com"))

    sent.clear()
    _login(flask_app, sent, "staff@tojoy.com", "内部员工")
    for to, msg in sent:
        assert "boss@tojoy.com" not in to or "重新登录" not in _decode(msg), \
            "内部账号恢复不该通知超管"


def test_extend_endpoint_is_gone(env):
    """手工延期接口已移除 —— 保留它会让「到期即自助恢复」这条路径出现第二个入口。"""
    flask_app, sent = env
    boss = _login(flask_app, sent, "boss@tojoy.com", "超管")
    from auth import email_code
    uid = email_code.user_id_for("boss@tojoy.com")
    assert boss.post(f"/api/accounts/{uid}/extend").status_code == 404

    import accounts
    assert not hasattr(accounts, "extend")
