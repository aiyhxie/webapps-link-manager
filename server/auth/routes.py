"""
认证路由（Blueprint）。

/auth/login          登录页；已登录则按回跳规则 302
/auth/email/code     发送验证码（POST）
/auth/email/verify   校验验证码并签发会话（POST）
/auth/profile        提交姓名与部门，把半登录态提升为正常（POST）
/auth/logout         删除当前域会话并使 Cookie 立即失效
/auth/verify         gateway 形态的 auth_request 校验端点
/auth/handoff        管理域签发一次性跳转凭证，302 到预览域
/auth/preview-entry  预览域消费跳转凭证，签发预览域独立会话
/auth/health         健康检查，排除在认证要求之外

这些路径全部不要求已认证（否则登录本身无法进行），由 app.py 的
before_request 白名单放行。**正因为它们不受那道门控保护，每个写接口都必须
自己完成全部校验** —— 这是本文件里所有 if 的存在理由。
"""
import json
import logging
import sys
import urllib.parse
from pathlib import Path
from typing import Optional, Tuple

from flask import (
    Blueprint,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
)

_server_dir = Path(__file__).parent.parent.resolve()
if str(_server_dir) not in sys.path:
    sys.path.insert(0, str(_server_dir))

import accounts
import audit
import config
import user_events
import user_directory
from auth import email_code, identity, session_store, signing

logger = logging.getLogger("webapps.auth.routes")

bp = Blueprint("auth", __name__, url_prefix="/auth")


# ── 工具 ─────────────────────────────────────────────────────────────────────

def _safe_return_to(raw: str) -> str:
    """
    回跳目标白名单（需求 1.14）。

    只接受以单个 / 开头的站内相对路径，或主机名等于管理域/预览域的绝对地址。
    `//evil.com` 这种「协议相对 URL」会被浏览器当成跨站跳转，必须挡掉，
    所以判断的是「以 / 开头且第二个字符不是 /」。

    反斜杠一并拒掉：WHATWG URL 规范把反斜杠与正斜杠同等对待，于是
    ``/\\evil.com/x`` 在浏览器里等价于 ``//evil.com/x`` —— 只挡 ``//`` 会被这种
    写法绕过。前端拿到这个值后是交给 window.location.replace() 执行的，
    绕过即为开放重定向，公网上可直接用于钓鱼。
    """
    if not raw:
        return "/"
    if "\\" in raw:
        return "/"
    if raw.startswith("/") and not raw.startswith("//"):
        return raw
    parsed = urllib.parse.urlsplit(raw)
    allowed_hosts = {
        identity._host_of(config.ADMIN_ORIGIN),
        identity._host_of(config.PREVIEW_ORIGIN),
    } - {""}
    if parsed.netloc.lower() in allowed_hosts:
        return raw
    return "/"


def _set_session_cookie(response, session_id: str, domain: str):
    response.set_cookie(
        identity.cookie_name_for(domain),
        session_id,
        httponly=True,
        secure=config.IS_PRODUCTION,   # 开发期是 http，加 Secure 会写不进去
        samesite="Lax",
        path="/",
        domain=identity.cookie_domain_for_request(),
        max_age=config.SESSION_ABSOLUTE_MAX,
    )
    return response


def _clear_session_cookie(response, domain: str):
    response.set_cookie(
        identity.cookie_name_for(domain), "",
        expires=0, httponly=True, secure=config.IS_PRODUCTION,
        samesite="Lax", path="/", domain=identity.cookie_domain_for_request(),
    )
    return response


def _client_ip() -> str:
    """
    来源 IP。委托给 identity.client_ip()，只在对端可信时才采信转发头。

    这个值是**发码限流的键**，所以它可不可伪造直接决定限流有没有意义：
    原来无条件读 X-Forwarded-For 的第一段，换个头就是一个新「IP」，
    一个人即可打满全站当日发信配额，导致所有人都收不到验证码、登不进来。
    """
    return identity.client_ip()


def _audit_auth(category: str, action: str, actor: str, detail: str = "", target: str = "",
                actor_id: str = "") -> None:
    """写一条认证或注册相关审计。绝不带验证码、令牌、会话标识、SMTP 凭据。"""
    try:
        audit.log(category, action, actor=actor or "-", ip=_client_ip(),
                  target=target, detail=detail,
                  actor_id=actor_id or "", actor_name=actor or "")
    except Exception:
        pass          # 审计失败不能影响认证流程


