"""
WebApps Link Manager - Flask Server

身份与权限（飞书 SSO 改造后）：
- 身份来自飞书扫码登录，会话持久化在 auth_sessions.json，重启不掉线
- embedded 形态：单进程直连，身份只从会话 Cookie 解析，客户端传入的
  X-Auth-* 头在 WSGI 层被删除
- gateway 形态：Nginx 做 auth_request 并注入 X-Auth-* 头，仅当对端在
  TRUSTED_GATEWAY_IPS 内才采信
- 项目所有权看 owner_id（飞书 UserID）；uploader_ip 降级为纯审计信息
- 管理员名单存在 metadata.json 的 _system_admin_list_，与飞书应用管理员解耦
- 应急管理员通道单独绑回环地址，飞书故障时兜底

数据存储：
- metadata.json  项目元数据 + 用户档案(_system_users_) + 管理员名单(_system_admin_list_)
                 + 应急账号(_system_admins_)
- auth_sessions.json  会话 / OAuth state / 跨域跳转凭证 / 应急失败计数
- logs/audit.jsonl    结构化审计日志

API 路由：
- GET    /api/me                      当前登录者身份与权限
- GET    /api/users                   用户档案列表（选人用）
- GET    /api/files                   项目列表（含 canManage / ownerId）
- POST   /api/files/upload            上传新项目
- PUT    /api/files/<key>             更新项目信息或密码
- DELETE /api/files/<key>             删除项目
- POST   /api/files/<key>/password    校验项目访问密码，签发访问凭证
- GET    /api/files/<key>/versions    版本列表
- POST   /api/files/<key>/versions    上传新版本
- PUT    /api/files/<key>/versions/<v>/restore   恢复版本
- DELETE /api/files/<key>/versions/<v>           删除版本
- POST   /api/projects/owner          批量指定负责人（超管）
- GET    /api/admins                  管理员名单
- POST   /api/admins                  添加普通管理员（超管）
- DELETE /api/admins/<user_id>        移除管理员（超管）
- GET    /api/logs                    审计日志查询
- GET    /api/status /api/changelog    系统信息
"""

import sys
import logging
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from jinja2 import ChoiceLoader, FileSystemLoader

from flask import (
    Flask, request, jsonify, send_from_directory, send_file, g, redirect
)

# Add server directory to path for imports
_server_dir = Path(__file__).parent.resolve()
sys.path.insert(0, str(_server_dir))

import access_stats
import user_events
import notifications
import config
from config import WEBAPPS_DIR, HOST, PORT, VERSION
import metadata
import file_manager
import changelog
import audit
import accounts
import mail_templates
import mailer
import pending_uploads
import permissions
import project_grants
import system_config
import user_directory
from permissions import can_manage, can_assign_owner, can_manage_admins
from auth import errors, identity, session_store, signing
from auth import routes as auth_routes
from auth import emergency
import grants_routes
import uploads_routes

logger = logging.getLogger("webapps")
logger.setLevel(logging.WARNING)
logger.addHandler(logging.StreamHandler())

# 不要求认证的路径前缀。
#
# /auth/  —— 登录本身必须可达，否则无法完成登录。
# /grants/ —— 审批人可能在手机邮件客户端里打开审批链接，那里没有会话 Cookie
#            （需求 7.13）。这两个端点的凭证是邮件里的一次性签名令牌，
#            它们自己完成全部校验，见 grants_routes.py。
#
# /assets/ —— 前端构建产物（SPA 的 JS/CSS 与页签图标），不含任何用户数据。
#            登录页、错误页同样引用这里的图标，未登录时也必须取得到。
#            它只服务 server/templates/assets/，与用户上传的 /files/ 不相干。
_PUBLIC_PREFIXES = ("/auth/", "/grants/", "/uploads/", "/assets/")

# 后登录模式：未登录访客可以浏览的只读入口。
#
# 与 _PUBLIC_PREFIXES 的区别：这些路径仍然**先解析身份**，已登录就按登录身份
# 处理；只有「完全没有有效会话」（401）时才以访客身份放行，g.actor 为 None。
# 半登录态（403 needProfile）与网关模式下的非可信来源（403）不受影响。
#
# 同样是默认拒绝 + 精确列举：只放行首页外壳、项目列表、版本号与外观配置。
# 项目内容（/files/、/protected/、/versions/）、版本历史、授权查询、消息、
# 日志以及一切写操作都不在这里，访客访问时照旧 302 到登录页或返回 401。
_ANONYMOUS_GET_PATHS = frozenset({
    "/",
    "/api/files",
    "/api/status",
    "/api/settings/theme",
})
# 外观图片：读取路由自己会把访客限制在「当前启用方案仍在引用的图片」之内。
_ANONYMOUS_GET_PREFIXES = ("/api/theme-assets/",)

# 公司品牌 LOGO 是页面框架资源，不属于任何用户项目。仅精确公开这两个文件；
# 不按扩展名或目录前缀放行，避免扩大 /files/ 的公开范围。
_PUBLIC_BRAND_FILENAMES = frozenset({
    "tojoy-logo-b.png",
    "tojoy-logo-w.png",
})
_PUBLIC_BRAND_PATHS = frozenset(
    f"/files/{name}" for name in _PUBLIC_BRAND_FILENAMES
)

# 半登录态（邮箱已验证但还没填姓名部门）唯一可访问的路径。
#
# 这里采用**默认拒绝**：`stage != active` 就拒，只显式放行这几个。反过来写成
# 「在需要保护的路由上逐个加检查」会更省事，但漏一个路由就是一个越权洞，而
# 路由还在不断新增。默认拒绝的代价是偶尔要往这个列表里补一项，代价小得多。
_PROFILE_PENDING_ALLOWED = (
    "/auth/profile",
    "/auth/logout",
    "/auth/health",
    "/api/me",
)


