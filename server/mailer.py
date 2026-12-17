"""
SMTP 发信层。

只做一件事：把一封已经组装好的邮件送出去。邮件内容的组装在 mail_templates.py，
配额与限流在 auth/email_code.py —— 这里既不知道验证码是什么，也不管发多少封。
这个切分是为了让测试能把整个网络层换成一个桩（替换模块级的 `_sender`），
从而保证测试过程中一封真实邮件都不会发出去。

实现约束：
- 只用标准库 smtplib + email，不引入任何第三方依赖。
- 全部异常收敛成 MailError，且 __str__ 里绝不包含 SMTP_PASSWORD。
  smtplib 的某些异常会把服务器返回的整行内容带上，理论上不含密码，
  但为了不依赖这个假设，对外暴露的信息一律由本模块自己措辞。
"""
import logging
import smtplib
import ssl
import sys
import time
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path
from typing import Callable, Optional, Tuple

_server_dir = Path(__file__).parent.resolve()
if str(_server_dir) not in sys.path:
    sys.path.insert(0, str(_server_dir))

import config

logger = logging.getLogger("webapps.mailer")

STAGE_CONFIG = "config"
STAGE_CONNECT = "connect"
STAGE_AUTH = "auth"
STAGE_SEND = "send"

# 失败后该把这个账号停用多久。
#   RETRY_NOW   本账号这次不行，但问题可能只在这一封（收件地址被拒之类），
#               不停用
#   COOLDOWN    临时故障（连不上、超时、4xx），停用 SMTP_ACCOUNT_COOLDOWN
#   TODAY       配额耗尽或账号被封，停用到当天结束
BENCH_NONE = "none"
BENCH_COOLDOWN = "cooldown"
BENCH_TODAY = "today"

# 网易拒信里表示「量/频率/风控」的片段。命中即认为该账号今天不能再用。
#
# 这份清单必然是不完整的 —— 163 不公布错误码表，也会调整措辞。所以策略是
# 「命中就按当日停用，没命中的 5xx 按冷却处理」：宁可少用一个账号一天，
# 也不要反复去撞一个已经被限的账号（撞多了信誉更差）。
# 实际遇到新的拒信措辞时，把原文加进这里即可 —— MailError.detail 里有原文。
_QUOTA_MARKERS = (
    "exceeded",          # ... has exceeded the limit
    "exceed",
    "limit",             # SC:LIM / user limit
    "too many",
    "frequency",
    "frequent",
    "quota",
    "spam",              # DT:SPM 等风控判定
    "dt:spm",
    "sc:lim",
    "reject",
    "blocked",
    "banned",
    "554",
)

# 对外的措辞。刻意不区分 connect / auth —— 对用户来说都是「发不出去」，
# 而区分开来会把「账号密码错」还是「网络不通」这类部署细节透给调用方。
_USER_MESSAGE = {
    STAGE_CONFIG: "邮件服务未配置完整，请联系管理员",
    STAGE_CONNECT: "邮件发送失败，请稍后再试",
    STAGE_AUTH: "邮件发送失败，请稍后再试",
    STAGE_SEND: "邮件发送失败，请稍后再试",
}


class MailError(Exception):
    """
    发信失败。

    stage 供日志与审计做归因，user_message 是唯一允许回显给用户的文案。
    detail 与 smtp_code 只进日志，不进响应。

    bench 告诉调用方「这个账号该歇多久」，由 classify_failure() 判定。
    把这个判断放在异常里而不是调用方，是为了让「怎么读 163 的拒信」这件事
    只有一处实现 —— 散在调用方迟早会出现两处判断不一致。
    """

    def __init__(self, stage: str, detail: str = "", smtp_code: int = 0,
                 bench: str = BENCH_COOLDOWN):
        self.stage = stage
        self.detail = detail or ""
        self.smtp_code = smtp_code
        self.bench = bench
        self.user_message = _USER_MESSAGE.get(stage, "邮件发送失败，请稍后再试")
        super().__init__(self.user_message)

    def __str__(self) -> str:
        return self.user_message


def classify_failure(stage: str, code: int, text: str) -> str:
    """
    判断一次失败该让账号歇多久。返回 BENCH_* 之一。

    只有服务商明确返回配额、频率或风控信号时才停用到当天结束。
    授权码错误、帐号刚被解除限制或短暂认证异常应当允许管理员修正后
    在冷却窗口结束后自动重试；把它们停用整天会把所有备用帐号耗尽。
    """
    blob = f"{code} {text}".lower()
    if any(marker in blob for marker in _QUOTA_MARKERS):
        return BENCH_TODAY

    # 认证被拒不等于发信配额耗尽：短暂冷却后允许修正授权码或服务商
    # 风控解除后自动恢复。明确的额度/风控关键字已在上方保留全天停用。
    if stage == STAGE_AUTH:
        return BENCH_COOLDOWN

    # 4xx 是 SMTP 里的「暂时不行，稍后再来」，按冷却处理
    if 400 <= code < 500:
        return BENCH_COOLDOWN
    if code >= 500:
        # 未命中配额关键词的 5xx：可能只是这一个收件地址有问题，
        # 停用整个账号过重，交给调用方直接换下一个账号试
        return BENCH_NONE
    return BENCH_COOLDOWN


