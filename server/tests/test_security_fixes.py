"""
公网部署前安全加固的回归测试。

每个用例对应一条实测复现过的漏洞。这些不是「理论上应该如此」的断言 ——
修复前它们全部失败，所以它们能真正锁住回归。

全程 tmp_path 沙箱：webapps / versions / metadata / 会话 / 审计 / 隔离区
全部重定向，真实数据零接触。SMTP 用桩，不发真实邮件。
"""
import io
import re
import zipfile

import pytest

import config

SECRET = "SUPER_SECRET_DO_NOT_LEAK"


@pytest.fixture
def env(sandbox, monkeypatch):
    monkeypatch.setattr(config, "PENDING_UPLOADS_DIR", sandbox / "pending_uploads")
    monkeypatch.setattr(config, "WEBAPPS_DIR", sandbox / "webapps")
    monkeypatch.setattr(config, "VERSIONS_DIR", sandbox / "versions")
    monkeypatch.setattr(config, "INTERNAL_EMAIL_DOMAINS", ["tojoy.com"])
    monkeypatch.setattr(config, "BOOTSTRAP_SUPER_ADMIN_EMAILS", ("boss@tojoy.com",))
    monkeypatch.setattr(config, "EMAIL_CODE_COOLDOWN", 0)
    monkeypatch.setattr(config, "GRANT_SCOPE", "external")
    monkeypatch.setattr(config, "TRUSTED_PROXY_IPS", [])
    monkeypatch.setattr(config, "CSRF_CHECK_ORIGIN", True)
    monkeypatch.setattr(config, "ADMIN_ORIGIN", "")
    monkeypatch.setattr(config, "PREVIEW_ORIGIN", "")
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

    # BASE_DIR 层面的「机密文件」，穿越的目标就是它们
    (sandbox / ".env").write_text(f"AUTH_SIGNING_SECRET={SECRET}\n", encoding="utf-8")
    (sandbox / ".auth_secret").write_text(SECRET, encoding="utf-8")

    import app as app_mod
    flask_app = app_mod.create_app()
    flask_app.config["TESTING"] = True
    return flask_app, sent, sandbox


def _login(flask_app, sent, email, name="某人"):
    c = flask_app.test_client()
    c.post("/auth/email/code", json={"email": email})
    text = sent[-1][1].get_payload()[0].get_payload(decode=True).decode()
    code = re.findall(r"\b\d{6}\b", text)[0]
    c.post("/auth/email/verify", json={"email": email, "code": code})
    c.post("/auth/profile", json={"name": name, "department": "测试部"})
    return c


