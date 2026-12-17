"""
Configuration for WebApps Link Manager

配置说明：
- PROJECT_DIR: 项目源码根目录
- BASE_DIR / DATA_DIR: 运行时数据根目录；默认是项目根目录，可通过
  APP_DATA_DIR 指向独立的数据目录
- SERVER_DIR: 服务端代码目录
- WEBAPPS_DIR: 用户 HTML 文件存放目录
- METADATA_FILE: 元数据存储文件路径
- HOST/PORT: 服务监听地址（默认 0.0.0.0:80）
- VERSION: 系统版本号（主版本.次版本.修订号）
         —— 唯一真相源为 changelog.json 中最新一条记录；未发布生产时
            changelog.add_entry() 合并当前版本，显式发布后下一次变更才递增。

认证相关配置（邮箱验证码登录）：
- 取值优先级：真实环境变量 > 项目根目录 .env 文件 > 代码内默认值
- SMTP 授权码、签名密钥等凭据只从环境变量/.env 读取，不入代码库
  （.gitignore 已排除 .env）
- 校验入口是 validate_auth_config()，**不在模块导入期执行** ——
  changelog.py 等命令行工具也会 import config，导入期退出会让它们无法运行。
  由 app.py 的启动入口在 app.run() 之前显式调用。
- 校验的错误信息只报变量名，绝不回显取值（尤其 SMTP_PASSWORD）。
"""
import os
import json
import sys
from pathlib import Path

# Source and runtime data directories.
#
# Local development keeps the historical layout: data lives in the repository
# root. A container can set APP_DATA_DIR (for example, /data) so all mutable
# state is kept outside the immutable application image. APP_DATA_DIR must be
# a real process environment variable because it is needed before .env is read.
PROJECT_DIR = Path(__file__).parent.parent.resolve()
SERVER_DIR = Path(__file__).parent.resolve()
_raw_app_data_dir = (os.environ.get("APP_DATA_DIR") or "").strip()
BASE_DIR = (
    Path(_raw_app_data_dir).expanduser().resolve()
    if _raw_app_data_dir
    else PROJECT_DIR
)
# Explicit alias for integrations that should describe this as data rather than
# source code. Existing modules continue to use BASE_DIR for compatibility.
DATA_DIR = BASE_DIR

WEBAPPS_DIR = BASE_DIR / "webapps"
VERSIONS_DIR = BASE_DIR / "versions"  # Historical version files storage
# 管理端外观图片与用户上传的原型完全隔离：它们不经过 /files/，也不进入
# WEBAPPS_DIR。暂存区和最终对象在同一文件系统，才能用 os.replace 原子发布。
THEME_ASSETS_DIR = BASE_DIR / "theme-assets"
THEME_ASSETS_STAGING_DIR = THEME_ASSETS_DIR / ".staging"
METADATA_FILE = BASE_DIR / "metadata.json"
USER_EVENTS_FILE = BASE_DIR / "user_events.json"
NOTIFICATIONS_FILE = BASE_DIR / "notifications.json"

# Server settings
HOST = "0.0.0.0"
# macOS 原生运行的局域网入口；绑定 80 需要相应权限。
PORT = 80

# Changelog file path (single source of truth for the version number)
CHANGELOG_FILE = BASE_DIR / "changelog.json"

# Fallback version when no changelog entries exist yet
DEFAULT_VERSION = "1.0.0"


def get_current_version() -> str:
    """
    Read the current system version from changelog.json (latest entry).
    changelog.json is the single source of truth. Changes share the current
    pending version until it is explicitly marked as released; the next change
    then opens one new patch version. Falls back to DEFAULT_VERSION when no
    changelog exists.
    """
    try:
        if CHANGELOG_FILE.exists():
            data = json.loads(CHANGELOG_FILE.read_text(encoding="utf-8"))
            recorded = data.get("last_recorded_version", "")
            if recorded:
                return recorded
            entries = data.get("entries", [])
            if entries:
                return entries[0].get("version", DEFAULT_VERSION)
    except (json.JSONDecodeError, IOError, OSError):
        pass
    return DEFAULT_VERSION


# Current system version (derived from changelog.json)
VERSION = get_current_version()