def _redact(text: str) -> str:
    """
    兜底脱敏：万一某条 SMTP 服务器响应里回显了凭据，也不会写进日志。

    遍历全部账号的授权码，不只是主账号 —— 漏掉备用账号的等于没脱敏。
    密码为空时不替换，否则空串会把整段文本切碎。
    """
    out = str(text)
    secrets_list = [a.get("password", "") for a in config.SMTP_ACCOUNTS]
    secrets_list.append(config.SMTP_PASSWORD)
    for secret in secrets_list:
        if secret:
            out = out.replace(secret, "***")
    return out


def accounts() -> tuple:
    """全部发件账号，顺序即优先级。"""
    return config.SMTP_ACCOUNTS


def primary_account() -> Optional[dict]:
    return config.SMTP_ACCOUNTS[0] if config.SMTP_ACCOUNTS else None


def _mask_recipient(email: str) -> str:
    """
    日志用的脱敏收件人：`a***@example.com`。

    需求 4.10 要求日志记录每次发信的收件人，但「记录到能对上人」和「记录到
    能直接拿去用」是两回事。日志文件排查时会被拷来拷去、贴进聊天窗口，把全部
    地址攒在里面等于给钓鱼备好名单。保留首字符与域名足够定位。

    这里自己实现而不复用 `auth.email_code.mask_email()`：那个模块 import 本
    模块，反向依赖会成环。一个四行函数不值得为它引入循环。
    """
    local, sep, domain = (email or "").strip().lower().partition("@")
    if not sep:
        return "***"
    return f"{local[:1]}***@{domain}"


def _sender_domain(account: dict) -> str:
    """取发件邮箱的域名，用于生成 Message-ID。"""
    return (account.get("user") or "").rpartition("@")[2] or "localhost"


def build_message(to: str, subject: str, text_body: str, html_body: str,
                  account: Optional[dict] = None):
    """
    组装一封 multipart/alternative 邮件。

    显式写 Date 与 Message-ID：缺这两个头是很多反垃圾规则的扣分项，
    163 侧对格式不完整的信件会直接退回 554。
    纯文本部分必须排在 HTML 之前 —— multipart/alternative 的语义是
    「后面的优先级更高」，顺序反了会让纯文本客户端看到 HTML 源码。
    """
    account = account or primary_account() or {}
    message = MIMEMultipart("alternative")
    # From 必须与认证账号一致 —— 163 会拒收 From 与登录账号不符的信件。
    # 显示名两个账号共用，所以用户看到的发件人名字是一样的，只有地址不同。
    message["From"] = formataddr(
        (str(Header(config.SMTP_FROM_NAME, "utf-8")), account.get("user", ""))
    )
    message["To"] = to
    message["Subject"] = Header(subject, "utf-8").encode()
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain=_sender_domain(account))
    message.attach(MIMEText(text_body, "plain", "utf-8"))
    message.attach(MIMEText(html_body, "html", "utf-8"))
    return message


def _smtp_code_of(exc) -> int:
    """从 smtplib 异常里取 SMTP 状态码，取不到返回 0。"""
    code = getattr(exc, "smtp_code", None)
    return code if isinstance(code, int) else 0


def _smtp_text_of(exc) -> str:
    """取服务器返回的原文，供关键词判定与日志。"""
    raw = getattr(exc, "smtp_error", None)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    return _redact(raw if raw else exc)


