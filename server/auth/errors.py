"""
统一错误页。

三条约束：
- 不回显任何上游原始响应内容（SMTP 服务器返回、异常堆栈），只给分类说明
- 不暴露应急管理员通道的路径
- 不出现 SMTP 凭据、验证码、审批令牌、会话标识
"""
import html
from typing import Optional, Tuple

_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" type="image/png" sizes="132x128" href="/assets/favicon.png">
<link rel="icon" type="image/svg+xml" href="/assets/favicon.svg">
<title>{title}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         display: flex; align-items: center; justify-content: center;
         min-height: 100vh; margin: 0; background: #f1f3f4; color: #202124; }}
  .card {{ background: #fff; padding: 36px 40px; border-radius: 12px; max-width: 460px;
          width: 90%; box-shadow: 0 1px 3px rgba(0,0,0,.12); }}
  h1 {{ font-size: 18px; margin: 0 0 12px; }}
  p {{ font-size: 14px; line-height: 1.7; color: #5f6368; margin: 0 0 20px; }}
  .code {{ font-family: ui-monospace, Menlo, monospace; font-size: 12px; color: #9aa0a6; }}
  a.btn {{ display: inline-block; background: #4285f4; color: #fff; text-decoration: none;
          padding: 10px 20px; border-radius: 6px; font-size: 14px; }}
  a.btn:hover {{ background: #3367d6; }}
  @media (prefers-color-scheme: dark) {{
    body {{ background: #202124; color: #e8eaed; }}
    .card {{ background: #292a2d; box-shadow: none; }}
    p {{ color: #9aa0a6; }}
  }}
</style>
</head>
<body>
  <div class="card">
    <h1>{title}</h1>
    <p>{detail}</p>
    {action}
    {code}
  </div>
</body>
</html>
"""


def error_page(title: str, detail: str, action_label: str = "",
               action_href: str = "", code: str = "",
               status: int = 400) -> Tuple[str, int, dict]:
    """
    渲染一个错误页。

    code 只放飞书的业务错误码这类**非敏感**标识，用于对着日志排查；
    绝不放响应体原文。
    """
    action_html = ""
    if action_label and action_href:
        action_html = (f'<a class="btn" href="{html.escape(action_href, quote=True)}">'
                       f'{html.escape(action_label)}</a>')
    code_html = f'<p class="code">错误标识：{html.escape(str(code))}</p>' if code else ""
    body = _PAGE.format(
        title=html.escape(title),
        detail=html.escape(detail),
        action=action_html,
        code=code_html,
    )
    return body, status, {"Content-Type": "text/html; charset=utf-8"}


def login_required_page(login_url: str = "/auth/login") -> Tuple[str, int, dict]:
    return error_page(
        "需要登录", "请使用邮箱验证码登录后继续访问。",
        "去登录", login_url, status=401,
    )


def auth_failed_page(reason: str, code: Optional[object] = None,
                     retry_url: str = "/auth/login") -> Tuple[str, int, dict]:
    return error_page(
        "登录失败", reason, "重新登录", retry_url,
        code=code if code is not None else "", status=400,
    )


def account_unusable_page(login_url: str = "/auth/login") -> Tuple[str, int, dict]:
    """
    账号已过期或已停用。刻意不区分两者：对使用者来说下一步动作一样（找管理员），
    而区分开来会让「这个账号存在但被停用了」变成可探测的信息。
    """
    return error_page(
        "账号不可用",
        "账号已过期或已被停用，请联系管理员处理后重新登录。",
        "重新登录", login_url, status=403,
    )


def profile_required_page() -> Tuple[str, int, dict]:
    return error_page(
        "请先完善资料",
        "这是第一次登录，需要先填写姓名与部门才能继续使用。",
        "去填写", "/auth/profile", status=403,
    )


def no_grant_page(denial: dict) -> Tuple[str, int, dict]:
    """
    无项目访问授权。

    浏览器直连内容地址（而不是从项目列表点进来）时走这里，因此这个页面必须
    自带申请入口 —— 用户手上只有一个 URL，没有可以回去点「申请授权」的界面。

    刻意只说项目标题与审批人称谓，不说审批人邮箱，也不列管理员名单：这个页面
    对任何一个已登录账号都可达，把名单放上去等于给内部人员做了张通讯录。
    """
    title = denial.get("projectTitle") or "该项目"
    approver = denial.get("approverName") or "项目负责人"
    if denial.get("requestStatus") == "pending":
        detail = (f"你对「{title}」的访问申请已提交，正在等待 {approver} 审批。"
                  f"审批通过后即可访问，无需重新申请。")
    else:
        detail = (f"暂无访问「{title}」项目权限，需要 {approver} 同意后方可访问。"
                  f"回到项目列表点击该项目，即可发送申请授权邮件。")
    return error_page("无访问权限", detail, "回到项目列表", "/", status=403)


def mail_unavailable_page(retry_url: str = "/auth/login") -> Tuple[str, int, dict]:
    return error_page(
        "邮件暂时无法发送",
        "验证码邮件发送失败或今日发信量已达上限，本次登录未完成。"
        "已登录的会话不受影响，稍后重试即可。",
        "重新登录", retry_url, status=503,
    )
