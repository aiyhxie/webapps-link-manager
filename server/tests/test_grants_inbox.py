"""
访问授权的审批人范围与处理权限。

角色口径（「运维」即超级管理员）：
- 运维：查看全部授权记录，处理全部尚未处理的申请。
- 管理员：查看全部授权记录；只能处理自己作为审批人收到的申请。
- 项目负责人 / 其他收到过申请的审批人：只看与自己有关的项目，处理自己收到的申请。
- 无关用户：没有「访问授权」入口，也拿不到任何处理链接。

站内「前往处理」与审批邮件里的按钮走同一个确认页，所以这里既验证新入口，也要
验证邮件旧流程没有被改坏。全程在 tmp_path 沙箱里，SMTP 用桩，真实数据零接触。
"""
import io
import json
import re
from urllib.parse import parse_qs, quote, urlsplit

import pytest

import config
import metadata
import project_grants
import user_directory

HTML = b"<html><head><title>Proj</title></head><body>HELLO</body></html>"


class World:
    """一个最小可用的系统：登录、上传、发申请、取处理链接都收在这里。"""

    def __init__(self, app, sent):
        self.app = app
        self.sent = sent

    # ── 登录：走真实的验证码流程，不手搓会话 ────────────────────────────
    @staticmethod
    def _text(msg):
        return msg.get_payload()[0].get_payload(decode=True).decode("utf-8")

    def _last_code(self):
        return re.findall(r"\b\d{6}\b", self._text(self.sent[-1][1]))[0]

    def login(self, email, name, dept="部门"):
        from auth.email_code import user_id_for
        client = self.app.test_client()
        client.post("/auth/email/code", json={"email": email})
        client.post("/auth/email/verify",
                    json={"email": email, "code": self._last_code()})
        client.post("/auth/profile", json={"name": name, "department": dept})
        return user_id_for(email), client

    def upload(self, client, name):
        body = client.post(
            "/api/files/upload",
            data={"file": (io.BytesIO(HTML), name)},
            content_type="multipart/form-data").get_json()
        assert body.get("success") and body.get("key"), body
        return body["key"]

    # ── 申请与取链接 ────────────────────────────────────────────────────
    @staticmethod
    def _url(key):
        return quote(key, safe=":")

    def request_access(self, client, key):
        r = client.post(f"/api/projects/{self._url(key)}/access-request")
        assert r.status_code == 200, r.get_data(as_text=True)
        return r.get_json()

    def link(self, client, key, applicant_id):
        return client.post("/api/grants/approval-link",
                           json={"projectKey": key, "userId": applicant_id})

    def email_token(self, to_email):
        """从发给某人的最新一封审批邮件里取确认页令牌。"""
        for to, msg in reversed(self.sent):
            if to_email not in to:
                continue
            m = re.search(r"/grants/approve\?t=([A-Za-z0-9._~%\-]+)", self._text(msg))
            if m:
                return m.group(1)
        raise AssertionError(f"{to_email} 没有收到审批邮件")


@pytest.fixture
def world(sandbox, monkeypatch):
    monkeypatch.setattr(config, "WEBAPPS_DIR", sandbox / "webapps")
    monkeypatch.setattr(config, "VERSIONS_DIR", sandbox / "versions")
    monkeypatch.setattr(config, "INTERNAL_EMAIL_DOMAINS", ["tojoy.com"])
    monkeypatch.setattr(config, "BOOTSTRAP_SUPER_ADMIN_EMAILS", ("boss@tojoy.com",))
    monkeypatch.setattr(config, "ADMIN_ORIGIN", "http://localhost")
    monkeypatch.setattr(config, "EMAIL_CODE_COOLDOWN", 0)
    for name in ("webapps", "versions", "logs"):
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

    import app as app_mod
    flask_app = app_mod.create_app()
    flask_app.config["TESTING"] = True
    return World(flask_app, sent)


@pytest.fixture
def cast(world):
    """
    固定的一组角色：
    - boss     运维（首登自动成为超级管理员），负责 p2
    - owner    普通员工，负责 p1
    - admin2   普通管理员，不负责任何项目
    - stranger 普通员工，和授权毫无关系
    - ext      外部协作方，申请访问者
    """
    boss_id, boss_c = world.login("boss@tojoy.com", "运维老板", "管理")
    owner_id, owner_c = world.login("owner@tojoy.com", "负责人甲", "产品部")
    admin2_id, _ = world.login("admin2@tojoy.com", "管理员乙", "管理")
    user_directory.add_admin(admin2_id)
    # 角色在每次请求时重读，但保险起见重新登录一次拿到干净的客户端
    admin2_id, admin2_c = world.login("admin2@tojoy.com", "管理员乙", "管理")
    stranger_id, stranger_c = world.login("stranger@tojoy.com", "路人丙", "市场部")
    ext_id, ext_c = world.login("ext@outside.com", "外部协作方", "供应商")

    p1 = world.upload(owner_c, "p1.html")
    p2 = world.upload(boss_c, "p2.html")
    return {
        "boss": (boss_id, boss_c), "owner": (owner_id, owner_c),
        "admin2": (admin2_id, admin2_c), "stranger": (stranger_id, stranger_c),
        "ext": (ext_id, ext_c), "p1": p1, "p2": p2,
    }