# Ensure runtime directories exist. Theme assets remain private until an
# authenticated route verifies a live metadata reference for their opaque ID.
WEBAPPS_DIR.mkdir(parents=True, exist_ok=True)
VERSIONS_DIR.mkdir(parents=True, exist_ok=True)
THEME_ASSETS_DIR.mkdir(parents=True, exist_ok=True)
THEME_ASSETS_STAGING_DIR.mkdir(parents=True, exist_ok=True)


# ── .env loading ─────────────────────────────────────────────────────────────

# .env remains next to the source tree. Container deployments inject secrets as
# process environment variables instead of putting a credentials file in /data.
ENV_FILE = PROJECT_DIR / ".env"


def _load_dotenv(path: Path = ENV_FILE) -> None:
    """
    Load KEY=VALUE pairs from `.env` into os.environ.

    Deliberately minimal (no python-dotenv dependency — the project keeps its
    runtime deps at flask + bcrypt). Real environment variables always win, so
    a shell export can override the file without editing it.

    Supported: blank lines, `#` comments, optional `export ` prefix,
    single/double quoted values. Malformed lines are skipped silently rather
    than crashing startup on a stray character.
    """
    try:
        if not path.exists():
            return
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if not key:
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            # Real env vars take precedence over the file
            os.environ.setdefault(key, value)
    except OSError:
        # An unreadable .env must not prevent the app (or changelog.py) from
        # starting; missing required values are caught by validate_auth_config().
        pass


_load_dotenv()


def _env(name: str, default: str = "") -> str:
    """Read an environment variable, trimming surrounding whitespace."""
    return (os.environ.get(name, default) or "").strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def _env_list(name: str, default: str = "") -> tuple:
    """Parse a comma-separated env var into a tuple of non-empty items."""
    raw = _env(name, default)
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _env_int(name: str, default: int) -> int:
    """
    Read an integer env var. A malformed value falls back to the default
    rather than crashing startup — these are all tuning knobs (timeouts,
    quotas), and a stray character in one of them should not take the service
    down. Security-critical values are never read through this helper.
    """
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


# ── Auth configuration ───────────────────────────────────────────────────────

# Deployment environment: "development" | "production".
# Controls the Secure cookie attribute and the allowed callback URL set.
DEPLOY_ENV = _env("DEPLOY_ENV", "development").lower()
IS_PRODUCTION = DEPLOY_ENV == "production"

# How the app resolves the caller's identity:
#   embedded — single process, no gateway. Identity comes ONLY from the session
#              cookie; every inbound X-Auth-* header is stripped and ignored.
#   gateway  — Nginx (or equivalent) terminates auth and injects X-Auth-*
#              headers. Trusted only when the peer address is in
#              TRUSTED_GATEWAY_IPS.
# Defaulting to "embedded" is the fail-safe choice: a missing/mistyped value
# must never make the app start trusting client-supplied identity headers.
AUTH_MODE = _env("AUTH_MODE", "embedded").lower() or "embedded"
VALID_AUTH_MODES = ("embedded", "gateway")

# Peer addresses allowed to supply X-Auth-* headers (gateway mode only).
TRUSTED_GATEWAY_IPS = _env_list("TRUSTED_GATEWAY_IPS", "127.0.0.1,::1")

# 允许提供 X-Forwarded-For 的对端地址。
#
# **默认为空，即完全不信任 XFF**。这是刻意的：XFF 是登录发码限流的键，无条件
# 信任它等于让限流形同虚设 —— 每个请求换一个头就是一个新的「IP」，一个人就能
# 打满全站当日发信配额，让所有人登不进去。
#
# 直连部署（当前形态）留空即正确：限流键退回 remote_addr，那是 TCP 对端地址，
# 伪造不了。放到 Nginx 后面时设成 Nginx 的地址（通常 127.0.0.1），此时才采信
# 它转发的 XFF —— 因为那条链上的第一段是 Nginx 自己写的，可信。
TRUSTED_PROXY_IPS = _env_list("TRUSTED_PROXY_IPS", "")

