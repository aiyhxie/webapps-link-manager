"""
外部账号上传新项目需审核（隔离区方案）的端到端测试。

这里守的是这个功能的全部意义所在：**未经审核的内容必须真的到不了任何人手上**。
所以除了正常流程，重点覆盖几条安全属性：
- 待审内容通过任何内容路径都不可达（隔离失效 = 功能等于不存在）
- 邮件确认页 GET 是纯只读的（邮箱网关会自动预取链接，一预取就批了的话
  等于超管从未参与决策）
- 审核令牌一次性，缺 confirm/decision 或伪造一律拒绝且不改状态
- 外部账号里的管理员豁免（否则他要审自己的上传，形成死循环）
- 没有可用超管时内容仍被隔离并如实告知，绝不静默发布

全程在 tmp_path 沙箱里跑：webapps / versions / metadata / 会话 / 审计日志 /
隔离区目录全部重定向，真实数据零接触。SMTP 用桩替换，不会发真实邮件。
"""
import io
import json
import re
import time
import zipfile

import pytest

import config

HTML = b"<html><head><title>External Proto</title></head><body>HELLO</body></html>"


class Env:
    """把「建应用 + 走真实登录 + 上传 + 从邮件里取审核链接」收在一处。"""

    def __init__(self, app, sent):
        self.app = app
        self.sent = sent

    # ── 登录：走真实的验证码流程，不手搓会话 ────────────────────────────
    def login(self, client, email, name="某人", dept="部门"):
        from auth.email_code import user_id_for
        client.post("/auth/email/code", json={"email": email})
        client.post("/auth/email/verify",
                    json={"email": email, "code": self._last_code()})
        client.post("/auth/profile", json={"name": name, "department": dept})
        return user_id_for(email)

    def client_as(self, email, name="某人", dept="部门"):
        c = self.app.test_client()
        user_id = self.login(c, email, name, dept)
        return user_id, c

    def upload(self, client, data=HTML, name="outer.html"):
        return client.post("/api/files/upload",
                           data={"file": (io.BytesIO(data), name)},
                           content_type="multipart/form-data")

    # ── 从桩收到的邮件里取东西 ──────────────────────────────────────────
    @staticmethod
    def _text(msg):
        return msg.get_payload()[0].get_payload(decode=True).decode("utf-8")

    def _last_code(self):
        return re.findall(r"\b\d{6}\b", self._text(self.sent[-1][1]))[0]

    def review_token(self):
        for _to, msg in reversed(self.sent):
            m = re.search(r"/uploads/review\?t=([A-Za-z0-9._~%\-]+)",
                          self._text(msg))
            if m:
                return m.group(1)
        raise AssertionError("审核邮件里没有确认页链接")

    def recipients(self):
        return [to for to, _msg in self.sent]

    # ── 待审记录 ────────────────────────────────────────────────────────
    @staticmethod
    def only_pending_id():
        import metadata
        import pending_uploads as pu
        ids = list(metadata.load_metadata().get(pu.PENDING_KEY, {}).keys())
        assert len(ids) == 1, f"期望恰好 1 条待审记录，实际 {ids}"
        return ids[0]


@pytest.fixture
def env(sandbox, monkeypatch):
    monkeypatch.setattr(config, "PENDING_UPLOADS_DIR", sandbox / "pending_uploads")
    monkeypatch.setattr(config, "WEBAPPS_DIR", sandbox / "webapps")
    monkeypatch.setattr(config, "VERSIONS_DIR", sandbox / "versions")
    monkeypatch.setattr(config, "EXTERNAL_UPLOAD_REVIEW", True)
    monkeypatch.setattr(config, "INTERNAL_EMAIL_DOMAINS", ["tojoy.com"])
    monkeypatch.setattr(config, "BOOTSTRAP_SUPER_ADMIN_EMAILS", ("boss@tojoy.com",))
    monkeypatch.setattr(config, "ADMIN_ORIGIN", "http://localhost")
    monkeypatch.setattr(config, "EMAIL_CODE_COOLDOWN", 0)
    for name in ("webapps", "versions", "logs", "pending_uploads"):
        (sandbox / name).mkdir(exist_ok=True)

    # file_manager 是 `from config import WEBAPPS_DIR` 的写法，模块级绑定，
    # 光改 config 不生效，必须连它自己的名字一起改。
    import file_manager
    monkeypatch.setattr(file_manager, "WEBAPPS_DIR", sandbox / "webapps")
    monkeypatch.setattr(file_manager, "VERSIONS_DIR", sandbox / "versions")

    import audit
    monkeypatch.setattr(audit, "AUDIT_FILE", sandbox / "logs" / "audit.jsonl")

    import mailer
    sent = []
    monkeypatch.setattr(mailer, "_sender",
                        lambda to, message, account=None: sent.append((to, message)))

    import app as app_mod
    flask_app = app_mod.create_app()
    flask_app.config["TESTING"] = True
    return Env(flask_app, sent)


