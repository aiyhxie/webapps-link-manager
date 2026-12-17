"""
后登录模式：未登录访客可以浏览项目列表，其余一切仍需登录。

开关在「设置中心 → 运行策略 → guestBrowse」，默认关闭；关闭时一切保持原样。

这组断言锁的是访客边界的两侧：
- 放行侧：首页外壳、前端静态资源、项目列表、版本号、外观配置对访客可达，
  且返回内容已经按访客收窄（无管理权限、无访问权限、无内网地址）。
- 拒绝侧：项目内容、版本历史、授权查询、消息、日志、写操作照旧要求登录；
  半登录态的门控不因访客放行而松动。
"""
import re

import pytest

import config


@pytest.fixture
def env(sandbox, monkeypatch):
    monkeypatch.setattr(config, "INTERNAL_EMAIL_DOMAINS", ["tojoy.com"])
    monkeypatch.setattr(config, "BOOTSTRAP_SUPER_ADMIN_EMAILS", ("boss@tojoy.com",))
    monkeypatch.setattr(config, "EMAIL_CODE_COOLDOWN", 0)
    monkeypatch.setattr(config, "CSRF_CHECK_ORIGIN", False)
    monkeypatch.setattr(config, "GRANT_SCOPE", "external")
    monkeypatch.setattr(config, "PREVIEW_ORIGIN", "")
    # 本文件默认在「后登录模式已开启」下测试；开关本身的行为见文末一组用例
    monkeypatch.setattr(config, "GUEST_BROWSE", True)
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
    import metadata
    (sandbox / "webapps" / "alpha.html").write_text(
        "<html><title>alpha</title><body>SECRET_ALPHA</body></html>", encoding="utf-8")
    metadata.set_file_meta("file:alpha.html", title="alpha", uploader_ip="10.9.8.7")
    import app as app_mod
    flask_app = app_mod.create_app()
    flask_app.config["TESTING"] = True
    return flask_app, sent


def _login(flask_app, sent, email, name="某人", *, complete_profile=True):
    c = flask_app.test_client()
    c.post("/auth/email/code", json={"email": email})
    text = sent[-1][1].get_payload()[0].get_payload(decode=True).decode()
    code = re.findall(r"\b\d{6}\b", text)[0]
    c.post("/auth/email/verify", json={"email": email, "code": code})
    if complete_profile:
        c.post("/auth/profile", json={"name": name, "department": "测试部"})
    return c


HTML = {"Accept": "text/html,application/xhtml+xml"}
JSON = {"Accept": "application/json"}


# ── 放行侧 ───────────────────────────────────────────────────────────────────

def test_guest_gets_spa_shell_instead_of_login_redirect(env):
    flask_app, _ = env
    resp = flask_app.test_client().get("/", headers=HTML)
    assert resp.status_code == 200
    assert b'<div id="root">' in resp.data


def test_guest_static_assets_pass_identity_gate(env):
    """/assets/ 不经身份门控：不存在的文件是 404，而不是 401 或 302 到登录页。"""
    flask_app, _ = env
    resp = flask_app.test_client().get("/assets/__no_such_file__.js")
    assert resp.status_code == 404


def test_guest_project_list_is_narrowed(env):
    flask_app, _ = env
    resp = flask_app.test_client().get("/api/files", headers=JSON)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert "baseUrl" not in body
    item = next(f for f in body["data"] if f["key"] == "file:alpha.html")
    assert item["title"] == "alpha"
    assert item["canManage"] is False
    assert item["hasAccess"] is False
    assert item["recentViews"] == 0
    assert "uploader_ip" not in item
    assert b"10.9.8.7" not in resp.data


def test_guest_status_only_exposes_version(env):
    flask_app, _ = env
    body = flask_app.test_client().get("/api/status").get_json()
    assert body["success"] is True and body["version"]
    for field in ("ip", "port", "webappsDir", "authMode"):
        assert field not in body


