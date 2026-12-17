"""
邮箱身份派生与验证码生命周期。

本模块是邮箱验证码登录的底座，分两层：

- **纯函数层**（本次实现）：邮箱规范化、形式校验、`user_id` 派生、账号类型判定。
  这一层不碰任何存储、不看时间、不发信，因此可以在任何地方安全调用 ——
  身份中间件、迁移脚本、命令行任命工具都会用到它。
- **有状态层**（任务 3.2 / 3.3 追加）：`request_code()` 与 `verify_code()`，
  涉及 `auth_sessions.json` 的读写、限流与发信。

为什么用邮箱的摘要而不是邮箱本身作主键：`server/auth/identity.py` 的
`_is_valid_user_id()` 只接受 1~64 位 `[A-Za-z0-9_-]`，而邮箱含 `@` 与 `.`
过不了这道校验。gateway 形态下 `user_id` 要经 `X-Auth-User-Id` 头传递，
一旦格式非法整条链路直接判未认证。派生出的 32 位十六进制串同时满足
「确定性」「可作 JSON 键」「日志里不泄露地址」三个要求。
"""
import hashlib
import hmac
import logging
import secrets
import sys
import time
from pathlib import Path
from typing import Callable, NamedTuple, Optional, Tuple

_server_dir = Path(__file__).parent.parent.resolve()
if str(_server_dir) not in sys.path:
    sys.path.insert(0, str(_server_dir))

import audit
import config
import mail_templates
import mailer
import system_config
from auth import session_store, signing

logger = logging.getLogger("webapps.auth.email_code")

# 账号类型常量。调用方一律引用这两个名字，不要写字面量 ——
# 这两个值会进用户档案、会话记录与前端响应，散落的字面量迟早会拼错一处。
KIND_INTERNAL = "internal"
KIND_EXTERNAL = "external"

# 邮箱形式约束。254 是 SMTP 信封对收件人地址的长度上限，
# 64 是 RFC 5321 对本地部分的上限；两者都取标准值而非自定义。
EMAIL_MAX_LENGTH = 254
EMAIL_LOCAL_MAX_LENGTH = 64

# user_id 结构：前缀 1 位 + 摘要 31 位 = 32 位。
# 前缀存在的意义是让「这是邮箱派生的身份」在日志里一眼可辨，
# 也便于迁移脚本区分飞书残留（`ou_` 前缀）与新身份。
_USER_ID_PREFIX = "u"
_USER_ID_DIGEST_LENGTH = 31


# ── 规范化与形式校验 ─────────────────────────────────────────────────────────

def normalize_email(raw: str) -> str:
    """
    邮箱的唯一规范形式：去首尾空白并整体转小写。

    整体小写（而非只小写域名）是刻意的。RFC 上本地部分区分大小写，但没有
    哪家真实邮件服务会把 `Xie@a.com` 与 `xie@a.com` 当两个人；若保留大小写，
    同一个人换个写法登录就会派生出第二个 `user_id`，档案、授权、审计全部分叉。
    宁可牺牲理论上的大小写敏感，也要保证「一个人一个身份」。
    """
    if not isinstance(raw, str):
        return ""
    return raw.strip().lower()


def is_valid_email(email: str) -> bool:
    """
    形式校验：只看长度与结构，不做 DNS 解析、不做投递性探测。

    刻意不用正则实现完整的 RFC 5322 —— 那个语法允许带引号的本地部分与注释，
    写出来的正则没人能审，而且放进来的地址照样可能投不出去。真正的存在性
    证明是「用户收到了发到这个地址的验证码」，这里只负责挡掉明显的垃圾输入，
    避免把它们喂给 SMTP 白白消耗发信配额。

    含任何空白字符一律拒绝：规范化只去首尾，中间的空格是错误输入而不是
    可修补的瑕疵，静默剔除会让用户登录到一个他没打算用的地址上。
    """
    if not isinstance(email, str) or not email:
        return False
    if len(email) > EMAIL_MAX_LENGTH:
        return False
    if any(ch.isspace() for ch in email):
        return False
    if email.count("@") != 1:
        return False
    local, _, domain = email.partition("@")
    if not local or len(local) > EMAIL_LOCAL_MAX_LENGTH:
        return False
    if not domain or "." not in domain:
        return False
    return True