# 是否对改状态的请求校验 Origin / Sec-Fetch-Site（CSRF 防护）。
#
# 认证靠 Cookie，而服务端此前没有任何 CSRF 防护，全靠 SameSite=Lax。Lax 能挡住
# 纯跨站表单提交，但挡不住两种情形：同源的 XSS（embedded 形态下上传的原型就与
# 管理 API 同源），以及 gateway 双域名下的兄弟子域（same-site 不受 Lax 约束）。
#
# 判定是「宽松拒绝」：只有在请求**带了** Origin 且与本站不符时才拒。不带 Origin
# 的请求（curl、老浏览器、同源 GET）一律放行，避免误伤自动化脚本与运维工具。
CSRF_CHECK_ORIGIN = _env_bool("CSRF_CHECK_ORIGIN", True)

# Public origins. In embedded mode these are optional and fall back to the
# request's own origin; in gateway mode they are required for absolute
# preview URLs and cross-domain handoff.
ADMIN_ORIGIN = _env("ADMIN_ORIGIN").rstrip("/")
PREVIEW_ORIGIN = _env("PREVIEW_ORIGIN").rstrip("/")

# Emergency admin channel: username/password login that survives an outage of
# the mail provider. MUST bind to a loopback address only.
EMERGENCY_BIND = _env("EMERGENCY_BIND", "127.0.0.1:8099")
EMERGENCY_ENABLED = _env_bool("EMERGENCY_ENABLED", True)
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost", "[::1]")

# Embedded-mode mitigation: serve uploaded prototypes with a sandbox CSP so a
# malicious prototype cannot read the management session from the same origin.
#
# 默认关闭，这是权衡后的选择：`sandbox` 不带 allow-same-origin 会让原型页面进入
# 「不透明源」，页面里任何 localStorage / sessionStorage / document.cookie 访问都
# 抛 SecurityError，同源 fetch 也被当跨域拦掉 —— 结果是大量正常原型（尤其带
# JS 交互的）直接白屏或样式错乱。把看原型这个核心功能搞坏的缓解措施不该是默认值。
#
# 真正的隔离手段是 gateway 形态的双域名（管理域 / 预览域），那里不需要这个开关。
# 只有在确认自己的原型都不依赖同源存储、且必须在 embedded 形态下加固时才开启。
PREVIEW_SANDBOX = _env_bool("PREVIEW_SANDBOX", False)

# 后登录模式：开启后未登录访客可以浏览首页与项目列表，打开项目、上传等操作前
# 再登录。这里只是首次部署的初始默认值，管理员在「设置中心 → 运行策略」里保存
# 过之后以那里为准。默认关闭，保持「必须登录才能查看」的原有行为。
GUEST_BROWSE = _env_bool("GUEST_BROWSE", False)


# ── 邮件发信（SMTP）─────────────────────────────────────────────────────────
#
# 身份提供方从飞书换成邮箱验证码后，SMTP 成了登录链路上的唯一外部依赖：
# 发不出信就没人能登录。所以这几项在 validate_auth_config() 里是硬校验。
#
# SMTP_PASSWORD 对 163 邮箱而言是「客户端授权码」而不是邮箱登录密码，
# 需在邮箱设置里开启 SMTP 服务后单独生成。它只从环境变量 / .env 读，
# 不入代码库，也不出现在任何响应、日志、审计与错误页中。

SMTP_HOST = _env("SMTP_HOST")
SMTP_PORT = _env_int("SMTP_PORT", 465)
SMTP_USER = _env("SMTP_USER")
SMTP_PASSWORD = _env("SMTP_PASSWORD")
SMTP_FROM_NAME = _env("SMTP_FROM_NAME", "原型极速分享平台")


def _collect_smtp_accounts() -> tuple:
    """
    收集全部发件账号，**返回顺序即优先级**：主账号在前，备用依次在后。

    配置形态是编号后缀，而不是 `user:pass@host,user:pass@host` 这种拼接串：
    163 的客户端授权码里可能出现 `:` 或 `@`，拼接串的解析会有歧义，而一个
    解析错误的后果是「谁都登不进来」。编号后缀还有个好处 —— 现有部署的
    .env 一行都不用改就继续按单账号工作。

        SMTP_USER / SMTP_PASSWORD          主账号
        SMTP_USER_2 / SMTP_PASSWORD_2      备用账号
        SMTP_USER_3 / ...                  可继续追加

    host / port 默认继承主账号，也可以按编号单独覆盖（换服务商时用得上）。
    编号必须连续，遇到第一个缺失就停止扫描 —— 否则配错一个编号会静默漏掉
    后面所有账号，而这种「少了一个备用」的问题平时根本发现不了。
    """
    accounts = []
    if SMTP_USER and SMTP_PASSWORD:
        accounts.append({
            "user": SMTP_USER,
            "password": SMTP_PASSWORD,
            "host": SMTP_HOST,
            "port": SMTP_PORT,
        })
    index = 2
    while True:
        user = _env(f"SMTP_USER_{index}")
        password = _env(f"SMTP_PASSWORD_{index}")
        if not user or not password:
            break
        accounts.append({
            "user": user,
            "password": password,
            "host": _env(f"SMTP_HOST_{index}") or SMTP_HOST,
            "port": _env_int(f"SMTP_PORT_{index}", SMTP_PORT),
        })
        index += 1
    return tuple(accounts)