def create_app():
    app = Flask(__name__, template_folder="templates")
    app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024  # 100MB max upload

    # 服务端渲染的 Jinja 页面（登录页、资料完善页、审批确认页）放在
    # server/views/，**不能**放 server/templates/ —— 后者是 vite 的构建输出
    # 目录，`npm run build` 会 emptyOutDir 把里面的文件全部删掉。这个坑踩过
    # 一次：前端一构建，登录页就 TemplateNotFound。
    #
    # 用 ChoiceLoader 同时从两个目录找：views 优先，templates 兜底（index.html
    # 仍然由 send_file 直接读，走不到这里，但保留兜底不影响什么）。
    app.jinja_loader = ChoiceLoader([
        FileSystemLoader(str(Path(__file__).parent / "views")),
        app.jinja_loader,
    ])

    @app.context_processor
    def _runtime_theme_context():
        """服务端页面每次渲染读取当前双主题，保存后无需重启。"""
        # 登录页据此决定是否显示「暂不登录，先浏览项目」
        guest_browse = system_config.guest_browse_enabled()
        try:
            return {"ui_theme": system_config.get_theme_settings(),
                    "guest_browse": guest_browse}
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取运行时主题失败，服务端页面使用默认值：%s", exc)
            return {"ui_theme": system_config.DEFAULT_THEME,
                    "guest_browse": guest_browse}

    # embedded 形态下从 WSGI environ 删除所有客户端传入的 X-Auth-* 头。
    # 这是结构性防护：应用根本看不到这些头，不依赖每个读取点自觉忽略。
    app.wsgi_app = identity.StripAuthHeaders(
        app.wsgi_app, enabled=(config.AUTH_MODE != "gateway"))

    app.register_blueprint(auth_routes.bp)
    app.register_blueprint(grants_routes.bp)
    app.register_blueprint(uploads_routes.bp)

    try:
        changelog.sync_prd_changelog()
    except Exception as e:
        logger.warning(f"PRD changelog sync failed on startup: {e}")

    try:
        pstats = pending_uploads.bootstrap()
        if pstats["expired"] or pstats["orphans"] or pstats["pending"]:
            logger.warning(
                f"上传审核队列：待审 {pstats['pending']} 条，"
                f"超时自动拒绝 {pstats['expired']} 条，清理孤儿目录 {pstats['orphans']} 个")
    except Exception as e:
        logger.warning(f"上传审核队列初始化异常：{e}")

    try:
        stats = session_store.bootstrap()
        logger.warning(
            f"会话存储就绪：保留 {stats['sessions_kept']} 条，"
            f"清理过期 {stats['sessions_dropped']} 条")
    except Exception as e:
        logger.warning(f"会话存储初始化异常：{e}")

    try:
        astats = access_stats.bootstrap()
        if astats["days_dropped"]:
            logger.warning(
                f"访问计数就绪：保留 {astats['days_kept']} 天，"
                f"清理过窗 {astats['days_dropped']} 天")
    except Exception as e:
        logger.warning(f"访问计数初始化异常：{e}")

    try:
        profile_stats = user_events.bootstrap()
        logger.warning(f"用户画像存储就绪：{profile_stats['users']} 个用户")
    except Exception as e:
        logger.warning(f"用户画像存储初始化异常：{e}")

    # ── 请求级身份解析 ───────────────────────────────────────────────────────

    def _is_public_path(path: str) -> bool:
        return path.startswith(_PUBLIC_PREFIXES) or path in _PUBLIC_BRAND_PATHS

    def _is_anonymous_browsable() -> bool:
        """当前请求是否属于访客可浏览的只读入口（只认 GET/HEAD）。"""
        if request.method not in ("GET", "HEAD"):
            return False
        path = request.path
        return path in _ANONYMOUS_GET_PATHS or path.startswith(_ANONYMOUS_GET_PREFIXES)

    _SAFE_METHODS = ("GET", "HEAD", "OPTIONS")

    def _origin_allowed() -> bool:
        """
        改状态请求的 Origin 是否属于本站。

        判定刻意「宽松拒绝」：只有在带了 Origin 且与本站不符时才判为不允许。
        不带 Origin 的请求一律放行 —— curl、运维脚本、老浏览器都不发这个头，
        而把它们一并拒掉会打破现有用法，收益却很小（真正的跨站请求由浏览器
        发出，浏览器一定会带 Origin）。

        允许的来源：请求自身的 Host，以及显式配置的管理域 / 预览域。
        """
        origin = request.headers.get("Origin", "").strip()
        if not origin or origin == "null":
            return True
        allowed = {f"{request.scheme}://{request.host}",
                   f"http://{request.host}", f"https://{request.host}"}
        for configured in (config.ADMIN_ORIGIN, config.PREVIEW_ORIGIN):
            if configured:
                allowed.add(configured.rstrip("/"))
        return origin.rstrip("/") in allowed

    @app.before_request
    def _check_csrf():
        """
        CSRF 门控。放在身份解析**之前** —— 跨站请求不该有机会走到业务逻辑，
        也不该因为「顺便刷新了会话活跃时间」而产生任何副作用。

        公共前缀（/auth/、/grants/、/uploads/）豁免：这三处的 POST 要么是登录
        本身（此时还没有会话，不存在 CSRF 的前提），要么是邮件里的一次性签名
        令牌驱动、自带 confirm 二次确认，攻击者拿不到令牌也就构造不出请求。
        """
        if not config.CSRF_CHECK_ORIGIN:
            return None
        if request.method in _SAFE_METHODS or _is_public_path(request.path):
            return None
        if _origin_allowed():
            return None
        audit.log("management", "跨站请求被拒", ip=identity.client_ip(),
                  target=request.path,
                  detail=f"Origin={request.headers.get('Origin', '')[:120]}")
        return jsonify({"success": False,
                        "message": "请求来源不被信任"}), 403

    @app.before_request
    def _resolve_identity():
        g.actor = None
        if _is_public_path(request.path):
            return None
        actor, error_status = identity.resolve_actor()
        if actor is None:
            if error_status == 403:
                return jsonify({
                    "success": False,
                    "message": "请求来源不被信任",
                }), 403
            if _is_anonymous_browsable() and system_config.guest_browse_enabled():
                # 后登录模式（设置中心 → 运行策略里开启）：以访客身份继续，
                # g.actor 保持 None。这些路由的处理函数都已按 actor 为 None
                # 收窄了返回内容。开关关闭时走下面的原有逻辑，必须先登录。
                return None
            if identity.wants_html():
                return redirect(
                    identity.login_url(request.full_path.rstrip("?")), code=302)
            return jsonify({
                "success": False,
                "message": "未登录或会话已过期，请重新登录",
                "needLogin": True,
            }), 401
        g.actor = actor

        # 半登录态门控（需求 3.2）。放在身份解析之后、业务之前的这一处，
        # 是所有路由的共同入口，因此不存在「某个路由忘了检查」的可能。
        if not actor.is_active and request.path not in _PROFILE_PENDING_ALLOWED:
            if identity.wants_html():
                return redirect("/auth/profile", code=302)
            return jsonify({
                "success": False,
                "message": "请先完善姓名与部门",
                "needProfile": True,
            }), 403
        return None

    def actor() -> permissions.Actor:
        return g.actor

    def get_client_ip():
        """
        取来源 IP，用于审计展示。

        只有当 TCP 对端在 TRUSTED_PROXY_IPS 内时才采信 X-Forwarded-For。
        直连部署下该列表为空，于是一律用 remote_addr —— 那是 TCP 对端地址，
        客户端伪造不了。原来无条件读 XFF，任何人都能往审计日志里写任意 IP。
        """
        return identity.client_ip()

    # ── 审计辅助 ─────────────────────────────────────────────────────────────

    def _project_title(key: str) -> str:
        meta = metadata.get_file_meta(key)
        if meta and meta.get("title"):
            return meta["title"]
        return key[5:] if key.startswith("file:") else key

    def audit_management(action: str, target: str = "", detail: str = ""):
        a = actor()
        audit.log("management", action, ip=get_client_ip(), target=target, detail=detail,
                  actor_id=(a.user_id if a else ""),
                  actor_name=(a.display if a else ""))

    def audit_admin_roster(action: str, target: str = "", detail: str = ""):
        """仅记录经 can_manage_admins 验证的运维名单变更。"""
        a = actor()
        if not can_manage_admins(a):
            logger.warning("拒绝将未验证操作者写入管理员名单审计")
            return
        audit.log("admin", action, ip=get_client_ip(), target=target, detail=detail,
                  actor_id=a.user_id, actor_name=a.display)

    def audit_project(action: str, key: str, detail: str = ""):
        a = actor()
        audit.log("project", action, ip=get_client_ip(),
                  target=_project_title(key), detail=detail,
                  actor_id=(a.user_id if a else ""),
                  actor_name=(a.display if a else ""))

    def audit_access(key: str, detail: str = ""):
        a = actor()
        audit.log("access", "查看项目", ip=get_client_ip(),
                  target=_project_title(key), detail=detail,
                  actor_id=(a.user_id if a else audit.ANONYMOUS_ACTOR_ID),
                  actor_name=(a.display if a else ""))
        # 同一处记两笔，因为两者的用途不同：审计要的是「谁在什么时候看了什么」
        # 的完整流水（按标题、可读），排序要的是「按项目键聚合的次数」。
        # 让排序去反查审计流水是行不通的 —— 那里存的是标题，改名即失联。
        #
        # 计数按项目键，且只在这一个函数里发生，所以口径与审计完全一致：
        # 只有项目入口页与历史版本页会调到这里，子资源（CSS/图片）不计。
        if a and a.user_id:
            access_stats.record(a.user_id, key)
            user_events.record("project_view", a.user_id, project_key=key)

    def _project_key_for_path(filename: str):
        """只有项目入口才记访问日志，静态资源与子页面不记。"""
        if not filename or ".." in filename:
            return None
        parts = filename.split("/")
        if len(parts) == 1 and filename.lower().endswith(".html"):
            return f"file:{filename}"
        if len(parts) == 2 and parts[1].lower() == "index.html":
            return f"file:{filename}"
        return None

    def _is_safe_content_path(filename: str) -> bool:
        """
        该相对路径是否安全地落在 WEBAPPS_DIR 之内。

        三道判断，缺一不可：
        - 含 `..` 直接拒。Werkzeug 在路由前已完成百分号解码，所以 `..%2f`、
          `%2e%2e%2f` 到这里都已经是字面的 `..`，一条规则覆盖全部编码变体。
        - 绝对路径与反斜杠直接拒（反斜杠是为了将来万一跑在 Windows 上）。
        - 最后用 resolve() 实地确认落点仍在 WEBAPPS_DIR 内 —— 符号链接绕不过
          字符串检查，只有解析后比对才拦得住。

        判断落点归属用 `root in target.parents` 而不是 `str.startswith`：
        后者是字符串前缀比较，`/webapps_evil` 会被误判成 `/webapps` 的子路径。
        也刻意不用 `Path.is_relative_to()` —— 那是 Python 3.9+ 才有的方法，
        而生产主机的解释器版本不在我们掌控内，用它等于给部署埋一个
        AttributeError；`parents` 从很早的版本就有。
        """
        if not filename or ".." in filename:
            return False
        if filename.startswith("/") or "\\" in filename:
            return False
        try:
            root = WEBAPPS_DIR.resolve()
            target = (root / filename).resolve()
        except (OSError, ValueError, RuntimeError):
            return False
        return target == root or root in target.parents

    def _owning_project_key(filename: str):
        """
        任意内容路径**归属**的项目标识，与 _project_key_for_path 的区别在于
        后者只认项目入口，而授权判定必须覆盖每一个子资源。

        `folder/res/app.css` 归属 `file:folder/index.html` —— 只拦入口是没用的，
        原型的 HTML 可以被绕过，直接请求子资源同样能把内容读走。

        路径形态不合法时返回 None。**调用方必须把 None 当作拒绝**，见
        `_content_access_denial()` 里的说明。返回的标识可能在 metadata 里查不到
        （比如一个没有 index.html 的遗留目录），此时元数据按空字典处理：
        负责人为空，于是非管理员、非豁免账号一律被拒 —— 失败方向是安全的那一侧。
        """
        if not _is_safe_content_path(filename):
            return None
        parts = [p for p in filename.split("/") if p]
        if not parts:
            return None
        if len(parts) == 1:
            return f"file:{parts[0]}"
        return f"file:{parts[0]}/index.html"

    def _canonical_project_key(filename: str):
        """
        取该路径在 metadata 里的真实键，必要时忽略大小写再找一次。

        存在的理由：macOS 的卷默认大小写不敏感，磁盘上 `proto/v1.9` 与请求里的
        `proto/V1.9` 是同一个文件，但 metadata 是 dict 精确匹配，后者查不到。
        查不到就意味着「没有 password 字段」，于是加了密码的项目被大小写变体
        绕过。这里补一次不区分大小写的回退查找，把大小写变体收敛回同一个键。
        """
        key = f"file:{filename}"
        if metadata.get_file_meta(key):
            return key
        lowered = key.lower()
        for candidate in metadata.load_metadata():
            if candidate.lower() == lowered:
                return candidate
        return key

    def _content_access_denial(filename: str):
        """
        内容访问的授权门控。放行返回 None，否则返回拒绝响应。

        **必须排在访问密码校验之前**（需求 6.5）：反过来的话，无授权用户只要
        知道密码就能读到内容，整个授权层形同虚设。

        路径形态可疑时**在这里就拒掉**，不放行。原来的写法是返回 None（放行），
        把 404 的责任推给下游的 send_from_directory —— 对 /files/ 与 /protected/
        成立，但 /versions/ 的下游是 file_manager.get_current_content()，那是裸
        路径拼接读文件，于是 `/versions/../.env/V1` 成了任意文件读取：任何已登录
        账号（含 7 天期的外部账号）都能读走 .env 里的 AUTH_SIGNING_SECRET，
        进而自行签发访问凭证。门控必须自己失败关闭，不能依赖下游实现细节。
        """
        if not _is_safe_content_path(filename):
            return ("文件不存在", 404) if identity.wants_html() else _deny(
                "文件不存在", 404)
        if filename in _PUBLIC_BRAND_FILENAMES:
            return None
        key = _owning_project_key(filename)
        if key is None:
            return ("文件不存在", 404) if identity.wants_html() else _deny(
                "文件不存在", 404)
        meta = metadata.get_file_meta(key) or {}
        a = actor()
        if project_grants.has_access(meta, a, key):
            return None

        denial = project_grants.access_denial(meta, key, a)
        audit.log("project", "访问被拒", ip=get_client_ip(),
                  target=denial["projectTitle"], detail="无项目访问授权",
                  actor_id=a.user_id if a else "",
                  actor_name=a.display if a else "")
        if identity.wants_html():
            return errors.no_grant_page(denial)
        # 响应体只含拒绝信息，不含内容的任何字节
        return jsonify({"success": False, "message":
                        f"暂无访问 {denial['projectTitle']} 项目权限",
                        "needGrant": True, "denial": denial}), 403

    def _deny(message: str, status: int = 403):
        return jsonify({"success": False, "message": message}), status

    # ── 当前用户与用户档案 ───────────────────────────────────────────────────

    @app.route("/api/me", methods=["GET"])
    def whoami():
        a = actor()
        data = a.to_public()
        # 账号到期时间与待审批数不属于「身份」，但前端每次加载都要用它们渲染
        # 导航栏（剩余天数提示、授权红点），单独再开一个接口不值得。
        profile = accounts.get_profile(a.user_id) or {}
        data["accountExpiresAt"] = profile.get("account_expires_at", 0)
        if a.is_admin:
            data["pendingUploads"] = pending_uploads.pending_count()
        # 「访问授权」入口属于管理员，也属于任何收到过访问申请的审批人（例如
        # 项目负责人）。待办数是「当前操作者自己能处理的」数量：运维是全部待审批，
        # 其他人只是自己收到的那部分。
        meta_snapshot = metadata.load_metadata()
        data["canViewGrants"] = project_grants.has_inbox(a, meta_snapshot)
        if data["canViewGrants"]:
            data["pendingGrants"] = project_grants.pending_count_for(a, meta_snapshot)
        # 外部账号需要知道自己有没有在等审核，据此决定要不要显示入口
        data["needsUploadReview"] = pending_uploads.requires_review(a)
        return jsonify({"success": True, "data": data})

    @app.route("/api/me/theme", methods=["POST"])
    def record_theme_preference():
        data = request.get_json(silent=True) or {}
        mode = data.get("mode")
        if mode not in ("light", "dark", "auto"):
            return _deny("主题模式只能是 light、dark 或 auto", 400)
        user_events.record("theme_selected", actor().user_id, context=mode)
        return jsonify({"success": True})

    # ── 站内消息 ─────────────────────────────────────────────────────────────

    @app.route("/api/notifications", methods=["GET"])
    def notification_list():
        status = request.args.get("status", "all")
        if status not in ("all", "unread"):
            return _deny("status 只能是 all 或 unread", 400)
        try:
            page = max(1, int(request.args.get("page", "1")))
            page_size = min(100, max(1, int(request.args.get("pageSize", "20"))))
        except (TypeError, ValueError):
            return _deny("分页参数格式错误", 400)
        data = notifications.list_for_user(
            actor().user_id, status=status, page=page, page_size=page_size)
        return jsonify({"success": True, "data": data})

    @app.route("/api/notifications/unread-count", methods=["GET"])
    def notification_unread_count():
        return jsonify({
            "success": True,
            "data": {"count": notifications.unread_count(actor().user_id)},
        })

    @app.route("/api/notifications/<message_id>/read", methods=["PUT"])
    def notification_mark_read(message_id):
        if not notifications.mark_read(actor().user_id, message_id):
            return _deny("消息不存在", 404)
        return jsonify({"success": True})

    @app.route("/api/notifications/read-all", methods=["PUT"])
    def notification_mark_all_read():
        changed = notifications.mark_all_read(actor().user_id)
        return jsonify({"success": True, "data": {"changed": changed}})

    @app.route("/api/users", methods=["GET"])
    def list_users():
        """
        用户档案列表，供「指定负责人」「添加管理员」选人。

        走的是最小权限路线（没申请飞书通讯录读取），所以候选只能是登录过本系统
        的人 —— 这个限制在前端提示里要说清楚，否则超管会找不到想指定的同事。

        限管理员：这份列表是全体账号的邮箱与部门，对普通员工没有用途，但对
        攻击者是一份现成的钓鱼目标清单（配合 /api/admins 还能定位谁是超管）。
        前端只在超管的「指定负责人」「管理员」抽屉里调它，收紧不影响界面。
        """
        if not actor().is_admin:
            return _deny("仅管理员可查看用户列表", 403)
        return jsonify({"success": True, "data": user_directory.list_users()})

    # ── 项目列表 ─────────────────────────────────────────────────────────────

    @app.route("/api/files", methods=["GET"])
    def list_files():
        files = file_manager.scan_webapps()
        a = actor()
        preview_origin = config.PREVIEW_ORIGIN
        # 默认排序用的访问次数。**一次性**读出当前用户的全部计数再按项目取值，
        # 不能按项目逐个查 —— 那会把一次文件读放大成 N 次。
        recent_views = access_stats.recent_counts(a.user_id if a else "")

        for f in files:
            meta = metadata.get_file_meta(f["key"]) or {}
            f["canManage"] = can_manage(meta, a)
            # 每个人的这个值都不一样：它是「你」近 3 天打开这个项目的次数
            f["recentViews"] = recent_views.get(f["key"], 0)
            # 列表本身对所有已完善资料的账号开放（标题、负责人、更新时间），
            # 但 hasAccess 决定卡片能不能点开 —— 外部协作方看得到有哪些项目，
            # 打开需要授权（需求 6.1、6.2）
            f["hasAccess"] = project_grants.has_access(meta, a, f["key"])
            f["ownerName"] = user_directory.get_display_name(
                f.get("ownerId", ""), f.get("ownerName", "")) if f.get("ownerId") else ""
            # 预览域绝对 URL：主机名取自配置而不是请求 Host 头，防 Host 头注入
            if preview_origin:
                f["url"] = f"{preview_origin}{f['url']}"
            # 访客（后登录模式）看不到上传来源 IP：那是审计信息，对浏览无用，
            # 却会把内网地址暴露给任何能打开首页的人。
            if a is None:
                f.pop("uploader_ip", None)

        payload = {"success": True, "data": files}
        # 服务器局域网地址同理只给已登录用户；前端拼链接用的是浏览器当前地址，
        # 访客缺这个字段不影响展示。
        if a is not None:
            payload["baseUrl"] = (preview_origin
                                  or f"http://{file_manager.get_local_ip()}:{PORT}")
        return jsonify(payload)

    # ── 上传 ─────────────────────────────────────────────────────────────────

    @app.route("/api/files/upload", methods=["POST"])
    def upload_file():
        """
        上传新项目。任意已认证用户都可以创建新项目（需求 7.11），
        新项目的负责人就是上传者。
        """
        a = actor()
        if not a.user_id or not a.display:
            return _deny("登录状态异常，请重新登录", 401)

        client_ip = get_client_ip()
        if "file" not in request.files:
            return _deny("没有上传文件", 400)
        file = request.files["file"]
        if file.filename == "":
            return _deny("文件名为空", 400)

        original_filename = file.filename
        original_lower = original_filename.lower()

        # 外部邮箱账号的新项目走审核队列：内容存进隔离区，不进 webapps/、
        # 不生成访问链接、项目列表里看不见，超管通过后才发布。
        #
        # 只拦新项目。外部账号若已是某项目负责人（那是超管指定的），
        # 上传新版本仍走原路径 —— 信任决定在指定负责人时就已经做过了。
        if pending_uploads.requires_review(a):
            if not (original_lower.endswith(".zip") or original_lower.endswith(".html")):
                return _deny("只支持 HTML 或 ZIP 文件", 400)
            kind = (pending_uploads.KIND_ZIP if original_lower.endswith(".zip")
                    else pending_uploads.KIND_HTML)
            ok, message, status, pending_id = pending_uploads.create(
                a, file.read(), original_filename, kind, uploader_ip=client_ip)
            if not ok:
                return _deny(message, status)

            approvers = _admin_reviewer_ids()
            sent, failed = _send_upload_review_emails(pending_id, a, approvers)
            audit.log("project", "上传待审核", ip=client_ip,
                      target=original_filename,
                      detail=f"上传者={a.display}（外部账号）；已通知 {sent} 名管理员"
                             + (f"，{failed} 封失败" if failed else ""),
                      actor_id=a.user_id, actor_name=a.display)
            user_events.record("upload_submitted", a.user_id,
                               context="zip" if kind == pending_uploads.KIND_ZIP else "html")
            if sent == 0:
                return jsonify({
                    "success": True, "pending": True, "pendingId": pending_id,
                    "message": "已提交待审核，但通知管理员的邮件发送失败，"
                               "请直接联系管理员",
                })
            return jsonify({
                "success": True, "pending": True, "pendingId": pending_id,
                "message": message,
            })

        if original_lower.endswith(".zip"):
            zip_data = file.read()
            success, message, keys = file_manager.extract_zip(
                zip_data, client_ip, a.user_id, a.display)
            if success:
                for k in (keys or []):
                    audit_project("新建项目", k, detail=f"ZIP上传 {original_filename}")
                    user_events.record("project_created", a.user_id,
                                       project_key=k, context="zip")
                notifications.notify_project_created(a.user_id, keys or [])
                return jsonify({"success": True, "message": message, "keys": keys})
            return _deny(message, 400)

        if original_lower.endswith(".html"):
            import re
            safe_name = re.sub(r'[^\w\s\u4e00-\u9fff.\-()（）]', '', original_filename).strip()
            if not safe_name.lower().endswith(".html"):
                safe_name = safe_name + ".html"
            file_data = file.read()
            success, message, key = file_manager.upload_file(
                file_data, safe_name, client_ip, a.user_id, a.display)
            if success:
                audit_project("新建项目", key, detail=f"HTML上传 {safe_name}")
                user_events.record("project_created", a.user_id,
                                   project_key=key, context="html")
                notifications.notify_project_created(a.user_id, [key])
                return jsonify({"success": True, "message": message, "key": key})
            return _deny(message, 400)

        return _deny("只支持 HTML 或 ZIP 文件", 400)

    # ── 更新项目信息 / 密码 ──────────────────────────────────────────────────

    @app.route("/api/files/<path:key>", methods=["PUT"])
    def update_file(key):
        data = request.get_json(silent=True)
        if not data:
            return _deny("无效的请求数据", 400)

        title = data.get("title")
        description = data.get("description")
        product_line = data.get("productLine")
        password = data.get("password")
        if title is None and description is None and product_line is None and password is None:
            return _deny("没有提供要更新的字段", 400)

        existing = metadata.get_file_meta(key)
        if not existing:
            rel_path = key[5:] if key.startswith("file:") else ""
            if not rel_path or not (WEBAPPS_DIR / rel_path).exists():
                return _deny("文件不存在", 404)
            # 磁盘上有文件但没有元数据（手工放进去的历史遗留）：
            # 只有管理员能给它补建元数据，避免任何人抢先认领
            if not actor().is_admin:
                return _deny("无权编辑此项目", 403)
            metadata.set_file_meta(
                key=key, title=title or Path(rel_path).name, uploader_ip="",
                description=description or "", password=password,
                owner_id="", owner_name="")
        else:
            if not can_manage(existing, actor()):
                return _deny("无权编辑此项目", 403)
            metadata.update_file_meta(key, title, description, product_line, password)

        if password is not None:
            audit_project("设置密码" if password else "清除密码", key)
        else:
            audit_project("编辑信息", key)
        user_events.record("project_updated", actor().user_id, project_key=key)
        return jsonify({"success": True, "message": "已更新"})

    # ── 版本 ─────────────────────────────────────────────────────────────────

    @app.route("/api/files/<path:key>/versions", methods=["GET"])
    def get_versions(key):
        meta = metadata.get_file_meta(key)
        if not meta:
            return _deny("文件不存在", 404)
        return jsonify({"success": True, "data": metadata.get_versions(key)})

    @app.route("/api/files/<path:key>/versions", methods=["POST"])
    def upload_new_version(key):
        a = actor()
        client_ip = get_client_ip()
        filename = key[5:] if key.startswith("file:") else key

        meta = metadata.get_file_meta(key)
        has_physical = (WEBAPPS_DIR / filename).exists()
        if not meta and not has_physical:
            return _deny("文件不存在", 404)
        if not can_manage(meta, a):
            return _deny("无权更新此项目", 403)

        if "file" not in request.files:
            return _deny("没有上传文件", 400)
        upload = request.files["file"]
        if upload.filename == "":
            return _deny("文件名为空", 400)
        lower = upload.filename.lower()
        if not (lower.endswith(".zip") or lower.endswith(".html")):
            return _deny("只支持 HTML 或 ZIP 文件", 400)

        file_data = upload.read()
        if lower.endswith(".zip"):
            success, msg, _ = file_manager.extract_zip_for_version(
                file_data, filename, client_ip, a.user_id, a.display)
        else:
            success, msg, _ = file_manager.update_file_version(
                key, file_data, client_ip, a.user_id, a.display)

        if not success:
            return _deny(msg, 400)
        current_v = metadata.get_versions(key).get("current_version", "V1")
        audit_project("上传新版本", key,
                      detail=f"{'ZIP' if lower.endswith('.zip') else 'HTML'} -> {current_v}")
        user_events.record("version_uploaded", a.user_id, project_key=key,
                           context="zip" if lower.endswith(".zip") else "html")
        notifications.notify_version_uploaded(a.user_id, key, current_v)
        return jsonify({"success": True, "message": msg, "version": current_v})

    @app.route("/api/files/<path:key>/versions/<version>/restore", methods=["PUT"])
    def restore_version(key, version):
        meta = metadata.get_file_meta(key)
        if not meta:
            return _deny("文件不存在", 404)
        if not can_manage(meta, actor()):
            return _deny("无权恢复此版本", 403)
        success, message = file_manager.restore_version_file(key, version, True)
        if success:
            audit_project("恢复版本", key, detail=f"-> {version}")
            user_events.record("project_updated", actor().user_id, project_key=key)
            return jsonify({"success": True, "message": message})
        return _deny(message, 400)

    @app.route("/api/files/<path:key>/versions/<version>", methods=["DELETE"])
    def delete_version(key, version):
        meta = metadata.get_file_meta(key)
        if not meta:
            return _deny("文件不存在", 404)
        if not can_manage(meta, actor()):
            return _deny("无权删除此版本", 403)
        success, message = file_manager.delete_version_file(key, version, True)
        if success:
            audit_project("删除版本", key, detail=f"{version}")
            user_events.record("project_updated", actor().user_id, project_key=key)
            return jsonify({"success": True, "message": message})
        return _deny(message, 400)

    @app.route("/api/files/<path:key>", methods=["DELETE"])
    def delete_file(key):
        meta = metadata.get_file_meta(key)
        allowed = can_manage(meta, actor())
        if meta and not allowed:
            return _deny("无权删除此项目", 403)
        if not meta and not actor().is_admin:
            # 无元数据的遗留文件只有管理员能清理
            return _deny("无权删除此项目", 403)
        # 先取标题再删，否则删完就查不到了
        title = _project_title(key)
        success, message = file_manager.delete_file(key, True)
        if success:
            a = actor()
            # 一并清掉该项目的授权记录（需求 6.7）：留着是脏数据，而且万一日后
            # 有新项目复用了同一个标识，旧授权会凭空生效
            dropped = project_grants.drop_project(key)
            audit.log("project", "删除项目", ip=get_client_ip(), target=title,
                      detail=f"同时清理 {dropped} 条授权记录" if dropped else "",
                      actor_id=a.user_id, actor_name=a.display)
            user_events.record("project_deleted", a.user_id, project_key=key)
            return jsonify({"success": True, "message": message})
        status = 404 if "不存在" in message else 400
        return _deny(message, status)

    # ── 新项目上传审核 ───────────────────────────────────────────────────────

    def _admin_reviewer_ids():
        """全部可用的管理员 —— 上传审核的审批人集合。"""
        out = []
        for entry in user_directory.list_admins():
            uid = entry.get("userId", "")
            profile = accounts.get_profile(uid)
            usable, _reason = accounts.is_usable(profile)
            if profile and usable and profile.get("email"):
                out.append(uid)
        return out

    def _send_upload_review_emails(pending_id, uploader, approver_ids):
        """
        给每名管理员发一封带独立令牌的审核邮件，返回 (成功数, 失败数)。

        每人一份独立令牌，理由与授权审批一致：令牌是一次性的，共用会导致第一个
        打开确认页的人消费掉它，其余人点开只看到「已失效」，也无法判断是谁处理的。
        """
        import time

        record = pending_uploads.get(pending_id) or {}
        review_ttl_days = pending_uploads.review_ttl_days(record)
        now = int(time.time())
        expires_at = record.get("expires_at")
        if (isinstance(expires_at, int) and not isinstance(expires_at, bool)
                and expires_at > now):
            token_expires_at = expires_at
        else:
            # create() 已写绝对到期点；这条仅覆盖升级期间读到不完整历史记录的
            # 防御性降级，正常新记录不会走这里。
            token_expires_at = now + review_ttl_days * 86400
        token_ttl = max(1, token_expires_at - now)

        sent = failed = 0
        for approver_id in approver_ids:
            email = user_directory.get_email(approver_id)
            if not email:
                failed += 1
                continue
            jti = session_store.register_grant_token(
                pending_id, uploader.user_id, approver_id,
                ttl=token_ttl, kind="upload")
            token = signing.issue_upload_review_credential(
                pending_id, uploader.user_id, approver_id, jti,
                expires_at=token_expires_at)
            base = config.ADMIN_ORIGIN or request.host_url.rstrip("/")
            confirm_url = f"{base}/uploads/review?t={quote(token, safe='')}"
            content = mail_templates.upload_review_email(
                uploader_name=uploader.display,
                uploader_dept=uploader.department or "未填写",
                uploader_email=uploader.email,
                original_name=record.get("original_name", ""),
                title=record.get("title", ""),
                size_kb=max(1, int(record.get("size", 0) / 1024)),
                kind=record.get("kind", ""),
                entry_count=record.get("entry_count", 0),
                created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                confirm_url=confirm_url,
                ttl_days=review_ttl_days,
            )
            try:
                mailer.send(email, content["subject"], content["text"],
                            content["html"])
                sent += 1
            except mailer.MailError as e:
                logger.warning("上传审核邮件发送失败 环节=%s", e.stage)
                failed += 1
        return sent, failed

    @app.route("/api/pending-uploads", methods=["GET"])
    def pending_upload_list():
        """
        待审列表。管理员看全部；其他人只看自己提交的（他要知道自己那条批没批）。
        """
        a = actor()
        pending_uploads.sweep_expired()
        if permissions.can_manage_accounts(a):
            return jsonify({"success": True,
                            "data": pending_uploads.list_all(),
                            "isReviewer": True})
        mine = [pending_uploads._public(pid, r)
                for pid, r in pending_uploads._bucket(
                    metadata.load_metadata()).items()
                if isinstance(r, dict) and r.get("uploader_id") == a.user_id]
        mine.sort(key=lambda x: x["createdAt"], reverse=True)
        return jsonify({"success": True, "data": mine, "isReviewer": False})

    @app.route("/api/pending-uploads/<pending_id>/approve", methods=["POST"])
    def pending_upload_approve(pending_id):
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可审核上传", 403)
        record = pending_uploads.get(pending_id)
        ok, message, status, keys = pending_uploads.approve(
            pending_id, a.user_id, channel=pending_uploads.CHANNEL_ADMIN)
        if not ok:
            return _deny(message, status)
        audit.log("project", "上传审核通过", ip=get_client_ip(),
                  target=(record or {}).get("title", "") or pending_id,
                  detail=f"上传者={(record or {}).get('uploader_email', '')}；"
                         f"发布 {len(keys)} 个项目；渠道=界面",
                  actor_id=a.user_id, actor_name=a.display)
        uploader_id = (record or {}).get("uploader_id", "")
        user_events.record("upload_approved", uploader_id,
                           actor_user_id=a.user_id, context="admin")
        for key in keys:
            user_events.record("project_created", uploader_id,
                               actor_user_id=a.user_id, project_key=key,
                               context="admin")
        notifications.notify_project_created(uploader_id, keys)
        if record:
            uploads_routes._notify_uploader(record, True, keys=keys)
        return jsonify({"success": True, "message": message, "keys": keys})

    @app.route("/api/pending-uploads/<pending_id>/reject", methods=["POST"])
    def pending_upload_reject(pending_id):
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可审核上传", 403)
        data = request.get_json(silent=True) or {}
        reason = str(data.get("reason", "") or "审核未通过")
        record = pending_uploads.get(pending_id)
        ok, message, status = pending_uploads.reject(
            pending_id, a.user_id, reason=reason,
            channel=pending_uploads.CHANNEL_ADMIN)
        if not ok:
            return _deny(message, status)
        audit.log("project", "上传审核拒绝", ip=get_client_ip(),
                  target=(record or {}).get("title", "") or pending_id,
                  detail=f"上传者={(record or {}).get('uploader_email', '')}；"
                         f"原因={reason}；渠道=界面",
                  actor_id=a.user_id, actor_name=a.display)
        user_events.record("upload_rejected", (record or {}).get("uploader_id", ""),
                           actor_user_id=a.user_id, context="admin")
        if record:
            uploads_routes._notify_uploader(record, False, reason=reason)
        return jsonify({"success": True, "message": message})

    @app.route("/api/pending-uploads/<pending_id>/download", methods=["GET"])
    def pending_upload_download(pending_id):
        """
        超管在界面上下载待审文件查看。

        与邮件里那个下载入口一样强制 attachment + nosniff：待审内容是未经审核的
        任意 HTML，在管理域内联渲染它就能读到管理员的会话。
        """
        if not permissions.can_manage_accounts(actor()):
            return _deny("仅管理员可下载待审文件", 403)
        record = pending_uploads.get(pending_id)
        data = pending_uploads.payload_bytes(pending_id)
        if record is None or data is None:
            return _deny("待审文件不存在", 404)
        name = record.get("original_name") or "payload"
        safe_name = "".join(c for c in name
                            if c.isprintable() and c not in '"\\\r\n')
        from flask import Response
        return Response(data, mimetype="application/octet-stream", headers={
            "Content-Disposition": f'attachment; filename="{safe_name or "payload"}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
            "Cache-Control": "no-store",
        })

    # ── 项目访问授权：查询与申请 ─────────────────────────────────────────────

    @app.route("/api/projects/<path:key>/access", methods=["GET"])
    def project_access(key):
        """当前用户对该项目的授权状态，供前端决定卡片能否点开。"""
        meta = metadata.get_file_meta(key)
        if meta is None:
            return _deny("项目不存在", 404)
        a = actor()
        allowed = project_grants.has_access(meta, a, key)
        payload = {"success": True, "hasAccess": allowed}
        if not allowed:
            payload["denial"] = project_grants.access_denial(meta, key, a)
        return jsonify(payload)

    @app.route("/api/projects/<path:key>/access-request", methods=["POST"])
    def request_project_access(key):
        """
        发起授权申请，并向审批人发邮件。

        顺序是刻意的：**先落 pending 记录，再发邮件**。反过来先发信的话，一次
        重复点击就能给审批人发第二封信 —— 而 create_request 正是靠「已有 pending
        记录」来去重的。代价是发信失败时会留下一条 pending 记录，此时申请人看到
        「已提交」但审批人没收到信；这一点由返回的提示文案交代清楚，并且超管在
        「访问授权」界面里能看到这条待审批记录，仍然可以直接处理。
        """
        meta = metadata.get_file_meta(key)
        if meta is None:
            return _deny("项目不存在", 404)
        a = actor()
        if project_grants.has_access(meta, a, key):
            return jsonify({"success": True, "message": "你已有该项目的访问权限",
                            "hasAccess": True})

        approver_ids = project_grants.approvers_for(meta)
        created, message, status = project_grants.create_request(key, a, approver_ids)
        if not created:
            return jsonify({"success": status == 200, "message": message}), status

        title = _project_title(key)
        sent, failed = _send_approval_emails(key, a, approver_ids, title)
        audit.log("project", "授权申请", ip=get_client_ip(), target=title,
                  detail=f"申请人={a.display}；已通知 {sent} 人"
                         + (f"，{failed} 封发送失败" if failed else ""),
                  actor_id=a.user_id, actor_name=a.display)
        user_events.record("grant_requested", a.user_id,
                           project_key=key, context="email")
        grant = project_grants.get_grant(key, a.user_id) or {}
        notifications.notify_grant_request(
            key, a.user_id, approver_ids, grant.get("requested_at", ""))

        if sent == 0:
            return jsonify({
                "success": True,
                "message": "申请已记录，但审批邮件发送失败，请联系管理员",
                "requestStatus": project_grants.STATUS_PENDING,
            })
        return jsonify({"success": True, "message": message,
                        "requestStatus": project_grants.STATUS_PENDING})

    def _send_approval_emails(project_key: str, applicant, approver_ids,
                              title: str):
        """
        给每个审批人发一封带独立令牌的审批邮件，返回 (成功数, 失败数)。

        每人一份独立令牌而不是共用一份：令牌是一次性的，共用会导致第一个打开
        确认页的人消费掉它，其余人点开只能看到「已失效」，无法判断到底是谁批的。
        独立令牌下谁先提交谁生效，其余人的令牌在状态变更后自然失效。
        """
        sent = failed = 0
        for approver_id in approver_ids:
            email = user_directory.get_email(approver_id)
            if not email:
                failed += 1
                continue
            jti = session_store.register_grant_token(
                project_key, applicant.user_id, approver_id)
            token = signing.issue_grant_credential(
                project_key, applicant.user_id, approver_id, jti)
            base = config.ADMIN_ORIGIN or request.host_url.rstrip("/")
            confirm_url = f"{base}/grants/approve?t={quote(token, safe='')}"
            content = mail_templates.approval_email(
                applicant_name=applicant.display,
                applicant_dept=applicant.department or "未填写",
                applicant_email=applicant.email,
                project_title=title,
                requested_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                confirm_url=confirm_url,
            )
            try:
                mailer.send(email, content["subject"], content["text"],
                            content["html"])
                sent += 1
            except mailer.MailError as e:
                logger.warning("审批邮件发送失败 环节=%s", e.stage)
                failed += 1
        return sent, failed

    # ── 指定负责人（超管）───────────────────────────────────────────────────

    @app.route("/api/projects/owner", methods=["POST"])
    def assign_owner():
        """
        批量指定负责人。校验顺序固定为 权限(403) → 参数(400) → 项目存在性(404)，
        并且全有或全无 —— 任一项目标识不存在则整批不改动。
        """
        if not can_assign_owner(actor()):
            return _deny("仅管理员可指定负责人", 403)

        data = request.get_json(silent=True) or {}
        raw_keys = data.get("keys")
        owner_id = (data.get("ownerId") or "").strip()
        if not isinstance(raw_keys, list) or not owner_id:
            return _deny("参数不完整", 400)

        keys = list(dict.fromkeys(k for k in raw_keys if isinstance(k, str) and k))
        if len(keys) == 0 or len(keys) > 100:
            return _deny("项目数量必须在 1~100 之间", 400)

        target = user_directory.get_user(owner_id)
        if not target:
            return _deny("该员工尚未登录过本系统，请让他先用飞书登录一次", 400)
        owner_name = target.get("name") or owner_id

        ok, missing, previous = metadata.set_owners_bulk(keys, owner_id, owner_name)
        if not ok:
            return _deny(f"项目不存在：{missing[0]}", 404)

        for key in keys:
            audit_project("指定负责人", key,
                          detail=f"{previous.get(key) or '（无）'} -> {owner_id}")
        return jsonify({"success": True,
                        "message": f"已为 {len(keys)} 个项目指定负责人",
                        "ownerName": owner_name})

    # ── 访问授权管理 ─────────────────────────────────────────────────────────

    @app.route("/api/grants", methods=["GET"])
    def grants_list():
        """
        授权记录查询，三个视角：不带参数的总览、`?project=<key>`、`?user=<user_id>`。

        管理员与运维可查看全部；项目负责人及其他收到过申请的审批人只能看与自己
        有关的项目（需求 8.8）。按用户视角对非管理员关闭 —— 那个视角天然跨项目，
        没法按「是不是你的项目」裁剪，给了就等于让审批人看到全站的授权分布。

        明细里的 `canDecide` 与总览里的 `myPending` 表示「当前操作者自己能处理」，
        管理员能看全部但不一定能处理全部，只有运维可以处理全部待审批申请。
        """
        a = actor()
        project_key = request.args.get("project", "").strip()
        user_id = request.args.get("user", "").strip()

        if project_key:
            meta = metadata.get_file_meta(project_key)
            if meta is None:
                return _deny("项目不存在", 404)
            if not project_grants.can_view_project(
                    a, meta, project_grants.records_of(project_key)):
                return _deny("无权查看此项目的访问授权", 403)
            return jsonify({"success": True,
                            "data": project_grants.list_by_project(project_key, a)})

        if user_id:
            if not permissions.can_manage_grants(a):
                return _deny("无权查看访问授权", 403)
            return jsonify({"success": True,
                            "data": project_grants.list_by_user(user_id, a)})
        if not project_grants.has_inbox(a):
            return _deny("无权查看访问授权", 403)
        return jsonify({"success": True,
                        "data": project_grants.summary_for(a)})

    @app.route("/api/grants/approval-link", methods=["POST"])
    def grants_approval_link():
        """
        为「自己能处理」的一条待审批申请签发处理链接，供站内「前往处理」使用。

        链接指向与审批邮件完全相同的两段式确认页（GET 只读、POST 才落库），所以
        站内入口和邮件入口走的是同一条审批路径，行为与审计保持一致。令牌绑定当前
        操作者，登记的有效期只有 1 小时：它会出现在浏览器地址栏和历史记录里，
        不该像邮件令牌那样长期有效。通知本身不保存令牌，每次点击现签发。
        """
        a = actor()
        data = request.get_json(silent=True) or {}
        project_key = str(data.get("projectKey", "")).strip()
        applicant_id = str(data.get("userId", "")).strip()
        if not project_key or not applicant_id:
            return _deny("参数不完整", 400)
        meta = metadata.get_file_meta(project_key)
        if meta is None:
            return _deny("项目不存在", 404)
        records = project_grants.records_of(project_key)
        if not project_grants.can_view_project(a, meta, records):
            return _deny("无权处理此项目的访问申请", 403)
        record = records.get(applicant_id)
        if not isinstance(record, dict):
            return _deny("申请记录不存在", 404)
        if record.get("status") != project_grants.STATUS_PENDING:
            return _deny("该申请已被处理", 409)
        if not project_grants.can_decide(a, meta, record):
            return _deny("你无权处理该申请，仅可查看", 403)

        jti = session_store.register_grant_token(
            project_key, applicant_id, a.user_id, ttl=3600)
        token = signing.issue_grant_credential(
            project_key, applicant_id, a.user_id, jti)
        return jsonify({
            "success": True,
            "path": f"/grants/approve?t={quote(token, safe='')}",
        })

    @app.route("/api/grants", methods=["POST"])
    def grants_add():
        """
        直接授权（超管），支持一个用户对多个项目批量。

        校验顺序固定为 权限(403) → 参数(400) → 项目存在性(404)（需求 8.6），
        且任一项目不存在则整个请求不生效 —— 部分成功会让调用方无法判断到底
        哪些生效了，而重试又会把已成功的再走一遍。
        """
        a = actor()
        if not permissions.can_manage_grants(a):
            return _deny("仅管理员可直接授权", 403)

        data = request.get_json(silent=True) or {}
        user_id = str(data.get("userId", "")).strip()
        keys = data.get("projectKeys")
        if isinstance(keys, str):
            keys = [keys]
        if not user_id or not isinstance(keys, list):
            return _deny("参数不完整", 400)

        # 去重且保持顺序，便于逐条审计时的可读性
        unique = list(dict.fromkeys(k for k in (str(x).strip() for x in keys) if k))
        if not unique:
            return _deny("请至少选择一个项目", 400)
        if len(unique) > project_grants.BATCH_MAX:
            return _deny(f"单次最多 {project_grants.BATCH_MAX} 个项目", 400)
        if accounts.get_profile(user_id) is None:
            return _deny("该用户尚未登录过本系统，请让他先登录一次", 400)

        missing = [k for k in unique if metadata.get_file_meta(k) is None]
        if missing:
            return _deny(f"项目不存在：{missing[0]}", 404)

        granted = 0
        for key in unique:
            ok, _message, _status = project_grants.admin_grant(key, user_id, a)
            if ok:
                granted += 1
                user_events.record("grant_approved", user_id,
                                   actor_user_id=a.user_id, project_key=key,
                                   context="admin")
                audit.log("project", "授予访问权限", ip=get_client_ip(),
                          target=_project_title(key),
                          detail=f"授予对象={user_directory.get_display_name(user_id)}；渠道=管理员",
                          actor_id=a.user_id, actor_name=a.display)
        return jsonify({"success": True, "message": f"已授权 {granted} 个项目",
                        "granted": granted})

    @app.route("/api/grants/<path:key>/<user_id>", methods=["DELETE"])
    def grants_revoke(key, user_id):
        """撤销授权。管理员可撤销任意；项目负责人只能撤销自己项目的。"""
        a = actor()
        meta = metadata.get_file_meta(key)
        if meta is None:
            return _deny("项目不存在", 404)
        if not permissions.can_manage_grants(a, meta):
            return _deny("无权撤销此项目的访问授权", 403)
        ok, message, status = project_grants.revoke(key, user_id, a)
        if not ok:
            return _deny(message, status)
        user_events.record("grant_revoked", user_id,
                           actor_user_id=a.user_id, project_key=key,
                           context="admin")
        audit.log("project", "撤销访问权限", ip=get_client_ip(),
                  target=_project_title(key),
                  detail=f"撤销对象={user_directory.get_display_name(user_id)}",
                  actor_id=a.user_id, actor_name=a.display)
        return jsonify({"success": True, "message": message})

    # ── 账号管理（超管）─────────────────────────────────────────────────────

    @app.route("/api/accounts", methods=["GET"])
    def accounts_list():
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可查看账号列表", 403)
        return jsonify({"success": True,
                        "data": accounts.list_accounts(
                            include_admin_role=a.is_super)})

    @app.route("/api/accounts/<user_id>", methods=["GET"])
    def account_detail(user_id):
        """用户画像详情。只返回可解释的结构化数据，不读取滚动审计作为画像真相源。"""
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可查看用户画像", 403)
        if (not user_id or len(user_id) > 64
                or not all(ch.isalnum() or ch in "_-" for ch in user_id)):
            return _deny("用户标识格式非法", 400)
        account = accounts.get_account(user_id, include_admin_role=a.is_super)
        if account is None:
            return _deny("账号不存在", 404)

        meta = metadata.load_metadata()
        owned_projects = []
        created_projects = []
        maintained_projects = []
        project_lookup = {}
        for key, item in meta.items():
            if not key.startswith("file:") or not isinstance(item, dict):
                continue
            versions = item.get("versions", {})
            versions = versions if isinstance(versions, dict) else {}
            public = {
                "key": key,
                "title": item.get("title") or key[5:],
                "productLine": item.get("product_line", ""),
                "ownerId": item.get("owner_id", ""),
                "ownerName": user_directory.get_display_name(
                    item.get("owner_id", ""), item.get("owner_name", "")),
                "currentVersion": item.get("current_version", "V1"),
                "createdAt": item.get("init_upload_time") or item.get("upload_time", ""),
                "updatedAt": item.get("upload_time", ""),
                "versionsUploaded": sum(
                    1 for value in versions.values()
                    if isinstance(value, dict) and value.get("owner_id") == user_id),
            }
            project_lookup[key] = public
            if item.get("owner_id") == user_id:
                owned_projects.append(public)
            first = versions.get("V1")
            if isinstance(first, dict) and first.get("owner_id") == user_id:
                created_projects.append(public)
            if public["versionsUploaded"]:
                maintained_projects.append(public)

        for collection in (owned_projects, created_projects, maintained_projects):
            collection.sort(key=lambda value: value.get("updatedAt", ""), reverse=True)

        persona = user_events.profile(user_id)
        legacy_views = access_stats.recent_counts(user_id)
        recent_projects = []
        seen_recent = set()
        for item in persona.get("recentProjects", []):
            key = item.get("projectKey", "")
            project = project_lookup.get(key)
            if not project:
                continue
            recent_projects.append({
                **project,
                "lastViewedAt": item.get("lastViewedAt", ""),
                "views": int(item.get("views", 0) or 0),
                "recentViews": legacy_views.get(key, 0),
            })
            seen_recent.add(key)
        for key, count in sorted(legacy_views.items(), key=lambda pair: pair[1], reverse=True):
            if key in seen_recent or key not in project_lookup:
                continue
            recent_projects.append({**project_lookup[key], "lastViewedAt": "",
                                    "views": count, "recentViews": count})

        grants = project_grants.list_by_user(user_id)
        pending = []
        for record in pending_uploads.list_by_user(user_id):
            pending.append({
                "title": record.get("title", ""),
                "originalName": record.get("original_name", ""),
                "kind": record.get("kind", ""),
                "status": record.get("status", ""),
                "createdAt": record.get("created_at", ""),
                "decidedAt": record.get("decided_at", ""),
                "decidedBy": user_directory.get_display_name(
                    record.get("decided_by", "")) if record.get("decided_by") else "",
                "publishedKeys": record.get("published_keys", []),
            })
        pending.sort(key=lambda value: value.get("createdAt", ""), reverse=True)

        # 平台协作关系只来自项目、授权和审批；不声称代表现实人脉。
        nodes = [{"id": f"user:{user_id}", "type": "user",
                  "label": account.get("name") or account.get("email") or user_id,
                  "primary": True}]
        edges = []
        node_ids = {f"user:{user_id}"}

        def add_project_edges(items, relation):
            for project in items[:50]:
                node_id = f"project:{project['key']}"
                if node_id not in node_ids:
                    nodes.append({"id": node_id, "type": "project",
                                  "label": project["title"], "projectKey": project["key"]})
                    node_ids.add(node_id)
                edges.append({"source": f"user:{user_id}", "target": node_id,
                              "relation": relation, "sourceType": "metadata"})

        add_project_edges(owned_projects, "负责")
        add_project_edges(created_projects, "创建")
        add_project_edges(maintained_projects, "维护")
        for grant in grants[:50]:
            key = grant.get("projectKey", "")
            node_id = f"project:{key}"
            if node_id not in node_ids:
                nodes.append({"id": node_id, "type": "project",
                              "label": grant.get("projectTitle") or key,
                              "projectKey": key})
                node_ids.add(node_id)
            edges.append({"source": f"user:{user_id}", "target": node_id,
                          "relation": "申请授权" if grant.get("channel") == "email" else "获授权",
                          "status": grant.get("status", ""), "sourceType": "grant"})

        approvals_done = 0
        grants_bucket = project_grants._bucket(meta)
        for project_key, records in grants_bucket.items():
            if not isinstance(records, dict):
                continue
            for applicant_id, record in records.items():
                if not isinstance(record, dict):
                    continue
                decided_by = record.get("decided_by", "")
                if applicant_id == user_id and decided_by:
                    other_id = f"user:{decided_by}"
                    if other_id not in node_ids:
                        nodes.append({"id": other_id, "type": "user",
                                      "label": user_directory.get_display_name(decided_by)})
                        node_ids.add(other_id)
                    edges.append({"source": other_id, "target": f"user:{user_id}",
                                  "relation": "审批授权", "status": record.get("status", ""),
                                  "projectKey": project_key, "sourceType": "grant"})
                if decided_by == user_id and applicant_id != user_id:
                    approvals_done += 1
                    other_id = f"user:{applicant_id}"
                    if other_id not in node_ids:
                        nodes.append({"id": other_id, "type": "user",
                                      "label": user_directory.get_display_name(applicant_id)})
                        node_ids.add(other_id)
                    edges.append({"source": f"user:{user_id}", "target": other_id,
                                  "relation": "审批授权", "status": record.get("status", ""),
                                  "projectKey": project_key, "sourceType": "grant"})

        scores = [
            {"role": "产品", "score": len(owned_projects) * 2 + approvals_done * 2,
             "evidence": [f"负责 {len(owned_projects)} 个项目",
                          f"审批 {approvals_done} 次平台协作"]},
            {"role": "设计", "score": len(created_projects) * 3 + len(maintained_projects) * 2,
             "evidence": [f"创建 {len(created_projects)} 个原型",
                          f"维护 {len(maintained_projects)} 个项目"]},
            {"role": "研发", "score": min(3, len(recent_projects)),
             "evidence": [f"近期浏览 {len(recent_projects)} 个不同项目"]},
        ]
        possible_roles = []
        for candidate in sorted(scores, key=lambda value: value["score"], reverse=True):
            if candidate["score"] < 3:
                continue
            possible_roles.append({
                "role": candidate["role"],
                "confidence": round(min(0.9, candidate["score"] / (candidate["score"] + 5)), 2),
                "evidence": candidate["evidence"],
            })
        if not possible_roles:
            possible_roles = [{"role": "未知", "confidence": 0,
                               "evidence": ["当前结构化行为数据不足"]}]

        audit_management("查看用户画像", target=account.get("name") or user_id,
                    detail=f"用户标识={user_id}")
        return jsonify({"success": True, "data": {
            "account": account,
            "summary": {
                "ownedProjects": len(owned_projects),
                "createdProjects": len(created_projects),
                "maintainedProjects": len(maintained_projects),
                "grants": len(grants),
                "pendingUploads": len(pending),
            },
            "ownedProjects": owned_projects,
            "createdProjects": created_projects,
            "maintainedProjects": maintained_projects,
            "recentViews": recent_projects[:50],
            "persona": persona,
            "grants": grants,
            "uploadReviews": pending,
            "possibleRoles": possible_roles,
            "graph": {"nodes": nodes[:100], "edges": edges[:200],
                      "label": "平台协作关系", "incomplete": True},
        }})

    def _runtime_policy_payload(policy):
        """Add public UI metadata without ever serializing deployment secrets."""
        payload = dict(policy)
        payload.pop("updatedBy", None)
        payload["envDefaults"] = system_config.runtime_policy_env_defaults()
        payload["limits"] = system_config.runtime_policy_limits()
        payload["previewSandboxAvailable"] = config.AUTH_MODE != "gateway"
        payload["previewSandboxEffective"] = bool(
            payload.get("previewSandbox") and config.AUTH_MODE != "gateway")
        # gateway 形态下 Nginx 在应用之前就要求登录，应用层的开关管不到那一层
        payload["guestBrowseAvailable"] = config.AUTH_MODE != "gateway"
        return payload

    def _runtime_policy_change_detail(before, after, account_sync):
        """Build an audit-safe summary: counts and switches, never secrets or raw payloads."""
        parts = [f"revision {before['revision']}→{after['revision']}"]
        if before["internalEmailDomains"] != after["internalEmailDomains"]:
            parts.append("内部域名数量 "
                         f"{len(before['internalEmailDomains'])}→"
                         f"{len(after['internalEmailDomains'])}")
        for key, label in (
            ("grantScope", "授权范围"),
            ("externalUploadReview", "外部上传审核"),
            ("pendingUploadTtlDays", "待审保留期"),
            ("pendingUploadMaxPerUser", "单用户待审上限"),
            ("previewSandbox", "原型 sandbox"),
            ("guestBrowse", "后登录模式"),
        ):
            if before[key] != after[key]:
                parts.append(f"{label} {before[key]}→{after[key]}")
        if account_sync:
            parts.append(f"重分类 {account_sync.get('reclassified', 0)} 个账号；"
                         f"重算 {account_sync.get('recalculated', 0)} 个到期日")
        return "；".join(parts)

    @app.route("/api/settings/runtime-policy", methods=["GET"])
    def runtime_policy_get():
        if not permissions.can_manage_accounts(actor()):
            return _deny("仅管理员可查看运行策略", 403)
        return jsonify({"success": True,
                        "data": _runtime_policy_payload(
                            system_config.get_runtime_policy())})

    @app.route("/api/settings/runtime-policy", methods=["PUT"])
    def runtime_policy_set():
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可修改运行策略", 403)
        data = request.get_json(silent=True) or {}
        before = system_config.get_runtime_policy()
        ok, message, status, current = system_config.set_runtime_policy(
            {
                "internalEmailDomains": data.get("internalEmailDomains"),
                "grantScope": data.get("grantScope"),
                "externalUploadReview": data.get("externalUploadReview"),
                "pendingUploadTtlDays": data.get("pendingUploadTtlDays"),
                "pendingUploadMaxPerUser": data.get("pendingUploadMaxPerUser"),
                "previewSandbox": data.get("previewSandbox"),
                # 新增字段：缺省时沿用当前值，而不是报错。发布期间仍开着旧版
                # 页面的管理员保存其他策略时不会因为少了这个字段而失败，
                # 也不会把后登录模式意外关掉或打开。
                "guestBrowse": data.get("guestBrowse", before.get("guestBrowse")),
            },
            data.get("expectedRevision"), a.user_id)
        if not ok:
            return jsonify({"success": False, "message": message,
                            "data": _runtime_policy_payload(current)}), status

        account_sync = {}
        sync_warning = ""
        if before["internalEmailDomains"] != current["internalEmailDomains"]:
            try:
                account_sync = accounts.reclassify_accounts_and_apply_ttl()
            except Exception as exc:  # noqa: BLE001 — policy itself is already durable
                logger.exception("内部域名策略已保存，但账号归类同步失败：%s", exc)
                sync_warning = "账号档案将在下次登录或访问时重新归类"

        detail = _runtime_policy_change_detail(before, current, account_sync)
        if sync_warning:
            detail = f"{detail}；账号同步失败，已降级为按后续访问收敛"
        audit_management("修改运行策略", target="管理员设置中心", detail=detail)
        response_message = message if not sync_warning else f"{message}；{sync_warning}"
        payload = _runtime_policy_payload(current)
        if account_sync:
            payload["accountSync"] = account_sync
        if sync_warning:
            payload["accountSyncWarning"] = sync_warning
        return jsonify({"success": True, "message": response_message,
                        "data": payload})

    def _reclaim_theme_asset_ids(candidate_ids=()):
        """延迟回收已解除引用的资源，并顺便清理足够老的崩溃遗留对象。"""
        import theme_assets

        try:
            theme_assets.cleanup_stale_staging()
            candidates = set(candidate_ids or ())
            candidates.update(theme_assets.list_final_asset_ids_older_than(
                theme_assets.ORPHAN_GRACE_SECONDS))
            reclaimable = system_config.find_unreferenced_theme_asset_ids(candidates)
        except Exception as exc:  # noqa: BLE001
            # metadata 或磁盘暂时不可用时宁可留下孤儿，也不能冒险删除仍被引用的图。
            logger.warning("主题资源延迟回收跳过：%s", exc)
            return
        for asset_id in reclaimable:
            if not theme_assets.remove_asset(asset_id):
                logger.warning("主题资源延迟回收失败：%s", asset_id[:8])

    @app.route("/api/settings/theme", methods=["GET"])
    def theme_settings_get():
        # 配置本身不敏感，所有已登录用户都要读取才能渲染同一套皮肤；
        # 最近操作者标识只属于审计信息，不下发给普通用户。
        public = dict(system_config.get_theme_settings())
        public.pop("updatedBy", None)
        return jsonify({"success": True, "data": public})

    @app.route("/api/settings/theme", methods=["PUT"])
    def theme_settings_set():
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可修改主题配置", 403)
        data = request.get_json(silent=True) or {}
        before = system_config.get_theme_settings()
        ok, message, status, current = system_config.set_theme_settings(
            {"schemaVersion": data.get("schemaVersion", 4),
             "light": data.get("light"), "dark": data.get("dark")},
            data.get("expectedRevision"), a.user_id)
        if not ok:
            return jsonify({"success": False, "message": message,
                            "data": current}), status
        audit_management("修改主题配置", target="双主题皮肤",
                         detail=f"revision {before['revision']}→{current['revision']}")
        return jsonify({"success": True, "message": message, "data": current})

    @app.route("/api/settings/theme/reset", methods=["POST"])
    def theme_settings_reset():
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可恢复默认主题", 403)
        data = request.get_json(silent=True) or {}
        before = system_config.get_theme_settings()
        ok, message, status, current = system_config.reset_theme_settings(
            data.get("expectedRevision"), a.user_id)
        if not ok:
            return jsonify({"success": False, "message": message,
                            "data": current}), status
        audit_management("恢复默认主题", target="双主题皮肤",
                         detail=f"revision {before['revision']}→{current['revision']}")
        return jsonify({"success": True, "message": message, "data": current})

    @app.route("/api/settings/theme-schemes", methods=["GET"])
    def theme_schemes_get():
        if not permissions.can_manage_accounts(actor()):
            return _deny("仅管理员可查看外观方案", 403)
        # 首次读取在事务内把既有 ui_theme 迁移为“默认外观方案”。
        return jsonify({"success": True,
                        "data": system_config.get_theme_scheme_catalog()})

    @app.route("/api/settings/theme-schemes", methods=["POST"])
    def theme_schemes_create():
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可新建外观方案", 403)
        data = request.get_json(silent=True) or {}
        ok, message, status, catalog = system_config.create_theme_scheme(
            data.get("name"), data.get("copyFromId"),
            data.get("expectedRevision"), a.user_id)
        if not ok:
            return jsonify({"success": False, "message": message, "data": catalog}), status
        audit_management("新建外观方案", target="外观设置",
                         detail=f"从现有方案复制：{str(data.get('copyFromId') or 'current')[:64]}")
        return jsonify({"success": True, "message": message, "data": catalog})

    @app.route("/api/settings/theme-schemes/<scheme_id>", methods=["PATCH"])
    def theme_scheme_rename(scheme_id):
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可重命名外观方案", 403)
        data = request.get_json(silent=True) or {}
        ok, message, status, catalog = system_config.rename_theme_scheme(
            scheme_id, data.get("name"), data.get("expectedRevision"), a.user_id)
        if not ok:
            return jsonify({"success": False, "message": message, "data": catalog}), status
        audit_management("重命名外观方案", target="外观设置",
                         detail=f"方案标识：{scheme_id[:64]}")
        return jsonify({"success": True, "message": message, "data": catalog})

    @app.route("/api/settings/theme-schemes/<scheme_id>/settings", methods=["PUT"])
    def theme_scheme_settings_set(scheme_id):
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可修改外观方案", 403)
        data = request.get_json(silent=True) or {}
        ok, message, status, catalog = system_config.update_theme_scheme_settings(
            scheme_id,
            {"schemaVersion": data.get("schemaVersion", 4),
             "light": data.get("light"), "dark": data.get("dark")},
            data.get("expectedRevision"), a.user_id)
        if not ok:
            return jsonify({"success": False, "message": message, "data": catalog}), status
        audit_management("修改外观方案", target="外观设置",
                         detail=f"方案标识：{scheme_id[:64]}")
        return jsonify({"success": True, "message": message, "data": catalog})

    @app.route("/api/settings/theme-schemes/<scheme_id>/assets/<slot>", methods=["POST"])
    def theme_scheme_asset_upload(scheme_id, slot):
        """上传一张已解码并规范化的方案私有图片，再以 catalog CAS 绑定。"""
        import theme_assets

        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可上传外观图片", 403)
        if not system_config.is_theme_asset_slot(slot):
            return _deny("外观资源槽位不存在", 404)
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            return _deny("请选择要上传的图片", 400)
        expected_revision_raw = request.form.get("expectedRevision")
        if (not isinstance(expected_revision_raw, str)
                or not expected_revision_raw.isascii()
                or not expected_revision_raw.isdecimal()
                or len(expected_revision_raw) > 16):
            return _deny("expectedRevision 必须是非负整数", 400)
        expected_revision = int(expected_revision_raw)
        try:
            payload, image = theme_assets.normalize_upload(upload)
            asset_id = theme_assets.new_asset_id()
            raw_scale = request.form.get("scale")
            scale = None
            if raw_scale is not None:
                if (not isinstance(raw_scale, str) or not raw_scale.isascii()
                        or not raw_scale.isdecimal() or len(raw_scale) > 3):
                    return _deny("展示比例必须是 0~200 之间的整数", 400)
                scale = int(raw_scale)
            ok, message, reference = system_config.build_theme_asset_reference(
                slot, asset_id, image,
                request.form.get("positionX"), request.form.get("positionY"), scale)
            if not ok:
                return _deny(message, 400)
        except theme_assets.ThemeAssetValidationError as exc:
            return _deny(str(exc), 400)
        except Exception as exc:  # noqa: BLE001
            logger.warning("外观图片解析失败：%s", exc)
            return _deny("图片处理失败，请更换后重试", 400)

        staged_path = None
        published = False
        try:
            staged_path = theme_assets.stage_normalized_asset(payload, asset_id)
            theme_assets.publish_staged_asset(staged_path, asset_id)
            published = True
            ok, message, status, catalog, retired_ids = system_config.replace_theme_scheme_asset(
                scheme_id, slot, reference, expected_revision, a.user_id)
        except theme_assets.ThemeAssetError as exc:
            logger.warning("外观图片存储失败：%s", exc)
            if published:
                _reclaim_theme_asset_ids((asset_id,))
            return _deny("图片保存失败，请稍后重试", 500)
        except Exception as exc:  # noqa: BLE001
            logger.exception("外观图片绑定失败：%s", exc)
            if published:
                _reclaim_theme_asset_ids((asset_id,))
            return _deny("图片保存失败，请稍后重试", 500)
        finally:
            if staged_path is not None:
                theme_assets.discard_staged_asset(staged_path)

        if not ok:
            # CAS 冲突等失败时，刚发布的候选尚无引用，扫描确认后再删。
            _reclaim_theme_asset_ids((asset_id,))
            return jsonify({"success": False, "message": message, "data": catalog}), status
        _reclaim_theme_asset_ids(retired_ids)
        audit_management("上传外观图片", target="外观设置",
                         detail=f"方案标识：{scheme_id[:64]}，槽位：{slot}")
        return jsonify({"success": True, "message": message, "data": catalog})

    @app.route("/api/settings/theme-schemes/<scheme_id>/assets/<slot>", methods=["PATCH"])
    def theme_scheme_asset_layout_set(scheme_id, slot):
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可修改外观图片位置", 403)
        data = request.get_json(silent=True) or {}
        ok, message, status, catalog = system_config.update_theme_scheme_asset_layout(
            scheme_id, slot, data.get("positionX"), data.get("positionY"),
            data.get("expectedRevision"), a.user_id, data.get("scale"))
        if not ok:
            return jsonify({"success": False, "message": message, "data": catalog}), status
        audit_management("调整外观图片位置", target="外观设置",
                         detail=f"方案标识：{scheme_id[:64]}，槽位：{slot}")
        return jsonify({"success": True, "message": message, "data": catalog})

    @app.route("/api/settings/theme-schemes/<scheme_id>/assets/<slot>", methods=["DELETE"])
    def theme_scheme_asset_delete(scheme_id, slot):
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可删除外观图片", 403)
        data = request.get_json(silent=True) or {}
        ok, message, status, catalog, retired_ids = system_config.remove_theme_scheme_asset(
            scheme_id, slot, data.get("expectedRevision"), a.user_id)
        if not ok:
            return jsonify({"success": False, "message": message, "data": catalog}), status
        _reclaim_theme_asset_ids(retired_ids)
        audit_management("删除外观图片", target="外观设置",
                         detail=f"方案标识：{scheme_id[:64]}，槽位：{slot}")
        return jsonify({"success": True, "message": message, "data": catalog})

    @app.route("/api/theme-assets/<scheme_id>/<slot>/<asset_id>", methods=["GET"])
    def theme_asset_read(scheme_id, slot, asset_id):
        """仅服务仍被当前方案引用的图片；管理员可预览其他方案。"""
        import theme_assets

        descriptor = system_config.get_theme_asset_for_read(
            scheme_id, slot, asset_id,
            allow_non_active_scheme=permissions.can_manage_accounts(actor()))
        if descriptor is None:
            # 对未授权和已解除引用的 opaque ID 使用同一 404，避免枚举资源存在性。
            return _deny("资源不存在", 404)
        asset_path = theme_assets.get_asset_path(asset_id)
        if asset_path is None:
            return _deny("资源不存在", 404)
        response = send_file(asset_path, mimetype="image/webp", conditional=True)
        response.headers["Cache-Control"] = "private, max-age=86400, immutable"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        return response

    @app.route("/api/settings/theme-schemes/<scheme_id>/activate", methods=["POST"])
    def theme_scheme_activate(scheme_id):
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可启用外观方案", 403)
        data = request.get_json(silent=True) or {}
        ok, message, status, catalog = system_config.activate_theme_scheme(
            scheme_id, data.get("expectedRevision"), a.user_id)
        if not ok:
            return jsonify({"success": False, "message": message, "data": catalog}), status
        audit_management("启用外观方案", target="外观设置",
                         detail=f"方案标识：{scheme_id[:64]}")
        return jsonify({"success": True, "message": message, "data": catalog})

    @app.route("/api/settings/theme-schemes/<scheme_id>", methods=["DELETE"])
    def theme_scheme_delete(scheme_id):
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可删除外观方案", 403)
        data = request.get_json(silent=True) or {}
        ok, message, status, catalog, retired_ids = system_config.delete_theme_scheme_with_assets(
            scheme_id, data.get("expectedRevision"), a.user_id)
        if not ok:
            return jsonify({"success": False, "message": message, "data": catalog}), status
        _reclaim_theme_asset_ids(retired_ids)
        audit_management("删除外观方案", target="外观设置",
                         detail=f"方案标识：{scheme_id[:64]}")
        return jsonify({"success": True, "message": message, "data": catalog})

    @app.route("/api/settings/account-ttl", methods=["GET"])
    def account_ttl_get():
        """
        当前生效的账号有效期配置与取值区间。

        带上 internalDays / externalDays 查询参数时额外返回影响预演 —— 前端在
        超管改动输入框后调它，把「将有 N 个账号立即失效」显示出来。做成 GET
        的参数而不是单开一个 POST 预演接口：这一步是纯读，没有任何副作用。
        """
        if not permissions.can_manage_accounts(actor()):
            return _deny("仅管理员可查看账号有效期设置", 403)
        current = system_config.get_account_ttl()
        payload = dict(current)
        payload.update(system_config.limits())
        payload["envDefaults"] = system_config.env_defaults()

        probe_internal = request.args.get("internalDays")
        probe_external = request.args.get("externalDays")
        if probe_internal is not None or probe_external is not None:
            ok_i, msg_i, days_i = system_config.validate_ttl(
                probe_internal if probe_internal is not None else current["internalDays"],
                "内部账号有效期")
            ok_e, msg_e, days_e = system_config.validate_ttl(
                probe_external if probe_external is not None else current["externalDays"],
                "外部账号有效期")
            if not ok_i or not ok_e:
                return _deny(msg_i or msg_e, 400)
            payload["impact"] = accounts.ttl_change_impact(days_i, days_e)
        return jsonify({"success": True, "data": payload})

    @app.route("/api/settings/account-ttl", methods=["PUT"])
    def account_ttl_set():
        """
        修改账号有效期天数，并立即按新天数重算全部账号的到期时间。

        两步分别在自己的事务里：先落配置，再重算。顺序不能反 —— 反过来的话
        重算用的是旧天数，等于什么都没做。中间若崩溃，结果是「配置已生效但
        到期日还是旧的」，各账号下次访问时自然收敛，不会留下错误状态。
        """
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可修改账号有效期", 403)
        data = request.get_json(silent=True) or {}
        before = system_config.get_account_ttl()
        ok, message, status, current = system_config.set_account_ttl(
            data.get("internalDays"), data.get("externalDays"))
        if not ok:
            return _deny(message, status)

        changed = accounts.apply_ttl(current["internalDays"],
                                     current["externalDays"])
        audit_management(
            "修改账号有效期",
            target="账号有效期设置",
            detail=f"内部 {before['internalDays']}→{current['internalDays']} 天，"
                   f"外部 {before['externalDays']}→{current['externalDays']} 天；"
                   f"重算 {changed} 个账号的到期时间")
        return jsonify({"success": True, "message": "已保存并生效",
                        "data": {**current, "recalculated": changed}})

    @app.route("/api/settings/smtp/recheck", methods=["POST"])
    def smtp_recheck():
        """
        超管按当前容器配置逐一进行 SMTP 认证检测，不发送邮件。

        仅在认证成功时定点清掉该帐号已有的停用状态；检测失败、无配置或
        任何异常都保留原状态。响应与审计只包含槽位和聚合计数，绝不暴露
        发件地址、主机、凭据、SMTP 码或服务端原始错误。
        """
        if not permissions.can_manage_accounts(actor()):
            return _deny("仅管理员可重新检测 SMTP 发件帐号", 403)
        if not mailer.is_configured():
            return _deny("邮件服务当前不可检测", 503)

        statuses = []
        passed = 0
        cleared = 0
        for index, account in enumerate(mailer.accounts(), 1):
            try:
                ok, _diagnostic = mailer.check_connection(account)
            except Exception:
                # 防御性兜底：绝不因为运维重检把未知异常或原始 SMTP 文本回传。
                ok = False
            role = "主用" if index == 1 else f"备用 {index - 1}"
            if ok:
                passed += 1
                did_clear = session_store.clear_current_account_bench_only(
                    account.get("user", ""))
                cleared += int(did_clear)
                statuses.append({
                    "slot": index,
                    "role": role,
                    "authentication": "passed",
                    "accountState": "cleared" if did_clear else "unchanged",
                })
            else:
                statuses.append({
                    "slot": index,
                    "role": role,
                    "authentication": "failed",
                    "accountState": "unchanged",
                })

        checked = len(statuses)
        failed = checked - passed
        audit_management(
            "重新检测 SMTP 发件帐号",
            target="SMTP 发件帐号",
            detail=(f"检测 {checked} 个；认证成功 {passed} 个；"
                    f"认证失败 {failed} 个；解除停用 {cleared} 个"),
        )
        return jsonify({
            "success": True,
            "message": "SMTP 发件帐号检测完成",
            "data": {
                "checked": checked,
                "passed": passed,
                "failed": failed,
                "cleared": cleared,
                "accounts": statuses,
            },
        })

    # 这里刻意没有「延长有效期」接口。账号到期后本人重新用邮箱验证码登录即可
    # 恢复（accounts.can_login 只拦停用、不拦到期），管理员代做这件事没有意义，
    # 只会把每一次正常的闲置变成一张工单。需要真正拦人时用 disable。

    @app.route("/api/accounts/<user_id>/disable", methods=["POST"])
    def account_disable(user_id):
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可停用账号", 403)
        if not a.is_super and user_directory.is_admin(user_id):
            return _deny("仅运维可管理管理员账号", 403)
        ok, message, status = accounts.disable(user_id, a.user_id)
        if not ok:
            return _deny(message, status)
        audit.log("management", "停用账号", ip=get_client_ip(),
                  target=user_directory.get_display_name(user_id),
                  actor_id=a.user_id, actor_name=a.display)
        return jsonify({"success": True, "message": message})

    @app.route("/api/accounts/<user_id>/enable", methods=["POST"])
    def account_enable(user_id):
        """
        解除停用，但不改到期时间 —— 与延期分开是刻意的：管理员可能只想撤销一次
        误操作，而不是给对方重新发 7 天。已过期的账号单独启用后仍然登不进去。
        """
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可启用账号", 403)
        if not a.is_super and user_directory.is_admin(user_id):
            return _deny("仅运维可管理管理员账号", 403)
        ok, message, status = accounts.enable(user_id)
        if not ok:
            return _deny(message, status)
        audit.log("management", "启用账号", ip=get_client_ip(),
                  target=user_directory.get_display_name(user_id),
                  actor_id=a.user_id, actor_name=a.display)
        return jsonify({"success": True, "message": message})

    @app.route("/api/accounts/<user_id>", methods=["PUT"])
    def account_update(user_id):
        """修改姓名与部门（需求 3.8）。"""
        a = actor()
        if not permissions.can_manage_accounts(a):
            return _deny("仅管理员可修改账号资料", 403)
        if not a.is_super and user_directory.is_admin(user_id):
            return _deny("仅运维可管理管理员账号", 403)
        data = request.get_json(silent=True) or {}
        ok, message, status = accounts.set_profile(
            user_id, str(data.get("name", "")), str(data.get("department", "")))
        if not ok:
            return _deny(message, status)
        audit.log("management", "修改账号资料", ip=get_client_ip(),
                  target=user_directory.get_display_name(user_id),
                  detail=f"姓名={str(data.get('name', '')).strip()}；"
                         f"部门={str(data.get('department', '')).strip()}",
                  actor_id=a.user_id, actor_name=a.display)
        return jsonify({"success": True, "message": message})

    # ── 管理员名单 ───────────────────────────────────────────────────────────

    @app.route("/api/admins", methods=["GET"])
    def admin_list():
        # 管理员名单与角色属于超级管理员专属信息，不能对普通管理员开放。
        if not can_manage_admins(actor()):
            return _deny("仅运维可查看管理员名单", 403)
        return jsonify({"success": True, "data": user_directory.list_admins()})

    @app.route("/api/admins", methods=["POST"])
    def admin_add():
        if not can_manage_admins(actor()):
            return _deny("只有运维可以维护管理员名单", 403)
        data = request.get_json(silent=True) or {}
        user_id = (data.get("userId") or "").strip()
        if not user_id:
            return _deny("缺少用户标识", 400)
        ok, message = user_directory.add_admin(user_id)
        if not ok:
            return _deny(message, 400)
        audit_admin_roster("添加管理员", target=user_id, detail="普通管理员")
        return jsonify({"success": True, "message": message})

    @app.route("/api/admins/<user_id>", methods=["DELETE"])
    def admin_remove(user_id):
        if not can_manage_admins(actor()):
            return _deny("只有运维可以维护管理员名单", 403)
        ok, message, status = user_directory.remove_admin(user_id, actor().user_id)
        if not ok:
            return _deny(message, status)
        audit_admin_roster("删除管理员", target=user_id)
        return jsonify({"success": True, "message": message})

    # ── 系统信息 ─────────────────────────────────────────────────────────────

    @app.route("/api/status", methods=["GET"])
    def status():
        if actor() is None:
            # 访客只拿版本号（侧边栏展示用）。服务器 IP、端口与磁盘路径属于
            # 部署细节，不对未登录的人公开。
            return jsonify({
                "success": True,
                "status": "running",
                "version": changelog.get_latest_version(),
            })
        return jsonify({
            "success": True,
            "status": "running",
            "ip": file_manager.get_local_ip(),
            "port": PORT,
            "webappsDir": str(WEBAPPS_DIR),
            "version": changelog.get_latest_version(),
            "authMode": config.AUTH_MODE,
        })

    @app.route("/api/changelog", methods=["GET"])
    def get_changelog():
        return jsonify({
            "success": True,
            "data": changelog.get_changelog_entries(),
            "current_version": VERSION,
        })

    # ── 项目访问密码与访问凭证 ──────────────────────────────────────────────

    ACCESS_COOKIE = "wl_access"

    def _access_cookie_name(key: str) -> str:
        import hashlib
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        return f"{ACCESS_COOKIE}_{digest}"

    @app.route("/api/files/<path:key>/session", methods=["GET"])
    def check_file_session(key):
        meta = metadata.get_file_meta(key)
        has_password = bool(meta and meta.get("password"))
        if not has_password:
            return jsonify({"success": True, "hasAccess": True, "hasPassword": False})
        token = request.cookies.get(_access_cookie_name(key), "")
        valid = signing.verify_access_credential(
            token, actor().user_id, key, meta.get("password"))
        return jsonify({"success": True, "hasAccess": valid, "hasPassword": True})

    @app.route("/api/files/<path:key>/password", methods=["POST"])
    def check_password(key):
        """
        校验项目访问密码，通过则签发无状态访问凭证。

        凭证绑定 用户 + 项目 + 密码版本，8 小时有效；密码一改，旧凭证在下次
        校验时自动失效（密码版本对不上），不需要维护撤销列表。
        """
        a = actor()
        data = request.get_json(silent=True) or {}
        password = data.get("password", "")
        if len(str(password)) > 128:
            return _deny("密码过长", 400)

        blocked, remain = session_store.emergency_is_blocked(f"pwd:{a.user_id}:{key}")
        if blocked:
            return jsonify({"success": False,
                            "message": f"尝试过于频繁，请 {remain // 60 + 1} 分钟后再试"}), 429

        meta = metadata.get_file_meta(key)
        if not metadata.check_file_password(key, password):
            session_store.emergency_record_failure(f"pwd:{a.user_id}:{key}")
            audit_project("密码校验失败", key)
            return _deny("密码错误", 401)

        session_store.emergency_clear_failures(f"pwd:{a.user_id}:{key}")
        credential = signing.issue_access_credential(
            a.user_id, key, (meta or {}).get("password"))
        resp = jsonify({"success": True, "message": "密码正确"})
        resp.set_cookie(
            _access_cookie_name(key), credential,
            max_age=config.ACCESS_CREDENTIAL_TTL, httponly=True,
            secure=config.IS_PRODUCTION, samesite="Lax", path="/",
            domain=identity.cookie_domain_for_request(),
        )
        return resp

    # ── 审计日志 ─────────────────────────────────────────────────────────────

    @app.route("/api/logs", methods=["GET"])
    def get_logs():
        """任意已登录管理员均可查看全部日志；普通员工不可见。"""
        if not actor().is_admin:
            return _deny("需要管理员权限", 403)
        try:
            page = int(request.args.get("page", 1))
        except ValueError:
            page = 1
        try:
            page_size = int(request.args.get("pageSize", 100))
        except ValueError:
            page_size = 100
        try:
            result = audit.query(
                q=request.args.get("q", ""),
                actor=request.args.get("actor", ""),
                actor_id=request.args.get("actor_id", ""),
                ip=request.args.get("ip", ""),
                category=request.args.get("category", ""),
                action_type=request.args.get("action_type", ""),
                page=page, page_size=page_size)
            return jsonify({"success": True, **result})
        except Exception as e:
            return jsonify({"success": False, "message": str(e)}), 500

    # ── 原型内容服务 ─────────────────────────────────────────────────────────

    def _is_html_path(filename: str) -> bool:
        return filename.lower().endswith((".html", ".htm"))

    def _sandbox_headers(filename: str = ""):
        """
        原型内容的响应头。

        nosniff 始终带上：原型是用户上传的任意内容，不能让浏览器猜类型。

        sandbox CSP 默认**不加**（PREVIEW_SANDBOX 默认 False）。它不带
        allow-same-origin 会把页面放进不透明源，导致原型里的 localStorage /
        sessionStorage / document.cookie 抛 SecurityError、同源 fetch 被拦，
        大量正常原型会白屏或样式错乱 —— 把核心功能搞坏的缓解不该是默认值。
        真正的隔离靠 gateway 形态的双域名。

        另外，即使开启也只加在 HTML 响应上：CSP 加在图片/CSS/JS 这类子资源的
        响应头里对它们本身没有任何作用，纯属噪音。
        """
        headers = {"X-Content-Type-Options": "nosniff"}
        if (config.AUTH_MODE != "gateway" and system_config.preview_sandbox_enabled()
                and (not filename or _is_html_path(filename))):
            headers["Content-Security-Policy"] = \
                "sandbox allow-scripts allow-forms allow-popups"
        return headers

    def _serve_project_file(filename: str):
        response = send_from_directory(WEBAPPS_DIR, filename)
        for k, v in _sandbox_headers(filename).items():
            response.headers[k] = v
        return response

    @app.route("/files/<path:filename>")
    def serve_file(filename):
        denied = _content_access_denial(filename)
        if denied is not None:
            return denied
        pkey = _project_key_for_path(filename)
        if pkey:
            # 规范化后再查密码：大小写变体不能绕过密码门（macOS 卷大小写不敏感）
            meta = metadata.get_file_meta(_canonical_project_key(filename))
            if meta and meta.get("password"):
                return redirect(f"/protected/{filename}", code=302)
            audit_access(pkey)
        return _serve_project_file(filename)

    @app.route("/protected/<path:filename>")
    def serve_protected_file(filename):
        denied = _content_access_denial(filename)
        if denied is not None:
            return denied
        key = _canonical_project_key(filename)
        meta = metadata.get_file_meta(key)
        if not meta or not meta.get("password"):
            pkey = _project_key_for_path(filename)
            if pkey:
                audit_access(pkey)
            return _serve_project_file(filename)

        token = request.cookies.get(_access_cookie_name(key), "")
        if signing.verify_access_credential(
                token, actor().user_id, key, meta.get("password")):
            audit_access(key)
            return _serve_project_file(filename)
        return _password_prompt_page(key, filename)

    def _password_prompt_page(key: str, filename: str):
        import html as _html
        safe_key = _html.escape(key, quote=True)
        return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" type="image/png" sizes="132x128" href="/assets/favicon.png">