def _notify_reactivation(profile: dict, email: str, account_kind: str) -> None:
    """
    外部账号从过期状态自助恢复时通知全部可用管理员。

    这是「到期可自助恢复」这个放松的补偿控制。外部账号的到期原本兼任了「外包
    离场后自动失效」的角色，允许自助恢复之后，那条保障就只剩「他的邮箱还能不能
    收信」，而离场人员的邮箱不在我们掌控内。所以这件事必须是可见的：管理员收到
    信之后可以判断这个人是否还该有访问权，需要拦就点「停用」——那一档不可自助
    绕过。

    **只通知外部账号**。内部员工请个长假回来触发恢复是完全正常的事，为它发信
    只会淹没真正需要注意的那几封，而且 SMTP 的日配额是和登录验证码共享的。

    整段吞异常、放在登录成功之后：通知发不出去绝不能让人登不进来。审计已经
    如实记录，就算这封信丢了也追得回来。
    """
    if account_kind != email_code.KIND_EXTERNAL:
        return
    try:
        # 在函数内 import：mailer 会拉起 SMTP 配置，而本模块被 app.py 在
        # 启动早期导入，顶层引入会让「配置有误」的失败点从校验函数漂到导入期。
        import mail_templates
        import mailer

        recipients = []
        for entry in user_directory.list_admins():
            uid = entry.get("userId", "")
            admin_profile = accounts.get_profile(uid)
            usable, _reason = accounts.is_usable(admin_profile)
            if usable and (admin_profile or {}).get("email"):
                recipients.append(admin_profile["email"])
        if not recipients:
            return

        content = mail_templates.reactivation_email(
            name=profile.get("name") or email,
            email=email,
            department=profile.get("department") or "未填写",
            last_active_day=profile.get("previousActiveDay") or "未知",
            expires_at_label=_expiry_label(profile.get("account_expires_at", 0)),
        )
        for to in recipients:
            try:
                mailer.send(to, content["subject"], content["text"],
                            content["html"])
            except mailer.MailError as e:
                logger.warning("过期恢复通知发送失败 环节=%s", e.stage)
    except Exception:
        logger.warning("过期恢复通知处理失败，登录不受影响", exc_info=True)


def _expiry_label(expires_at) -> str:
    """把到期时间戳渲染成日期字符串，供邮件正文展示。"""
    if not isinstance(expires_at, int) or expires_at <= 0:
        return "不限"
    import datetime as _dt
    return _dt.date.fromtimestamp(expires_at).isoformat()


def _json_body() -> dict:
    """
    宽松地取 JSON 请求体。

    `silent=True` 是为了让「Content-Type 写错」这类客户端小问题落到后面的字段
    校验上（返回「请输入邮箱」），而不是直接 400 一个 Flask 默认的 HTML 错误页
    —— 后者对着 fetch 调用方毫无信息量。
    """
    return request.get_json(silent=True) or {}


# ── 登录页 ───────────────────────────────────────────────────────────────────

@bp.route("/login", methods=["GET"])
def login():
    """
    渲染登录页。已有有效会话时直接按回跳规则 302（需求 1.15）。

    半登录态（资料未完善）会被导向资料完善页而不是首页：否则用户会进到主界面
    然后每个请求都吃 403，看起来像系统坏了。
    """
    domain = identity.current_domain()
    return_to = _safe_return_to(request.args.get("return_to", ""))

    actor, _sid = identity.resolve_session_actor(domain)
    if actor:
        if not actor.is_active:
            return _render_profile_page(actor, return_to)
        return redirect(return_to, code=302)

    return render_template("login.html", mode="login",
                           return_to_json=json.dumps(return_to), email="")


def _render_profile_page(actor, return_to: str):
    return render_template("login.html", mode="profile",
                           return_to_json=json.dumps(return_to),
                           email=actor.email or "")


@bp.route("/profile", methods=["GET"])
def profile_page():
    """资料完善页。未登录则回登录页。"""
    domain = identity.current_domain()
    return_to = _safe_return_to(request.args.get("return_to", ""))
    actor, _sid = identity.resolve_session_actor(domain)
    if not actor:
        return redirect(identity.login_url(return_to), code=302)
    if actor.is_active:
        return redirect(return_to, code=302)
    return _render_profile_page(actor, return_to)


# ── 邮箱验证码 ───────────────────────────────────────────────────────────────