def test_guest_can_read_theme(env):
    flask_app, _ = env
    body = flask_app.test_client().get("/api/settings/theme").get_json()
    assert body["success"] is True
    assert "updatedBy" not in body["data"]


def test_logged_in_list_and_status_unchanged(env):
    """已登录用户的返回内容不受访客收窄影响。"""
    flask_app, sent = env
    c = _login(flask_app, sent, "staff@tojoy.com", "员工")
    body = c.get("/api/files").get_json()
    assert "baseUrl" in body
    item = next(f for f in body["data"] if f["key"] == "file:alpha.html")
    assert item["hasAccess"] is True
    assert item["uploader_ip"] == "10.9.8.7"
    status = c.get("/api/status").get_json()
    assert "webappsDir" in status and "ip" in status


def test_forged_identity_header_still_yields_guest_view(env):
    flask_app, _ = env
    body = flask_app.test_client().get(
        "/api/files", headers={"X-Auth-User-Id": "u_forged"}).get_json()
    assert all(f["canManage"] is False and f["hasAccess"] is False
               for f in body["data"])


# ── 拒绝侧 ───────────────────────────────────────────────────────────────────

def test_guest_me_is_401_need_login(env):
    """/api/me 的契约不变：访客是 401 needLogin，前端据此切到访客视图。"""
    flask_app, _ = env
    resp = flask_app.test_client().get("/api/me")
    assert resp.status_code == 401
    assert resp.get_json()["needLogin"] is True


@pytest.mark.parametrize("path", [
    "/files/alpha.html",
    "/protected/alpha.html",
    "/versions/alpha.html/V1",
])
def test_guest_project_content_redirects_to_login(env, path):
    flask_app, _ = env
    c = flask_app.test_client()
    resp = c.get(path, headers=HTML)
    assert resp.status_code == 302
    location = resp.headers["Location"]
    assert location.startswith("/auth/login?return_to=")
    assert "alpha.html" in location
    resp = c.get(path, headers=JSON)
    assert resp.status_code == 401
    assert b"SECRET_ALPHA" not in resp.data


@pytest.mark.parametrize("path", [
    "/api/changelog",
    "/api/logs",
    "/api/users",
    "/api/notifications",
    "/api/files/file%3Aalpha.html/versions",
    "/api/files/file%3Aalpha.html/session",
    "/api/projects/file%3Aalpha.html/access",
    "/api/grants",
    "/api/accounts",
    "/api/admins",
    "/api/pending-uploads",
    "/api/settings/runtime-policy",
    "/api/settings/theme-schemes",
])
def test_guest_other_reads_still_need_login(env, path):
    flask_app, _ = env
    resp = flask_app.test_client().get(path, headers=JSON)
    assert resp.status_code == 401, path
    assert resp.get_json()["needLogin"] is True


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/files/upload"),
    ("PUT", "/api/files/file%3Aalpha.html"),
    ("DELETE", "/api/files/file%3Aalpha.html"),
    ("POST", "/api/files"),
    ("PUT", "/api/settings/theme"),
    ("POST", "/api/projects/file%3Aalpha.html/access-request"),
    ("POST", "/api/me/theme"),
])
def test_guest_writes_still_need_login(env, method, path):
    """白名单只认 GET/HEAD：同一路径换成写方法照样 401。"""
    flask_app, _ = env
    resp = flask_app.test_client().open(path, method=method, headers=JSON, json={})
    assert resp.status_code == 401, (method, path)
    import metadata
    assert metadata.get_file_meta("file:alpha.html")["title"] == "alpha"


def test_profile_pending_gate_not_loosened(env):
    """半登录态不是访客：首页仍跳资料完善页，项目列表仍 403 needProfile。"""
    flask_app, sent = env
    c = _login(flask_app, sent, "new@tojoy.com", complete_profile=False)
    resp = c.get("/", headers=HTML)
    assert resp.status_code == 302
    assert resp.headers["Location"].startswith("/auth/profile")
    resp = c.get("/api/files", headers=JSON)
    assert resp.status_code == 403
    assert resp.get_json()["needProfile"] is True


