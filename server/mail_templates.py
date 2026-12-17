"""
邮件正文模板：验证码、授权申请审批、授权结果通知。

三条格式纪律，都是为了不被企业邮箱的反垃圾规则判死：
- 主题固定，不带随机串（带随机串的主题在网关侧扣分很重）。
- 正文里链接数量尽可能少，且不用任何短链服务。
- 一律提供纯文本 + HTML 两个版本，只有 HTML 的信件同样扣分。

所有用户可控的字段（姓名、部门、邮箱、项目标题）在进 HTML 之前一律 escape。
这些值来自用户自填，直接拼进 HTML 就是一个存储型注入 —— 收信人是审批人，
也就是超级管理员，正是最不该被打的目标。
"""
from html import escape
from typing import Dict, List, Tuple

BRAND = "原型极速分享平台"

SUBJECT_CODE = f"{BRAND}登录验证码"
SUBJECT_APPROVAL = f"{BRAND}项目访问授权申请"
SUBJECT_APPROVED = f"{BRAND}项目访问授权已通过"
SUBJECT_REJECTED = f"{BRAND}项目访问授权未通过"

_HTML_SHELL = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"></head>
<body style="margin:0;padding:24px;background:#f5f5f5;
             font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;">
  <div style="max-width:520px;margin:0 auto;background:#fff;border-radius:8px;
              padding:28px 32px;color:#1f1f1f;line-height:1.7;font-size:14px;">
    <div style="font-size:16px;font-weight:600;margin-bottom:18px;">{brand}</div>
    {body}
    <div style="margin-top:28px;padding-top:16px;border-top:1px solid #eee;
                color:#8c8c8c;font-size:12px;">
      本邮件由系统自动发送，请勿直接回复。
    </div>
  </div>