# ── 门控范围 ───────────────────────────────────────────────────────────────
def test_internal_account_publishes_directly(env):
    """内部邮箱不受影响 —— 这个功能只针对外部账号，不能误伤员工。"""
    _uid, c = env.client_as("staff@tojoy.com", "员工", "产品部")
    body = env.upload(c, name="inner.html").get_json()
    assert body["success"] is True
    assert body.get("pending") is not True, body
    assert body.get("key"), body

    import pending_uploads as pu
    assert pu.pending_count() == 0
    rows = c.get("/api/files").get_json()["data"]
    assert any(f["key"] == body["key"] for f in rows)


def test_external_admin_is_exempt(env):
    """外部邮箱的超管豁免审核，否则他得审自己的上传，形成死循环。"""
    import user_directory
    env.client_as("boss@tojoy.com", "老板", "管理")
    ext, _c = env.client_as("ext-admin@outside.com", "外部管理员", "合作方")
    user_directory.add_admin(ext, level=user_directory.LEVEL_SUPER)

    _uid, c2 = env.client_as("ext-admin@outside.com", "外部管理员", "合作方")
    body = env.upload(c2, name="byadmin.html").get_json()
    assert body.get("pending") is not True, body
    assert body.get("key"), body


def test_kill_switch_falls_back_to_direct_publish(env, monkeypatch):
    monkeypatch.setattr(config, "EXTERNAL_UPLOAD_REVIEW", False)
    _uid, c = env.client_as("vendor@outside.com", "外包甲", "供应商")
    body = env.upload(c, name="direct.html").get_json()
    assert body["success"] is True and not body.get("pending"), body


# ── 隔离本身 ───────────────────────────────────────────────────────────────
def test_pending_content_is_unreachable(env):
    """
    这是整个功能的核心断言：待审内容不能通过任何内容路径读到。
    这条一旦失效，前面所有的审批流程都只是装饰。
    """
    env.client_as("boss@tojoy.com", "老板", "管理")
    _uid, c = env.client_as("vendor@outside.com", "外包甲", "供应商")
    env.upload(c, name="secret.html")

    for path in ("/files/secret.html", "/protected/secret.html",
                 "/pending_uploads/secret.html", "/versions/secret.html/v1"):
        r = c.get(path)
        assert r.status_code in (403, 404), f"{path} 不该可达，实际 {r.status_code}"
        assert b"HELLO" not in r.data, f"{path} 泄露了待审内容"


def test_no_reviewer_still_quarantines(env):
    """
    没有可用超管时，绝不能因为「通知不出去」就退回直接发布 ——
    那等于攻击者只要让邮件发失败就能绕过审核。
    """
    import pending_uploads as pu
    _uid, c = env.client_as("vendor@outside.com", "外包甲", "供应商")
    env.sent.clear()
    body = env.upload(c).get_json()
    assert body["success"] is True and body.get("pending") is True, body
    assert ("发送失败" in body["message"] or "联系管理员" in body["message"]), body
    assert pu.pending_count() == 1
    assert not (config.WEBAPPS_DIR / "outer.html").exists()