SMTP_ACCOUNTS = _collect_smtp_accounts()

# 单账号每日发信上限。
#
# 163 **没有公开**免费邮箱的日限额，它是动态的、与发件人信誉相关，所以这个值
# 只能是保守估计，不是真相。真正的兜底是把 163 的配额类拒信当作硬信号即时
# 停用该账号（见 mailer.classify_failure），两条机制并用：
#   - 计数器没跳但被拒 → 按拒信停用，不会硬撞
#   - 被拒之前计数器先跳 → 主动切备用，不去触碰它的阈值
SMTP_ACCOUNT_DAILY_LIMIT = _env_int("SMTP_ACCOUNT_DAILY_LIMIT", 150)

# 账号遇到临时故障（连不上、超时、4xx）后的停用时长。
#
# 这条不加会很难受：主账号挂掉之后，每个登录请求都要先吃满它的 15 秒超时才
# 轮到备用，用户侧等同于系统卡死。停用状态与配额一起持久化，进程重启不丢。
SMTP_ACCOUNT_COOLDOWN = _env_int("SMTP_ACCOUNT_COOLDOWN", 600)

# 连接与发送的整体超时。发信是在用户请求链路上同步做的，超时必须短于
# 前端的等待耐心；15 秒是权衡后的值。
SMTP_TIMEOUT = _env_int("SMTP_TIMEOUT", 15)

# 全站每日发信总量上限。163 免费邮箱的真实限额未公开，150 是保守估计，
# 用 server/check_smtp.py 实测后按观测值调整。
SMTP_DAILY_LIMIT = _env_int("SMTP_DAILY_LIMIT", 150)


# ── 账号与授权 ───────────────────────────────────────────────────────────────

# 内部邮箱域名。属于该列表的账号走 30 天自动续期，其余按外部账号处理。
# 留空是合法配置，效果是所有账号都按外部处理（有效期 7 天且不续期）。
INTERNAL_EMAIL_DOMAINS = tuple(
    d.lower().lstrip("@") for d in _env_list("INTERNAL_EMAIL_DOMAINS", "tojoy.com")
)

# 项目级授权的适用范围：
#   external — 只对外部账号生效，内部员工默认可读全部项目
#   all      — 对所有非管理员、非负责人的账号生效
# 默认 external：44 个项目 × 95 名内部员工逐项目审批不具备可运营性。
GRANT_SCOPE = _env("GRANT_SCOPE", "external").lower() or "external"
VALID_GRANT_SCOPES = ("external", "all")

# 账号有效期天数的**初始默认值**。生效值的真相来源是 metadata.json 里的
# _system_config_（见 server/system_config.py）—— 超管在「账号管理 → 有效期
# 设置」里改过一次之后，这两个变量就不再影响运行时。
#
# 上限 30 天，超出会在 system_config 里被收进区间：会话本身有 30 天的绝对
# 上限，配得更长也不会生效，只会让配置项的语义变得不诚实。
ACCOUNT_TTL_INTERNAL_DAYS = _env_int("ACCOUNT_TTL_INTERNAL_DAYS", 30)
ACCOUNT_TTL_EXTERNAL_DAYS = _env_int("ACCOUNT_TTL_EXTERNAL_DAYS", 7)

# 首个超级管理员的 bootstrap 白名单（逗号分隔的邮箱）。仅在管理员名单为空时
# 生效，名单一旦非空就完全忽略。另有 server/grant_admin.py 可从命令行任命。
BOOTSTRAP_SUPER_ADMIN_EMAILS = tuple(
    e.strip().lower() for e in _env_list("BOOTSTRAP_SUPER_ADMIN_EMAILS")
)


