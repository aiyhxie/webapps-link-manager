"""
项目列表默认排序所依赖的访问计数。

这套断言锁的是三件容易写坏的事：计数是**按用户隔离**的（否则默认排序会变成
全站热门榜）、窗口是近 3 个自然日（超窗的不算）、以及统计失败不能影响看项目。
"""
import re
from datetime import date, timedelta

import pytest

import config


@pytest.fixture
def env(sandbox, monkeypatch):
    monkeypatch.setattr(config, "INTERNAL_EMAIL_DOMAINS", ["tojoy.com"])
    monkeypatch.setattr(config, "BOOTSTRAP_SUPER_ADMIN_EMAILS", ("boss@tojoy.com",))
    monkeypatch.setattr(config, "EMAIL_CODE_COOLDOWN", 0)
    monkeypatch.setattr(config, "CSRF_CHECK_ORIGIN", False)
    monkeypatch.setattr(config, "GRANT_SCOPE", "external")
    monkeypatch.setattr(config, "WEBAPPS_DIR", sandbox / "webapps")
    monkeypatch.setattr(config, "VERSIONS_DIR", sandbox / "versions")
    monkeypatch.setattr(config, "PENDING_UPLOADS_DIR", sandbox / "pending_uploads")
    for name in ("webapps", "versions", "logs", "pending_uploads"):
        (sandbox / name).mkdir(exist_ok=True)

    import file_manager
    monkeypatch.setattr(file_manager, "WEBAPPS_DIR", sandbox / "webapps")
    monkeypatch.setattr(file_manager, "VERSIONS_DIR", sandbox / "versions")
    import audit
    monkeypatch.setattr(audit, "AUDIT_FILE", sandbox / "logs" / "audit.jsonl")

    import mailer
    sent = []
    monkeypatch.setattr(mailer, "_sender",
                        lambda to, message, account=None: sent.append((to, message)))

    # 两个项目，都由内部员工可读（GRANT_SCOPE=external 下内部账号免授权）
    import metadata
    for name in ("alpha.html", "beta.html"):
        (sandbox / "webapps" / name).write_text(
            f"<html><title>{name}</title></html>", encoding="utf-8")
        metadata.update_file_meta(f"file:{name}", title=name)

    import app as app_mod
    flask_app = app_mod.create_app()
    flask_app.config["TESTING"] = True
    return flask_app, sent


def _login(flask_app, sent, email, name="某人"):
    c = flask_app.test_client()
    c.post("/auth/email/code", json={"email": email})
    text = sent[-1][1].get_payload()[0].get_payload(decode=True).decode()
    code = re.findall(r"\b\d{6}\b", text)[0]
    c.post("/auth/email/verify", json={"email": email, "code": code})
    c.post("/auth/profile", json={"name": name, "department": "测试部"})
    return c


def _views(client):
    """项目列表里每个项目的 recentViews，键是项目标识。"""
    data = client.get("/api/files").get_json()["data"]
    return {f["key"]: f.get("recentViews") for f in data}


def test_opening_project_counts_once(env):
    """打开项目入口页计 1 次，刷新累加。"""
    flask_app, sent = env
    c = _login(flask_app, sent, "staff@tojoy.com", "员工")

    assert _views(c)["file:alpha.html"] == 0
    for _ in range(3):
        assert c.get("/files/alpha.html").status_code == 200
    assert _views(c)["file:alpha.html"] == 3
    assert _views(c)["file:beta.html"] == 0


def test_sub_resources_do_not_count(env):
    """子资源（CSS/图片）不计入 —— 否则一个图多的原型会把排序刷爆。"""
    flask_app, sent = env
    import config as cfg
    (cfg.WEBAPPS_DIR / "proj").mkdir()
    (cfg.WEBAPPS_DIR / "proj" / "index.html").write_text("<html></html>", encoding="utf-8")
    (cfg.WEBAPPS_DIR / "proj" / "app.css").write_text("body{}", encoding="utf-8")
    import metadata
    metadata.update_file_meta("file:proj/index.html", title="proj")

    c = _login(flask_app, sent, "staff@tojoy.com", "员工")
    c.get("/files/proj/index.html")
    for _ in range(5):
        c.get("/files/proj/app.css")
    assert _views(c)["file:proj/index.html"] == 1


def test_counts_are_per_user(env):
    """
    每个人的计数互不影响。这是需求的核心 —— 默认排序是「我常看的」，
    不是「大家常看的」。
    """
    flask_app, sent = env
    a = _login(flask_app, sent, "a@tojoy.com", "甲")
    b = _login(flask_app, sent, "b@tojoy.com", "乙")

    for _ in range(4):
        a.get("/files/alpha.html")
    b.get("/files/beta.html")

    assert _views(a) == {"file:alpha.html": 4, "file:beta.html": 0}
    assert _views(b) == {"file:alpha.html": 0, "file:beta.html": 1}


def test_window_is_three_calendar_days(env):
    """窗口内的桶累加，超出 3 个自然日的桶不参与。"""
    flask_app, sent = env
    c = _login(flask_app, sent, "staff@tojoy.com", "员工")

    import access_stats
    from auth import email_code
    uid = email_code.user_id_for("staff@tojoy.com")
    today = date.today()
    with access_stats._store.transaction() as data:
        days = data.setdefault("days", {})
        for offset, count in ((0, 1), (1, 2), (2, 4), (3, 8), (10, 16)):
            key = (today - timedelta(days=offset)).isoformat()
            days.setdefault(key, {}).setdefault(uid, {})["file:alpha.html"] = count

    # 今天 + 前两天 = 1 + 2 + 4；第 3 天与第 10 天的不算
    assert access_stats.recent_counts(uid)["file:alpha.html"] == 7
    assert _views(c)["file:alpha.html"] == 7


def test_bootstrap_prunes_out_of_window_days(env):
    """启动时裁掉过窗的桶，文件不会无限增长。"""
    flask_app, _sent = env
    import access_stats
    today = date.today()
    with access_stats._store.transaction() as data:
        days = data.setdefault("days", {})
        for offset in (0, 1, 2, 3, 4, 30, 90):
            days[(today - timedelta(days=offset)).isoformat()] = {}

    stats = access_stats.bootstrap()
    assert stats["days_dropped"] == 3          # 4 / 30 / 90 天前
    remaining = set(access_stats._store.load()["days"])
    assert remaining == {(today - timedelta(days=i)).isoformat() for i in range(4)}


def test_stats_failure_does_not_break_serving(env, monkeypatch):
    """
    统计写失败时项目照常能看、列表照常能出。

    计数挂在「打开原型」这条路径上，它坏了只该丢一次计数，不该让人看不了项目。
    """
    flask_app, sent = env
    c = _login(flask_app, sent, "staff@tojoy.com", "员工")

    import access_stats

    def boom(*_a, **_kw):
        raise OSError("磁盘满了")

    monkeypatch.setattr(access_stats._store, "transaction", boom)
    monkeypatch.setattr(access_stats._store, "load", boom)

    assert c.get("/files/alpha.html").status_code == 200
    listing = c.get("/api/files")
    assert listing.status_code == 200
    # 读不到计数时退化为 0，前端据此按创建时间排
    assert all(f.get("recentViews") == 0 for f in listing.get_json()["data"])


def test_anonymous_access_is_not_counted(env):
    """没有身份就没有归属，不该记到任何人名下。"""
    flask_app, _sent = env
    import access_stats
    access_stats.record("", "file:alpha.html")
    access_stats.record("u" + "a" * 31, "")
    assert access_stats._store.load()["days"] == {}