def _smtp_send(to: str, message, account: Optional[dict] = None) -> None:
    """
    真实发送。这是唯一接触网络的函数，测试通过替换 `_sender` 把它整个换掉。

    每个异常都带上 SMTP 码与服务器原文交给 classify_failure() —— 「该停用多久」
    完全取决于 163 说了什么，而不是我们猜的配额数字。
    """
    account = account or primary_account() or {}
    user = account.get("user", "")
    password = account.get("password", "")
    host = account.get("host") or config.SMTP_HOST
    port = account.get("port") or config.SMTP_PORT

    context = ssl.create_default_context()
    try:
        server = smtplib.SMTP_SSL(host, port,
                                  timeout=config.SMTP_TIMEOUT, context=context)
    except (smtplib.SMTPException, OSError, ssl.SSLError) as e:
        code = _smtp_code_of(e)
        raise MailError(STAGE_CONNECT, f"{type(e).__name__}: {_redact(e)}",
                        smtp_code=code,
                        bench=classify_failure(STAGE_CONNECT, code, str(e))) from e

    try:
        try:
            server.login(user, password)
        except smtplib.SMTPAuthenticationError as e:
            code = _smtp_code_of(e)
            raise MailError(STAGE_AUTH, f"认证被拒 code={code} {_smtp_text_of(e)}",
                            smtp_code=code,
                            bench=classify_failure(STAGE_AUTH, code,
                                                   _smtp_text_of(e))) from e
        except (smtplib.SMTPException, OSError, ssl.SSLError) as e:
            # SMTPAuthenticationError 已在上方单独处理；其余登录期间的
            # 断连、超时、TLS 或协议异常并不能证明授权码错误。特别是在
            # 部署网络出现瞬断时，把它们标为 auth 会导致有效帐号
            # 被停用一整天，所有备用帐号也可能依次被耗尽。
            code = _smtp_code_of(e)
            text = _smtp_text_of(e)
            raise MailError(STAGE_CONNECT, f"{type(e).__name__}: {_redact(e)}",
                            smtp_code=code,
                            bench=classify_failure(STAGE_CONNECT, code, text)) from e

        try:
            server.sendmail(user, [to], message.as_string())
        except (smtplib.SMTPException, OSError) as e:
            code = _smtp_code_of(e)
            text = _smtp_text_of(e)
            raise MailError(STAGE_SEND, f"{type(e).__name__} code={code} {text}",
                            smtp_code=code,
                            bench=classify_failure(STAGE_SEND, code, text)) from e
    finally:
        try:
            server.quit()
        except Exception:
            pass          # 关闭失败不影响已经成功的投递


# 模块级发送器。测试注入桩即替换这个名字，不需要 monkeypatch smtplib。
_sender: Callable[[str, object], None] = _smtp_send


def set_sender(fn: Optional[Callable[[str, object], None]]) -> Callable:
    """替换发送器并返回原来的那个，便于测试用完还原。"""
    global _sender
    previous = _sender
    _sender = fn or _smtp_send
    return previous


def is_configured() -> bool:
    return bool(config.SMTP_HOST and config.SMTP_ACCOUNTS)


def send(to: str, subject: str, text_body: str, html_body: str,
         account: Optional[dict] = None) -> float:
    """
    用指定账号发一封邮件，返回耗时秒数。失败抛 MailError。

    account 为 None 时用主账号 —— 保留这个默认值是为了让审批邮件、结果通知
    这些不涉及配额轮换的调用点不必关心账号选择。需要轮换的登录验证码走
    email_code 里的选号逻辑。

    调用方的责任：先过限流与配额，再调这里；发送成功之后才计入配额
    （失败不能占用用户的每日额度）。
    """
    if not is_configured():
        raise MailError(STAGE_CONFIG, "没有可用的发件账号", bench=BENCH_NONE)
    if not to or "@" not in to:
        # 收件地址非法是调用方的问题，与账号健康无关，不该停用账号
        raise MailError(STAGE_SEND, "收件地址非法", bench=BENCH_NONE)

    account = account or primary_account()
    started = time.monotonic()
    message = build_message(to, subject, text_body, html_body, account)
    try:
        _sender(to, message, account)
    except MailError as e:
        logger.warning("发信失败 收件人=%s 发件账号=%s 环节=%s 停用=%s 详情=%s",
                       _mask_recipient(to), _mask_recipient(account.get("user", "")),
                       e.stage, e.bench, e.detail)
        raise
    elapsed = time.monotonic() - started
    logger.info("发信成功 收件人=%s 发件账号=%s 耗时=%.2fs",
                _mask_recipient(to),
                _mask_recipient(account.get("user", "")), elapsed)
    return elapsed


def check_connection(account: Optional[dict] = None) -> Tuple[bool, str]:
    """
    只做连接与认证，不发信。供连通性检查脚本与运维排查使用。
    返回 (是否成功, 说明)。说明中不含任何凭据。
    """
    if not is_configured():
        return False, "没有可用的发件账号（至少需要 SMTP_USER + SMTP_PASSWORD）"
    account = account or primary_account() or {}
    host = account.get("host") or config.SMTP_HOST
    port = account.get("port") or config.SMTP_PORT
    context = ssl.create_default_context()
    try:
        with smtplib.SMTP_SSL(host, port,
                              timeout=config.SMTP_TIMEOUT, context=context) as server:
            server.login(account.get("user", ""), account.get("password", ""))
        return True, "连接与认证成功"
    except smtplib.SMTPAuthenticationError as e:
        return False, f"认证被拒（code={e.smtp_code}），请确认使用的是客户端授权码而非邮箱密码"
    except (smtplib.SMTPException, OSError, ssl.SSLError) as e:
        return False, f"{type(e).__name__}: {_redact(e)}"
