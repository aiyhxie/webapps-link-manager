"""
运行期系统配置：管理员在后台能改、改完立即生效、重启不丢。

## 为什么需要这一层

原来账号有效期只有 `.env` 里的 `ACCOUNT_TTL_*` 一个来源，改一次要登服务器编辑
文件再重启进程。有效期是需要按人员流动情况随时调的运营参数，不是部署参数，
把它锁在 `.env` 里等于事实上不可调。

取值优先级：

    metadata.json 的 _system_config_  >  .env / 环境变量  >  代码默认值

`.env` 由此降级为「初始默认值」—— 管理员在界面上改过一次之后，那份配置就成为
真相来源，`.env` 不再影响运行时。这个方向是刻意的：反过来（每次启动用 .env
覆盖）会让界面上的修改在下一次重启后神秘消失。

## 为什么存在 metadata.json 里而不是单独开一个文件

`metadata._store` 已经提供原子写、自动备份、损坏自愈与跨进程文件锁。再开一个
存储就要把这四件事重新实现一遍，而系统配置的读写频次极低（读走缓存、写只在
管理员点保存时），完全不需要独立的存储。

## 上限为什么是 30 天

会话本身有 `SESSION_ABSOLUTE_MAX = 30 天` 的硬上限。把账号有效期配得比它还长
不会带来任何效果 —— 到第 30 天用户仍然要重新验一次邮箱验证码。把两者对齐，
配置项的语义才是诚实的：填 30 就是 30。
"""
import copy
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

_server_dir = Path(__file__).parent.resolve()
if str(_server_dir) not in sys.path:
    sys.path.insert(0, str(_server_dir))

import config
import metadata
import user_directory

CONFIG_KEY = "_system_config_"

KEY_TTL_INTERNAL = "account_ttl_internal_days"
KEY_TTL_EXTERNAL = "account_ttl_external_days"

# 有效期的取值区间。上限与 SESSION_ABSOLUTE_MAX（30 天）对齐，见模块头说明。
# 下限 1 天而不是 0：0 天意味着「配好的当天就全员失效」，那不是有效期设置，
# 那是全员停用，误填一个 0 就把所有人锁在门外，包括操作者自己。
TTL_MIN = 1
TTL_MAX = 30


def _clamp(value: int) -> int:
    return max(TTL_MIN, min(TTL_MAX, value))


def env_defaults() -> Dict[str, int]:
    """
    `.env` 提供的初始默认值，已收进合法区间。

    收进区间而不是原样返回：老部署的 `.env` 里可能写着 60，超过上限之后
    直接采用会让「上限 30」这条约束在没人改过配置的部署上根本不生效。
    """
    return {
        "internalDays": _clamp(int(config.ACCOUNT_TTL_INTERNAL_DAYS)),
        "externalDays": _clamp(int(config.ACCOUNT_TTL_EXTERNAL_DAYS)),
    }


def _read(meta: Dict[str, Any]) -> Dict[str, int]:
    """
    从一份已加载的 metadata 里解析有效期配置，缺失或非法则回退到 .env。

    逐项回退而不是整块回退：只写了一项的历史数据（或手工编辑过的文件）
    不该让另一项也失效。
    """
    defaults = env_defaults()
    bucket = meta.get(CONFIG_KEY)
    if not isinstance(bucket, dict):
        return defaults
    out = dict(defaults)
    for field, key in (("internalDays", KEY_TTL_INTERNAL),
                       ("externalDays", KEY_TTL_EXTERNAL)):
        raw = bucket.get(key)
        if isinstance(raw, bool):          # bool 是 int 的子类，得先挡掉
            continue
        if isinstance(raw, int) and TTL_MIN <= raw <= TTL_MAX:
            out[field] = raw
    return out


def get_account_ttl() -> Dict[str, int]:
    """当前生效的两类账号有效期天数。纯读，走 metadata 的无锁路径。"""
    return _read(metadata.load_metadata())


def account_ttl_days(account_kind: str) -> int:
    """按账号类型取有效期天数。这是 accounts.py 计算到期时间的唯一入口。"""
    ttl = get_account_ttl()
    return (ttl["internalDays"] if account_kind == "internal"
            else ttl["externalDays"])


def validate_ttl(raw: Any, label: str) -> Tuple[bool, str, int]:
    """
    校验单个天数取值，返回 (是否合法, 提示, 规整后的值)。

    非整数一律拒绝而不是尽力解析：这个值决定谁能登录，"12天" 这种输入
    应该让操作者看到明确的报错，不该被猜成 12。
    """
    if isinstance(raw, bool):
        return False, f"{label}必须是 {TTL_MIN}~{TTL_MAX} 之间的整数天", 0
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped.isdigit():
            return False, f"{label}必须是 {TTL_MIN}~{TTL_MAX} 之间的整数天", 0
        raw = int(stripped)
    if not isinstance(raw, int):
        return False, f"{label}必须是 {TTL_MIN}~{TTL_MAX} 之间的整数天", 0
    if raw < TTL_MIN or raw > TTL_MAX:
        return False, f"{label}只能在 {TTL_MIN}~{TTL_MAX} 天之间", 0
    return True, "", raw


def set_account_ttl(internal_days: Any,
                    external_days: Any) -> Tuple[bool, str, int, Dict[str, int]]:
    """
    写入两类账号的有效期天数，返回 (是否成功, 提示, 状态码, 生效值)。

    两项一起校验、一起写入：只改成功一项会留下「界面显示的和实际生效的不一致」
    的中间状态，而这种状态在有效期这种安全相关配置上很难被发现。

    **不在这里顺带重算各账号的到期时间** —— 那一步在 accounts 层做，需要遍历
    全部账号档案，属于账号的事，放这里会让配置模块反过来依赖账号模块。
    调用方（app.py 的路由）负责把两步串起来，两步在各自的事务里。
    """
    ok, message, internal = validate_ttl(internal_days, "内部账号有效期")
    if not ok:
        return False, message, 400, get_account_ttl()
    ok, message, external = validate_ttl(external_days, "外部账号有效期")
    if not ok:
        return False, message, 400, get_account_ttl()

    with metadata._store.transaction() as meta:
        bucket = user_directory._bucket(meta, CONFIG_KEY)
        bucket[KEY_TTL_INTERNAL] = internal
        bucket[KEY_TTL_EXTERNAL] = external

    return True, "已保存", 200, {"internalDays": internal,
                                 "externalDays": external}


def limits() -> Dict[str, int]:
    return {"minDays": TTL_MIN, "maxDays": TTL_MAX}


# ── 管理员运行策略 ───────────────────────────────────────────────────────────
#
# 此处管理的是运行中的业务规则，而不是容器如何启动：SMTP、签名密钥、数据目录、
# 网关信任边界与首次超管引导仍必须留在部署层。它们要么是秘密，要么在应用能读取
# metadata 之前就需要生效，放入普通后台表单会破坏启动或削弱安全边界。

RUNTIME_POLICY_SCHEMA_VERSION = 1
KEY_RUNTIME_POLICY = "runtime_policy"

# 输入上限既保证界面可运营，也避免把错误配置变成待审队列或 metadata 的膨胀来源。
INTERNAL_EMAIL_DOMAINS_MAX = 50
PENDING_UPLOAD_TTL_MIN = 1
PENDING_UPLOAD_TTL_MAX = 30
PENDING_UPLOAD_MAX_PER_USER_MIN = 1
PENDING_UPLOAD_MAX_PER_USER_MAX = 50

_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)


def _runtime_policy_request_cache() -> Optional[Dict[str, Any]]:
    """Return the current request's policy snapshot when Flask is available.

    授权列表会在一次请求中对许多项目重复调用 `has_access()`。不缓存会把一次
    页面渲染放大为数十次 metadata 文件读取；缓存只活到当前请求结束，因此保存
    后的下一次请求必然看到新值，也不会把进程内旧值长期当成真相来源。
    """
    try:
        from flask import g, has_request_context
        if not has_request_context():
            return None
        value = getattr(g, "_runtime_policy_snapshot", None)
        return copy.deepcopy(value) if isinstance(value, dict) else None
    except (ImportError, RuntimeError):
        return None