# ── 身份派生 ─────────────────────────────────────────────────────────────────

def user_id_for(email: str) -> str:
    """
    由邮箱确定性派生用户主键：`u` + sha256 十六进制前 31 位，共 32 位。

    内部再调一次 `normalize_email()` 是防御性的，不是冗余：调用点分散在
    登录路由、迁移脚本、任命工具与测试里，只要有一处忘了先规范化，就会为
    同一个人造出第二个身份，而这种分叉在数据里极难回溯修复。多一次 strip
    加 lower 的开销可以忽略，换来的是「同一邮箱在任何调用点得到同一
    user_id」这条不变式（设计文档 Property 5）无条件成立。

    摘要截断到 31 位而不是用满 64 位：`user_id` 会出现在 JSON 键、HTTP 头与
    审计记录里，短一点更耐看，而 124 位熵对「不碰撞」这个要求远远够用。
    """
    normalized = normalize_email(email)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return _USER_ID_PREFIX + digest[:_USER_ID_DIGEST_LENGTH]


def domain_of(email: str) -> str:
    """取规范化邮箱 `@` 之后的部分；没有 `@` 时返回空字符串。"""
    normalized = normalize_email(email)
    _local, sep, domain = normalized.rpartition("@")
    return domain if sep else ""


def account_kind_for(email: str) -> str:
    """
    按邮箱域名判定账号类型：命中设置中心的内部域名为内部，其余为外部。

    比较方式是**整个域名相等**，绝不能用 `endswith`。`endswith("tojoy.com")`
    会把 `eviltojoy.com` 与 `tojoy.com.attacker.net` 一并判成内部账号，而内部
    账号在 `GRANT_SCOPE=external` 下可读全部项目 —— 那就是一条只需注册一个
    域名就能拿到全站读权限的提权路径。

    `system_config` 每个请求只读取一次策略快照；配置为空是合法的，其效果是
    所有账号按外部处理，属于「配置错了就没人有额外权限」的安全侧失败。
    """
    domain = domain_of(email)
    if not domain:
        return KIND_EXTERNAL
    return (KIND_INTERNAL if system_config.is_internal_email(email)
            else KIND_EXTERNAL)


def is_internal(email: str) -> bool:
    """便捷判定，避免调用方与 KIND_* 常量比较时写错方向。"""
    return account_kind_for(email) == KIND_INTERNAL


# ── 验证码签发与限流（任务 3.2 追加）─────────────────────────────────────────

# 建议给路由层的 HTTP 状态码。放在这里而不是路由层自己判断，是因为「哪种拒绝
# 对应哪个码」属于本模块的语义：429（你稍后可以再来）与 503（系统这边发不出去）
# 对用户的含义完全不同，让两个模块各自维护一套映射迟早会走偏。
STATUS_OK = 200
STATUS_BAD_REQUEST = 400
STATUS_FORBIDDEN = 403
STATUS_TOO_MANY_REQUESTS = 429
STATUS_UNAVAILABLE = 503

# HMAC 的用途标签。经 signing.derive_key() 派生子密钥，与 handoff / access 凭证
# 用的不是同一把 —— 验证码摘要这把密钥即便泄露，也伪造不出一张跳转凭证。
_CODE_PURPOSE = "email-code"

# 验证码位数。6 位是收敛于「用户愿意手抄」与「猜中概率」之间的常规取值：
# 单次猜中概率百万分之一，配合 5 次上限与 15 分钟封禁，暴力猜解不成立。
_CODE_DIGITS = 6

# 各类拒绝对应的用户可见文案。集中在一处是为了保证「四类合一」这种刻意的
# 信息合并不会在某个分支上被写漏（设计文档 Error Handling 一节）。
MSG_SENT = "验证码已发送，请查收邮件"
MSG_INVALID_EMAIL = "邮箱格式不正确"
MSG_ACCOUNT_UNUSABLE = "账号已过期，请联系管理员"
MSG_ADDRESS_QUOTA = "今日验证码次数已用完"
MSG_IP_QUOTA = "请求过于频繁，请稍后再试"
MSG_SITE_QUOTA = "发信服务繁忙，请稍后再试"