# ── 外部账号上传审核 ────────────────────────────────────────────────────────
#
# 开启后，非内部域名的账号上传新项目不会直接发布，而是进隔离区等超管审核。
# 这条开关默认开着 —— 关掉它意味着任何拿到外部账号的人都能往平台上放任意
# HTML，而 HTML 是可执行内容。
#
# 只管**新项目**：外部账号若已是某项目负责人（那是超管指定的，信任决定已经
# 做过），上传新版本仍走原路径。
EXTERNAL_UPLOAD_REVIEW = _env_bool("EXTERNAL_UPLOAD_REVIEW", True)

# 隔离区目录。**绝不能**放在 WEBAPPS_DIR 下面 —— 那里的内容会被 /files/
# 直接对外提供，未审内容一旦落进去就等于已发布。
PENDING_UPLOADS_DIR = BASE_DIR / "pending_uploads"

# 超管多少天不处理就自动拒绝。与审批令牌的有效期一致，避免出现「令牌还在但
# 记录已过期」或反过来的错配。
PENDING_UPLOAD_TTL_DAYS = _env_int("PENDING_UPLOAD_TTL_DAYS", 7)

# 单个用户在隔离区里最多同时挂多少条待审。
# 没有这道闸，一个外部账号可以把审核队列刷满、也能把磁盘写满。
PENDING_UPLOAD_MAX_PER_USER = _env_int("PENDING_UPLOAD_MAX_PER_USER", 5)


# ── 验证码与审批令牌的时效 ───────────────────────────────────────────────────
#
# 全部按「严格大于」判定过期：距签发正好 EMAIL_CODE_TTL 秒仍然有效。

EMAIL_CODE_TTL = 600              # 验证码有效期 10 分钟
EMAIL_CODE_COOLDOWN = 60          # 同一邮箱重复发码的冷却时间
EMAIL_CODE_MAX_ATTEMPTS = 5       # 连续输错次数上限
EMAIL_CODE_BLOCK_WINDOW = 900     # 达到上限后的封禁时长 15 分钟
EMAIL_PER_ADDRESS_DAILY = 10      # 单个邮箱每日最多收到的本系统邮件数
EMAIL_PER_IP_HOURLY = 20          # 单个来源 IP 每小时最多发起的发码请求数
GRANT_TOKEN_TTL = 7 * 24 * 60 * 60   # 审批令牌有效期 7 天


# HMAC key for signed credentials (handoff / project access tokens).
# In embedded mode a missing value is auto-generated and persisted by
# server/auth/signing.py so that already-issued credentials survive a restart.
AUTH_SIGNING_SECRET = _env("AUTH_SIGNING_SECRET")
AUTH_SECRET_FILE = BASE_DIR / ".auth_secret"

# Session storage (sessions / OAuth states / handoff credentials).
AUTH_SESSIONS_FILE = BASE_DIR / "auth_sessions.json"

# ── 项目列表的默认排序 ──────────────────────────────────────────────────────
#
# 「当前用户近 N 天访问该项目的次数」的聚合计数，见 server/access_stats.py。
# 单独一个文件而不放进 metadata.json：访问计数是高频写，而 metadata.json 的
# 每次写都是整文件原子写 + 跨进程锁，混在一起会让「打开一个原型」去和项目
# 编辑、账号续期抢同一把锁。
ACCESS_STATS_FILE = BASE_DIR / "access_stats.json"

# 统计窗口天数，按本地自然日算（含今天）。与账号有效期同样以 0 点为界，
# 两处对「一天」的理解保持一致。
RECENT_VIEW_DAYS = 3

# Session lifetimes, in seconds.
SESSION_IDLE_MAX = 7 * 24 * 60 * 60          # 604800 — sliding idle window
SESSION_ABSOLUTE_MAX = 30 * 24 * 60 * 60     # 2592000 — hard cap
SESSION_TOUCH_INTERVAL = 300                 # throttle last_seen_at writes
OAUTH_STATE_TTL = 10 * 60                    # OAuth state validity
HANDOFF_TTL = 60                             # cross-domain handoff credential
ACCESS_CREDENTIAL_TTL = 8 * 60 * 60          # project password access token
EMERGENCY_SESSION_TTL = 60 * 60              # fixed, never extended