def me(client):
    return client.get("/api/me").get_json()["data"]


def summary(client):
    r = client.get("/api/grants")
    return r.status_code, (r.get_json().get("data") if r.status_code == 200 else None)


# ── 通知 ───────────────────────────────────────────────────────────────────
def test_request_notifies_owner_with_applicant_and_no_token(world, cast):
    """通知带「前往处理」所需的申请人标识，但绝不把审批令牌明文落盘。"""
    ext_id, ext_c = cast["ext"]
    _owner_id, owner_c = cast["owner"]
    world.request_access(ext_c, cast["p1"])

    items = owner_c.get("/api/notifications").get_json()["data"]["items"]
    grant_items = [i for i in items if i["type"] == "grant_request"]
    assert len(grant_items) == 1, items
    action = grant_items[0]["action"]
    assert action["type"] == "grants"
    assert action["projectKey"] == cast["p1"]
    assert action["applicantId"] == ext_id

    raw = config.NOTIFICATIONS_FILE.read_text(encoding="utf-8")
    assert "/grants/approve" not in raw and "t=ey" not in raw


def test_notification_action_normalization():
    import notifications
    grants = notifications._normalize_action({
        "type": "grants", "projectKey": "file:a.html",
        "applicantId": "u1", "token": "secret", "path": "/grants/approve?t=x"})
    assert grants == {"type": "grants", "projectKey": "file:a.html", "applicantId": "u1"}
    # applicantId 只对访问申请有意义，其他类型一律丢弃
    project = notifications._normalize_action({
        "type": "project", "projectKey": "file:a.html", "applicantId": "u1"})
    assert "applicantId" not in project


# ── 入口与待办数 ────────────────────────────────────────────────────────────
def test_inbox_entry_and_pending_count_by_role(world, cast):
    ext_id, ext_c = cast["ext"]
    # 没人申请之前：只有管理员有入口，负责人还没"收到过申请"
    assert me(cast["boss"][1])["canViewGrants"] is True
    assert me(cast["admin2"][1])["canViewGrants"] is True
    assert me(cast["owner"][1])["canViewGrants"] is False
    assert me(cast["stranger"][1])["canViewGrants"] is False

    world.request_access(ext_c, cast["p1"])

    owner = me(cast["owner"][1])
    assert owner["canViewGrants"] is True        # 收到过申请 → 有入口
    assert owner["pendingGrants"] == 1
    assert owner["isAdmin"] is False

    boss = me(cast["boss"][1])
    assert boss["pendingGrants"] == 1            # 运维：可处理全部待审批

    admin2 = me(cast["admin2"][1])
    assert admin2["canViewGrants"] is True
    assert admin2["pendingGrants"] == 0          # 管理员：不是审批人，没有自己的待办

    stranger = me(cast["stranger"][1])
    assert stranger["canViewGrants"] is False
    assert "pendingGrants" not in stranger

    assert me(ext_c)["canViewGrants"] is False   # 申请人自己没有审批入口


# ── 列表范围 ────────────────────────────────────────────────────────────────
def test_summary_scoping_by_role(world, cast):
    _ext_id, ext_c = cast["ext"]
    world.request_access(ext_c, cast["p1"])      # 负责人：owner
    world.request_access(ext_c, cast["p2"])      # 负责人：boss

    # 负责人只看到自己的项目
    code, rows = summary(cast["owner"][1])
    assert code == 200
    assert [r["projectKey"] for r in rows] == [cast["p1"]]
    assert rows[0]["pending"] == 1 and rows[0]["myPending"] == 1

    # 运维看到全部，且全部都能处理
    code, rows = summary(cast["boss"][1])
    assert code == 200 and len(rows) == 2
    assert all(r["pending"] == 1 and r["myPending"] == 1 for r in rows)

    # 管理员看到全部，但不是审批人，所以没有可处理的
    code, rows = summary(cast["admin2"][1])
    assert code == 200 and len(rows) == 2
    assert all(r["pending"] == 1 and r["myPending"] == 0 for r in rows)

    # 无关用户和申请人本人都进不来
    assert summary(cast["stranger"][1])[0] == 403
    assert summary(ext_c)[0] == 403