class CodeRequest(NamedTuple):
    """
    发码结果。

    做成具名元组而不是裸 tuple，是为了让路由层直接拿 `status` 与 `cooldown`
    回给前端，不必自己拼文案、也不必按分支猜状态码 —— 文案与状态码的对应
    关系只在本模块维护一份。仍然可以按 `(sent, message, status, cooldown)`
    解包，兼容设计文档里的三元组写法。

    - `sent`：邮件是否**确实已经发出**。为假时保证没有任何配额被消耗。
    - `cooldown`：距离下一次可以发码还剩多少秒。成功时是完整的冷却时长，
      被冷却挡住时是真实剩余秒数（需求 1.7 要求告知剩余等待时间），
      其余拒绝一律 0 —— 那些情况下等 60 秒也没用。
    """
    sent: bool
    message: str
    status: int
    cooldown: int


# 账号可用性检查的钩子签名：接受规范化邮箱，返回 (是否可用, 拒绝文案)。
AccountCheck = Callable[[str], Tuple[bool, str]]


def _always_usable(_email: str) -> Tuple[bool, str]:
    """
    默认的账号可用性检查：一律通过。

    `server/accounts.py` 属于任务 4，此刻还不存在。把这一步做成可注入的钩子
    而不是在本模块里硬编码到期逻辑，避免两处各写一份「账号算不算过期」的判定
    —— 那种重复迟早会在某次改动后只更新一处。任务 4 完成后由路由层把
    `accounts.is_usable()` 的包装传进来即可，本模块不用改。
    """
    return True, ""