def _verify(flask_app, sent, email, return_to):
    c = flask_app.test_client()
    c.post("/auth/email/code", json={"email": email})
    text = sent[-1][1].get_payload()[0].get_payload(decode=True).decode()
    code = re.findall(r"\b\d{6}\b", text)[0]
    body = c.post("/auth/email/verify",
                  json={"email": email, "code": code, "returnTo": return_to}).get_json()
    return c, body


def test_first_login_keeps_return_to_through_profile_step(env):
    """访客点项目 → 首次登录 → 完善资料 → 仍然回到那个项目，而不是首页。"""
    flask_app, sent = env
    c, body = _verify(flask_app, sent, "fresh@tojoy.com", "/files/alpha.html")
    assert body["needProfile"] is True
    assert body["redirectTo"] == "/auth/profile?return_to=%2Ffiles%2Falpha.html"
    page = c.get(body["redirectTo"], headers=HTML).get_data(as_text=True)
    assert '"/files/alpha.html"' in page
    saved = c.post("/auth/profile", json={"name": "新人", "department": "测试部",
                                          "returnTo": "/files/alpha.html"}).get_json()
    assert saved["redirectTo"] == "/files/alpha.html"


@pytest.mark.parametrize("return_to", ["", "/", "//evil.example/x", "https://evil.example/"])
def test_first_login_profile_redirect_ignores_unsafe_return_to(env, return_to):
    flask_app, sent = env
    _c, body = _verify(flask_app, sent, "fresh2@tojoy.com", return_to)
    assert body["redirectTo"] == "/auth/profile"


def test_login_page_offers_way_back_to_browsing(env):
    flask_app, _ = env
    resp = flask_app.test_client().get("/auth/login", headers=HTML)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'href="/"' in html and "暂不登录" in html
    assert 'href="/assets/favicon.svg"' in html


# ── 开关：设置中心 → 运行策略 → 后登录模式 ─────────────────────────────────

def _policy(client):
    return client.get("/api/settings/runtime-policy").get_json()["data"]


def _put_policy(client, **changes):
    current = _policy(client)
    body = {k: current[k] for k in (
        "internalEmailDomains", "grantScope", "externalUploadReview",
        "pendingUploadTtlDays", "pendingUploadMaxPerUser", "previewSandbox",
        "guestBrowse")}
    body.update(changes)
    body["expectedRevision"] = current["revision"]
    return client.put("/api/settings/runtime-policy", json=body)


def test_switch_defaults_to_off_and_keeps_login_required(env, monkeypatch):
    """未配置过时以 GUEST_BROWSE 为初始值，默认关闭：一切与改造前相同。"""
    monkeypatch.setattr(config, "GUEST_BROWSE", False)
    flask_app, sent = env
    guest = flask_app.test_client()
    resp = guest.get("/", headers=HTML)
    assert resp.status_code == 302
    assert resp.headers["Location"].startswith("/auth/login")
    assert guest.get("/api/files", headers=JSON).status_code == 401
    assert guest.get("/api/status", headers=JSON).status_code == 401
    assert guest.get("/api/settings/theme", headers=JSON).status_code == 401
    # 页签图标不受开关影响：登录页也要能取到
    assert guest.get("/assets/__no_such_file__.js").status_code == 404
    assert "暂不登录" not in guest.get("/auth/login", headers=HTML).get_data(as_text=True)
    boss = _login(flask_app, sent, "boss@tojoy.com", "超管")
    policy = _policy(boss)
    assert policy["guestBrowse"] is False
    assert policy["envDefaults"]["guestBrowse"] is False
    assert policy["guestBrowseAvailable"] is True