def test_project_detail_flags_by_role(world, cast):
    ext_id, ext_c = cast["ext"]
    world.request_access(ext_c, cast["p1"])
    url = f"/api/grants?project={quote(cast['p1'], safe=':')}"

    def row(client):
        r = client.get(url)
        assert r.status_code == 200, r.get_data(as_text=True)
        records = [x for x in r.get_json()["data"] if x["userId"] == ext_id]
        assert len(records) == 1
        return records[0]

    assert row(cast["owner"][1])["canDecide"] is True
    assert row(cast["boss"][1])["canDecide"] is True
    admin2_row = row(cast["admin2"][1])
    assert admin2_row["canDecide"] is False       # 能看，但不能处理
    assert admin2_row["canRevoke"] is True        # 撤销沿用原规则：任一管理员

    assert cast["stranger"][1].get(url).status_code == 403

    # 「按用户」视角仍然只属于管理员，负责人看不到
    by_user = f"/api/grants?user={ext_id}"
    assert cast["admin2"][1].get(by_user).status_code == 200
    assert cast["owner"][1].get(by_user).status_code == 403


# ── 站内处理链接 ────────────────────────────────────────────────────────────
def test_approval_link_requires_decide_permission(world, cast):
    ext_id, ext_c = cast["ext"]
    world.request_access(ext_c, cast["p1"])

    assert world.link(cast["stranger"][1], cast["p1"], ext_id).status_code == 403
    assert world.link(ext_c, cast["p1"], ext_id).status_code == 403
    # 管理员能看到这条申请，但不是审批人：拿不到处理链接
    r = world.link(cast["admin2"][1], cast["p1"], ext_id)
    assert r.status_code == 403
    assert "仅可查看" in r.get_json()["message"]
    # 未登录
    assert world.link(world.app.test_client(), cast["p1"], ext_id).status_code == 401
    # 参数不完整 / 记录不存在
    assert cast["owner"][1].post("/api/grants/approval-link", json={}).status_code == 400
    assert world.link(cast["owner"][1], cast["p1"], "u" + "0" * 31).status_code == 404


def test_owner_processes_via_in_app_link(world, cast):
    ext_id, ext_c = cast["ext"]
    owner_id, owner_c = cast["owner"]
    world.request_access(ext_c, cast["p1"])
    assert ext_c.get(f"/api/projects/{quote(cast['p1'], safe=':')}/access"
                     ).get_json()["hasAccess"] is False

    r = world.link(owner_c, cast["p1"], ext_id)
    assert r.status_code == 200, r.get_data(as_text=True)
    path = r.get_json()["path"]
    assert path.startswith("/grants/approve?t=")      # 相对路径，不依赖 ADMIN_ORIGIN

    anon = world.app.test_client()
    page = anon.get(path)                              # 与邮件一致：GET 只读确认页
    assert page.status_code == 200
    assert project_grants.get_grant(cast["p1"], ext_id)["status"] == "pending"

    token = parse_qs(urlsplit(path).query)["t"][0]
    done = anon.post("/grants/approve", data={
        "t": token, "confirm": "yes", "decision": "approve"})
    assert done.status_code == 200
    record = project_grants.get_grant(cast["p1"], ext_id)
    assert record["status"] == project_grants.STATUS_APPROVED
    assert record["decided_by"] == owner_id

    # 处理完成后：不能再换链接，待办清零，申请人拿到访问权
    assert world.link(owner_c, cast["p1"], ext_id).status_code == 409
    assert me(owner_c)["pendingGrants"] == 0
    _code, rows = summary(owner_c)
    assert rows[0]["pending"] == 0 and rows[0]["myPending"] == 0
    assert ext_c.get(f"/api/projects/{quote(cast['p1'], safe=':')}/access"
                     ).get_json()["hasAccess"] is True
    # 已处理的记录对所有人都只是「查看」
    detail = owner_c.get(f"/api/grants?project={quote(cast['p1'], safe=':')}"
                         ).get_json()["data"]
    assert detail[0]["canDecide"] is False