<link rel="icon" type="image/svg+xml" href="/assets/favicon.svg">
<title>需要密码访问</title>
<style>
 body {{ font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
        display:flex;justify-content:center;align-items:center;min-height:100vh;
        margin:0;background:#f1f3f4;color:#202124; }}
 .card {{ background:#fff;padding:36px 40px;border-radius:12px;max-width:400px;
         width:90%;text-align:center;box-shadow:0 1px 3px rgba(0,0,0,.12); }}
 h2 {{ font-size:18px;margin:0 0 8px; }}
 p {{ color:#5f6368;font-size:14px;margin:0 0 20px; }}
 input {{ width:100%;padding:11px;border:1px solid #dadce0;border-radius:6px;
         box-sizing:border-box;font-size:14px; }}
 button {{ width:100%;padding:11px;margin-top:12px;background:#4285f4;color:#fff;
          border:none;border-radius:6px;font-size:15px;cursor:pointer; }}
 .err {{ color:#ea4335;font-size:13px;margin-top:10px;display:none; }}
 @media (prefers-color-scheme: dark) {{
   body {{ background:#202124;color:#e8eaed; }}
   .card {{ background:#292a2d;box-shadow:none; }}
   input {{ background:#202124;border-color:#5f6368;color:#e8eaed; }}
 }}
</style></head><body>
<div class="card">
  <h2>🔒 此项目已加密</h2>
  <p>请输入访问密码</p>
  <form id="f"><input type="password" id="p" placeholder="访问密码" required>
  <button type="submit">确认访问</button></form>
  <p class="err" id="e">密码错误</p>
</div>
<script>
document.getElementById('f').onsubmit = async function(ev) {{
  ev.preventDefault();
  try {{
    const r = await fetch('/api/files/' + encodeURIComponent('{safe_key}') + '/password', {{
      method:'POST', credentials:'same-origin',
      headers:{{'Content-Type':'application/json'}},
      body: JSON.stringify({{password: document.getElementById('p').value}})
    }});
    const d = await r.json();
    if (d.success) {{ window.location.reload(); }}
    else {{ const e=document.getElementById('e'); e.textContent=d.message||'密码错误'; e.style.display='block'; }}
  }} catch(_) {{ document.getElementById('e').style.display='block'; }}
}};
</script></body></html>""", 401

    @app.route("/assets/<path:filename>")
    def serve_assets(filename):
        return send_from_directory(Path(__file__).parent / "templates" / "assets",
                                   filename)

    def _inject_base_href(content: bytes, filename: str, version: str) -> bytes:
        import re as _re
        from urllib.parse import quote
        safe_filename = quote(filename, safe="/")
        base_tag = f'<base href="/versions/{safe_filename}/{version}/res/">'.encode()
        match = _re.search(rb'<head[^>]*>', content, _re.IGNORECASE)
        if match:
            return content[:match.end()] + base_tag + content[match.end():]
        return base_tag + content

    @app.route("/versions/<path:filename>/<version>")
    def serve_version(filename, version):
        denied = _content_access_denial(filename)
        if denied is not None:
            return denied
        key = _canonical_project_key(filename)
        meta = metadata.get_file_meta(key)
        if meta and meta.get("password"):
            token = request.cookies.get(_access_cookie_name(key), "")
            if not signing.verify_access_credential(
                    token, actor().user_id, key, meta.get("password")):
                return _password_prompt_page(key, filename)

        content = file_manager.get_version_content(filename, version)
        headers = {"Content-Type": "text/html; charset=utf-8",
                   **_sandbox_headers(filename)}
        if content is not None:
            audit_access(key, detail=f"历史版本 {version}")
            return _inject_base_href(content, filename, version), 200, headers
        content = file_manager.get_current_content(filename)
        if content is not None:
            audit_access(key, detail=f"请求{version}，返回当前版本")
            return content, 200, headers
        return "文件不存在", 404

    @app.route("/versions/<path:filename>/<version>/res/<path:subpath>")
    def serve_version_subresource(filename, version, subpath):
        # 子资源同样要过授权门 —— 只拦入口页的话，直接请求 res/ 下的文件
        # 就能把原型内容整份读走
        denied = _content_access_denial(filename)
        if denied is not None:
            return denied
        content = file_manager.get_version_subresource(filename, version, subpath)
        if content is None:
            return "资源不存在", 404
        import mimetypes
        mime_type = mimetypes.guess_type(subpath)[0] or "application/octet-stream"
        return content, 200, {"Content-Type": mime_type, **_sandbox_headers(subpath)}

    # ── SPA ──────────────────────────────────────────────────────────────────

    @app.route("/", methods=["GET"])
    def index():
        response = send_file(Path(__file__).parent / "templates" / "index.html")
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

    return app


def main():
    # 认证配置有误时在这里终止，不监听任何端口
    config.abort_on_invalid_auth_config()

    app = create_app()
    local_ip = file_manager.get_local_ip()
    print("=" * 56)
    print("WebApps Link Manager 已启动")
    print("=" * 56)
    print(f"管理界面   : http://{local_ip}:{PORT}/")
    print(f"文件目录   : {WEBAPPS_DIR}")
    print(f"身份模式   : {config.AUTH_MODE}")
    print(f"部署环境   : {config.DEPLOY_ENV}")
    admins = user_directory.admin_count()
    print(f"管理员数量 : {admins}" + ("（首个通过飞书应用管理员校验的登录者将成为运维）"
                                     if admins == 0 else ""))
    if config.EMERGENCY_ENABLED:
        host, port = config.emergency_host_port()
        print(f"应急通道   : http://{host}:{port}/emergency/login （仅本机可访问）")
    print("=" * 56)

    if config.EMERGENCY_ENABLED:
        emergency.start_in_background()

    app.run(host=HOST, port=PORT, debug=False, threaded=True)


if __name__ == "__main__":
    main()
