"""
新项目上传审核端点（Blueprint，前缀 /uploads）。

GET  /uploads/review    渲染确认页，**不产生任何状态变更**
POST /uploads/review    通过并发布，或拒绝
GET  /uploads/download  下载待审文件供审核人本地查看

两段式与「下载而非内联预览」这两个决定的理由写在
server/views/upload_review.html 的注释里。

这三个端点**不要求登录**：超管很可能在手机邮件客户端里打开链接，那里没有
会话 Cookie。令牌本身就是凭证 —— 有签名、有效期与待审记录一致、jti 落库
保证只能消费一次。正因为不受 before_request 的门控保护，本文件里每一处校验
都不能省。
"""
import logging
import sys
from pathlib import Path
from typing import Optional, Tuple

from flask import Blueprint, Response, render_template, request

_server_dir = Path(__file__).parent.resolve()
if str(_server_dir) not in sys.path:
    sys.path.insert(0, str(_server_dir))

import audit
import config
import mail_templates
import mailer
import pending_uploads
import user_events
import notifications
import user_directory
from auth import session_store, signing

logger = logging.getLogger("webapps.uploads")

bp = Blueprint("uploads", __name__, url_prefix="/uploads")

TOKEN_KIND = "upload"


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
        pass          # 审计失败不能影响审核


def _invalid():
    """
    令牌失效的统一响应。

    过期、签名不符、已消费、记录已被处理（含超时自动拒绝）几种情况给同一个
    页面：区分开来会让「这个待审记录存在过吗」变成可探测的信息。
    """
    return render_template("upload_review.html", mode="invalid"), 400


def _resolve(token: str) -> Tuple[Optional[dict], Optional[dict]]:
    """
    校验令牌并取出待审记录（**不消费令牌**）。

    返回 (payload, pending_record)，任一为 None 表示不可用。
    """
    payload = signing.verify(token, TOKEN_KIND)
    if not payload:
        return None, None
    stored = session_store.peek_grant_token(payload.get("jti", ""))
    if not stored or (stored.get("kind") or "grant") != TOKEN_KIND:
        return None, None
    pending_id = payload.get("pid", "")
    if stored.get("project_key") != pending_id:
        return None, None

    record = pending_uploads.get(pending_id)
    if not record or record.get("status") != pending_uploads.STATUS_PENDING:
        return None, None
    return payload, record


@bp.route("/review", methods=["GET"])
def review_page():
    """审核确认页。**只读** —— 不消费令牌、不改任何状态。"""
    token = request.args.get("t", "")
    payload, record = _resolve(token)
    if not payload:
        return _invalid()

    from urllib.parse import quote
    kind = record.get("kind", "")
    return render_template(
        "upload_review.html",
        mode="confirm",
        token=token,
        token_q=quote(token, safe=""),
        uploader_name=record.get("uploader_name", ""),
        uploader_dept=record.get("uploader_department", "") or "未填写",
        uploader_email=record.get("uploader_email", ""),
        title=record.get("title", ""),
        description=record.get("description", ""),
        original_name=record.get("original_name", ""),
        kind_label="ZIP 压缩包" if kind == pending_uploads.KIND_ZIP else "HTML 单文件",
        size_kb=max(1, int(record.get("size", 0) / 1024)),
        sha256=record.get("sha256", ""),
        created_at=record.get("created_at", ""),
        entries=record.get("entries", []),
        entry_count=record.get("entry_count", 0),
        invalid_zip=bool(record.get("invalid_zip")),
        ttl_days=pending_uploads.review_ttl_days(record),
    )


@bp.route("/download", methods=["GET"])
def download():
    """
    下载待审文件，供审核人在本地查看。

    **不消费令牌** —— 审核人可能要看几遍再决定。

    强制 `Content-Disposition: attachment` 与 `nosniff`：待审内容是未经审核的
    任意 HTML，绝不能在管理域内联渲染，否则它可以读到审核人的会话。浏览器
    拿到 attachment 就只会下载，不会执行。
    """
    token = request.args.get("t", "")
    payload, record = _resolve(token)
    if not payload:
        return _invalid()

    data = pending_uploads.payload_bytes(payload.get("pid", ""))
    if data is None:
        return _invalid()

    name = record.get("original_name") or (
        "payload.zip" if record.get("kind") == pending_uploads.KIND_ZIP
        else "payload.html")
    # 文件名里的引号与换行会破坏响应头，一律剔除
    safe_name = "".join(c for c in name if c.isprintable() and c not in '"\\\r\n')
    return Response(
        data,
        mimetype="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name or "payload"}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
            "Cache-Control": "no-store",
        },
    )