@bp.route("/email/code", methods=["POST"])
def send_email_code():
    """
    发送登录验证码。

    门控用 `accounts.can_login_email`：**只拦停用，不拦到期**。到期是正常的
    闲置结果，本人重新验证一次邮箱就该能回来；换成 `is_usable` 那套判定会把
    过期账号挡在这一步，自助恢复无从发生，每次正常闲置都变成一张工单。
    停用仍然连码都不发。

    全部限流与配额判定在 email_code 里，本函数只负责把结果翻译成 HTTP。
    """
    body = _json_body()
    email = str(body.get("email", ""))

    result = email_code.request_code(
        email, _client_ip(), account_check=accounts.can_login_email
    )
    payload = {
        "success": result.sent,
        "message": result.message,
        "cooldown": result.cooldown,
    }
    return jsonify(payload), result.status


@bp.route("/email/verify", methods=["POST"])
def verify_email_code():
    """
    校验验证码并签发会话。

    成功路径的顺序是刻意的：**先建档续期，再签发会话**。反过来的话会话里带的
    `account_expires_at` 会是上一轮的旧值（甚至没有），于是「会话不得比账号
    活得更久」这条不变式在首次登录时就不成立。

    首个超管 bootstrap 也放在这里：名单为空且邮箱在白名单内才授予。名单非空
    就完全跳过，所以这个配置留着不会变成长期的提权后门（需求 5.12）。
    """
    body = _json_body()
    email = str(body.get("email", ""))
    code = str(body.get("code", ""))
    return_to = _safe_return_to(str(body.get("returnTo", "")))

    result = email_code.verify_code(
        email, code, _client_ip(), account_check=accounts.can_login_email
    )
    if not result.ok:
        payload = {"success": False, "message": result.message}
        if result.retry_after:
            payload["retryAfter"] = result.retry_after
        return jsonify(payload), result.status

    profile = accounts.ensure_on_login(result.email, _client_ip())
    user_id = result.user_id

    if user_directory.admin_count() == 0 and \
            result.email in config.BOOTSTRAP_SUPER_ADMIN_EMAILS:
        if user_directory.bootstrap_super_admin(email=result.email,
                                                user_id=user_id):
            _audit_auth("management", "初始化运维账号", result.email, target=user_id,
                        actor_id=user_id,
                        detail="首次登录且在 bootstrap 白名单内")

    needs_profile = accounts.needs_profile(profile)
    stage = (session_store.STAGE_PROFILE_PENDING if needs_profile
             else session_store.STAGE_ACTIVE)

    domain = identity.current_domain()
    session_id = session_store.create_session(
        user_id,
        profile.get("name") or result.email,
        domain,
        email=result.email,
        account_kind=result.account_kind,
        stage=stage,
        account_expires_at=profile.get("account_expires_at", 0),
    )
    if profile.get("reactivated"):
        _audit_auth("login", "过期账号自助恢复", profile.get("name") or result.email,
                    target=user_id, actor_id=user_id,
                    detail=f"类型={result.account_kind}；"
                           f"上次活跃={profile.get('previousActiveDay') or '未知'}")
        _notify_reactivation(profile, result.email, result.account_kind)

    _audit_auth("login", "登录", profile.get("name") or result.email, target=user_id,
                actor_id=user_id, detail="邮箱验证码登录")
    user_events.record("login", user_id, context="email")

    # 首次登录要先完善资料：把回跳目标一并带过去，否则后登录模式下访客点了某个
    # 项目、注册完却落在首页。资料页读取时会再过一遍 _safe_return_to。
    profile_url = "/auth/profile"
    if return_to and return_to != "/":
        profile_url += "?return_to=" + urllib.parse.quote(return_to, safe="")
    response = make_response(jsonify({
        "success": True,
        "message": "登录成功",
        "needProfile": needs_profile,
        "redirectTo": profile_url if needs_profile else return_to,
    }))
    return _set_session_cookie(response, session_id, domain)


@bp.route("/profile", methods=["POST"])
def submit_profile():
    """
    提交姓名与部门。`profile_pending` 与 `active` 会话都可调用（改自己的资料）。

    成功后把会话阶段提升为 active，不重新登录（需求 3.5）。阶段本身在
    `identity._actor_from_session()` 里是按档案实时判定的，这里的提升只是让
    会话记录跟上，避免下次读到一个已经不准的快照。
    """
    domain = identity.current_domain()
    actor, session_id = identity.resolve_session_actor(domain)
    if not actor:
        return jsonify({"success": False, "message": "未登录或会话已过期，请重新登录",
                        "needLogin": True}), 401

    body = _json_body()
    was_incomplete = accounts.needs_profile(accounts.get_profile(actor.user_id))
    ok, message, status = accounts.set_profile(
        actor.user_id, str(body.get("name", "")), str(body.get("department", ""))
    )
    if not ok:
        return jsonify({"success": False, "message": message}), status

    if session_id:
        session_store.promote_session_stage(session_id)
    if was_incomplete:
        _audit_auth("register", "注册", str(body.get("name", "")).strip(),
                    target=actor.user_id, actor_id=actor.user_id,
                    detail=f"部门={str(body.get('department', '')).strip()}")
    else:
        _audit_auth("management", "修改资料", str(body.get("name", "")).strip(),
                    target=actor.user_id, actor_id=actor.user_id,
                    detail=f"部门={str(body.get('department', '')).strip()}")
    user_events.record("profile_completed" if was_incomplete else "profile_updated",
                       actor.user_id)

    return jsonify({
        "success": True,
        "message": "已保存",
        "redirectTo": _safe_return_to(str(body.get("returnTo", ""))),
    })


