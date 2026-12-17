"""
授权审批端点（Blueprint，前缀 /grants）。

GET  /grants/approve   渲染确认页，**不产生任何状态变更**
POST /grants/approve   真正批准或拒绝

两段式的理由写在 templates/grant_approve.html 的注释里，简言之：企业邮箱安全
网关会自动预取邮件里的链接，GET 一旦有副作用就等于每封审批邮件发出即自动同意。
Property 12 对这条性质做了断言。

这两个端点**不要求登录**（需求 7.13）：审批人很可能在手机邮件客户端里打开，
那里没有会话 Cookie。令牌本身就是凭证 —— 它有签名、有 7 天有效期、jti 落库
保证一次性。因此本文件里的每一处校验都不能省。
"""
import logging
import sys
from pathlib import Path
from typing import Optional, Tuple

from flask import Blueprint, render_template, request

_server_dir = Path(__file__).parent.resolve()
if str(_server_dir) not in sys.path:
    sys.path.insert(0, str(_server_dir))

import accounts
import audit
import user_events
import mail_templates
import mailer
import metadata
import project_grants
import user_directory
from auth import session_store, signing

logger = logging.getLogger("webapps.grants")

bp = Blueprint("grants", __name__, url_prefix="/grants")


def _client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.headers.get("X-Real-IP", request.remote_addr or "")


def _audit(action: str, actor_name: str, target: str, detail: str = "",
           actor_id: str = "") -> None:
    try:
        audit.log("project", action, actor=actor_name or "-", ip=_client_ip(),
                  target=target, detail=detail,
                  actor_id=actor_id, actor_name=actor_name)
    except Exception:
        pass          # 审计失败不能影响审批


def _project_title(project_key: str) -> str:
    meta = metadata.get_file_meta(project_key) or {}
    if meta.get("title"):
        return meta["title"]
    return project_key[5:] if project_key.startswith("file:") else project_key


def _invalid_page():
    """
    令牌失效的统一响应。

    过期、签名不符、已消费、申请已被处理四种情况给同一个页面（需求 7.8）：
    区分开来会让「这个令牌存在过吗」变成可探测的信息，而令牌是可以被暴力尝试的。
    """
    return render_template("grant_approve.html", mode="invalid"), 400


def _resolve(token: str) -> Tuple[Optional[dict], Optional[dict]]:
    """
    校验令牌签名并取出登记记录（**不消费**）。

    返回 (payload, store_record)，任一为 None 表示不可用。
    """
    payload = signing.verify(token, "grant")
    if not payload:
        return None, None
    record = session_store.peek_grant_token(payload.get("jti", ""))
    if not record:
        return None, None
    # 签名已经覆盖了这些字段，这里再比一次防止「拿 A 项目的令牌去批 B 项目」
    if record.get("project_key") != payload.get("key"):
        return None, None
    if record.get("applicant_id") != payload.get("sub"):
        return None, None
    return payload, record


@bp.route("/approve", methods=["GET"])
def approve_page():
    """
    审批确认页。**只读** —— 不消费令牌、不改任何授权状态。

    邮箱网关的自动预取会打到这里，因此这个函数里出现任何写操作都是 bug。
    """
    token = request.args.get("t", "")
    payload, _record = _resolve(token)
    if not payload:
        return _invalid_page()

    project_key = payload.get("key", "")
    applicant_id = payload.get("sub", "")
    grant = project_grants.get_grant(project_key, applicant_id)
    if not grant or grant.get("status") != project_grants.STATUS_PENDING:
        # 申请已被处理（可能是另一位超管先批了，或在界面上直接授权了）
        return _invalid_page()

    profile = accounts.get_profile(applicant_id) or {}
    return render_template(
        "grant_approve.html",
        mode="confirm",
        token=token,
        project_title=_project_title(project_key),
        applicant_name=profile.get("name") or grant.get("email", "") or applicant_id,
        applicant_dept=profile.get("department", "") or "未填写",
        applicant_email=grant.get("email") or profile.get("email", ""),
        requested_at=grant.get("requested_at", ""),
    )


@bp.route("/approve", methods=["POST"])
def approve_submit():
    """
    真正的批准/拒绝。要求令牌 + confirm 字段 + 明确的 decision。

    `confirm` 是防自动化的第二道保险：网关预取只会 GET，但个别客户端会对表单
    做预提交，缺这个字段就不处理。
    """
    body = request.get_json(silent=True) if request.is_json else None
    source = body if isinstance(body, dict) else request.form
    token = str(source.get("t", "") or "")
    confirm = str(source.get("confirm", "") or "")
    decision = str(source.get("decision", "") or "")

    if confirm != "yes" or decision not in ("approve", "reject"):
        return _invalid_page()

    payload, _record = _resolve(token)
    if not payload:
        return _invalid_page()

    project_key = payload.get("key", "")
    applicant_id = payload.get("sub", "")
    approver_id = payload.get("apr", "")
    jti = payload.get("jti", "")

    # 一次性消费：先消费再改状态。反过来的话「改状态成功但消费失败」会留下一个
    # 还能再用一次的令牌。
    consumed = session_store.consume_grant_token(jti, project_key, applicant_id)
    if not consumed:
        return _invalid_page()

    approve = decision == "approve"
    ok, message, _status = project_grants.decide(
        project_key, applicant_id, approver_id, approve,
        channel=project_grants.CHANNEL_EMAIL)
    if not ok:
        # 令牌已经消费掉了，但状态没变（通常是被别人先处理了）。
        # 不回滚令牌：它本来就该一次性，重复打开应当看到「已失效」。
        return _invalid_page()

    title = _project_title(project_key)
    approver_name = user_directory.get_display_name(approver_id)
    applicant_profile = accounts.get_profile(applicant_id) or {}
    applicant_label = applicant_profile.get("name") or \
        applicant_profile.get("email") or applicant_id
    _audit("授权批准" if approve else "授权拒绝", approver_name, title,
           detail=f"申请人={applicant_label}；渠道=邮件", actor_id=approver_id)
    user_events.record(
        "grant_approved" if approve else "grant_rejected",
        applicant_id, actor_user_id=approver_id, project_key=project_key,
        context="email")

    _notify_applicant(applicant_id, title, approve, approver_name)

    return render_template(
        "grant_approve.html", mode="result",
        approved=approve,
        result_text=(f"已授予对「{title}」的访问权限" if approve
                     else f"已拒绝该申请（项目：{title}）"),
    )


def _notify_applicant(applicant_id: str, project_title: str, approved: bool,
                      approver_name: str) -> None:
    """
    给申请人发结果通知。发信失败不影响审批结果 —— 授权已经落库生效了，
    通知只是告知，为了一封信回滚一次已完成的审批是本末倒置。
    """
    email = user_directory.get_email(applicant_id)
    if not email:
        return
    try:
        content = mail_templates.decision_email(
            project_title, approved, approver_name or "项目负责人")
        mailer.send(email, content["subject"], content["text"], content["html"])
    except mailer.MailError as e:
        logger.warning("授权结果通知发送失败 环节=%s", e.stage)