@bp.route("/review", methods=["POST"])
def review_submit():
    """
    通过并发布，或拒绝。要求令牌 + confirm 字段 + 明确的 decision。

    `confirm` 是防自动化的第二道保险：网关预取只会 GET，但个别客户端会对表单
    做预提交，缺这个字段就不处理。
    """
    body = request.get_json(silent=True) if request.is_json else None
    source = body if isinstance(body, dict) else request.form
    token = str(source.get("t", "") or "")
    confirm = str(source.get("confirm", "") or "")
    decision = str(source.get("decision", "") or "")
    reason = str(source.get("reason", "") or "")

    if confirm != "yes" or decision not in ("approve", "reject"):
        return _invalid()

    payload, record = _resolve(token)
    if not payload:
        return _invalid()

    pending_id = payload.get("pid", "")
    uploader_id = payload.get("sub", "")
    approver_id = payload.get("apr", "")

    # 一次性消费：先消费再改状态。反过来「状态改了但消费失败」会留下一张
    # 还能再用一次的令牌。
    consumed = session_store.consume_grant_token(
        payload.get("jti", ""), pending_id, uploader_id, kind=TOKEN_KIND)
    if not consumed:
        return _invalid()

    approver_name = user_directory.get_display_name(approver_id)
    title = record.get("title") or record.get("original_name", "")

    if decision == "approve":
        ok, message, _status, keys = pending_uploads.approve(
            pending_id, approver_id, channel=pending_uploads.CHANNEL_EMAIL)
        if not ok:
            # 令牌已消费但发布失败（记录已被别人处理、文件丢失等）。
            # 不回滚令牌：它本来就该一次性，重复打开应当看到「已失效」。
            _audit("上传审核失败", approver_name, title,
                   detail=f"发布未成功：{message}", actor_id=approver_id)
            return _invalid()
        _audit("上传审核通过", approver_name, title,
               detail=f"上传者={record.get('uploader_email', '')}；"
                      f"发布 {len(keys)} 个项目；渠道=邮件",
               actor_id=approver_id)
        user_events.record("upload_approved", uploader_id,
                           actor_user_id=approver_id, context="email")
        for key in keys:
            user_events.record("project_created", uploader_id,
                               actor_user_id=approver_id, project_key=key,
                               context="email")
        notifications.notify_project_created(uploader_id, keys)
        _notify_uploader(record, True, keys=keys)
        return render_template(
            "upload_review.html", mode="result", approved=True,
            result_text=f"已通过并发布「{title}」")

    ok, message, _status = pending_uploads.reject(
        pending_id, approver_id, reason=reason or "审核未通过",
        channel=pending_uploads.CHANNEL_EMAIL)
    if not ok:
        return _invalid()
    _audit("上传审核拒绝", approver_name, title,
           detail=f"上传者={record.get('uploader_email', '')}；渠道=邮件",
           actor_id=approver_id)
    user_events.record("upload_rejected", uploader_id,
                       actor_user_id=approver_id, context="email")
    _notify_uploader(record, False, reason=reason or "审核未通过")
    return render_template(
        "upload_review.html", mode="result", approved=False,
        result_text=f"已拒绝并删除「{title}」")


def _notify_uploader(record: dict, approved: bool, reason: str = "",
                     keys: Optional[list] = None) -> None:
    """
    通知上传者结果。发信失败不影响审核结论 —— 发布或删除已经落地了，
    为一封通知回滚一次已完成的审核是本末倒置。
    """
    email = record.get("uploader_email", "")
    if not email:
        return
    project_url = ""
    if approved and keys:
        first = keys[0]
        rel = first[5:] if first.startswith("file:") else first
        base = config.PREVIEW_ORIGIN or config.ADMIN_ORIGIN
        if base:
            project_url = f"{base}/files/{rel}"
    try:
        content = mail_templates.upload_result_email(
            record.get("title", ""), record.get("original_name", ""),
            approved, reason=reason, project_url=project_url)
        mailer.send(email, content["subject"], content["text"], content["html"])
    except mailer.MailError as e:
        logger.warning("上传审核结果通知发送失败 环节=%s", e.stage)