def _remember_runtime_policy(policy: Dict[str, Any]) -> None:
    """Refresh the current request cache after a successful policy write."""
    try:
        from flask import g, has_request_context
        if has_request_context():
            g._runtime_policy_snapshot = copy.deepcopy(policy)
    except (ImportError, RuntimeError):
        pass


def _normalize_internal_domains(raw: Any, *, strict: bool) -> Tuple[bool, str, list]:
    """Validate exact-match email domains used for the internal-account rule."""
    if not isinstance(raw, (list, tuple)):
        return False, "内部邮箱域名必须是域名列表", []
    if len(raw) > INTERNAL_EMAIL_DOMAINS_MAX:
        return False, f"内部邮箱域名最多可填写 {INTERNAL_EMAIL_DOMAINS_MAX} 个", []

    normalized = []
    for value in raw:
        if not isinstance(value, str):
            return False, "内部邮箱域名必须是文本", []
        domain = value.strip().lower().lstrip("@")
        if not domain or not _DOMAIN_RE.fullmatch(domain):
            if strict:
                return False, f"内部邮箱域名格式无效：{value[:80] or '空值'}", []
            continue
        if domain not in normalized:
            normalized.append(domain)
    return True, "", normalized


def _runtime_int(value: Any, label: str, minimum: int, maximum: int,
                 *, allow_string: bool = True) -> Tuple[bool, str, int]:
    """Validate one bounded integer; bool is rejected before Python treats it as int."""
    if isinstance(value, bool):
        return False, f"{label}必须是 {minimum}~{maximum} 之间的整数", 0
    if allow_string and isinstance(value, str):
        text = value.strip()
        if not text.isdigit():
            return False, f"{label}必须是 {minimum}~{maximum} 之间的整数", 0
        value = int(text)
    if not isinstance(value, int) or value < minimum or value > maximum:
        return False, f"{label}只能在 {minimum}~{maximum} 之间", 0
    return True, "", value


def runtime_policy_env_defaults() -> Dict[str, Any]:
    """Read safe, bounded first-run defaults from the legacy environment layer."""
    _ok, _message, domains = _normalize_internal_domains(
        getattr(config, "INTERNAL_EMAIL_DOMAINS", ()) or (), strict=False)
    scope = str(getattr(config, "GRANT_SCOPE", "external") or "external").lower()
    if scope not in getattr(config, "VALID_GRANT_SCOPES", ("external", "all")):
        scope = "external"

    def bounded(value: Any, minimum: int, maximum: int, fallback: int) -> int:
        ok, _message, result = _runtime_int(
            value, "环境默认值", minimum, maximum, allow_string=False)
        return result if ok else fallback

    return {
        "internalEmailDomains": domains,
        "grantScope": scope,
        "externalUploadReview": bool(
            getattr(config, "EXTERNAL_UPLOAD_REVIEW", True)),
        "pendingUploadTtlDays": bounded(
            getattr(config, "PENDING_UPLOAD_TTL_DAYS", 7),
            PENDING_UPLOAD_TTL_MIN, PENDING_UPLOAD_TTL_MAX, 7),
        "pendingUploadMaxPerUser": bounded(
            getattr(config, "PENDING_UPLOAD_MAX_PER_USER", 5),
            PENDING_UPLOAD_MAX_PER_USER_MIN,
            PENDING_UPLOAD_MAX_PER_USER_MAX, 5),
        "previewSandbox": bool(getattr(config, "PREVIEW_SANDBOX", False)),
        "guestBrowse": bool(getattr(config, "GUEST_BROWSE", False)),
    }


def runtime_policy_limits() -> Dict[str, Any]:
    """Public constraints consumed by the administrator settings form."""
    return {
        "maxInternalEmailDomains": INTERNAL_EMAIL_DOMAINS_MAX,
        "pendingUploadTtlDays": {
            "min": PENDING_UPLOAD_TTL_MIN,
            "max": PENDING_UPLOAD_TTL_MAX,
        },
        "pendingUploadMaxPerUser": {
            "min": PENDING_UPLOAD_MAX_PER_USER_MIN,
            "max": PENDING_UPLOAD_MAX_PER_USER_MAX,
        },
    }


def _merge_runtime_policy(raw: Any) -> Dict[str, Any]:
    """Merge one persisted policy object onto field-level environment defaults."""
    defaults = runtime_policy_env_defaults()
    merged: Dict[str, Any] = {
        "schemaVersion": RUNTIME_POLICY_SCHEMA_VERSION,
        "revision": 0,
        **copy.deepcopy(defaults),
        "updatedAt": "",
    }
    if not isinstance(raw, dict):
        return merged

    revision = raw.get("revision")
    if isinstance(revision, int) and not isinstance(revision, bool) and revision >= 0:
        merged["revision"] = revision
    updated_at = raw.get("updatedAt")
    if isinstance(updated_at, str):
        merged["updatedAt"] = updated_at[:64]

    ok, _message, domains = _normalize_internal_domains(
        raw.get("internalEmailDomains"), strict=False)
    if ok:
        merged["internalEmailDomains"] = domains

    scope = raw.get("grantScope")
    if isinstance(scope, str) and scope.lower() in getattr(
            config, "VALID_GRANT_SCOPES", ("external", "all")):
        merged["grantScope"] = scope.lower()

    for field in ("externalUploadReview", "previewSandbox", "guestBrowse"):
        if isinstance(raw.get(field), bool):
            merged[field] = raw[field]

    for field, label, minimum, maximum in (
        ("pendingUploadTtlDays", "待审保留期", PENDING_UPLOAD_TTL_MIN,
         PENDING_UPLOAD_TTL_MAX),
        ("pendingUploadMaxPerUser", "单用户待审上限",
         PENDING_UPLOAD_MAX_PER_USER_MIN, PENDING_UPLOAD_MAX_PER_USER_MAX),
    ):
        ok, _message, value = _runtime_int(
            raw.get(field), label, minimum, maximum, allow_string=False)
        if ok:
            merged[field] = value
    return merged


def get_runtime_policy() -> Dict[str, Any]:
    """Return the effective non-secret business policy for the current request."""
    cached = _runtime_policy_request_cache()
    if cached is not None:
        return cached
    meta = metadata.load_metadata()
    bucket = meta.get(CONFIG_KEY)
    raw = bucket.get(KEY_RUNTIME_POLICY) if isinstance(bucket, dict) else None
    policy = _merge_runtime_policy(raw)
    _remember_runtime_policy(policy)
    return copy.deepcopy(policy)


def _validate_runtime_policy(raw: Any) -> Tuple[bool, str, Dict[str, Any]]:
    """Validate a complete policy replacement before it reaches metadata."""
    if not isinstance(raw, dict):
        return False, "运行策略必须是对象", {}

    required = (
        "internalEmailDomains", "grantScope", "externalUploadReview",
        "pendingUploadTtlDays", "pendingUploadMaxPerUser", "previewSandbox",
        "guestBrowse",
    )
    missing = [field for field in required if field not in raw]
    if missing:
        return False, f"缺少运行策略字段：{', '.join(missing)}", {}

    ok, message, domains = _normalize_internal_domains(
        raw.get("internalEmailDomains"), strict=True)
    if not ok:
        return False, message, {}

    scope = raw.get("grantScope")
    if not isinstance(scope, str) or scope.lower() not in getattr(
            config, "VALID_GRANT_SCOPES", ("external", "all")):
        return False, "项目授权范围只能是 external 或 all", {}

    for field, label in (("externalUploadReview", "外部账号上传审核"),
                         ("previewSandbox", "原型 sandbox"),
                         ("guestBrowse", "后登录模式")):
        if not isinstance(raw.get(field), bool):
            return False, f"{label}必须是 true 或 false", {}

    ok, message, review_ttl = _runtime_int(
        raw.get("pendingUploadTtlDays"), "待审保留期",
        PENDING_UPLOAD_TTL_MIN, PENDING_UPLOAD_TTL_MAX)
    if not ok:
        return False, message, {}
    ok, message, queue_limit = _runtime_int(
        raw.get("pendingUploadMaxPerUser"), "单用户待审上限",
        PENDING_UPLOAD_MAX_PER_USER_MIN, PENDING_UPLOAD_MAX_PER_USER_MAX)
    if not ok:
        return False, message, {}

    return True, "", {
        "internalEmailDomains": domains,
        "grantScope": scope.lower(),
        "externalUploadReview": raw["externalUploadReview"],
        "pendingUploadTtlDays": review_ttl,
        "pendingUploadMaxPerUser": queue_limit,
        "previewSandbox": raw["previewSandbox"],
        "guestBrowse": raw["guestBrowse"],
    }