def _code_digest(code: str) -> str:
    """
    验证码的存储形态：用签名子密钥做 HMAC-SHA256，取十六进制摘要。

    用带密钥的 HMAC 而不是裸 sha256：6 位码只有一百万种可能，裸摘要在本机
    几秒就能穷举完，等于没存。加了密钥之后，光拿到 `auth_sessions.json`
    （服务器上就是一份普通文件，SMB 共享上谁挂载谁能读）还原不出明文，
    还得同时拿到 `.auth_secret` 或环境变量。

    这挡不住同时拿到两者的攻击者，但挡住了「顺手 cat 一下就拿到别人的码」
    这条最现实的路径，而这正是需求 1.5 要防的东西。
    """
    return hmac.new(
        signing.derive_key(_CODE_PURPOSE), code.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _generate_code() -> str:
    """
    生成 6 位十进制验证码，用 `secrets` 而不是 `random`。

    `random` 是梅森旋转，观察到少量输出就能反推内部状态并预测后续所有值；
    验证码是登录凭证，可预测等于可冒充任意邮箱登录。零填充保证长度恒为 6，
    否则 `randbelow` 取到 42 会发出「42」这样的码，用户以为发错了。
    """
    return str(secrets.randbelow(10 ** _CODE_DIGITS)).zfill(_CODE_DIGITS)


def mask_email(email: str) -> str:
    """
    日志与审计用的脱敏形式：`a***@example.com`。

    完整邮箱不进日志。日志文件的读取门槛比业务数据低得多（排查时会被拷来
    拷去、贴进聊天窗口），把 95 个人的地址攒在里面等于给钓鱼攻击备好了名单。
    保留首字符与域名是为了让排查时还能对上人。
    """
    normalized = normalize_email(email)
    local, sep, domain = normalized.partition("@")
    if not sep:
        return "***"
    return f"{local[:1]}***@{domain}"


def _audit(action: str, user_id: str, email: str, ip: str, detail: str = "") -> None:
    """
    写一条发码相关的审计。审计失败绝不向上抛（需求 11.6）。

    `target` 写脱敏邮箱、`actor_id` 写 `user_id`：两者合起来足够定位到人，
    又不会把可用的邮箱地址成批留在审计文件里。显式禁用 actor_email 回填，
    防止通用审计层通过 user_id 重新取回完整邮箱。验证码明文在任何字段都不出现。
    """
    try:
        audit.log("login", action, ip=ip, target=mask_email(email),
                  detail=detail, actor_id=user_id, actor_email="")
    except Exception:
        logger.debug("发码审计写入失败，已忽略", exc_info=True)


def cooldown_remaining(user_id: str, now: Optional[int] = None) -> int:
    """
    距离下一次可以发码还剩多少秒；不在冷却中返回 0。

    基准是 `sent_at`（上一次**发信成功**的时刻）而不是记录的写入时刻：
    发信失败时 `sent_at` 不会被更新，于是失败的那次不占用用户 60 秒
    （需求 4.11）。
    """
    record = session_store.get_email_code(user_id)
    if not record:
        return 0
    sent_at = record.get("sent_at")
    if not isinstance(sent_at, int) or sent_at <= 0:
        return 0
    current = int(time.time()) if now is None else now
    remaining = sent_at + config.EMAIL_CODE_COOLDOWN - current
    return remaining if remaining > 0 else 0


def available_accounts(now: Optional[int] = None) -> list:
    """
    当前可用的发件账号，**保持配置顺序**（主账号在前）。

    一个账号被跳过有两种原因：
      - 今日用量已达 SMTP_ACCOUNT_DAILY_LIMIT（我们自己的软保护）
      - 被 163 的拒信判定为不可用，处于停用期（硬信号）

    两者并用是刻意的：163 不公开真实限额，只靠计数器可能还没跳就被拒，
    只靠拒信则会主动去撞它的阈值、损害发件人信誉。
    """
    current = int(time.time()) if now is None else now
    out = []
    for account in mailer.accounts():
        user = account.get("user", "")
        if not user:
            continue
        remaining, _reason = session_store.account_bench_remaining(user, current)
        if remaining != 0:
            continue
        if session_store.account_usage(user, current) >= config.SMTP_ACCOUNT_DAILY_LIMIT:
            continue
        out.append(account)
    return out


def _send_with_failover(to: str, content: dict, user_id: str, ip: str,
                        now: int):
    """
    按优先级依次尝试可用账号，返回 (成功发出的账号地址, 最后一次失败)。

    「主账号用满再切备用」的语义就落在 available_accounts() 的顺序上 ——
    主账号只要还可用就一直排在第一个，备用平时根本不会被选中。这比轮流发
    更利于发件人信誉：绝大多数邮件来自同一个地址，收件方那边的积累是连续的。

    失败后按 MailError.bench 把账号停用，再试下一个。停用这一步很关键：
    不停用的话，主账号挂掉之后每个登录请求都要先吃满它的超时才轮到备用。
    """
    last_error = None
    for account in available_accounts(now):
        user = account.get("user", "")
        try:
            mailer.send(to, content["subject"], content["text"],
                        content["html"], account=account)
        except mailer.MailError as e:
            last_error = e
            if e.bench == mailer.BENCH_TODAY:
                session_store.bench_account(user, "today", e.detail, now=now)
                _audit("发件账号停用", user_id, to, ip,
                       detail=f"账号={mask_email(user)} 停用至今日结束 环节={e.stage}")
            elif e.bench == mailer.BENCH_COOLDOWN:
                session_store.bench_account(
                    user, "cooldown", e.detail,
                    cooldown=config.SMTP_ACCOUNT_COOLDOWN, now=now)
                _audit("发件账号停用", user_id, to, ip,
                       detail=f"账号={mask_email(user)} 停用 "
                              f"{config.SMTP_ACCOUNT_COOLDOWN} 秒 环节={e.stage}")
            _audit("发码失败", user_id, to, ip,
                   detail=f"账号={mask_email(user)} 环节={e.stage}")
            continue

        # 成功即解除该账号此前可能残留的停用标记 —— 偶发故障不该把账号一直挂着
        session_store.clear_account_bench(user)
        return user, None

    if last_error is None:
        # 一个账号都没轮到：全部处于停用或已达单账号上限
        _audit("发码被拒", user_id, to, ip, detail="无可用发件账号")
    return None, last_error


def request_code(email: str, ip: str = "",
                 account_check: Optional[AccountCheck] = None) -> CodeRequest:
    """
    签发并发送一个登录验证码。

    检查顺序是固定的，**从最便宜、最不泄露信息的一项排到最贵的一项**：

    1. 邮箱形式 —— 纯计算，挡掉垃圾输入，不让它们消耗后面任何资源。
    2. 账号可用性 —— 已停用/已过期的账号连码都不该收到。
    3. 60 秒冷却 —— 挡住连点按钮，这是最高频的一种「超额」。
    4. 单邮箱日配额 —— 防止拿本系统当轰炸机去骚扰某一个地址。
    5. IP 小时配额 —— 防止一个来源换着邮箱把全站配额刷空。
    6. 全站日配额 —— 最后一道，保护发件账号不被打进服务商限额。

    5 在 4 之后、6 在 5 之后不是随意排的：把全站配额放最前会让任何一个人
    的滥用先撞上全站上限，于是所有人一起登不进来；先按邮箱、再按 IP、最后
    按全站，滥用者会先撞到只影响他自己的那道墙。

    副作用的时序同样是刻意的：**先写摘要、再发信、成功之后才计入配额与
    `sent_at`**（需求 4.11）。反过来先记账再发信，SMTP 一超时用户就白扣一次
    额度，还得等 60 秒才能重试。代价是发信失败时盘上会留一条无人使用的
    摘要记录，它会自然过期，也会被 `bootstrap()` 清掉。

    `ip` 允许为空（命令行工具、测试），此时跳过 IP 维度的配额。
    """
    normalized = normalize_email(email)
    if not is_valid_email(normalized):
        # 不写审计、不落任何存储：格式非法的输入连「有人试过这个地址」都不值得记。
        return CodeRequest(False, MSG_INVALID_EMAIL, STATUS_BAD_REQUEST, 0)

    user_id = user_id_for(normalized)
    check = account_check or _always_usable

    usable, reason = check(normalized)
    if not usable:
        # **静默成功**：不发信、不落码，但对外与正常发码同一个响应。
        #
        # 原来这里回 403「账号已过期」，而未注册的地址回 200「已发送」——
        # 这个差异就是一个邮箱枚举接口：外部人员可以逐个试，把哪些地址在本系统
        # 里存在、哪些已停用全部问出来，配合公开的公司邮箱命名规则等于拿到一份
        # 员工名册与钓鱼目标清单。
        #
        # 代价是账号真的过期时用户看不到原因，只会收不到邮件。这个代价可以接受：
        # 停用与到期都是管理员的主动动作，用户该从管理员那里得到通知，而不是
        # 从一个未认证接口的报错里得到。审计仍然如实记录，排查不受影响。
        _audit("发码被拒", user_id, normalized, ip,
               detail=f"账号不可用（对外静默）：{reason or '未说明'}")
        return CodeRequest(True, MSG_SENT, STATUS_OK, 0)

    now = int(time.time())

    remaining = cooldown_remaining(user_id, now)
    if remaining > 0:
        # 冷却是正常的用户行为（手快连点两下），不写审计，免得把审计刷满。
        return CodeRequest(False, f"请在 {remaining} 秒后再试",
                           STATUS_TOO_MANY_REQUESTS, remaining)

    site_total, address_count, ip_count = session_store.send_quota_counts(
        user_id, ip, now
    )

    if address_count >= config.EMAIL_PER_ADDRESS_DAILY:
        _audit("发码被拒", user_id, normalized, ip, detail="单邮箱日配额耗尽")
        return CodeRequest(False, MSG_ADDRESS_QUOTA, STATUS_TOO_MANY_REQUESTS, 0)

    if ip and ip_count >= config.EMAIL_PER_IP_HOURLY:
        _audit("发码被拒", user_id, normalized, ip, detail="来源 IP 小时配额耗尽")
        return CodeRequest(False, MSG_IP_QUOTA, STATUS_TOO_MANY_REQUESTS, 0)

    if site_total >= config.SMTP_DAILY_LIMIT:
        # 503 而不是 429：这不是用户的错，是系统这边发不出去了。状态码的区别
        # 直接决定前端该说「你太快了」还是「我们这边忙」（需求 4.7）。
        _audit("发码被拒", user_id, normalized, ip,
               detail=f"全站日配额耗尽（上限 {config.SMTP_DAILY_LIMIT}）")
        return CodeRequest(False, MSG_SITE_QUOTA, STATUS_UNAVAILABLE, 0)

    # 明文只存在于这个局部变量与发出去的那封邮件里。不写日志、不写审计、
    # 不进返回值 —— 这是需求 1.5 的全部内容。
    code = _generate_code()
    session_store.save_email_code(
        user_id, _code_digest(code), now + config.EMAIL_CODE_TTL
    )

    content = mail_templates.code_email(code, config.EMAIL_CODE_TTL // 60)
    sent_with, failure = _send_with_failover(
        normalized, content, user_id, ip, now
    )
    if sent_with is None:
        # 不调 mark_email_code_sent()、不调 record_send()：`sent_at` 保持原值，
        # 三项配额一个都不加。用户马上重试不会被冷却挡住，也没白扣额度。
        message = failure.user_message if failure else MSG_SITE_QUOTA
        return CodeRequest(False, message, STATUS_UNAVAILABLE, 0)

    # 到这里 SMTP 已经 250 了，才开始记账。两次写而不是一次：`sent_at` 属于
    # 验证码记录、配额属于 send_quota，各自的事务边界不同，硬凑成一次事务会
    # 让 session_store 的两个容器耦合起来。
    session_store.mark_email_code_sent(user_id, now)
    session_store.record_send(user_id, ip, now, account_user=sent_with)

    logger.info("已发送登录验证码 收件人=%s", mask_email(normalized))
    _audit("发码请求", user_id, normalized, ip, detail="发送成功")
    return CodeRequest(True, MSG_SENT, STATUS_OK, config.EMAIL_CODE_COOLDOWN)


# ── 验证码校验（任务 3.3 追加）───────────────────────────────────────────────

# 校验失败的两条文案。「验证码不正确或已失效」刻意把四种情况合成一句：
# 无待验证记录 / 已过期 / 已被用掉 / 摘要不符（需求 1.11）。区分开来会泄露
# 「这个邮箱刚刚请求过验证码」这类信息，够探测者拿去做撞库前的筛选。
MSG_CODE_INVALID = "验证码不正确或已失效"
MSG_CODE_BLOCKED = "尝试过多，请 15 分钟后再试"


class CodeVerification(NamedTuple):
    """
    校验结果。成功时一并带回路由层建会话所需的全部身份信息，省掉再算一次
    `user_id_for()` 与 `account_kind_for()` —— 那种「两处各算一次」的写法
    迟早会有一处忘了先规范化邮箱。

    - `ok`：是否通过。为假时 `user_id` / `email` / `account_kind` 无意义。
    - `retry_after`：被封禁时的剩余秒数；其余情况 0。
    """
    ok: bool
    message: str
    status: int
    user_id: str
    email: str
    account_kind: str
    retry_after: int


_FAILED = CodeVerification(
    False, MSG_CODE_INVALID, STATUS_BAD_REQUEST, "", "", "", 0
)


def verify_code(email: str, code: str, ip: str = "",
                account_check: Optional[AccountCheck] = None) -> CodeVerification:
    """
    校验验证码。通过则该码立即失效，且失败计数与封禁状态一并清零。

    账号可用性在这里**再查一次**，不是冗余：发码与验码之间隔着最多 10 分钟，
    超管完全可能在这个窗口里把账号停用。只在发码时查，会让一个已被停用的账号
    凭着 10 分钟前拿到的码照样登进来（需求 2.5）。

    真正的原子性在 `session_store.consume_email_code()` 里 —— 判封禁、判过期、
    比摘要、删记录全在一个事务内完成。本函数只负责规范化输入、把结果翻译成
    HTTP 语义、以及写审计。
    """
    normalized = normalize_email(email)
    if not is_valid_email(normalized):
        return _FAILED._replace(message=MSG_INVALID_EMAIL)

    user_id = user_id_for(normalized)
    check = account_check or _always_usable
    usable, reason = check(normalized)
    if not usable:
        _audit("验证码校验失败", user_id, normalized, ip, detail="账号不可用")
        return _FAILED._replace(
            message=reason or MSG_ACCOUNT_UNUSABLE, status=STATUS_FORBIDDEN
        )

    # 明文只用来算摘要，算完就没有别的用处。不进日志、不进审计、不进返回值。
    outcome, retry_after = session_store.consume_email_code(
        user_id, _code_digest(str(code or "").strip())
    )

    if outcome == session_store.CODE_BLOCKED:
        _audit("验证码校验失败", user_id, normalized, ip,
               detail=f"尝试过多，封禁剩余 {retry_after} 秒")
        return _FAILED._replace(
            message=MSG_CODE_BLOCKED,
            status=STATUS_TOO_MANY_REQUESTS,
            retry_after=retry_after,
        )

    if outcome != session_store.CODE_OK:
        _audit("验证码校验失败", user_id, normalized, ip, detail="验证码无效")
        return _FAILED

    return CodeVerification(
        True, "", STATUS_OK, user_id, normalized,
        account_kind_for(normalized), 0,
    )