# ── 邮件两段式审批 ─────────────────────────────────────────────────────────
def test_confirm_page_get_is_readonly(env):
    """
    邮箱网关会自动预取邮件里的链接。GET 只要有副作用，超管就等于从未参与决策。
    这里连点五次 + 下载一次，要求记录、令牌、发布物三样零变化。
    """
    import metadata
    import pending_uploads as pu
    from auth import session_store

    env.client_as("boss@tojoy.com", "老板", "管理")
    _uid, c = env.client_as("vendor@outside.com", "外包甲", "供应商")
    env.sent.clear()
    env.upload(c)
    token = env.review_token()

    snapshot = (
        json.dumps(metadata.load_metadata().get(pu.PENDING_KEY), sort_keys=True),
        json.dumps(session_store._store.load().get("grant_tokens"), sort_keys=True),
        sorted(p.name for p in config.WEBAPPS_DIR.iterdir()),
    )

    anon = env.app.test_client()
    for _ in range(5):
        r = anon.get(f"/uploads/review?t={token}")
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "通过并发布" in html and "拒绝" in html

    d = anon.get(f"/uploads/download?t={token}")
    assert d.status_code == 200 and d.data == HTML
    assert "attachment" in d.headers.get("Content-Disposition", ""), \
        "待审内容必须强制下载 —— 内联渲染会让未审 HTML 读到管理员会话"
    assert d.headers.get("X-Content-Type-Options") == "nosniff"
    anon.get("/uploads/review?t=bogus")

    assert (
        json.dumps(metadata.load_metadata().get(pu.PENDING_KEY), sort_keys=True),
        json.dumps(session_store._store.load().get("grant_tokens"), sort_keys=True),
        sorted(p.name for p in config.WEBAPPS_DIR.iterdir()),
    ) == snapshot, "确认页 GET 产生了副作用"


def test_token_is_single_use_and_guarded(env):
    import pending_uploads as pu

    env.client_as("boss@tojoy.com", "老板", "管理")
    _uid, c = env.client_as("vendor@outside.com", "外包甲", "供应商")
    env.sent.clear()
    env.upload(c)
    token = env.review_token()
    pid = env.only_pending_id()

    anon = env.app.test_client()
    for data in ({"t": token, "decision": "approve"},
                 {"t": token, "confirm": "no", "decision": "approve"},
                 {"t": token, "confirm": "yes"},
                 {"t": token, "confirm": "yes", "decision": "bogus"},
                 {"t": "forged", "confirm": "yes", "decision": "approve"}):
        assert anon.post("/uploads/review", data=data).status_code == 400, data
    assert pu.get(pid)["status"] == pu.STATUS_PENDING, "被拒的提交不得改状态"

    assert anon.post("/uploads/review", data={
        "t": token, "confirm": "yes", "decision": "approve"}).status_code == 200
    assert anon.post("/uploads/review", data={
        "t": token, "confirm": "yes", "decision": "reject"}).status_code == 400, \
        "令牌应一次性"
    assert pu.get(pid)["status"] == pu.STATUS_APPROVED, "第二次提交不得改写结论"


def test_email_approve_publishes_with_uploader_as_owner(env):
    import metadata
    import pending_uploads as pu

    env.client_as("boss@tojoy.com", "老板", "管理")
    vendor, c = env.client_as("vendor@outside.com", "外包甲", "供应商")
    env.sent.clear()
    env.upload(c)
    token = env.review_token()
    pid = env.only_pending_id()
    env.sent.clear()

    anon = env.app.test_client()
    r = anon.post("/uploads/review", data={
        "t": token, "confirm": "yes", "decision": "approve"})
    assert r.status_code == 200 and "已通过并发布" in r.get_data(as_text=True)

    published = [k for k in metadata.load_metadata() if k.startswith("file:")]
    assert len(published) == 1, published
    assert metadata.get_file_meta(published[0])["owner_id"] == vendor, \
        "负责人应是上传者而不是审批人"
    assert (config.WEBAPPS_DIR / "outer.html").exists()
    assert pu.get(pid)["status"] == pu.STATUS_APPROVED
    assert not (config.PENDING_UPLOADS_DIR / pid).exists(), "隔离区目录应删除"
    assert "vendor@outside.com" in env.recipients(), "应通知上传者"


def test_email_reject_deletes_payload(env):
    import metadata
    import pending_uploads as pu

    env.client_as("boss@tojoy.com", "老板", "管理")
    _vendor, c = env.client_as("vendor@outside.com", "外包甲", "供应商")
    env.sent.clear()
    env.upload(c)
    token = env.review_token()
    pid = env.only_pending_id()
    env.sent.clear()

    anon = env.app.test_client()
    r = anon.post("/uploads/review", data={
        "t": token, "confirm": "yes", "decision": "reject"})
    assert r.status_code == 200 and "已拒绝" in r.get_data(as_text=True)
    assert pu.get(pid)["status"] == pu.STATUS_REJECTED
    assert not (config.PENDING_UPLOADS_DIR / pid).exists(), "拒绝后文件必须删除"
    assert not [k for k in metadata.load_metadata() if k.startswith("file:")]
    assert "vendor@outside.com" in env.recipients()