def test_admin_toggles_switch_and_it_takes_effect_immediately(env, monkeypatch):
    monkeypatch.setattr(config, "GUEST_BROWSE", False)
    flask_app, sent = env
    boss = _login(flask_app, sent, "boss@tojoy.com", "超管")
    guest = flask_app.test_client()
    assert guest.get("/api/files", headers=JSON).status_code == 401

    resp = _put_policy(boss, guestBrowse=True)
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["data"]["guestBrowse"] is True
    assert guest.get("/api/files", headers=JSON).status_code == 200
    assert guest.get("/", headers=HTML).status_code == 200
    assert "暂不登录" in guest.get("/auth/login", headers=HTML).get_data(as_text=True)
    # 开启后访客的拒绝侧不变
    assert guest.get("/files/alpha.html", headers=JSON).status_code == 401

    resp = _put_policy(boss, guestBrowse=False)
    assert resp.status_code == 200
    assert guest.get("/api/files", headers=JSON).status_code == 401
    assert guest.get("/", headers=HTML).status_code == 302


def test_saved_switch_overrides_env_default(env, monkeypatch):
    """保存过之后以设置中心为准，改环境变量不再生效。"""
    flask_app, sent = env
    boss = _login(flask_app, sent, "boss@tojoy.com", "超管")
    assert _put_policy(boss, guestBrowse=False).status_code == 200
    monkeypatch.setattr(config, "GUEST_BROWSE", True)
    assert flask_app.test_client().get("/api/files", headers=JSON).status_code == 401


def test_switch_change_is_audited(env):
    flask_app, sent = env
    boss = _login(flask_app, sent, "boss@tojoy.com", "超管")
    assert _put_policy(boss, guestBrowse=False).status_code == 200
    import audit
    text = audit.AUDIT_FILE.read_text(encoding="utf-8")
    assert "后登录模式 True→False" in text


def test_put_without_field_keeps_current_value(env):
    """发布期间旧版页面保存别的策略时不带这个字段：沿用当前值，不报错也不改它。"""
    flask_app, sent = env
    boss = _login(flask_app, sent, "boss@tojoy.com", "超管")
    current = _policy(boss)
    assert current["guestBrowse"] is True
    body = {k: current[k] for k in (
        "internalEmailDomains", "grantScope", "externalUploadReview",
        "pendingUploadTtlDays", "pendingUploadMaxPerUser", "previewSandbox")}
    body["pendingUploadTtlDays"] = 9
    body["expectedRevision"] = current["revision"]
    resp = boss.put("/api/settings/runtime-policy", json=body)
    assert resp.status_code == 200, resp.get_json()
    after = resp.get_json()["data"]
    assert after["guestBrowse"] is True and after["pendingUploadTtlDays"] == 9


@pytest.mark.parametrize("bad", ["true", 1, None, "off"])
def test_switch_rejects_non_boolean(env, bad):
    flask_app, sent = env
    boss = _login(flask_app, sent, "boss@tojoy.com", "超管")
    before = _policy(boss)
    resp = _put_policy(boss, guestBrowse=bad)
    assert resp.status_code == 400
    assert _policy(boss)["revision"] == before["revision"]


def test_only_admins_can_change_switch(env):
    flask_app, sent = env
    _login(flask_app, sent, "boss@tojoy.com", "超管")
    staff = _login(flask_app, sent, "staff@tojoy.com", "员工")
    resp = staff.put("/api/settings/runtime-policy",
                     json={"guestBrowse": False, "expectedRevision": 0})
    assert resp.status_code == 403
    assert flask_app.test_client().get("/api/files", headers=JSON).status_code == 200


def test_switch_fails_closed_when_policy_unreadable(env, monkeypatch):
    """策略读不到时按关闭处理：访客被要求登录，而不是看到更多。"""
    flask_app, _ = env
    import system_config

    def boom():
        raise OSError("metadata unavailable")
    monkeypatch.setattr(system_config, "get_runtime_policy", boom)
    assert system_config.guest_browse_enabled() is False
    resp = flask_app.test_client().get("/api/files", headers=JSON)
    assert resp.status_code == 401