def set_runtime_policy(raw: Any, expected_revision: Any,
                       updated_by: str) -> Tuple[bool, str, int, Dict[str, Any]]:
    """Atomically replace the full policy with optimistic-concurrency protection."""
    current = get_runtime_policy()
    if (isinstance(expected_revision, bool) or not isinstance(expected_revision, int)
            or expected_revision < 0):
        return False, "expectedRevision 必须是非负整数", 400, current
    ok, message, normalized = _validate_runtime_policy(raw)
    if not ok:
        return False, message, 400, current

    with metadata._store.transaction() as meta:
        bucket = user_directory._bucket(meta, CONFIG_KEY)
        current = _merge_runtime_policy(bucket.get(KEY_RUNTIME_POLICY))
        if current["revision"] != expected_revision:
            return False, "运行策略已被其他管理员更新，请刷新后重试", 409, current
        stored = {
            "schemaVersion": RUNTIME_POLICY_SCHEMA_VERSION,
            "revision": current["revision"] + 1,
            **normalized,
            "updatedAt": datetime.now().isoformat(timespec="seconds"),
            # 保留给故障追溯，不随设置 API 下发，避免额外暴露操作者标识。
            "updatedBy": (updated_by or "")[:64],
        }
        bucket[KEY_RUNTIME_POLICY] = stored

    public = _merge_runtime_policy(stored)
    _remember_runtime_policy(public)
    return True, "已保存并立即生效", 200, public


def internal_email_domains() -> Tuple[str, ...]:
    """Current exact-match internal email domains; an empty set is safe fail-closed."""
    return tuple(get_runtime_policy()["internalEmailDomains"])


def is_internal_email(email: str) -> bool:
    """Whether an email's complete domain is currently classified as internal."""
    if not isinstance(email, str):
        return False
    _local, separator, domain = email.strip().lower().rpartition("@")
    return bool(separator and domain and domain in internal_email_domains())


def grant_scope() -> str:
    return str(get_runtime_policy()["grantScope"])


def external_upload_review_enabled() -> bool:
    return bool(get_runtime_policy()["externalUploadReview"])


def pending_upload_ttl_days() -> int:
    return int(get_runtime_policy()["pendingUploadTtlDays"])


def pending_upload_max_per_user() -> int:
    return int(get_runtime_policy()["pendingUploadMaxPerUser"])


def preview_sandbox_enabled() -> bool:
    return bool(get_runtime_policy()["previewSandbox"])


def guest_browse_enabled() -> bool:
    """
    后登录模式是否开启：未登录访客能否浏览首页与项目列表。

    这是身份门控每个未认证请求都会走的判断，读失败时**按关闭处理**（要求登录）。
    失败方向必须是收紧的那一侧：metadata 暂时读不到不该让访客看到更多东西。
    """
    try:
        return bool(get_runtime_policy().get("guestBrowse", False))
    except Exception:                            # noqa: BLE001 —— 见上方说明
        return False


# ── 运行时双主题 ─────────────────────────────────────────────────────────────