def test_operator_can_decide_any_pending_request(world, cast):
    """运维可以处理不属于自己的待审批申请，处理人记为运维本人。"""
    ext_id, ext_c = cast["ext"]
    boss_id, boss_c = cast["boss"]
    world.request_access(ext_c, cast["p1"])          # p1 的负责人是 owner，不是 boss

    r = world.link(boss_c, cast["p1"], ext_id)
    assert r.status_code == 200, r.get_data(as_text=True)
    token = parse_qs(urlsplit(r.get_json()["path"]).query)["t"][0]
    world.app.test_client().post("/grants/approve", data={
        "t": token, "confirm": "yes", "decision": "reject"})
    record = project_grants.get_grant(cast["p1"], ext_id)
    assert record["status"] == project_grants.STATUS_REJECTED
    assert record["decided_by"] == boss_id


def test_email_flow_still_works(world, cast):
    """审批邮件里的按钮保持不变：令牌直接可用，无需登录。"""
    ext_id, ext_c = cast["ext"]
    owner_id, _ = cast["owner"]
    world.request_access(ext_c, cast["p1"])

    token = world.email_token("owner@tojoy.com")
    anon = world.app.test_client()
    assert anon.get(f"/grants/approve?t={token}").status_code == 200
    anon.post("/grants/approve", data={
        "t": token, "confirm": "yes", "decision": "approve"})
    record = project_grants.get_grant(cast["p1"], ext_id)
    assert record["status"] == project_grants.STATUS_APPROVED
    assert record["decided_by"] == owner_id


# ── 审批人范围 ──────────────────────────────────────────────────────────────
def test_ownerless_project_falls_back_to_admins(world, cast):
    """无负责人的存量项目，申请发给全部管理员；他们各自都能处理。"""
    ext_id, ext_c = cast["ext"]
    with metadata._store.transaction() as meta:
        meta[cast["p1"]]["owner_id"] = ""
        meta[cast["p1"]]["owner_name"] = ""
    world.request_access(ext_c, cast["p1"])

    record = project_grants.get_grant(cast["p1"], ext_id)
    boss_id = cast["boss"][0]
    admin2_id = cast["admin2"][0]
    assert set(record["approver_ids"]) == {boss_id, admin2_id}

    assert me(cast["admin2"][1])["pendingGrants"] == 1
    assert world.link(cast["admin2"][1], cast["p1"], ext_id).status_code == 200
    assert world.link(cast["stranger"][1], cast["p1"], ext_id).status_code == 403


def test_demoted_admin_loses_decide_right(world, cast):
    """处理资格跟随当前角色：不再是管理员的人，不能凭旧的审批人快照继续处理。"""
    ext_id, ext_c = cast["ext"]
    boss_id, _ = cast["boss"]
    admin2_id, admin2_c = cast["admin2"]
    with metadata._store.transaction() as meta:
        meta[cast["p1"]]["owner_id"] = ""
    world.request_access(ext_c, cast["p1"])
    assert world.link(admin2_c, cast["p1"], ext_id).status_code == 200

    ok, _msg, _code = user_directory.remove_admin(admin2_id, operator_id=boss_id)
    assert ok
    assert world.link(admin2_c, cast["p1"], ext_id).status_code == 403
    # 但他曾被列为审批人，仍可查看这个项目的记录
    assert admin2_c.get(f"/api/grants?project={quote(cast['p1'], safe=':')}"
                        ).status_code == 200


def test_direct_grant_keeps_approver_snapshot(world, cast):
    """运维随后直接授权，不应让收到过申请的负责人丢掉这条记录。"""
    ext_id, ext_c = cast["ext"]
    owner_id, owner_c = cast["owner"]
    world.request_access(ext_c, cast["p1"])
    before = project_grants.get_grant(cast["p1"], ext_id)["approver_ids"]
    assert before == [owner_id]

    r = cast["boss"][1].post("/api/grants", json={
        "userId": ext_id, "projectKeys": [cast["p1"]]})
    assert r.get_json()["success"] is True
    record = project_grants.get_grant(cast["p1"], ext_id)
    assert record["status"] == project_grants.STATUS_APPROVED
    assert record["approver_ids"] == before
    assert me(owner_c)["canViewGrants"] is True


# ── 文案 ────────────────────────────────────────────────────────────────────
def test_super_admin_wording_is_ops(world, cast):
    """非运维访问运维专属接口时，提示里统一叫「运维」。"""
    for method, path in (("get", "/api/admins"),):
        r = getattr(cast["admin2"][1], method)(path)
        assert r.status_code == 403
        msg = r.get_json()["message"]
        assert "运维" in msg and "超级管理员" not in msg and "超管" not in msg, msg
    r = cast["admin2"][1].post("/api/admins", json={"userId": "u" + "1" * 31})
    assert r.status_code == 403
    assert "运维" in r.get_json()["message"]