def _zip_of(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, body in entries.items():
            zf.writestr(name, body)
    return buf.getvalue()


# ── 1 路径穿越（最高危：可读 AUTH_SIGNING_SECRET）────────────────────────────
def test_content_routes_reject_traversal(env):
    """
    `/versions/` 曾是任意文件读取：授权门控对含 `..` 的路径返回「放行」，
    把 404 的责任推给下游的 send_from_directory，但这条路的下游是裸路径拼接
    读文件。任何已登录账号都能读走 .env 里的签名密钥进而伪造凭证。
    """
    flask_app, sent, _sandbox = env
    victim = _login(flask_app, sent, "outsider@vendor.com", "外部乙")
    assert victim.get("/api/me").get_json()["data"]["isAdmin"] is False

    for target in (".env", ".auth_secret", "metadata.json"):
        for probe in (f"/versions/../{target}/V1",
                      f"/versions/..%2f{target}/V1",
                      f"/versions/%2e%2e%2f{target}/V1",
                      f"/files/../{target}",
                      f"/files/..%2f{target}",
                      f"/protected/../{target}"):
            r = victim.get(probe)
            body = r.get_data(as_text=True)
            assert SECRET not in body, f"{probe} 泄露了机密内容"
            assert "_system_users_" not in body, f"{probe} 泄露了 metadata"
            assert r.status_code in (403, 404), f"{probe} 应 403/404，实得 {r.status_code}"


def test_resolve_inside_rejects_escape():
    """读文件层的纵深防御：不依赖上游门控是否守住。"""
    import file_manager
    root = config.WEBAPPS_DIR
    assert file_manager._resolve_inside(root, "../.env") is None
    assert file_manager._resolve_inside(root, "/etc/passwd") is None
    assert file_manager._resolve_inside(root, "a/../../b") is None
    assert file_manager._resolve_inside(root, "") is None
    # 正常相对路径要放行
    assert file_manager._resolve_inside(root, "proj/index.html") is not None


# ── 2 Zip Slip：跨项目覆盖 ──────────────────────────────────────────────────
def test_zip_slip_cannot_overwrite_sibling_project(env):
    """
    原来的检查是 `str(resolved).startswith(str(extract_to))` —— 字符串前缀比较。
    `webapps/proto_v1` 是 `webapps/proto_v1.9` 的字符串前缀，于是条目名
    `../proto_v1.9/index.html` 能穿到隔壁项目里去覆盖它的入口文件。
    """
    flask_app, sent, sandbox = env
    victim_dir = sandbox / "webapps" / "proto_v1.9"
    victim_dir.mkdir(parents=True)
    (victim_dir / "index.html").write_text("ORIGINAL", encoding="utf-8")

    import file_manager
    data = _zip_of({
        "proto_v1/index.html": "<html><title>A</title></html>",
        "proto_v1/../proto_v1.9/index.html": "PWNED",
    })
    file_manager.extract_zip(data, "127.0.0.1", owner_id="u" + "a" * 31)

    assert (victim_dir / "index.html").read_text(encoding="utf-8") == "ORIGINAL", \
        "隔壁项目的入口文件被覆盖了"


# ── 3 zip 炸弹配额 ─────────────────────────────────────────────────────────
def test_zip_entry_count_capped():
    import file_manager
    data = _zip_of({f"p/f{i}.txt": "x" for i in
                    range(file_manager.MAX_ZIP_ENTRIES + 10)})
    ok, msg = file_manager.check_zip_budget(data)
    assert ok is False and "文件数" in msg, msg


def test_zip_uncompressed_size_capped():
    """高压缩比的大文件：压缩包很小，解压后能把磁盘写满。"""
    import file_manager
    big = b"\0" * (64 * 1024 * 1024)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i in range(12):                      # 声明约 768MB，超过 512MB 上限
            zf.writestr(f"p/big{i}.bin", big)
    ok, msg = file_manager.check_zip_budget(buf.getvalue())
    assert ok is False, msg
    assert ("体积" in msg or "压缩比" in msg), msg


def test_normal_zip_passes_budget():
    """配额不能误伤正常项目。"""
    import file_manager
    data = _zip_of({"p/index.html": "<html></html>",
                    "p/res/a.css": "body{}" * 100})
    ok, msg = file_manager.check_zip_budget(data)
    assert ok is True, msg


# ── 4 开放重定向 ───────────────────────────────────────────────────────────
def test_return_to_rejects_backslash():
    """WHATWG 下反斜杠等价于正斜杠，只挡 `//` 会被 `/\\host` 绕过。"""
    from auth import routes
    assert routes._safe_return_to("/\\evil.example/x") == "/"
    assert routes._safe_return_to("\\\\evil.example/x") == "/"
    assert routes._safe_return_to("//evil.example/x") == "/"
    assert routes._safe_return_to("/projects?id=1") == "/projects?id=1"


# ── 5 Cookie 不再跨子域 ────────────────────────────────────────────────────
def test_session_cookie_is_host_only(env):
    """
    显式给出 Domain 会让 Cookie 覆盖该域及全部子域（RFC 6265），
    于是管理域的会话会下发到预览域，双域名隔离白做。必须完全不发这个属性。
    """
    flask_app, sent, _sandbox = env
    c = flask_app.test_client()
    c.post("/auth/email/code", json={"email": "someone@tojoy.com"})
    text = sent[-1][1].get_payload()[0].get_payload(decode=True).decode()
    code = re.findall(r"\b\d{6}\b", text)[0]
    r = c.post("/auth/email/verify",
               json={"email": "someone@tojoy.com", "code": code})
    cookies = r.headers.getlist("Set-Cookie")
    assert cookies, "没有下发会话 Cookie"
    for raw in cookies:
        assert "Domain=" not in raw, f"Cookie 带了 Domain：{raw}"


# ── 6 名单接口收窄 ─────────────────────────────────────────────────────────
def test_user_and_admin_lists_require_admin(env):
    flask_app, sent, _sandbox = env
    _login(flask_app, sent, "boss@tojoy.com", "超管")          # 首登成为超管
    plain = _login(flask_app, sent, "staff@tojoy.com", "普通员工")

    for path in ("/api/users", "/api/admins"):
        r = plain.get(path)
        assert r.status_code == 403, f"{path} 对普通员工应 403，实得 {r.status_code}"
        assert "@" not in r.get_data(as_text=True), f"{path} 仍泄露了邮箱"

    boss = _login(flask_app, sent, "boss@tojoy.com", "超管")
    for path in ("/api/users", "/api/admins"):
        assert boss.get(path).status_code == 200, f"{path} 对超管应放行"


# ── 7 邮箱枚举 ─────────────────────────────────────────────────────────────
def test_unusable_account_response_matches_unknown_address(env):
    """
    已注册但已停用 → 曾回 403「账号已过期」；未注册 → 200「已发送」。
    差异即枚举接口。现在两者必须完全一致，且停用账号不真的发信。
    """
    flask_app, sent, _sandbox = env
    import accounts
    from auth import email_code

    _login(flask_app, sent, "boss@tojoy.com", "超管")
    victim = "leaver@tojoy.com"
    _login(flask_app, sent, victim, "离职员工")
    accounts.disable(email_code.user_id_for(victim), "u" + "a" * 31)

    c = flask_app.test_client()
    sent.clear()
    disabled_res = c.post("/auth/email/code", json={"email": victim})
    disabled_sent = len(sent)

    sent.clear()
    unknown_res = c.post("/auth/email/code",
                         json={"email": "nobody-here@tojoy.com"})

    assert disabled_res.status_code == unknown_res.status_code, \
        f"状态码可区分：停用 {disabled_res.status_code} vs 未知 {unknown_res.status_code}"
    assert disabled_res.get_json()["message"] == unknown_res.get_json()["message"], \
        "提示文案可区分"
    assert disabled_sent == 0, "停用账号不应真的收到验证码邮件"


# ── 8 XFF 不可伪造 ─────────────────────────────────────────────────────────
def test_forwarded_for_ignored_when_peer_untrusted(env):
    """
    XFF 是发码限流的键。无条件信任它意味着换个头就是一个新「IP」，
    一个人即可打满全站配额让所有人登不进来。
    """
    flask_app, _sent, _sandbox = env
    with flask_app.test_request_context(
            "/", headers={"X-Forwarded-For": "1.2.3.4",
                          "X-Real-IP": "5.6.7.8"}):
        from auth import identity
        assert identity.client_ip() != "1.2.3.4", "仍在采信客户端的 XFF"
        assert identity.client_ip() != "5.6.7.8", "仍在采信客户端的 X-Real-IP"


def test_forwarded_for_honoured_behind_trusted_proxy(env, monkeypatch):
    """放到 Nginx 后面时要能拿到真实客户端 IP，取链条最右端那一段。"""
    flask_app, _sent, _sandbox = env
    monkeypatch.setattr(config, "TRUSTED_PROXY_IPS", ["127.0.0.1"])
    with flask_app.test_request_context(
            "/", environ_base={"REMOTE_ADDR": "127.0.0.1"},
            headers={"X-Forwarded-For": "9.9.9.9, 203.0.113.7"}):
        from auth import identity
        assert identity.client_ip() == "203.0.113.7"


# ── 9 CSRF ─────────────────────────────────────────────────────────────────
def test_cross_origin_write_rejected(env):
    flask_app, sent, _sandbox = env
    boss = _login(flask_app, sent, "boss@tojoy.com", "超管")

    r = boss.post("/api/admins", json={"userId": "u" + "b" * 31},
                  headers={"Origin": "https://evil.example"})
    assert r.status_code == 403, f"跨站写操作应 403，实得 {r.status_code}"
    assert "来源" in r.get_json()["message"]

    # 同源要放行（这里不关心业务是否成功，只要不是被 CSRF 门拦掉）
    same = boss.post("/api/admins", json={"userId": "u" + "b" * 31},
                     headers={"Origin": "http://localhost"})
    assert same.status_code != 403 or "来源" not in same.get_json().get("message", "")

    # 不带 Origin 的请求放行（curl、运维脚本）
    bare = boss.post("/api/admins", json={"userId": "u" + "b" * 31})
    assert bare.status_code != 403 or "来源" not in bare.get_json().get("message", "")


def test_cross_origin_get_still_allowed(env):
    """只拦改状态的方法，GET 不受影响。"""
    flask_app, sent, _sandbox = env
    boss = _login(flask_app, sent, "boss@tojoy.com", "超管")
    r = boss.get("/api/files", headers={"Origin": "https://evil.example"})
    assert r.status_code == 200


def test_email_approval_endpoints_exempt_from_origin_check(env):
    """
    /uploads/ 与 /grants/ 是邮件里的一次性令牌驱动、自带 confirm 二次确认，
    豁免 Origin 校验。这里确认豁免生效（拿不到令牌所以是 400，不是 403）。
    """
    flask_app, _sent, _sandbox = env
    c = flask_app.test_client()
    r = c.post("/uploads/review",
               data={"t": "forged", "confirm": "yes", "decision": "approve"},
               headers={"Origin": "https://evil.example"})
    assert r.status_code == 400, f"应因令牌无效而 400，实得 {r.status_code}"


# ── 10 密码大小写绕过 ──────────────────────────────────────────────────────
def test_password_gate_survives_case_variant(env):
    """
    metadata 是 dict 精确匹配，而 macOS 卷大小写不敏感：请求 `Proto.html`
    而磁盘/元数据是 `proto.html` 时，元数据查不到 → 不进密码分支 → 直接吐内容。
    """
    flask_app, sent, sandbox = env
    import metadata

    (sandbox / "webapps" / "proto.html").write_text("SECRET_BODY", encoding="utf-8")
    metadata.update_file_meta("file:proto.html", {
        "title": "加密项目", "description": "",
        "owner_id": "u" + "z" * 31, "owner_name": "别人",
    })
    metadata.set_file_password("file:proto.html", "pw123456")

    staff = _login(flask_app, sent, "staff@tojoy.com", "普通员工")

    exact = staff.get("/files/proto.html")
    assert "SECRET_BODY" not in exact.get_data(as_text=True), "精确路径就漏了"

    variant = staff.get("/files/Proto.html")
    assert "SECRET_BODY" not in variant.get_data(as_text=True), \
        "大小写变体绕过了密码门"