def emergency_host_port() -> tuple:
    """Split EMERGENCY_BIND into (host, port). Port falls back to 8099."""
    raw = EMERGENCY_BIND.strip()
    if raw.startswith("["):                 # bracketed IPv6, e.g. [::1]:8099
        host, _, rest = raw.partition("]")
        host = host.lstrip("[")
        port = rest.lstrip(":") or "8099"
    else:
        host, _, port = raw.rpartition(":")
        if not host:                        # no colon at all — treat as host
            host, port = raw, "8099"
        port = port or "8099"
    try:
        return host, int(port)
    except ValueError:
        return host, 8099


def is_loopback_host(host: str) -> bool:
    return host.strip().lower() in LOOPBACK_HOSTS


class ConfigError(Exception):
    """Raised for a configuration problem that must stop startup."""


def validate_auth_config() -> None:
    """
    Validate auth configuration. Raises ConfigError on any fatal problem.

    Called from the app's startup path BEFORE binding a port, so a
    misconfiguration results in "nobody can log in" rather than "anyone can
    impersonate anyone". Never called at import time — command line tools such
    as changelog.py import this module without needing SMTP credentials.

    SMTP 三项是硬校验：邮箱验证码是唯一的登录方式，发不出信就没人能登录，
    这种情况必须在监听端口之前暴露出来，而不是等第一个用户点「获取验证码」。

    Error messages name the offending variable but never echo its value.
    """
    problems = []

    if AUTH_MODE not in VALID_AUTH_MODES:
        problems.append(
            f"AUTH_MODE 取值非法（应为 {' 或 '.join(VALID_AUTH_MODES)}）"
        )

    if not SMTP_HOST:
        problems.append("SMTP_HOST 未设置或为空")
    if not SMTP_USER:
        problems.append("SMTP_USER 未设置或为空")
    if not SMTP_PASSWORD:
        problems.append("SMTP_PASSWORD 未设置或为空")
    if not SMTP_ACCOUNTS:
        problems.append("没有可用的发件账号（至少需要 SMTP_USER + SMTP_PASSWORD）")
    else:
        # 同一个地址配两遍是无效的备用：它们共享 163 那一侧的同一个额度，
        # 切过去也一样被拒。启动时就点出来，别等线上发不出信才发现。
        seen = set()
        for account in SMTP_ACCOUNTS:
            addr = account["user"].lower()
            if addr in seen:
                problems.append("发件账号存在重复地址，备用账号必须是不同邮箱")
                break
            seen.add(addr)

    if GRANT_SCOPE not in VALID_GRANT_SCOPES:
        problems.append(
            f"GRANT_SCOPE 取值非法（应为 {' 或 '.join(VALID_GRANT_SCOPES)}）"
        )

    if AUTH_MODE == "gateway":
        if not TRUSTED_GATEWAY_IPS:
            problems.append("gateway 模式下 TRUSTED_GATEWAY_IPS 不能为空")
        if not ADMIN_ORIGIN:
            problems.append("gateway 模式下 ADMIN_ORIGIN 不能为空")
        if not PREVIEW_ORIGIN:
            problems.append("gateway 模式下 PREVIEW_ORIGIN 不能为空")
        if not AUTH_SIGNING_SECRET:
            problems.append("gateway 模式下 AUTH_SIGNING_SECRET 必须显式设置")

    if EMERGENCY_ENABLED:
        host, _port = emergency_host_port()
        if not is_loopback_host(host):
            problems.append(
                f"EMERGENCY_BIND 的监听地址必须是回环地址"
                f"（{'/'.join(LOOPBACK_HOSTS[:3])}），当前配置为 {host}"
            )

    if problems:
        raise ConfigError("；".join(problems))


def abort_on_invalid_auth_config() -> None:
    """Validate and terminate the process on failure, without binding a port."""
    try:
        validate_auth_config()
    except ConfigError as e:
        sys.stderr.write(
            "\n[启动终止] 认证配置有误，进程未监听任何端口。\n"
            f"  原因：{e}\n"
            f"  请检查环境变量或 {ENV_FILE}（可参考 .env.example）。\n\n"
        )
        raise SystemExit(1)