THEME_SCHEMA_VERSION = 4
KEY_THEME = "ui_theme"
_HEX_COLOR_RE = re.compile(r"^#([0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_RGB_COLOR_RE = re.compile(r"^(rgb|rgba)\((.*)\)$", re.IGNORECASE)
_INTEGER_CHANNEL_RE = re.compile(r"^(0|[1-9]\d{0,2})$")
_ALPHA_CHANNEL_RE = re.compile(r"^(0(?:\.\d+)?|1(?:\.0+)?)$")


# 主题图片的 ID、格式、尺寸和位置全部由服务端控制。文件字节由
# theme_assets.py 写入独立目录；这里仅保存不可执行的引用元数据。
#
# 三个槛位分两类定位能力：
# - logo：不支持定位，固定等比缩放到导航高度。
# - navAtmosphere：导航栏氛围图，展示区域有固定高度也有宽度，横纵向都需要控制。
# - uploadCardAtmosphere：上传新项目卡片背景，卡片高度不由图片决定，
#   纵向始终居中，只开放横向 left/center/right。
THEME_ASSET_SLOTS = (
    "logo",
    "navAtmosphere",
    "uploadCardAtmosphere",
)
_THEME_ASSET_SLOT_SET = frozenset(THEME_ASSET_SLOTS)
_THEME_POSITIONED_ASSET_SLOTS = frozenset({"navAtmosphere", "uploadCardAtmosphere"})
# 用户明确要求恢复：上传卡背景与导航栏氛围图一样，横纵向都可独立摆放。
_THEME_VERTICAL_POSITIONED_ASSET_SLOTS = frozenset({"navAtmosphere", "uploadCardAtmosphere"})
THEME_ASSET_POSITION_X_VALUES = ("left", "center", "right")
THEME_ASSET_POSITION_Y_VALUES = ("top", "center", "bottom")
_THEME_ASSET_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_THEME_ASSET_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
THEME_ASSET_MAX_BYTES = 5 * 1024 * 1024
THEME_ASSET_MAX_DIMENSION = 4096
THEME_ASSET_MAX_PIXELS = 16_000_000

# 展示比例：直接对应图片原始像素尺寸的百分比缩放（100 = 原始像素尺寸，
# 50 = 缩小一半，200 =放大两倍），不再是相对展示区域的相对值 —— 相对区域的
# 旧模型在图片本就小于展示区域时会出现「拖动滑块视觉上毫无变化」的死区（区域
# 上限本就大于图片，滑块在很大一段区间内都夹不到真实约束）。改成绝对像素比例
# 后任何拖动都会立即反映到渲染尺寸，超出展示区域的部分由容器的 overflow:hidden
# 裁切，允许用户主动放大裁切构图。THEME_ASSET_DEFAULT_SCALE 仅作为持久化数据
# 缺失/损坏时的保底回退，真正的「初始值」由前端在上传时按图片与展示区域算出
# 的等比适配比例显式提交，不依赖这个常量。
THEME_ASSET_SCALE_MIN = 0
THEME_ASSET_SCALE_MAX = 200
THEME_ASSET_DEFAULT_SCALE = 100


def _parse_color(value: Any) -> Optional[Tuple[int, int, int, float]]:
    """Parse the limited theme color grammar; arbitrary CSS is never accepted."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    hex_match = _HEX_COLOR_RE.fullmatch(text)
    if hex_match:
        hex_value = hex_match.group(1)
        if len(hex_value) in (3, 4):
            hex_value = "".join(channel * 2 for channel in hex_value)
        has_alpha = len(hex_value) == 8
        return (
            int(hex_value[0:2], 16),
            int(hex_value[2:4], 16),
            int(hex_value[4:6], 16),
            int(hex_value[6:8], 16) / 255 if has_alpha else 1.0,
        )

    rgb_match = _RGB_COLOR_RE.fullmatch(text)
    if not rgb_match:
        return None
    channels = [channel.strip() for channel in rgb_match.group(2).split(",")]
    expects_alpha = rgb_match.group(1).lower() == "rgba"
    if len(channels) != (4 if expects_alpha else 3):
        return None
    if not all(_INTEGER_CHANNEL_RE.fullmatch(channel) for channel in channels[:3]):
        return None
    rgb = [int(channel) for channel in channels[:3]]
    if any(channel > 255 for channel in rgb):
        return None
    if expects_alpha and not _ALPHA_CHANNEL_RE.fullmatch(channels[3]):
        return None
    return rgb[0], rgb[1], rgb[2], float(channels[3]) if expects_alpha else 1.0


def _serialize_color(color: Tuple[int, int, int, float]) -> str:
    r, g, b, alpha = color
    rgb = f"#{round(r):02x}{round(g):02x}{round(b):02x}"
    if alpha >= 1:
        return rgb
    return f"{rgb}{round(max(0.0, min(1.0, alpha)) * 255):02x}"


def _normalize_color(value: Any) -> Optional[str]:
    parsed = _parse_color(value)
    return _serialize_color(parsed) if parsed else None


_COLOR_FIELDS = (
    "primary", "pageBg", "headerBg", "siderBg", "cardBg", "elevatedBg",
    "inputBg", "textPrimary", "textSecondary", "textTertiary", "border",
    "split", "accentSoft", "accentStrong", "urlText", "urlBg", "cardTitle",
    "cardMeta", "versionChipBg", "versionChipText", "textOnBrand",
    "headerTitleColor",
)
_ARRAY_FIELDS = ("introGradientColors", "streamerColors", "headerGlowColors")

DEFAULT_THEME = {
    "schemaVersion": THEME_SCHEMA_VERSION,
    "revision": 0,
    "light": {
        "primary": "#1677ff", "pageBg": "#f4f6fb", "headerBg": "#ffffff",
        "siderBg": "#ffffff", "cardBg": "#ffffff", "elevatedBg": "#ffffff",
        "inputBg": "#f4f6fb", "textPrimary": "#141414", "textSecondary": "#595959",
        "textTertiary": "#808080", "border": "#d9d9d9", "split": "#f0f0f0",
        "accentSoft": "#e6f4ff", "accentStrong": "#4096ff",
        "urlText": "#33333380", "urlBg": "#f3f8ff", "cardTitle": "#333333",
        "cardMeta": "#595959", "versionChipBg": "#f4f6fb",
        "versionChipText": "#595959", "textOnBrand": "#ffffff",
        "headerTitleColor": "#141414",
        "introGradientColors": ["#6366f1", "#ec4899", "#8b5cf6", "#312e81"],
        "streamerColors": ["#03a9f4", "#f441a5", "#ffeb3b", "#09a8f4"],
        "headerGlowColors": ["#0958d9", "#4096ff"],
        "cardRadius": 12, "controlRadius": 8, "shadowStrength": 0.14, "streamerSpeed": 4,
    },
    "dark": {
        "primary": "#4f7cff", "pageBg": "#060d1d", "headerBg": "#0f1835",
        "siderBg": "#0f1835", "cardBg": "#142141", "elevatedBg": "#192442",
        "inputBg": "#192442", "textPrimary": "#f5f7ff", "textSecondary": "#aab3c2",
        "textTertiary": "#7f8da8", "border": "#303e63", "split": "#243255",
        "accentSoft": "#203056", "accentStrong": "#4f7cff",
        "urlText": "#c7d2e580", "urlBg": "#213057", "cardTitle": "#f5f7ff",
        "cardMeta": "#7f8da8", "versionChipBg": "#203056",
        "versionChipText": "#aab3c2", "textOnBrand": "#ffffff",
        "headerTitleColor": "#f5f7ff",
        "introGradientColors": ["#4f7cff", "#2dd4ff", "#273c6e", "#0f1b3a"],
        "streamerColors": ["#03a9f4", "#f441a5", "#ffeb3b", "#09a8f4"],
        "headerGlowColors": ["#4f7cff", "#2dd4ff"],
        "cardRadius": 12, "controlRadius": 8, "shadowStrength": 0.5, "streamerSpeed": 4,
    },
}


def _merge_theme(raw: Any) -> Dict[str, Any]:
    """把存量配置安全合并到代码默认值，损坏字段逐项回退。"""
    out = copy.deepcopy(DEFAULT_THEME)
    if not isinstance(raw, dict):
        return out
    raw_schema = raw.get("schemaVersion", 1)
    if (isinstance(raw_schema, bool) or not isinstance(raw_schema, int)
            or raw_schema < 1):
        raw_schema = 1
    revision = raw.get("revision")
    if isinstance(revision, int) and not isinstance(revision, bool) and revision >= 0:
        out["revision"] = revision
    for mode in ("light", "dark"):
        source = raw.get(mode)
        if not isinstance(source, dict):
            continue
        for field in _COLOR_FIELDS:
            normalized = _normalize_color(source.get(field))
            if normalized:
                if (mode == "dark" and field == "urlText"
                        and raw_schema < 2 and normalized == "#c7d2e5"):
                    normalized = DEFAULT_THEME["dark"]["urlText"]
                out[mode][field] = normalized
        for field in _ARRAY_FIELDS:
            value = source.get(field)
            expected = 2 if field == "headerGlowColors" else 4
            normalized = [_normalize_color(item) for item in value] if isinstance(value, list) else []
            if len(normalized) == expected and all(normalized):
                out[mode][field] = normalized
        radius = source.get("cardRadius")
        valid_radius = (
            isinstance(radius, int) and not isinstance(radius, bool)
            and 4 <= radius <= 24
        )
        if valid_radius:
            out[mode]["cardRadius"] = radius
        control_radius = source.get("controlRadius")
        if (isinstance(control_radius, int) and not isinstance(control_radius, bool)
                and 4 <= control_radius <= 24):
            out[mode]["controlRadius"] = control_radius
        elif raw_schema < 3 and valid_radius:
            out[mode]["controlRadius"] = radius
        strength = source.get("shadowStrength")
        if (isinstance(strength, (int, float)) and not isinstance(strength, bool)
                and 0 <= strength <= 1):
            out[mode]["shadowStrength"] = round(float(strength), 2)
        speed = source.get("streamerSpeed")
        if (isinstance(speed, (int, float)) and not isinstance(speed, bool)
                and 1 <= speed <= 12):
            out[mode]["streamerSpeed"] = round(float(speed), 1)
    out["updatedAt"] = str(raw.get("updatedAt", ""))[:32]
    out["updatedBy"] = str(raw.get("updatedBy", ""))[:64]
    return out


def is_theme_asset_slot(slot: Any) -> bool:
    return isinstance(slot, str) and slot in _THEME_ASSET_SLOT_SET


def _is_valid_theme_asset_id(asset_id: Any) -> bool:
    return isinstance(asset_id, str) and bool(_THEME_ASSET_ID_RE.fullmatch(asset_id))


def _is_valid_theme_asset_dimension(value: Any) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)
            and 1 <= value <= THEME_ASSET_MAX_DIMENSION)


def _empty_theme_assets() -> Dict[str, Any]:
    return {slot: None for slot in THEME_ASSET_SLOTS}


def _is_valid_theme_asset_scale(value: Any) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)
            and THEME_ASSET_SCALE_MIN <= value <= THEME_ASSET_SCALE_MAX)


def _normalize_theme_asset(slot: str, raw: Any) -> Optional[Dict[str, Any]]:
    if slot not in _THEME_ASSET_SLOT_SET or not isinstance(raw, dict):
        return None
    asset_id = raw.get("id")
    width = raw.get("width")
    height = raw.get("height")
    byte_count = raw.get("bytes")
    sha256 = raw.get("sha256")
    if (not _is_valid_theme_asset_id(asset_id)
            or not _is_valid_theme_asset_dimension(width)
            or not _is_valid_theme_asset_dimension(height)
            or width * height > THEME_ASSET_MAX_PIXELS
            or isinstance(byte_count, bool) or not isinstance(byte_count, int)
            or byte_count < 1 or byte_count > THEME_ASSET_MAX_BYTES
            or not isinstance(sha256, str)
            or not _THEME_ASSET_SHA256_RE.fullmatch(sha256)):
        return None
    asset = {
        "id": asset_id,
        "mime": "image/webp",
        "width": width,
        "height": height,
        "bytes": byte_count,
        "sha256": sha256,
        "updatedAt": _theme_text(raw.get("updatedAt"), 32),
    }
    if slot in _THEME_POSITIONED_ASSET_SLOTS:
        horizontal = raw.get("positionX")
        asset["positionX"] = horizontal if horizontal in THEME_ASSET_POSITION_X_VALUES else "center"
        scale = raw.get("scale")
        asset["scale"] = scale if _is_valid_theme_asset_scale(scale) else THEME_ASSET_DEFAULT_SCALE
    if slot in _THEME_VERTICAL_POSITIONED_ASSET_SLOTS:
        vertical = raw.get("positionY")
        asset["positionY"] = vertical if vertical in THEME_ASSET_POSITION_Y_VALUES else "center"
    return asset


def _normalize_theme_assets(raw: Any) -> Dict[str, Any]:
    source = raw if isinstance(raw, dict) else {}
    return {
        slot: _normalize_theme_asset(slot, source.get(slot))
        for slot in THEME_ASSET_SLOTS
    }


def build_theme_asset_reference(slot: Any, asset_id: Any, image: Any,
                                position_x: Any = None,
                                position_y: Any = None,
                                scale: Any = None) -> Tuple[bool, str, Dict[str, Any]]:
    """把可信解码器给出的输出元数据再收窄成可持久化的固定资源引用。"""
    if not is_theme_asset_slot(slot):
        return False, "外观资源槽位不存在", {}
    if not isinstance(image, dict):
        return False, "图片元数据无效", {}
    candidate = {
        "id": asset_id,
        "mime": "image/webp",
        "width": image.get("width"),
        "height": image.get("height"),
        "bytes": image.get("bytes"),
        "sha256": image.get("sha256"),
        "updatedAt": _theme_timestamp(),
    }
    if slot in _THEME_POSITIONED_ASSET_SLOTS:
        if position_x not in THEME_ASSET_POSITION_X_VALUES:
            return False, "横向展示方式只能是 left、center 或 right", {}
        candidate["positionX"] = position_x
        # 首次上传未显式指定缩放比例时按 100%（原始尺寸）计算，而不是拒绝请求：
        # 缩放是可选的展示调整项，不该成为上传流程的必填前置条件。
        candidate["scale"] = THEME_ASSET_DEFAULT_SCALE if scale is None else scale
        if not _is_valid_theme_asset_scale(candidate["scale"]):
            return False, f"展示比例必须是 {THEME_ASSET_SCALE_MIN}~{THEME_ASSET_SCALE_MAX} 之间的整数", {}
    if slot in _THEME_VERTICAL_POSITIONED_ASSET_SLOTS:
        if position_y not in THEME_ASSET_POSITION_Y_VALUES:
            return False, "纵向展示方式只能是 top、center 或 bottom", {}
        candidate["positionY"] = position_y
    normalized = _normalize_theme_asset(slot, candidate)
    if normalized is None:
        return False, "图片资源元数据无效", {}
    return True, "", normalized


THEME_SCHEME_CATALOG_SCHEMA_VERSION = 1
KEY_THEME_SCHEMES = "ui_theme_schemes"
DEFAULT_THEME_SCHEME_ID = "default"
DEFAULT_THEME_SCHEME_NAME = "默认外观方案"
THEME_SCHEME_MAX = 20
THEME_SCHEME_NAME_MAX_LENGTH = 40
_THEME_SCHEME_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


def _theme_timestamp() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _theme_text(value: Any, limit: int = 64) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _validate_theme_scheme_name(value: Any) -> Tuple[bool, str, str]:
    """Validate a human-facing catalog name without treating it as an identifier."""
    if not isinstance(value, str):
        return False, "方案名称必须是文本", ""
    name = " ".join(value.strip().split())
    if not name:
        return False, "方案名称不能为空", ""
    if len(name) > THEME_SCHEME_NAME_MAX_LENGTH:
        return False, f"方案名称最多 {THEME_SCHEME_NAME_MAX_LENGTH} 个字符", ""
    if any(ord(char) < 32 for char in name):
        return False, "方案名称不能包含控制字符", ""
    return True, "", name


def _theme_scheme_settings(raw: Any, revision: int) -> Dict[str, Any]:
    settings = _merge_theme(raw)
    settings["schemaVersion"] = THEME_SCHEMA_VERSION
    settings["revision"] = revision
    return settings


def _theme_catalog_from_legacy(raw: Any) -> Dict[str, Any]:
    """首次迁移时保留旧配色，并给默认方案建立全部空资源槽。"""
    legacy = _merge_theme(raw)
    revision = legacy["revision"]
    created_at = _theme_text(legacy.get("updatedAt"), 32)
    created_by = _theme_text(legacy.get("updatedBy"), 64)
    return {
        "schemaVersion": THEME_SCHEME_CATALOG_SCHEMA_VERSION,
        "revision": revision,
        "activeSchemeId": DEFAULT_THEME_SCHEME_ID,
        "schemes": [{
            "id": DEFAULT_THEME_SCHEME_ID,
            "name": DEFAULT_THEME_SCHEME_NAME,
            "settings": _theme_scheme_settings(legacy, revision),
            # 内置 Logo 由前端在该槽为空时回退，迁移不复制框架文件。
            "assets": _empty_theme_assets(),
            "createdAt": created_at,
            "createdBy": created_by,
            "updatedAt": created_at,
            "updatedBy": created_by,
        }],
        "updatedAt": created_at,
        "updatedBy": created_by,
    }


def _normalize_theme_catalog(raw: Any) -> Optional[Dict[str, Any]]:
    """兼容 catalog schema v1，并为早期方案补上受控的空资源槽。"""
    if not isinstance(raw, dict):
        return None
    schema = raw.get("schemaVersion")
    if (isinstance(schema, bool) or not isinstance(schema, int)
            or schema != THEME_SCHEME_CATALOG_SCHEMA_VERSION):
        return None
    revision = raw.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        return None
    source_schemes = raw.get("schemes")
    if not isinstance(source_schemes, list):
        return None

    schemes = []
    seen_ids = set()
    seen_names = set()
    for source in source_schemes:
        if len(schemes) >= THEME_SCHEME_MAX or not isinstance(source, dict):
            break
        scheme_id = source.get("id")
        if (not isinstance(scheme_id, str)
                or not _THEME_SCHEME_ID_RE.fullmatch(scheme_id)
                or scheme_id in seen_ids):
            continue
        ok, _message, name = _validate_theme_scheme_name(source.get("name"))
        if not ok or name.casefold() in seen_names:
            continue
        schemes.append({
            "id": scheme_id,
            "name": name,
            "settings": _theme_scheme_settings(source.get("settings"), revision),
            "assets": _normalize_theme_assets(source.get("assets")),
            "createdAt": _theme_text(source.get("createdAt"), 32),
            "createdBy": _theme_text(source.get("createdBy"), 64),
            "updatedAt": _theme_text(source.get("updatedAt"), 32),
            "updatedBy": _theme_text(source.get("updatedBy"), 64),
        })
        seen_ids.add(scheme_id)
        seen_names.add(name.casefold())

    if not schemes:
        return None
    active_scheme_id = raw.get("activeSchemeId")
    if active_scheme_id not in seen_ids:
        active_scheme_id = schemes[0]["id"]
    return {
        "schemaVersion": THEME_SCHEME_CATALOG_SCHEMA_VERSION,
        "revision": revision,
        "activeSchemeId": active_scheme_id,
        "schemes": schemes,
        "updatedAt": _theme_text(raw.get("updatedAt"), 32),
        "updatedBy": _theme_text(raw.get("updatedBy"), 64),
    }


def _theme_catalog_from_bucket(bucket: Dict[str, Any]) -> Dict[str, Any]:
    catalog = _normalize_theme_catalog(bucket.get(KEY_THEME_SCHEMES))
    return catalog if catalog is not None else _theme_catalog_from_legacy(bucket.get(KEY_THEME))


def _active_theme_scheme(catalog: Dict[str, Any]) -> Dict[str, Any]:
    active_id = catalog["activeSchemeId"]
    for scheme in catalog["schemes"]:
        if scheme["id"] == active_id:
            return scheme
    return catalog["schemes"][0]


def _active_theme_settings(catalog: Dict[str, Any]) -> Dict[str, Any]:
    return _theme_scheme_settings(_active_theme_scheme(catalog)["settings"],
                                  catalog["revision"])


def _public_theme_assets(scheme: Dict[str, Any]) -> Dict[str, Any]:
    public = _empty_theme_assets()
    assets = _normalize_theme_assets(scheme.get("assets"))
    for slot, asset in assets.items():
        if asset is None:
            continue
        item = {
            "id": asset["id"],
            "url": f"/api/theme-assets/{scheme['id']}/{slot}/{asset['id']}",
            "width": asset["width"],
            "height": asset["height"],
        }
        if slot in _THEME_POSITIONED_ASSET_SLOTS:
            item["positionX"] = asset["positionX"]
            item["scale"] = asset["scale"]
        if slot in _THEME_VERTICAL_POSITIONED_ASSET_SLOTS:
            item["positionY"] = asset["positionY"]
        public[slot] = item
    return public


def _active_theme_payload(catalog: Dict[str, Any]) -> Dict[str, Any]:
    scheme = _active_theme_scheme(catalog)
    settings = _theme_scheme_settings(scheme["settings"], catalog["revision"])
    settings["schemeId"] = scheme["id"]
    settings["assets"] = _public_theme_assets(scheme)
    return settings


def _public_theme_scheme(scheme: Dict[str, Any], revision: int) -> Dict[str, Any]:
    settings = _theme_scheme_settings(scheme["settings"], revision)
    settings.pop("updatedBy", None)
    return {
        "id": scheme["id"],
        "name": scheme["name"],
        "settings": settings,
        "assets": _public_theme_assets(scheme),
        "createdAt": scheme["createdAt"],
        "updatedAt": scheme["updatedAt"],
    }


def _public_theme_catalog(catalog: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "schemaVersion": THEME_SCHEME_CATALOG_SCHEMA_VERSION,
        "revision": catalog["revision"],
        "activeSchemeId": catalog["activeSchemeId"],
        "schemes": [
            _public_theme_scheme(scheme, catalog["revision"])
            for scheme in catalog["schemes"]
        ],
        "updatedAt": catalog["updatedAt"],
    }


def _find_theme_scheme(catalog: Dict[str, Any], scheme_id: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(scheme_id, str):
        return None
    for scheme in catalog["schemes"]:
        if scheme["id"] == scheme_id:
            return scheme
    return None


def _catalog_name_is_available(catalog: Dict[str, Any], name: str,
                               except_id: Optional[str] = None) -> bool:
    wanted = name.casefold()
    return all(
        scheme["id"] == except_id or scheme["name"].casefold() != wanted
        for scheme in catalog["schemes"]
    )


def _next_theme_scheme_id(catalog: Dict[str, Any]) -> str:
    existing = {scheme["id"] for scheme in catalog["schemes"]}
    base = datetime.now().strftime("scheme-%Y%m%d%H%M%S%f")
    candidate = base
    index = 2
    while candidate in existing:
        candidate = f"{base}-{index}"
        index += 1
    return candidate


def _commit_theme_catalog(bucket: Dict[str, Any], catalog: Dict[str, Any],
                          updated_by: str, changed_scheme_ids: tuple = ()) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """在 metadata 同一事务中推进 CAS，并保留旧 ui_theme 投影。"""
    now = _theme_timestamp()
    next_revision = catalog["revision"] + 1
    changed = set(changed_scheme_ids)
    catalog["schemaVersion"] = THEME_SCHEME_CATALOG_SCHEMA_VERSION
    catalog["revision"] = next_revision
    catalog["updatedAt"] = now
    catalog["updatedBy"] = (updated_by or "")[:64]
    for scheme in catalog["schemes"]:
        settings = _theme_scheme_settings(scheme["settings"], next_revision)
        scheme["assets"] = _normalize_theme_assets(scheme.get("assets"))
        if scheme["id"] in changed:
            settings["updatedAt"] = now
            settings["updatedBy"] = (updated_by or "")[:64]
            scheme["updatedAt"] = now
            scheme["updatedBy"] = (updated_by or "")[:64]
        scheme["settings"] = settings
    active = _active_theme_settings(catalog)
    bucket[KEY_THEME_SCHEMES] = copy.deepcopy(catalog)
    bucket[KEY_THEME] = copy.deepcopy(active)
    return catalog, active


def get_theme_settings() -> Dict[str, Any]:
    """读取活跃方案，并附加只含受控 URL 的当前主题资源。"""
    meta = metadata.load_metadata()
    bucket = meta.get(CONFIG_KEY)
    if not isinstance(bucket, dict):
        legacy = _merge_theme(None)
        legacy["schemeId"] = DEFAULT_THEME_SCHEME_ID
        legacy["assets"] = _empty_theme_assets()
        return legacy
    catalog = _normalize_theme_catalog(bucket.get(KEY_THEME_SCHEMES))
    if catalog is not None:
        return _active_theme_payload(catalog)
    legacy = _merge_theme(bucket.get(KEY_THEME))
    legacy["schemeId"] = DEFAULT_THEME_SCHEME_ID
    legacy["assets"] = _empty_theme_assets()
    return legacy


def get_theme_scheme_catalog() -> Dict[str, Any]:
    """首次管理读取时，把旧单主题迁移成携带空资源槽的默认方案。"""
    with metadata._store.transaction() as meta:
        bucket = user_directory._bucket(meta, CONFIG_KEY)
        catalog = _normalize_theme_catalog(bucket.get(KEY_THEME_SCHEMES))
        if catalog is None:
            catalog = _theme_catalog_from_legacy(bucket.get(KEY_THEME))
            bucket[KEY_THEME_SCHEMES] = copy.deepcopy(catalog)
            bucket[KEY_THEME] = copy.deepcopy(_active_theme_settings(catalog))
        return _public_theme_catalog(catalog)


def _validate_theme_payload(raw: Any) -> Tuple[bool, str, Dict[str, Any]]:
    if not isinstance(raw, dict):
        return False, "主题配置格式错误", {}
    return True, "", _merge_theme(raw)


def _valid_theme_revision(value: Any) -> bool:
    return (not isinstance(value, bool) and isinstance(value, int) and value >= 0)


def _theme_catalog_error(message: str, status: int) -> Tuple[bool, str, int, Dict[str, Any]]:
    return False, message, status, get_theme_scheme_catalog()


def _theme_catalog_error_with_assets(message: str, status: int) -> Tuple[bool, str, int, Dict[str, Any], tuple]:
    ok, current_message, current_status, catalog = _theme_catalog_error(message, status)
    return ok, current_message, current_status, catalog, ()


def create_theme_scheme(name: Any, copy_from_id: Any, expected_revision: Any,
                        updated_by: str) -> Tuple[bool, str, int, Dict[str, Any]]:
    if not _valid_theme_revision(expected_revision):
        return _theme_catalog_error("expectedRevision 必须是非负整数", 400)
    ok, message, normalized_name = _validate_theme_scheme_name(name)
    if not ok:
        return _theme_catalog_error(message, 400)
    with metadata._store.transaction() as meta:
        bucket = user_directory._bucket(meta, CONFIG_KEY)
        catalog = _theme_catalog_from_bucket(bucket)
        if catalog["revision"] != expected_revision:
            return False, "外观方案已被其他管理员更新，请重新载入后再试", 409, _public_theme_catalog(catalog)
        if len(catalog["schemes"]) >= THEME_SCHEME_MAX:
            return False, f"最多保存 {THEME_SCHEME_MAX} 套外观方案", 400, _public_theme_catalog(catalog)
        if not _catalog_name_is_available(catalog, normalized_name):
            return False, "已存在同名外观方案", 400, _public_theme_catalog(catalog)
        source = _find_theme_scheme(catalog, copy_from_id) or _active_theme_scheme(catalog)
        now = _theme_timestamp()
        new_scheme = {
            "id": _next_theme_scheme_id(catalog),
            "name": normalized_name,
            "settings": copy.deepcopy(source["settings"]),
            # 禁止复用源方案图片引用；新方案要上传自己的资源，删除不会互相影响。
            "assets": _empty_theme_assets(),
            "createdAt": now,
            "createdBy": (updated_by or "")[:64],
            "updatedAt": now,
            "updatedBy": (updated_by or "")[:64],
        }
        catalog["schemes"].append(new_scheme)
        catalog, _active = _commit_theme_catalog(bucket, catalog, updated_by, (new_scheme["id"],))
    return True, "外观方案已创建", 200, _public_theme_catalog(catalog)


def rename_theme_scheme(scheme_id: Any, name: Any, expected_revision: Any,
                        updated_by: str) -> Tuple[bool, str, int, Dict[str, Any]]:
    if not _valid_theme_revision(expected_revision):
        return _theme_catalog_error("expectedRevision 必须是非负整数", 400)
    ok, message, normalized_name = _validate_theme_scheme_name(name)
    if not ok:
        return _theme_catalog_error(message, 400)
    with metadata._store.transaction() as meta:
        bucket = user_directory._bucket(meta, CONFIG_KEY)
        catalog = _theme_catalog_from_bucket(bucket)
        if catalog["revision"] != expected_revision:
            return False, "外观方案已被其他管理员更新，请重新载入后再试", 409, _public_theme_catalog(catalog)
        scheme = _find_theme_scheme(catalog, scheme_id)
        if scheme is None:
            return False, "外观方案不存在", 404, _public_theme_catalog(catalog)
        if not _catalog_name_is_available(catalog, normalized_name, scheme["id"]):
            return False, "已存在同名外观方案", 400, _public_theme_catalog(catalog)
        scheme["name"] = normalized_name
        catalog, _active = _commit_theme_catalog(bucket, catalog, updated_by, (scheme["id"],))
    return True, "外观方案名称已保存", 200, _public_theme_catalog(catalog)


def update_theme_scheme_settings(scheme_id: Any, raw: Any, expected_revision: Any,
                                 updated_by: str) -> Tuple[bool, str, int, Dict[str, Any]]:
    if not _valid_theme_revision(expected_revision):
        return _theme_catalog_error("expectedRevision 必须是非负整数", 400)
    ok, message, normalized = _validate_theme_payload(raw)
    if not ok:
        return _theme_catalog_error(message, 400)
    with metadata._store.transaction() as meta:
        bucket = user_directory._bucket(meta, CONFIG_KEY)
        catalog = _theme_catalog_from_bucket(bucket)
        if catalog["revision"] != expected_revision:
            return False, "外观方案已被其他管理员更新，请重新载入后再试", 409, _public_theme_catalog(catalog)
        scheme = _find_theme_scheme(catalog, scheme_id)
        if scheme is None:
            return False, "外观方案不存在", 404, _public_theme_catalog(catalog)
        scheme["settings"] = normalized
        catalog, _active = _commit_theme_catalog(bucket, catalog, updated_by, (scheme["id"],))
    return True, "外观方案已保存", 200, _public_theme_catalog(catalog)


def activate_theme_scheme(scheme_id: Any, expected_revision: Any,
                          updated_by: str) -> Tuple[bool, str, int, Dict[str, Any]]:
    if not _valid_theme_revision(expected_revision):
        return _theme_catalog_error("expectedRevision 必须是非负整数", 400)
    with metadata._store.transaction() as meta:
        bucket = user_directory._bucket(meta, CONFIG_KEY)
        catalog = _theme_catalog_from_bucket(bucket)
        if catalog["revision"] != expected_revision:
            return False, "外观方案已被其他管理员更新，请重新载入后再试", 409, _public_theme_catalog(catalog)
        scheme = _find_theme_scheme(catalog, scheme_id)
        if scheme is None:
            return False, "外观方案不存在", 404, _public_theme_catalog(catalog)
        if catalog["activeSchemeId"] == scheme["id"]:
            return True, "该方案已是当前外观", 200, _public_theme_catalog(catalog)
        catalog["activeSchemeId"] = scheme["id"]
        catalog, _active = _commit_theme_catalog(bucket, catalog, updated_by)
    return True, "已设为当前外观方案", 200, _public_theme_catalog(catalog)


def _theme_asset_ids_from_scheme(scheme: Dict[str, Any]) -> tuple:
    assets = _normalize_theme_assets(scheme.get("assets"))
    return tuple(asset["id"] for asset in assets.values() if asset is not None)


def _theme_asset_ids_from_catalog(catalog: Dict[str, Any]) -> set:
    return {
        asset_id
        for scheme in catalog["schemes"]
        for asset_id in _theme_asset_ids_from_scheme(scheme)
    }


def delete_theme_scheme_with_assets(scheme_id: Any, expected_revision: Any,
                                    updated_by: str) -> Tuple[bool, str, int, Dict[str, Any], tuple]:
    if not _valid_theme_revision(expected_revision):
        return _theme_catalog_error_with_assets("expectedRevision 必须是非负整数", 400)
    with metadata._store.transaction() as meta:
        bucket = user_directory._bucket(meta, CONFIG_KEY)
        catalog = _theme_catalog_from_bucket(bucket)
        if catalog["revision"] != expected_revision:
            return False, "外观方案已被其他管理员更新，请重新载入后再试", 409, _public_theme_catalog(catalog), ()
        scheme = _find_theme_scheme(catalog, scheme_id)
        if scheme is None:
            return False, "外观方案不存在", 404, _public_theme_catalog(catalog), ()
        if len(catalog["schemes"]) <= 1:
            return False, "至少保留一套外观方案", 400, _public_theme_catalog(catalog), ()
        if catalog["activeSchemeId"] == scheme["id"]:
            return False, "当前外观方案不能删除，请先启用另一套方案", 400, _public_theme_catalog(catalog), ()
        retired_ids = _theme_asset_ids_from_scheme(scheme)
        catalog["schemes"] = [item for item in catalog["schemes"] if item["id"] != scheme["id"]]
        catalog, _active = _commit_theme_catalog(bucket, catalog, updated_by)
    return True, "外观方案已删除", 200, _public_theme_catalog(catalog), retired_ids


def delete_theme_scheme(scheme_id: Any, expected_revision: Any,
                        updated_by: str) -> Tuple[bool, str, int, Dict[str, Any]]:
    """保留原函数合同；需要文件回收候选的 HTTP 层改用 with_assets 版本。"""
    ok, message, status, catalog, _retired = delete_theme_scheme_with_assets(
        scheme_id, expected_revision, updated_by)
    return ok, message, status, catalog


def replace_theme_scheme_asset(scheme_id: Any, slot: Any, asset: Any,
                               expected_revision: Any, updated_by: str) -> Tuple[bool, str, int, Dict[str, Any], tuple]:
    if not _valid_theme_revision(expected_revision):
        return _theme_catalog_error_with_assets("expectedRevision 必须是非负整数", 400)
    if not is_theme_asset_slot(slot):
        return _theme_catalog_error_with_assets("外观资源槽位不存在", 404)
    normalized_asset = _normalize_theme_asset(slot, asset)
    if normalized_asset is None:
        return _theme_catalog_error_with_assets("图片资源元数据无效", 400)
    with metadata._store.transaction() as meta:
        bucket = user_directory._bucket(meta, CONFIG_KEY)
        catalog = _theme_catalog_from_bucket(bucket)
        if catalog["revision"] != expected_revision:
            return False, "外观方案已被其他管理员更新，请重新载入后再试", 409, _public_theme_catalog(catalog), ()
        scheme = _find_theme_scheme(catalog, scheme_id)
        if scheme is None:
            return False, "外观方案不存在", 404, _public_theme_catalog(catalog), ()
        assets = _normalize_theme_assets(scheme.get("assets"))
        previous = assets.get(slot)
        normalized_asset["updatedAt"] = _theme_timestamp()
        assets[slot] = normalized_asset
        scheme["assets"] = assets
        catalog, _active = _commit_theme_catalog(bucket, catalog, updated_by, (scheme["id"],))
    retired = (previous["id"],) if previous is not None else ()
    return True, "外观图片已保存", 200, _public_theme_catalog(catalog), retired


def remove_theme_scheme_asset(scheme_id: Any, slot: Any, expected_revision: Any,
                              updated_by: str) -> Tuple[bool, str, int, Dict[str, Any], tuple]:
    if not _valid_theme_revision(expected_revision):
        return _theme_catalog_error_with_assets("expectedRevision 必须是非负整数", 400)
    if not is_theme_asset_slot(slot):
        return _theme_catalog_error_with_assets("外观资源槽位不存在", 404)
    with metadata._store.transaction() as meta:
        bucket = user_directory._bucket(meta, CONFIG_KEY)
        catalog = _theme_catalog_from_bucket(bucket)
        if catalog["revision"] != expected_revision:
            return False, "外观方案已被其他管理员更新，请重新载入后再试", 409, _public_theme_catalog(catalog), ()
        scheme = _find_theme_scheme(catalog, scheme_id)
        if scheme is None:
            return False, "外观方案不存在", 404, _public_theme_catalog(catalog), ()
        assets = _normalize_theme_assets(scheme.get("assets"))
        previous = assets.get(slot)
        if previous is None:
            return False, "该资源槽位尚未上传图片", 404, _public_theme_catalog(catalog), ()
        assets[slot] = None
        scheme["assets"] = assets
        catalog, _active = _commit_theme_catalog(bucket, catalog, updated_by, (scheme["id"],))
    return True, "外观图片已删除", 200, _public_theme_catalog(catalog), (previous["id"],)


def update_theme_scheme_asset_layout(scheme_id: Any, slot: Any, position_x: Any,
                                     position_y: Any, expected_revision: Any,
                                     updated_by: str, scale: Any = None) -> Tuple[bool, str, int, Dict[str, Any]]:
    """
    调整某槛位的展示位置和/或展示比例。

    position_y 仅对 _THEME_VERTICAL_POSITIONED_ASSET_SLOTS 生效并校验；
    不支持纵向的槛位会忽略调用方传入的 position_y，不写入、也不因它非法而
    报错。scale 为 None 时保留该槛位当前已保存的比例值不变 —— 前端拖动位置
    九宫格和拖动缩放滑块是两个独立操作，各自只提交自己改动的那个维度，不能
    互相覆盖对方未触碰的值。
    """
    if not _valid_theme_revision(expected_revision):
        return _theme_catalog_error("expectedRevision 必须是非负整数", 400)
    if slot not in _THEME_POSITIONED_ASSET_SLOTS:
        return _theme_catalog_error("该资源槽位不支持展示位置设置", 400)
    if position_x not in THEME_ASSET_POSITION_X_VALUES:
        return _theme_catalog_error("横向展示方式只能是 left、center 或 right", 400)
    supports_vertical = slot in _THEME_VERTICAL_POSITIONED_ASSET_SLOTS
    if supports_vertical and position_y not in THEME_ASSET_POSITION_Y_VALUES:
        return _theme_catalog_error("纵向展示方式只能是 top、center 或 bottom", 400)
    if scale is not None and not _is_valid_theme_asset_scale(scale):
        return _theme_catalog_error(
            f"展示比例必须是 {THEME_ASSET_SCALE_MIN}~{THEME_ASSET_SCALE_MAX} 之间的整数", 400)
    with metadata._store.transaction() as meta:
        bucket = user_directory._bucket(meta, CONFIG_KEY)
        catalog = _theme_catalog_from_bucket(bucket)
        if catalog["revision"] != expected_revision:
            return False, "外观方案已被其他管理员更新，请重新载入后再试", 409, _public_theme_catalog(catalog)
        scheme = _find_theme_scheme(catalog, scheme_id)
        if scheme is None:
            return False, "外观方案不存在", 404, _public_theme_catalog(catalog)
        assets = _normalize_theme_assets(scheme.get("assets"))
        asset = assets.get(slot)
        if asset is None:
            return False, "请先上传该位置的图片", 400, _public_theme_catalog(catalog)
        asset["positionX"] = position_x
        if supports_vertical:
            asset["positionY"] = position_y
        if scale is not None:
            asset["scale"] = scale
        asset["updatedAt"] = _theme_timestamp()
        assets[slot] = asset
        scheme["assets"] = assets
        catalog, _active = _commit_theme_catalog(bucket, catalog, updated_by, (scheme["id"],))
    return True, "图片展示位置已保存", 200, _public_theme_catalog(catalog)


def find_unreferenced_theme_asset_ids(candidate_ids: Any) -> tuple:
    """在 metadata 锁内扫描全部方案引用，返回可在锁外安全延迟回收的候选。"""
    try:
        candidates = set(candidate_ids)
    except TypeError:
        return ()
    wanted = {asset_id for asset_id in candidates if _is_valid_theme_asset_id(asset_id)}
    if not wanted:
        return ()
    with metadata._store.transaction() as meta:
        bucket = meta.get(CONFIG_KEY)
        catalog = _theme_catalog_from_bucket(bucket if isinstance(bucket, dict) else {})
        referenced = _theme_asset_ids_from_catalog(catalog)
        return tuple(sorted(wanted - referenced))


def get_theme_asset_for_read(scheme_id: Any, slot: Any, asset_id: Any,
                             allow_non_active_scheme: bool = False) -> Optional[Dict[str, Any]]:
    """仅在资源仍被允许读取的方案引用时返回内部描述符。"""
    if (not is_theme_asset_slot(slot) or not _is_valid_theme_asset_id(asset_id)
            or not isinstance(scheme_id, str)):
        return None
    meta = metadata.load_metadata()
    bucket = meta.get(CONFIG_KEY)
    if not isinstance(bucket, dict):
        return None
    catalog = _normalize_theme_catalog(bucket.get(KEY_THEME_SCHEMES))
    if catalog is None:
        return None
    scheme = _find_theme_scheme(catalog, scheme_id)
    if scheme is None:
        return None
    if (not allow_non_active_scheme
            and scheme["id"] != catalog["activeSchemeId"]):
        return None
    asset = _normalize_theme_assets(scheme.get("assets")).get(slot)
    if asset is None or asset["id"] != asset_id:
        return None
    return copy.deepcopy(asset)


def set_theme_settings(raw: Any, expected_revision: Any,
                       updated_by: str) -> Tuple[bool, str, int, Dict[str, Any]]:
    """兼容旧 API：只更新活跃方案的 palette，不触碰独立的资源引用。"""
    if not _valid_theme_revision(expected_revision):
        return False, "expectedRevision 必须是非负整数", 400, get_theme_settings()
    ok, message, normalized = _validate_theme_payload(raw)
    if not ok:
        return False, message, 400, get_theme_settings()
    with metadata._store.transaction() as meta:
        bucket = user_directory._bucket(meta, CONFIG_KEY)
        catalog = _theme_catalog_from_bucket(bucket)
        current = _active_theme_settings(catalog)
        if current["revision"] != expected_revision:
            return False, "主题配置已被其他管理员更新，请刷新后重试", 409, _active_theme_payload(catalog)
        active_scheme = _active_theme_scheme(catalog)
        active_scheme["settings"] = normalized
        catalog, _active = _commit_theme_catalog(bucket, catalog, updated_by, (active_scheme["id"],))
    return True, "已保存并生效", 200, _active_theme_payload(catalog)


def reset_theme_settings(expected_revision: Any,
                         updated_by: str) -> Tuple[bool, str, int, Dict[str, Any]]:
    """恢复 palette 默认值，但保留该方案已上传的独立品牌图片。"""
    if not _valid_theme_revision(expected_revision):
        return False, "expectedRevision 必须是非负整数", 400, get_theme_settings()
    with metadata._store.transaction() as meta:
        bucket = user_directory._bucket(meta, CONFIG_KEY)
        catalog = _theme_catalog_from_bucket(bucket)
        current = _active_theme_settings(catalog)
        if current["revision"] != expected_revision:
            return False, "主题配置已被其他管理员更新，请刷新后重试", 409, _active_theme_payload(catalog)
        active_scheme = _active_theme_scheme(catalog)
        active_scheme["settings"] = copy.deepcopy(DEFAULT_THEME)
        catalog, _active = _commit_theme_catalog(bucket, catalog, updated_by, (active_scheme["id"],))
    return True, "已恢复当前外观方案的系统默认值", 200, _active_theme_payload(catalog)