@bp.route("/logout", methods=["POST", "GET"])
def logout():
    """
    登出：只删当前域的会话，另一域不受影响；记录不存在时结果一致（幂等）。
    """
    domain = identity.current_domain()
    session_id = request.cookies.get(identity.cookie_name_for(domain), "")
    actor, _ = identity.resolve_session_actor(domain)
    session_store.delete_session(session_id)
    if actor:
        _audit_auth("login", "退出登录", actor.display, target=actor.user_id,
                    actor_id=actor.user_id)

    if identity.wants_html():
        response = make_response(redirect("/auth/login", code=302))
    else:
        response = make_response(jsonify({"success": True, "message": "已退出登录"}))
    return _clear_session_cookie(response, domain)


# ── gateway 形态：校验端点与跨域跳转 ─────────────────────────────────────────

@bp.route("/verify", methods=["GET"])
def verify():
    """
    Nginx auth_request 的校验端点。

    200 时把身份放在响应头里，由网关取出后作为请求头注入给业务应用；
    401 时网关按 Accept 决定是 302 到登录页还是直接回 401。
    """
    domain = identity.current_domain()
    actor, _sid = identity.resolve_session_actor(domain)
    if not actor:
        return "", 401
    response = make_response("", 200)
    response.headers[identity.HEADER_USER_ID] = actor.user_id
    response.headers[identity.HEADER_USER_NAME] = identity.encode_user_name(actor.display)
    return response


@bp.route("/handoff", methods=["GET"])
def handoff():
    """
    管理域签发一次性跳转凭证，把用户送到预览域并在那里建立独立会话。

    管理域没有有效会话时先回登录页，登录完成后会回到这里。
    """
    to = request.args.get("to", "/")
    actor, _sid = identity.resolve_session_actor(session_store.DOMAIN_ADMIN)
    if not actor:
        return redirect(
            identity.login_url(f"/auth/handoff?to={urllib.parse.quote(to, safe='')}"),
            code=302)
    jti = session_store.register_handoff(actor.user_id)
    credential = signing.issue_handoff_credential(actor.user_id, jti)
    preview = config.PREVIEW_ORIGIN or ""
    target = (f"{preview}/auth/preview-entry"
              f"?c={urllib.parse.quote(credential, safe='')}"
              f"&to={urllib.parse.quote(to, safe='')}")
    return redirect(target, code=302)


@bp.route("/preview-entry", methods=["GET"])
def preview_entry():
    """预览域消费跳转凭证：校验签名、未过期、未使用，随后签发预览域会话。"""
    credential = request.args.get("c", "")
    to = _safe_return_to(request.args.get("to", "/"))

    payload = signing.verify(credential, "handoff")
    if not payload:
        return redirect(f"{config.ADMIN_ORIGIN}/auth/login", code=302)
    user_id = payload.get("sub", "")
    jti = payload.get("jti", "")
    if not session_store.consume_handoff(jti, user_id):
        return redirect(f"{config.ADMIN_ORIGIN}/auth/login", code=302)

    profile = accounts.get_profile(user_id) or {}
    usable, _reason = accounts.is_usable(profile)
    if not usable:
        # 凭证有效但账号已停用/已过期：不签发预览域会话
        return redirect(f"{config.ADMIN_ORIGIN}/auth/login", code=302)

    session_id = session_store.create_session(
        user_id,
        user_directory.get_display_name(user_id),
        session_store.DOMAIN_PREVIEW,
        email=profile.get("email", ""),
        account_kind=profile.get("account_kind", ""),
        account_expires_at=profile.get("account_expires_at", 0),
    )
    response = make_response(redirect(to, code=302))
    return _set_session_cookie(response, session_id, session_store.DOMAIN_PREVIEW)


@bp.route("/health", methods=["GET"])
def health():
    """健康检查。刻意不暴露版本、路径、配置等内部信息。"""
    return jsonify({"status": "ok"})