</body></html>"""


def _shell(body_html: str) -> str:
    return _HTML_SHELL.format(brand=escape(BRAND), body=body_html)


def _rows(pairs: List[Tuple[str, str]]) -> str:
    """把「字段名 / 值」渲染成一张两列表格，值已 escape。"""
    cells = "".join(
        f'<tr><td style="padding:4px 16px 4px 0;color:#8c8c8c;'
        f'white-space:nowrap;vertical-align:top;">{escape(label)}</td>'
        f'<td style="padding:4px 0;word-break:break-all;">{escape(value)}</td></tr>'
        for label, value in pairs
    )
    return f'<table style="border-collapse:collapse;margin:16px 0;">{cells}</table>'


def code_email(code: str, ttl_minutes: int) -> Dict[str, str]:
    """登录验证码。"""
    text = (
        f"你正在登录{BRAND}。\n\n"
        f"验证码：{code}\n\n"
        f"验证码 {ttl_minutes} 分钟内有效，仅可使用一次。\n"
        f"如果这不是你本人的操作，忽略本邮件即可，你的账号不会有任何变化。\n"
    )
    html = _shell(
        f"<p>你正在登录{escape(BRAND)}，请在登录页输入以下验证码：</p>"
        f'<div style="margin:20px 0;padding:16px;background:#f5f5f5;border-radius:6px;'
        f'text-align:center;font-size:28px;font-weight:600;letter-spacing:8px;'
        f'font-family:Menlo,Consolas,monospace;">{escape(code)}</div>'
        f"<p>验证码 {ttl_minutes} 分钟内有效，仅可使用一次。</p>"
        f'<p style="color:#8c8c8c;">如果这不是你本人的操作，忽略本邮件即可，'
        f"你的账号不会有任何变化。</p>"
    )
    return {"subject": SUBJECT_CODE, "text": text, "html": html}


def approval_email(applicant_name: str, applicant_dept: str, applicant_email: str,
                   project_title: str, requested_at: str,
                   confirm_url: str) -> Dict[str, str]:
    """
    发给审批人的授权申请。

    邮件里只放一个链接，指向确认页。确认页是只读的 —— 打开它不会批准任何东西，
    真正的批准动作要在页面上再点一次。这一层是刻意的：企业邮箱安全网关会自动
    预取邮件里的链接做恶意判定，如果链接本身就能批准，等于每封申请一发出就
    自动同意了。文案里也把这一点讲清楚，免得审批人以为点开就完事了。
    """
    pairs = [
        ("申请人", applicant_name),
        ("部门", applicant_dept),
        ("邮箱", applicant_email),
        ("申请项目", project_title),
        ("申请时间", requested_at),
    ]
    text = (
        f"有一条项目访问授权申请等待你处理。\n\n"
        + "".join(f"{label}：{value}\n" for label, value in pairs)
        + f"\n请打开下面的链接，在页面上选择「同意」或「拒绝」：\n{confirm_url}\n\n"
        f"打开链接本身不会做出任何决定，需要你在页面上再点一次确认。\n"
        f"该链接 7 天内有效，且只能使用一次。\n"
    )
    html = _shell(
        "<p>有一条项目访问授权申请等待你处理。</p>"
        + _rows(pairs)
        + f'<p style="margin:24px 0;"><a href="{escape(confirm_url, quote=True)}" '
        f'style="display:inline-block;padding:10px 24px;background:#1677ff;color:#fff;'
        f'text-decoration:none;border-radius:6px;font-weight:500;">前往处理</a></p>'
        f'<p style="color:#8c8c8c;">打开链接本身不会做出任何决定，'
        f"需要你在页面上选择「同意」或「拒绝」。该链接 7 天内有效，且只能使用一次。</p>"
    )
    return {"subject": SUBJECT_APPROVAL, "text": text, "html": html}


SUBJECT_UPLOAD_REVIEW = f"{BRAND}新项目上传待审核"
SUBJECT_UPLOAD_APPROVED = f"{BRAND}新项目已通过审核"
SUBJECT_UPLOAD_REJECTED = f"{BRAND}新项目未通过审核"


def upload_review_email(uploader_name: str, uploader_dept: str,
                        uploader_email: str, original_name: str,
                        title: str, size_kb: int, kind: str,
                        entry_count: int, created_at: str,
                        confirm_url: str, ttl_days: int) -> Dict[str, str]:
    """
    发给超管的新项目上传审核请求。

    与授权审批邮件同样是两段式：这里的链接只打开确认页，真正的发布/拒绝要在
    页面上再点一次。理由相同 —— 邮箱安全网关会自动预取链接，GET 有副作用就
    等于每封审核邮件一发出就自动通过了。
    """
    kind_label = "ZIP 压缩包" if kind == "zip" else "HTML 单文件"
    pairs = [
        ("上传者", uploader_name),
        ("部门", uploader_dept),
        ("邮箱", uploader_email),
        ("项目标题", title or "（未能从内容中解析）"),
        ("文件", f"{original_name}（{kind_label}，{size_kb} KB"
                 + (f"，含 {entry_count} 个文件）" if kind == "zip" else "）")),
        ("上传时间", created_at),
    ]
    text = (
        f"有一个来自外部邮箱账号的新项目上传等待审核。\n\n"
        + "".join(f"{label}：{value}\n" for label, value in pairs)
        + f"\n该内容目前存放在隔离区，尚未发布：项目列表里看不到它，也没有\n"
        f"任何可访问的链接。通过审核后才会正式发布。\n\n"
        f"请打开下面的链接，在页面上选择「通过并发布」或「拒绝」：\n{confirm_url}\n\n"
        f"打开链接本身不会做出任何决定，需要你在页面上再点一次确认。\n"
        f"该链接 {ttl_days} 天内有效，且只能使用一次。\n"
        f"若 {ttl_days} 天内无人处理，系统会自动拒绝并删除该上传。\n"
    )
    html = _shell(
        "<p>有一个来自<strong>外部邮箱账号</strong>的新项目上传等待审核。</p>"
        + _rows(pairs)
        + "<p style=\"color:#8c8c8c;\">该内容目前存放在隔离区，尚未发布：项目列表里"
          "看不到它，也没有任何可访问的链接。</p>"
        + f'<p style="margin:24px 0;"><a href="{escape(confirm_url, quote=True)}" '
        f'style="display:inline-block;padding:10px 24px;background:#1677ff;color:#fff;'
        f'text-decoration:none;border-radius:6px;font-weight:500;">前往审核</a></p>'
        + f'<p style="color:#8c8c8c;">打开链接本身不会做出任何决定。该链接 '
        f"{ttl_days} 天内有效且只能使用一次；若无人处理，系统会自动拒绝并删除该上传。</p>"
    )
    return {"subject": SUBJECT_UPLOAD_REVIEW, "text": text, "html": html}


def upload_result_email(title: str, original_name: str, approved: bool,
                        reason: str = "", project_url: str = "") -> Dict[str, str]:
    """发给上传者的审核结果通知。"""
    label = title or original_name
    if approved:
        text = f"你上传的项目「{label}」已通过审核并发布。\n"
        if project_url:
            text += f"\n访问地址：{project_url}\n"
        body = f"<p>你上传的项目「{escape(label)}」已通过审核并发布。</p>"
        if project_url:
            body += (
                f'<p style="margin:24px 0;"><a href="{escape(project_url, quote=True)}" '
                f'style="display:inline-block;padding:10px 24px;background:#1677ff;'
                f'color:#fff;text-decoration:none;border-radius:6px;font-weight:500;">'
                f"打开项目</a></p>"
            )
        subject = SUBJECT_UPLOAD_APPROVED
    else:
        text = f"你上传的项目「{label}」未通过审核，文件已删除。\n"
        if reason:
            text += f"\n原因：{reason}\n"
        text += "\n如需重新提交，请修改后再次上传。\n"
        body = (f"<p>你上传的项目「{escape(label)}」未通过审核，文件已删除。</p>")
        if reason:
            body += f'<p style="color:#8c8c8c;">原因：{escape(reason)}</p>'
        body += '<p style="color:#8c8c8c;">如需重新提交，请修改后再次上传。</p>'
        subject = SUBJECT_UPLOAD_REJECTED
    return {"subject": subject, "text": text, "html": _shell(body)}


def decision_email(project_title: str, approved: bool,
                   approver_name: str, project_url: str = "") -> Dict[str, str]:
    """发给申请人的审批结果通知。"""
    if approved:
        text = (
            f"你申请访问的项目「{project_title}」已获得 {approver_name} 的授权。\n"
        )
        if project_url:
            text += f"\n访问地址：{project_url}\n"
        body = (
            f"<p>你申请访问的项目「{escape(project_title)}」已获得 "
            f"{escape(approver_name)} 的授权。</p>"
        )
        if project_url:
            body += (
                f'<p style="margin:24px 0;"><a href="{escape(project_url, quote=True)}" '
                f'style="display:inline-block;padding:10px 24px;background:#1677ff;'
                f'color:#fff;text-decoration:none;border-radius:6px;font-weight:500;">'
                f"打开项目</a></p>"
            )
        subject = SUBJECT_APPROVED
    else:
        text = (
            f"你申请访问的项目「{project_title}」未获得授权。\n"
            f"如仍需访问，请与 {approver_name} 沟通后重新申请。\n"
        )
        body = (
            f"<p>你申请访问的项目「{escape(project_title)}」未获得授权。</p>"
            f'<p style="color:#8c8c8c;">如仍需访问，请与 {escape(approver_name)} '
            f"沟通后重新申请。</p>"
        )
        subject = SUBJECT_REJECTED
    return {"subject": subject, "text": text, "html": _shell(body)}


SUBJECT_REACTIVATION = f"{BRAND}外部账号已过期后重新登录"


def reactivation_email(name: str, email: str, department: str,
                       last_active_day: str,
                       expires_at_label: str) -> Dict[str, str]:
    """
    发给超管的知情通知：一个已过期的外部账号自己重新验证邮箱回来了。

    这封信是「到期可自助恢复」这个设计的补偿控制，不是审批 —— 所以**没有任何
    链接和按钮**。恢复已经发生了，让超管去点一下「确认」只会带来一段账号能用
    但等待批准的悬空状态，而真正需要拦人时该用的动作是「停用」，那在界面上。

    只对外部账号发。内部员工休假回来触发恢复是正常的事，为它发信会淹没真正
    需要注意的那几封，而且 SMTP 日配额与登录验证码共享。
    """
    pairs = [
        ("账号", name),
        ("邮箱", email),
        ("部门", department),
        ("上次活跃", last_active_day),
        ("新的到期日", expires_at_label),
    ]
    text = (
        f"一个已过期的外部账号刚刚通过邮箱验证码重新登录，有效期已自动续满。\n\n"
        + "".join(f"{label}：{value}\n" for label, value in pairs)
        + f"\n这是正常流程：账号到期只是登录状态失效，本人重新验证一次邮箱即可恢复。\n"
        f"如果这个人已经不该再有访问权限（例如已离场），请在「账号管理」里对他\n"
        f"执行「停用」—— 停用之后他连验证码都收不到，无法再自助恢复。\n"
    )
    html = _shell(
        "<p>一个已过期的<strong>外部账号</strong>刚刚通过邮箱验证码重新登录，"
        "有效期已自动续满。</p>"
        + _rows(pairs)
        + '<p style="color:#8c8c8c;">这是正常流程：账号到期只是登录状态失效，'
          "本人重新验证一次邮箱即可恢复。</p>"
        + '<p style="color:#8c8c8c;">如果这个人已经不该再有访问权限（例如已离场），'
          "请在「账号管理」里对他执行<strong>停用</strong> —— 停用之后他连验证码"
          "都收不到，无法再自助恢复。</p>"
    )
    return {"subject": SUBJECT_REACTIVATION, "text": text, "html": html}