def test_auto_reject_on_expiry(env):
    """超管长期不处理不能让文件无限堆积，也不能让旧链接还能批。"""
    import metadata
    import pending_uploads as pu

    env.client_as("boss@tojoy.com", "老板", "管理")
    _vendor, c = env.client_as("vendor@outside.com", "外包甲", "供应商")
    env.sent.clear()
    env.upload(c)
    token = env.review_token()
    pid = env.only_pending_id()

    with metadata._store.transaction() as m:
        m[pu.PENDING_KEY][pid]["expires_at"] = int(time.time()) - 1

    assert len(pu.sweep_expired()) == 1
    rec = pu.get(pid)
    assert rec["status"] == pu.STATUS_EXPIRED, rec
    assert f"{config.PENDING_UPLOAD_TTL_DAYS} 天" in rec["reject_reason"], rec
    assert not (config.PENDING_UPLOADS_DIR / pid).exists()

    anon = env.app.test_client()
    assert anon.get(f"/uploads/review?t={token}").status_code == 400, \
        "过期记录的审核链接应失效"


# ── 界面接口契约（前端直接依赖这些字段）────────────────────────────────────
def test_api_contract_for_frontend(env, monkeypatch):
    su, su_c = env.client_as("boss@tojoy.com", "超管", "管理")
    _ext, ext_c = env.client_as("zhang@vendor.com", "外部张三", "供应商")

    # /api/me 的两个字段
    me_ext = ext_c.get("/api/me").get_json()["data"]
    assert me_ext["needsUploadReview"] is True, me_ext
    assert "pendingUploads" not in me_ext          # 非超管不给计数

    me_su = su_c.get("/api/me").get_json()["data"]
    assert me_su["needsUploadReview"] is False
    assert me_su["pendingUploads"] == 0

    env.sent.clear()
    body = env.upload(ext_c, name="demo.html").get_json()
    assert body["success"] is True and body["pending"] is True, body
    assert body.get("pendingId")
    assert "boss@tojoy.com" in env.recipients(), "审核邮件应发给超管"

    listed = ext_c.get("/api/files").get_json()["data"]
    assert all("demo" not in f["path"] for f in listed), listed
    assert su_c.get("/api/me").get_json()["data"]["pendingUploads"] == 1

    # 列表按角色裁剪
    ext_list = ext_c.get("/api/pending-uploads").get_json()
    assert ext_list["isReviewer"] is False
    assert len(ext_list["data"]) == 1
    assert ext_list["data"][0]["status"] == "pending"
    assert ext_list["data"][0]["daysRemaining"] >= 0

    su_list = su_c.get("/api/pending-uploads").get_json()
    assert su_list["isReviewer"] is True
    row = su_list["data"][0]
    for k in ("pendingId", "uploaderName", "uploaderEmail", "originalName",
              "kind", "size", "title", "status", "createdAt", "daysRemaining",
              "entryCount", "invalidZip"):
        assert k in row, (k, row)

    # 非超管既不能批也不能下载
    pid = row["pendingId"]
    assert ext_c.post(f"/api/pending-uploads/{pid}/approve").status_code == 403
    assert ext_c.get(f"/api/pending-uploads/{pid}/download").status_code == 403

    dl = su_c.get(f"/api/pending-uploads/{pid}/download")
    assert dl.status_code == 200
    assert "attachment" in dl.headers.get("Content-Disposition", "")
    assert dl.headers.get("X-Content-Type-Options") == "nosniff"

    assert su_c.post(f"/api/pending-uploads/{pid}/approve").get_json()["success"]
    assert su_c.get("/api/me").get_json()["data"]["pendingUploads"] == 0
    after = su_c.get("/api/files").get_json()["data"]
    assert any("demo" in f["path"] for f in after), after


def test_zip_upload_reports_entry_listing(env):
    """ZIP 待审时要让超管看到里面有什么，否则他只能盲批。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("proto/index.html", "<html><title>Z</title><body>Z</body></html>")
        zf.writestr("proto/res/a.css", "body{}")

    _su, su_c = env.client_as("boss@tojoy.com", "超管", "管理")
    _ext, ext_c = env.client_as("zhang@vendor.com", "外部张三", "供应商")
    body = env.upload(ext_c, data=buf.getvalue(), name="proto.zip").get_json()
    assert body["pending"] is True, body

    row = su_c.get("/api/pending-uploads").get_json()["data"][0]
    assert row["kind"] == "zip"
    assert row["entryCount"] >= 2, row
    assert any("index.html" in e for e in row["entries"]), row
    assert row["invalidZip"] is False
