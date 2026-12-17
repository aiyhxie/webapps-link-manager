/**
 * WebApps Link Manager - React Frontend
 *
 * 功能说明：
 * - 文件列表展示：自动扫描 webapps 目录下所有 HTML 文件
 * - 文件上传：支持 HTML 和 ZIP 文件上传（拖拽或点击）
 * - 文件编辑：编辑标题、描述、产品线
 * - 文件删除：基于飞书身份的权限控制（项目负责人或管理员）
 * - 密码保护：可为文件设置访问密码
 * - 身份认证：飞书扫码登录，凭据只走 HttpOnly Cookie，前端不保存 token
 * - 管理员系统：运维可维护管理员名单、指定项目负责人、查看日志
 * - 主题切换：支持浅色、深色、自动跟随系统三种模式
 * - 产品线筛选：支持按产品线和负责人筛选文件
 *
 * 组件结构：
 * - App.tsx: 主组件，包含所有业务逻辑（已整合所有功能）
 * - components/EditModal.tsx: 编辑文件信息弹窗
 * - components/PasswordModal.tsx: 设置/修改密码弹窗
 */
import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { ConfigProvider, Layout, Typography, message, Modal, Input, Button, Space, Card, Empty, Tooltip, Badge, Dropdown, MenuProps, Progress, Select, Skeleton, notification } from 'antd';
import { SearchOutlined, CopyOutlined, EditOutlined, DeleteOutlined, GlobalOutlined, MenuOutlined, AppstoreOutlined, SunOutlined, MoonOutlined, MoreOutlined, PlusOutlined, CheckOutlined, LockOutlined, UnlockOutlined, InboxOutlined, UserOutlined, LogoutOutlined, TeamOutlined, KeyOutlined, FileTextOutlined, DownOutlined, SafetyCertificateOutlined, IdcardOutlined, EyeInvisibleOutlined, AuditOutlined, BellOutlined, SettingOutlined, BgColorsOutlined, PictureOutlined, LoginOutlined } from '@ant-design/icons';
import EditModal from './components/EditModal';
import PasswordModal from './components/PasswordModal';
import ChangelogModal from './components/ChangelogModal';
import LogsDrawer from './components/LogsDrawer';
import OwnerAssignDrawer from './components/OwnerAssignDrawer';
import AutoThemeIcon from './components/AutoThemeIcon';
import { formatUploadTime } from './utils/datetime';
import { useMobile } from './hooks/useMobile';
import './styles/app.css';
import AccessRequestModal from './components/AccessRequestModal';
import AccountsDrawer from './components/AccountsDrawer';
import GrantsDrawer from './components/GrantsDrawer';
import PendingUploadsDrawer from './components/PendingUploadsDrawer';
import NotificationCenterDrawer from './components/NotificationCenterDrawer';
import ResponsiveDrawer from './components/ResponsiveDrawer';
import ResponsivePopconfirm from './components/ResponsivePopconfirm';
import AppearanceSettingsWorkspace from './components/AppearanceSettingsWorkspace';
import AtmosphereSettingsWorkspace from './components/AtmosphereSettingsWorkspace';
import SettingsCenterDrawer from './components/SettingsCenterDrawer';
import type { FileInfo, ChangelogEntry, CurrentUser, AdminEntry, DirectoryUser, VersionInfo, AccessDenial, ThemeMode, ThemeSchemeCatalog, ThemeAsset, ThemePreview, NotificationEntry } from './types';
import { PRODUCT_LINES } from './types';
import { DEFAULT_THEME_SETTINGS, EMPTY_THEME_ASSETS, applyThemeCssVariables, buildAntdTheme, introGradient, normalizeThemeAssets, normalizeThemeSettings } from './theme';
import { api, clearLegacyCredentials, redirectToLogin } from './api';
import { openGrantApproval } from './utils/grantApproval';

/**
 * 排序模式。
 *
 * `default` 是独立语义，不是「创建时间降序」的别名 —— 它按**当前用户**近 3 天
 * 对每个项目的访问次数降序，次数相同再按创建时间降序。所以它没有升序对偶，
 * 点击不切换方向（「访问最少的排最前」不是任何人想要的视图）。
 */
type SortMode = 'default' | 'init_desc' | 'init_asc' | 'update_desc' | 'update_asc';

const SORT_MODES: readonly SortMode[] = [
  'default', 'init_desc', 'init_asc', 'update_desc', 'update_asc',
] as const;

/**
 * 读取上次选择的排序方式。
 *
 * 必须做兼容映射：1.0.44 之前存过 `product_line` 与 `ip`（产品线 / 上传者排序，
 * 已下线），老用户的 localStorage 里还留着。不映射的话 switch 会落到 default
 * 分支返回 0，表现为「列表完全不排序」—— 一个只有老用户会遇到、且很难联想到
 * 是缓存导致的怪现象。
 */
function readSavedSortMode(): SortMode {
  const saved = localStorage.getItem('sortMode') as SortMode | null;
  return saved && SORT_MODES.includes(saved) ? saved : 'default';
}

function notificationShownKey(userId: string): string {
  return `notification-shown:${userId}`;
}

function readShownNotifications(userId: string): string[] {
  try {
    const parsed = JSON.parse(localStorage.getItem(notificationShownKey(userId)) || '[]');
    return Array.isArray(parsed) ? parsed.filter(item => typeof item === 'string') : [];
  } catch {
    return [];
  }
}

function rememberShownNotifications(userId: string, ids: string[]): void {
  try {
    const merged = Array.from(new Set([...readShownNotifications(userId), ...ids]));
    localStorage.setItem(notificationShownKey(userId), JSON.stringify(merged.slice(-200)));
  } catch {
    // 隐私模式禁用 localStorage 时只影响“刷新后不重复弹”，不影响消息本身。
  }
}

/** In-flight upload state used to drive the progress UI. */
type UploadState = { name: string; percent: number; processing: boolean };

/**
 * 把受控的九宫格定位值映射为 flex 对齐关键字。
 *
 * 氛围图的展示区域尺寸必须等于图片实际渲染尺寸（宽或高超出可视空间才等比
 * 缩小，否则按原始像素展示），因此不能用 `object-position` ——
 * 那是「图片撑满一个更大容器后，在容器内的裁切/对齐方式」，会让容器和图片
 * 尺寸脱钩，正是本次要修的 bug。改为容器本身按九宫格值做 flex 对齐，图片作为
 * 容器的唯一子元素，用 max-width/max-height 限制渲染尺寸，容器尺寸随之收缩。
 */
function themeAssetAlignItems(positionY: string | undefined): string {
  if (positionY === 'top') return 'flex-start';
  if (positionY === 'bottom') return 'flex-end';
  return 'center';
}

function themeAssetJustifyContent(positionX: string | undefined): string {
  if (positionX === 'left') return 'flex-start';
  if (positionX === 'right') return 'flex-end';
  return 'center';
}

/**
 * 图片的精确渲染尺寸：scale（0~200，默认 100）是相对图片原始像素尺寸的直接
 * 百分比 —— 100 = 原始像素大小，50 = 缩小一半，200 = 放大一倍。不再是「相对
 * 展示区域封顶」的旧模型：旧模型下如果图片本身小于展示区域，拖动滑块在很大
 * 一段区间内都夹不到真实约束，视觉上毫无变化；改成绝对像素比例后，拖动的
 * 每一步都会立即反映到渲染尺寸。放大超出展示区域的部分由容器的
 * overflow:hidden 裁切（配合九宫格对齐决定裁切时保留的那一侧），不会撑大或
 * 挤走布局中的其它元素。
 */
function themeAssetImageStyle(asset: ThemeAsset): React.CSSProperties {
  const scale = Math.max(0, Math.min(200, asset.scale ?? 100)) / 100;
  return {
    display: 'block',
    width: Math.round(asset.width * scale),
    height: Math.round(asset.height * scale),
  };
}

const { Header, Sider, Content } = Layout;
const { Text } = Typography;

function App() {
  const [notificationApi, notificationContextHolder] = notification.useNotification();
  const [files, setFiles] = useState<FileInfo[]>([]);
  const [baseUrl, setBaseUrl] = useState('');
  const [version, setVersion] = useState('');
  const [loading, setLoading] = useState(true);
  const [searchText, setSearchText] = useState('');
  const [isSearchFocused, setIsSearchFocused] = useState(false);
  const [selectedOwner, setSelectedOwner] = useState<string | null>(null);
  const [selectedProductLine, setSelectedProductLine] = useState<string | null>(null);
  const [editVisible, setEditVisible] = useState(false);
  const [editingFile, setEditingFile] = useState<FileInfo | null>(null);
  const [drawerVisible, setDrawerVisible] = useState(false);
  const [passwordModalVisible, setPasswordModalVisible] = useState(false);
  const [passwordFile, setPasswordFile] = useState<FileInfo | null>(null);
  const [versionModalVisible, setVersionModalVisible] = useState(false);
  const [versionFile, setVersionFile] = useState<FileInfo | null>(null);
  const [versionList, setVersionList] = useState<Record<string, VersionInfo>>({});
  const [currentVersion, setCurrentVersion] = useState('');

  // Changelog state
  const [changelogVisible, setChangelogVisible] = useState(false);
  const [changelogEntries, setChangelogEntries] = useState<ChangelogEntry[]>([]);

  // Card-level success tip state
  const [successTip, setSuccessTip] = useState<{ key: string; message: string } | null>(null);

  // Upload progress state.
  // `processing` = all bytes sent, server is still unzipping/writing, so the
  // bar sits at 100% with a "处理中" label instead of looking stuck.
  const [newUpload, setNewUpload] = useState<UploadState | null>(null);
  const [versionUploads, setVersionUploads] = useState<Record<string, UploadState>>({});
  const [themeMode, setThemeMode] = useState<ThemeMode>(() => {
    const saved = localStorage.getItem('themeMode');
    return saved === 'light' || saved === 'dark' || saved === 'auto' ? saved : 'auto';
  });
  const [prefersDark, setPrefersDark] = useState(
    () => window.matchMedia('(prefers-color-scheme: dark)').matches);
  const [activeTheme, setActiveTheme] = useState<ThemePreview>({
    settings: DEFAULT_THEME_SETTINGS,
    assets: { ...EMPTY_THEME_ASSETS },
  });
  const [themeSchemeCatalog, setThemeSchemeCatalog] = useState<ThemeSchemeCatalog | null>(null);
  const [previewTheme, setPreviewTheme] = useState<ThemePreview | null>(null);
  // 外观配置（配色）与氛围图配置（图片）是两个独立菜单入口，同一时刻只会打开
  // 一个；null 表示两者都未打开。
  const [themeWorkspaceKind, setThemeWorkspaceKind] = useState<'appearance' | 'atmosphere' | null>(null);
  const [themePreviewMode, setThemePreviewMode] = useState<'light' | 'dark' | null>(null);
  const [themeWorkspaceCollapsed, setThemeWorkspaceCollapsed] = useState(false);
  const isMobile = useMobile();

  const [sortMode, setSortMode] = useState<SortMode>(readSavedSortMode);

  const [isDragging, setIsDragging] = useState(false);
  const [draggingOverKey, setDraggingOverKey] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const versionInputRefs = useRef<Record<string, HTMLInputElement | null>>({});

  // 当前登录者。null 表示未登录或尚未拉到 /api/me 结果，二者用 meLoaded 区分
  const [me, setMe] = useState<CurrentUser | null>(null);
  const [meLoaded, setMeLoaded] = useState(false);
  const [notificationItems, setNotificationItems] = useState<NotificationEntry[]>([]);
  const [notificationUnread, setNotificationUnread] = useState(0);
  const [notificationPage, setNotificationPage] = useState(1);
  const [notificationTotal, setNotificationTotal] = useState(0);
  const [notificationLoading, setNotificationLoading] = useState(false);
  const [notificationDrawerOpen, setNotificationDrawerOpen] = useState(false);
  const [selectedNotificationId, setSelectedNotificationId] = useState<string | null>(null);
  const notificationRequestSequence = useRef(0);
  const notificationReadPending = useRef(new Set<string>());
  const notificationReadCompleted = useRef(new Set<string>());
  const notificationPageRef = useRef(1);
  const notificationDrawerOpenRef = useRef(false);
  const [adminManageVisible, setAdminManageVisible] = useState(false);
  const [ownerAssignVisible, setOwnerAssignVisible] = useState(false);
  const [accountsVisible, setAccountsVisible] = useState(false);
  const [settingsCenterVisible, setSettingsCenterVisible] = useState(false);
  const [accountsRefreshKey, setAccountsRefreshKey] = useState(0);
  const [grantsVisible, setGrantsVisible] = useState(false);
  // 从消息跳转到「访问授权」时，直接定位到对应项目的记录
  const [grantsFocusProject, setGrantsFocusProject] = useState<string | null>(null);
  const [pendingUploadsVisible, setPendingUploadsVisible] = useState(false);
  const [accessModalOpen, setAccessModalOpen] = useState(false);
  const [accessDenial, setAccessDenial] = useState<AccessDenial | null>(null);
  const [logsVisible, setLogsVisible] = useState(false);
  const [directoryUsers, setDirectoryUsers] = useState<DirectoryUser[]>([]);

  // 后登录模式下的访客：可以浏览项目列表，上传、打开项目等操作前先登录。
  // 必须等 /api/me 有了结果再判定，否则首屏会先闪一下「登录」按钮。
  const isGuest = meLoaded && !me;
  const isAdmin = !!me?.isAdmin;
  // 「运维」即运维，只是对外的叫法。
  const isSuperAdmin = !!me?.isSuperAdmin;
  // 管理员，或收到过访问申请的审批人（如项目负责人），都有「访问授权」入口。
  const canViewGrants = !!me?.canViewGrants;
  // 消息弹窗卡片里的「前往处理」按钮要调用 handleNotificationAction，而它定义在
  // 通知加载逻辑之后；用 ref 间接引用，避免为此调整整段 hook 的声明顺序。
  const notificationActionRef = useRef<(item: NotificationEntry) => void>(() => undefined);

  const preferredTheme: 'light' | 'dark' = themeMode === 'auto'
    ? (prefersDark ? 'dark' : 'light')
    : themeMode;
  const currentTheme: 'light' | 'dark' = themeWorkspaceKind !== null && themePreviewMode
    ? themePreviewMode
    : preferredTheme;
  const effectiveTheme = previewTheme ?? activeTheme;
  const palette = effectiveTheme.settings[currentTheme];
  const effectiveThemeAssets = effectiveTheme.assets;
  const navAtmosphere = effectiveThemeAssets.navAtmosphere;
  const uploadCardAtmosphere = effectiveThemeAssets.uploadCardAtmosphere;
  const theme = useMemo(
    () => buildAntdTheme(palette, currentTheme === 'dark'),
    [palette, currentTheme],
  );
  const bgColor = palette.pageBg;
  const headerBg = palette.headerBg;
  const siderBg = palette.siderBg;
  const cardBg = palette.cardBg;
  const borderColor = palette.border;
  const textColor = palette.textPrimary;
  const textSecondary = palette.textSecondary;
  const fillBg = palette.inputBg;
  const badgeBg = palette.versionChipBg;
  const builtInLogoUrl = currentTheme === 'dark' ? '/files/tojoy-logo-w.png' : '/files/tojoy-logo-b.png';
  const logoUrl = effectiveThemeAssets.logo?.url ?? builtInLogoUrl;

  // 欢迎区主标题使用配置色，副标题在同色基础上固定为 50% 透明度。
  const introTextColor = palette.textOnBrand;
  const introSortTextColor = palette.textOnBrand;

  /**
   * 把当前主题同步到 <body> 上。
   *
   * `.theme-dark` / `.theme-light` 原来只挂在 Layout 元素上，而抽屉、弹窗、气泡
   * 都是 React portal 到 document.body 的 —— 它们在那个作用域**之外**，于是任何
   * 写成 `.theme-dark .ant-drawer-xxx` 的样式都匹配不到（抽屉关闭按钮的深浅色
   * 底就卡在这里）。挂到 body 上之后 portal 出去的内容也能拿到主题上下文。
   */
  useEffect(() => {
    const next = currentTheme === 'dark' ? 'theme-dark' : 'theme-light';
    const stale = currentTheme === 'dark' ? 'theme-light' : 'theme-dark';
    document.body.classList.add(next);
    document.body.classList.remove(stale);
    applyThemeCssVariables(palette, currentTheme === 'dark');
    return () => { document.body.classList.remove(next); };
  }, [currentTheme, palette]);

  const loadFiles = useCallback(async () => {
    try {
      const data = await api.getFiles();
      if (data.success && data.data) {
        setFiles(data.data);
        if (data.baseUrl) setBaseUrl(data.baseUrl);
      }
      // Also load status for version
      const status = await api.getStatus();
      if (status.success && status.version) {
        setVersion(status.version);
      }
    } catch {
      message.error('加载文件列表失败');
    } finally {
      setLoading(false);
    }
  }, []);

  const loadChangelog = useCallback(async () => {
    try {
      const data = await api.getChangelog();
      if (data.success && data.data) {
        setChangelogEntries(data.data);
      }
    } catch {
      // silently fail - changelog is not critical
    }
  }, []);

  // 版本更新记录只对已登录用户开放，访客点击时先去登录
  const handleShowChangelog = useCallback(() => {
    if (isGuest) {
      redirectToLogin();
      return;
    }
    loadChangelog().then(() => setChangelogVisible(true));
  }, [isGuest, loadChangelog]);

  useEffect(() => {
    loadFiles();
  }, [loadFiles]);

  useEffect(() => {
    if (me?.userId) loadChangelog();
  }, [me?.userId, loadChangelog]);

  // 拉取当前登录者。后登录模式下未登录访客也能进到这个页面：/api/me 返回
  // needLogin 时就是访客，页面保持可浏览，只在需要身份的操作前引导登录。
  // 半登录态仍会被后端 302 到 /auth/profile，不会渲染到这里。
  //
  // 只有明确的 needLogin 才降级为访客；网络抖动等其他失败保留当前身份，
  // 免得轮询中的一次失败把已登录用户的界面打回访客视图。
  const loadMe = useCallback(async () => {
    const res = await api.getMe();
    if (res.success && res.data) {
      setMe(res.data);
    } else if (res.needLogin) {
      setMe(null);
    }
    setMeLoaded(true);
  }, []);

  // 身份变化时重新拉项目列表：访客在别的标签页登录后切回来，或已登录用户的
  // 会话过期退回访客，列表里的 canManage / hasAccess 都要按新身份重算。
  // 首次拿到身份时不重拉 —— 那一次列表与 /api/me 用的是同一个 Cookie。
  const lastIdentityRef = useRef<string | null | undefined>(undefined);
  useEffect(() => {
    if (!meLoaded) return;
    const current = me?.userId ?? null;
    if (lastIdentityRef.current !== undefined && lastIdentityRef.current !== current) {
      void loadFiles();
    }
    lastIdentityRef.current = current;
  }, [meLoaded, me?.userId, loadFiles]);

  // 访客切回本标签页时复查一次登录状态（例如刚在新标签页里完成了登录）
  useEffect(() => {
    if (!isGuest) return undefined;
    const recheck = () => {
      if (document.visibilityState === 'visible') void loadMe();
    };
    window.addEventListener('focus', recheck);
    document.addEventListener('visibilitychange', recheck);
    return () => {
      window.removeEventListener('focus', recheck);
      document.removeEventListener('visibilitychange', recheck);
    };
  }, [isGuest, loadMe]);

  const markNotificationRead = useCallback(async (item: NotificationEntry) => {
    if (
      item.readAt
      || notificationReadPending.current.has(item.id)
      || notificationReadCompleted.current.has(item.id)
    ) return;

    notificationReadPending.current.add(item.id);
    // 使读取前发出的列表请求失效，避免旧响应把刚读消息恢复为未读。
    notificationRequestSequence.current += 1;
    setNotificationLoading(false);
    try {
      const res = await api.markNotificationRead(item.id);
      if (!res.success) return;
      notificationReadCompleted.current.add(item.id);
      const stamp = new Date().toISOString();
      setNotificationItems(current => current.map(candidate => (
        candidate.id === item.id ? { ...candidate, readAt: candidate.readAt || stamp } : candidate
      )));
      setNotificationUnread(current => Math.max(0, current - 1));
    } finally {
      notificationReadPending.current.delete(item.id);
    }
  }, []);

  const openNotificationDetail = useCallback((item: NotificationEntry) => {
    setSelectedNotificationId(item.id);
    setNotificationDrawerOpen(true);
    void markNotificationRead(item);
  }, [markNotificationRead]);

  const loadNotifications = useCallback(async (announce = true, page = 1) => {
    if (!me?.userId) return;
    const requestSequence = ++notificationRequestSequence.current;
    setNotificationLoading(true);
    const [listRes, countRes] = await Promise.all([
      api.getNotifications('all', page, 20),
      api.getNotificationUnreadCount(),
    ]);
    if (requestSequence !== notificationRequestSequence.current) return;
    setNotificationLoading(false);
    if (!listRes.success || !listRes.data) return;

    const items = listRes.data.items.map(item => (
      notificationReadCompleted.current.has(item.id) && !item.readAt
        ? { ...item, readAt: new Date().toISOString() }
        : item
    ));
    notificationPageRef.current = listRes.data.page;
    setNotificationItems(items);
    setNotificationPage(listRes.data.page);
    setNotificationTotal(listRes.data.total);
    setNotificationUnread(
      countRes.success && countRes.data
        ? countRes.data.count
        : listRes.data.unreadCount,
    );

    // 摘要通知只从最新一页产生，翻阅历史页时不重复弹出。
    if (!announce || page !== 1) return;
    const shown = new Set(readShownNotifications(me.userId));
    const fresh = items.filter(item => !item.readAt && !shown.has(item.id));
    if (fresh.length === 0) return;
    // 一次轮询最多展示 3 张摘要卡，但把本批次都记为已展示，避免积压消息
    // 在后续每分钟继续刷屏；完整列表始终保留在消息中心。
    rememberShownNotifications(me.userId, fresh.map(item => item.id));
    fresh.slice(0, 3).reverse().forEach((item) => {
      const toastKey = `notification-${item.id}`;
      notificationApi.open({
        key: toastKey,
        message: item.title,
        description: item.summary,
        placement: 'topRight',
        duration: 6,
        showProgress: true,
        pauseOnHover: true,
        style: { cursor: 'pointer' },
        onClick: () => openNotificationDetail(item),
        // 访问申请与审批邮件一致，弹窗里也直接给出「前往处理」
        btn: item.type === 'grant_request' && item.action.type === 'grants' ? (
          <Button
            type="primary"
            size="small"
            onClick={(event) => {
              event.stopPropagation();
              notificationApi.destroy(toastKey);
              void markNotificationRead(item);
              notificationActionRef.current(item);
            }}
          >
            前往处理
          </Button>
        ) : undefined,
      });
    });
  }, [me?.userId, notificationApi, openNotificationDetail, markNotificationRead]);

  const openNotificationCenter = useCallback(() => {
    setSelectedNotificationId(null);
    setNotificationDrawerOpen(true);
    void loadNotifications(false, 1);
  }, [loadNotifications]);

  useEffect(() => {
    notificationDrawerOpenRef.current = notificationDrawerOpen;
  }, [notificationDrawerOpen]);

  useEffect(() => {
    if (!me?.userId) return undefined;
    notificationReadPending.current.clear();
    notificationReadCompleted.current.clear();
    notificationPageRef.current = 1;
    setNotificationPage(1);
    void loadNotifications(true, 1);
    const poll = () => {
      if (document.visibilityState !== 'visible') return;
      const page = notificationDrawerOpenRef.current ? notificationPageRef.current : 1;
      void loadNotifications(page === 1, page);
      // 一并刷新「访问授权」红点：在处理页批准/拒绝后切回来、或有新申请到达时，
      // 导航栏的待办数应当随之变化，而不是停在上一次加载的数字。
      void loadMe();
    };
    const timer = window.setInterval(poll, 60_000);
    window.addEventListener('focus', poll);
    document.addEventListener('visibilitychange', poll);
    return () => {
      notificationRequestSequence.current += 1;
      window.clearInterval(timer);
      window.removeEventListener('focus', poll);
      document.removeEventListener('visibilitychange', poll);
    };
  }, [me?.userId, loadNotifications, loadMe]);

  const markAllNotificationsRead = useCallback(async () => {
    notificationRequestSequence.current += 1;
    setNotificationLoading(false);
    const res = await api.markAllNotificationsRead();
    if (!res.success) {
      message.error(res.message || '标记已读失败');
      return;
    }
    const stamp = new Date().toISOString();
    setNotificationItems(current => current.map((item) => {
      notificationReadCompleted.current.add(item.id);
      return { ...item, readAt: item.readAt || stamp };
    }));
    setNotificationUnread(0);
  }, []);

  // 同时清理浏览器里遗留的旧管理员 token（改造前存在 localStorage）
  useEffect(() => {
    clearLegacyCredentials();
    loadMe();
    api.getThemeSettings().then(res => {
      if (res.success && res.data) {
        setActiveTheme({
          settings: normalizeThemeSettings(res.data),
          assets: normalizeThemeAssets(res.data.assets),
        });
      }
    });
  }, [loadMe]);

  useEffect(() => {
    const mediaQuery = window.matchMedia('(prefers-color-scheme: dark)');
    const handler = (event: MediaQueryListEvent) => setPrefersDark(event.matches);
    setPrefersDark(mediaQuery.matches);
    mediaQuery.addEventListener('change', handler);
    return () => mediaQuery.removeEventListener('change', handler);
  }, []);

  /**
   * 负责人分组。key 用 ownerId（稳定），展示用姓名。
   * ownerId 为空的项目归入「未指定负责人」，并排在最后一位 ——
   * 存量项目在运维指定负责人之前都会落在这一组。
   */
  const OWNERLESS = '__ownerless__';
  const uniqueOwners = useMemo(() => {
    const map = new Map<string, { id: string; name: string; count: number }>();
    files.forEach(f => {
      const id = f.ownerId || OWNERLESS;
      const name = f.ownerId ? (f.ownerName || f.ownerId) : '未指定负责人';
      const hit = map.get(id);
      if (hit) hit.count += 1;
      else map.set(id, { id, name, count: 1 });
    });
    const list = Array.from(map.values());
    return list.sort((a, b) => {
      if (a.id === OWNERLESS) return 1;
      if (b.id === OWNERLESS) return -1;
      return a.name.localeCompare(b.name);
    });
  }, [files]);

  const uniqueProductLines = useMemo(() => {
    const pls = new Set<string>();
    files.forEach(f => {
      if (f.productLine) pls.add(f.productLine);
    });
    return Array.from(pls).sort();
  }, [files]);

  const filteredFiles = useMemo(() => {
    let result = files.filter(f => {
      const matchSearch = !searchText ||
        f.title.toLowerCase().includes(searchText.toLowerCase()) ||
        f.path.toLowerCase().includes(searchText.toLowerCase()) ||
        (f.description || '').toLowerCase().includes(searchText.toLowerCase());
      const matchOwner = !selectedOwner
        || (selectedOwner === OWNERLESS ? !f.ownerId : f.ownerId === selectedOwner);
      const matchPl = !selectedProductLine || f.productLine === selectedProductLine;
      return matchSearch && matchOwner && matchPl;
    });

    // Sort files
    const byInitDesc = (a: FileInfo, b: FileInfo) =>
      (b.init_upload_time || '').localeCompare(a.init_upload_time || '');

    result.sort((a, b) => {
      switch (sortMode) {
        case 'default': {
          // 「我最近常看的排前面」。次数相同（含都为 0，也就是新用户或三天
          // 没登录过的人）时退回创建时间降序 —— 那是一个稳定且可解释的次序，
          // 不会因为两个项目都没被访问过就出现随机排列。
          const va = a.recentViews || 0;
          const vb = b.recentViews || 0;
          return vb !== va ? vb - va : byInitDesc(a, b);
        }
        case 'init_desc':
          return byInitDesc(a, b);
        case 'init_asc':
          return (a.init_upload_time || '').localeCompare(b.init_upload_time || '');
        case 'update_desc':
          return (b.upload_time || '').localeCompare(a.upload_time || '');
        case 'update_asc':
          return (a.upload_time || '').localeCompare(b.upload_time || '');
        default:
          return byInitDesc(a, b);
      }
    });

    return result;
  }, [files, searchText, selectedOwner, selectedProductLine, sortMode]);

  const handleUpload = async (file: File) => {
    if (newUpload) {
      message.warning('有文件正在上传，请稍候');
      return false;
    }
    setNewUpload({ name: file.name, percent: 0, processing: false });
    const result = await api.uploadFile(file, (percent) => {
      setNewUpload(prev => (prev ? { ...prev, percent, processing: percent >= 100 } : prev));
    });
    setNewUpload(null);
    if (result.success) {
      // 外部账号的新项目进了待审隔离区：没有发布、没有访问链接、列表里也不会出现。
      // 这里刻意用 Modal 而不是 message —— 一闪而过的「上传成功」会让人以为
      // 项目已经上线，然后把不存在的链接发给别人。
      if (result.pending) {
        Modal.info({
          title: '已提交，等待管理员审核',
          okText: '知道了',
          content: (
            <div style={{ fontSize: 13, lineHeight: 1.8 }}>
              {result.message || '你使用的是外部邮箱账号，新项目需要管理员审核通过后才会发布。'}
              <br />
              审核结果会通过邮件通知你，也可以在导航栏「我提交的项目」里查看进度。
            </div>
          ),
        });
        loadMe();
        return false;
      }
      message.success(result.message || '上传成功');
      loadFiles();
      // Show card-level success tip
      if (result.data?.key) {
        setSuccessTip({ key: result.data.key, message: '项目添加成功' });
        setTimeout(() => setSuccessTip(null), 3000);
      }
    } else {
      message.error(result.message || '上传失败');
    }
    return false;
  };

  const handleFileInputChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const files = e.target.files;
    if (files && files.length > 0) {
      handleUpload(files[0]);
    }
    // Reset input so same file can be selected again
    e.target.value = '';
  };

  const handleDragOver = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragging(true);
  };

  const handleDragLeave = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragging(false);
  };

  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragging(false);

    if (isGuest) {
      redirectToLogin();
      return;
    }
    const files = e.dataTransfer.files;
    if (files && files.length > 0) {
      const file = files[0];
      const name = file.name.toLowerCase();
      if (name.endsWith('.html') || name.endsWith('.zip')) {
        handleUpload(file);
      } else {
        message.error('只支持 HTML 或 ZIP 文件');
      }
    }
  };

  const handleEdit = (file: FileInfo) => {
    setEditingFile(file);
    setEditVisible(true);
  };

  const handleEditSubmit = async (values: { title: string; description: string; productLine: string }) => {
    if (!editingFile) return;
    const result = await api.updateFile(editingFile.key, values);
    if (result.success) {
      message.success('已更新');
      setEditVisible(false);
      loadFiles();
    } else {
      message.error(result.message || '更新失败');
    }
  };

  const handleDelete = async (file: FileInfo) => {
    const result = await api.deleteFile(file.key);
    if (result.success) {
      message.success(result.message || '已删除');
      loadFiles();
    } else {
      message.error(result.message || '删除失败');
    }
  };

  const handleSetPassword = (file: FileInfo) => {
    setPasswordFile(file);
    setPasswordModalVisible(true);
  };

  const handleLogout = async () => {
    await api.logout();
    // 后端已清掉会话 Cookie。后登录模式下退出后回到首页，以访客身份继续浏览
    window.location.href = '/';
  };

  // 管理员名单（以飞书 UserID 为主键）
  const [adminUsers, setAdminUsers] = useState<AdminEntry[]>([]);

  const loadAdminUsers = useCallback(async () => {
    const result = await api.getAdmins();
    if (result.success && result.data) setAdminUsers(result.data);
  }, []);

  // 候选人只能来自已登录过本系统的用户 —— 走的是最小权限路线，
  // 没有申请飞书通讯录读取权限，所以同事必须先登录一次才能被选中。
  const loadDirectoryUsers = useCallback(async () => {
    const result = await api.getDirectoryUsers();
    if (result.success && result.data) setDirectoryUsers(result.data);
  }, []);

  useEffect(() => {
    if (adminManageVisible) {
      loadAdminUsers();
      loadDirectoryUsers();
    }
  }, [adminManageVisible, loadAdminUsers, loadDirectoryUsers]);

  useEffect(() => {
    if (ownerAssignVisible) loadDirectoryUsers();
  }, [ownerAssignVisible, loadDirectoryUsers]);

  const handleDeleteAdmin = async (userId: string) => {
    const result = await api.removeAdmin(userId);
    if (result.success) {
      message.success(result.message || '管理员已删除');
      loadAdminUsers();
      loadFiles();
    } else {
      message.error(result.message || '删除失败');
    }
  };

  const handleAddAdmin = async (userId: string) => {
    const result = await api.addAdmin(userId);
    if (result.success) {
      message.success(result.message || '已添加管理员');
      loadAdminUsers();
      loadFiles();
    } else {
      message.error(result.message || '添加失败');
    }
  };

  const handleAssignOwner = async (keys: string[], ownerId: string) => {
    const result = await api.assignOwner(keys, ownerId);
    if (result.success) {
      message.success(result.message || '已指定负责人');
      setOwnerAssignVisible(false);
      loadFiles();
    } else {
      message.error(result.message || '指定失败');
    }
  };

  const handlePasswordSubmit = async (password: string) => {
    if (!passwordFile) return;
    const result = await api.updateFile(passwordFile.key, { password });
    if (result.success) {
      message.success(password ? '密码已设置' : '密码已清除');
      setPasswordModalVisible(false);
      loadFiles();
    } else {
      message.error(result.message || '操作失败');
    }
  };

  const handleClearPassword = async () => {
    if (!passwordFile) return;
    const result = await api.updateFile(passwordFile.key, { password: '' });
    if (result.success) {
      message.success('密码已清除');
      setPasswordModalVisible(false);
      loadFiles();
    } else {
      message.error(result.message || '操作失败');
    }
  };

  // Version management
  const handleShowVersions = async (file: FileInfo) => {
    if (isGuest) {
      redirectToLogin();
      return;
    }
    setVersionFile(file);
    const result = await api.getVersions(file.key);
    if (result.success && result.data) {
      setVersionList(result.data.versions || {});
      setCurrentVersion(result.data.current_version || 'V1');
    }
    setVersionModalVisible(true);
  };

  const handleUploadNewVersion = async (targetFile: FileInfo, file: File) => {
    if (versionUploads[targetFile.key]) {
      message.warning('该项目正在上传新版本，请稍候');
      return;
    }
    const setProgress = (state: UploadState | null) => {
      setVersionUploads(prev => {
        const next = { ...prev };
        if (state) next[targetFile.key] = state;
        else delete next[targetFile.key];
        return next;
      });
    };
    setProgress({ name: file.name, percent: 0, processing: false });
    const result = await api.uploadNewVersion(targetFile.key, file, (percent) => {
      setProgress({ name: file.name, percent, processing: percent >= 100 });
    });
    setProgress(null);
    if (result.success) {
      message.success(`${targetFile.title} ${result.version} 版本更新成功`);
      loadFiles();
      // Show card-level success tip
      setSuccessTip({ key: targetFile.key, message: `已更新为 ${result.version} 版本` });
      setTimeout(() => setSuccessTip(null), 3000);
      // Refresh version list only if the version history modal is open for this file
      if (versionFile?.key === targetFile.key) {
        const vr = await api.getVersions(targetFile.key);
        if (vr.success && vr.data) {
          setVersionList(vr.data.versions || {});
          setCurrentVersion(vr.data.current_version || 'V1');
        }
      }
    } else {
      message.error(result.message || '版本更新失败');
    }
  };

  const handleRestoreVersion = async (version: string) => {
    if (!versionFile) return;
    const result = await api.restoreVersion(versionFile.key, version);
    if (result.success) {
      message.success(`${versionFile.title} 已恢复为 ${version} 版本`);
      loadFiles();
      // Refresh version list
      const vr = await api.getVersions(versionFile.key);
      if (vr.success && vr.data) {
        setVersionList(vr.data.versions || {});
        setCurrentVersion(vr.data.current_version || 'V1');
      }
    } else {
      message.error(result.message || '恢复失败');
    }
  };

  const handleDeleteVersion = async (version: string) => {
    if (!versionFile) return;
    const result = await api.deleteVersion(versionFile.key, version);
    if (result.success) {
      message.success(`已删除 ${version} 版本`);
      loadFiles();
      // Refresh version list
      const vr = await api.getVersions(versionFile.key);
      if (vr.success && vr.data) {
        setVersionList(vr.data.versions || {});
        setCurrentVersion(vr.data.current_version || 'V1');
      }
    } else {
      message.error(result.message || '删除失败');
    }
  };


  /**
   * 打开项目。
   *
   * hasAccess 为 false 时不跳转，先弹授权提示 —— 直接跳过去只会看到一个 403
   * 页面，用户既不知道该找谁，也没有申请入口。访问密码仍在目标页面上校验，
   * 授权判定在服务端排在密码之前，这里只做「能不能点开」这一层。
   *
   * 弹窗前再查一次 /access 而不是直接用列表里的 hasAccess：列表可能是几分钟前
   * 拉的，这期间授权状态可能已经变了（审批人刚点了同意）。多一次请求换来的是
   * 不会出现「明明批了却还弹提示」。
   */
  const handleCardClick = async (file: FileInfo) => {
    // 访客：照常在新标签页打开项目地址。服务端会先把那个标签页带到登录页，
    // 登录完成后直接回到该项目；当前列表页切回来时会自动刷新为登录状态。
    if (isGuest) {
      window.open(file.url, '_blank');
      return;
    }
    if (file.hasAccess) {
      window.open(file.url, '_blank');
      return;
    }
    const res = await api.getProjectAccess(file.key);
    if (res.success && res.hasAccess) {
      window.open(file.url, '_blank');
      loadFiles();
      return;
    }
    setAccessDenial(res.denial || {
      projectKey: file.key,
      projectTitle: file.title,
      approverName: file.ownerName || '管理员',
      requestStatus: '',
      canRequest: true,
    });
    setAccessModalOpen(true);
  };

  const handleNotificationAction = (item: NotificationEntry) => {
    if (item.action.type === 'changelog') {
      setNotificationDrawerOpen(false);
      handleShowChangelog();
      return;
    }
    if (item.action.type === 'grants') {
      const { projectKey, applicantId } = item.action;
      const openRecords = () => {
        setNotificationDrawerOpen(false);
        setGrantsFocusProject(projectKey || null);
        setGrantsVisible(true);
      };
      if (projectKey && applicantId) {
        // 与审批邮件里的「前往处理」同一个确认页。已被别人处理或自己无权处理时，
        // 改为打开访问授权里对应项目的记录，让用户看到现状而不是只收到一条报错。
        void openGrantApproval(projectKey, applicantId).then((result) => {
          if (!result.opened && canViewGrants) openRecords();
        });
        return;
      }
      // 旧消息没有申请人信息，只能带用户去看对应项目的授权记录
      if (canViewGrants) openRecords();
      else message.info('请在审批邮件中处理该申请');
      return;
    }
    if (item.action.type === 'project' && item.action.projectKey) {
      const file = files.find(candidate => candidate.key === item.action.projectKey);
      if (!file) {
        message.warning('项目暂未出现在列表中，请刷新后重试');
        return;
      }
      setNotificationDrawerOpen(false);
      void handleCardClick(file);
    }
  };

  notificationActionRef.current = handleNotificationAction;

  const copyToClipboard = (text: string) => {
    // Try modern API first
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(() => {
        message.success('复制成功');
      }).catch(() => {
        // Fallback to textarea method
        tryClipboardCopy(text);
      });
    } else {
      // Fallback to textarea method
      tryClipboardCopy(text);
    }
  };

  const tryClipboardCopy = (text: string) => {
    const textarea = document.createElement('textarea');
    textarea.value = text;
    textarea.style.cssText = 'position:fixed;left:-9999px;top:-9999px;';
    document.body.appendChild(textarea);
    textarea.focus();
    textarea.select();
    try {
      const success = document.execCommand('copy');
      if (success) {
        message.success('复制成功');
      } else {
        message.error('复制失败');
      }
    } catch {
      message.error('复制失败');
    } finally {
      document.body.removeChild(textarea);
    }
  };

  const themeIcon = {
    light: <SunOutlined />,
    dark: <MoonOutlined />,
    auto: <AutoThemeIcon />,
  }[themeMode];

  const accentColor = palette.primary;
  const cardTitleColor = palette.cardTitle;
  const urlColor = palette.urlText;
  const urlBg = palette.urlBg;
  const copyIconColor = palette.textTertiary;
  const accentSoft = palette.accentSoft;
  const accentStrong = palette.accentStrong;
  const cardMetaColor = palette.cardMeta;
  const versionChipBg = palette.versionChipBg;
  const versionChipColor = palette.versionChipText;

  /**
   * 产品线标签在深色模式下的取色。
   *
   * 原来深色一律白字 + 15% 白底，等于把产品线的颜色编码信息丢掉了 ——
   * 而那套配色是用来快速区分产品线的，丢了就只剩文字。改为保留原色作前景，
   * 同色低透明度作背景。PRODUCT_LINES 里的颜色都是中等明度（#27AE60、
   * #5E8AE6 这类），画在近黑底上对比度够。
   */
  const productTagStyle = (colors: { color: string; bg: string }) => {
    if (currentTheme !== 'dark') {
      return { color: colors.color, background: colors.bg };
    }
    const hex = colors.color.replace('#', '');
    const r = parseInt(hex.slice(0, 2), 16);
    const g = parseInt(hex.slice(2, 4), 16);
    const b = parseInt(hex.slice(4, 6), 16);
    return {
      color: colors.color,
      background: `rgba(${r}, ${g}, ${b}, 0.18)`,
    };
  };
  const themeItems: MenuProps['items'] = [
    {
      key: 'auto',
      icon: <AutoThemeIcon />,
      label: (
        <span className="theme-menu-label">
          <span>跟随系统</span>
          <span className="theme-menu-accessories">
            {themeMode === 'auto' && <CheckOutlined style={{ color: accentColor }} />}
          </span>
        </span>
      ),
    },
    {
      key: 'light',
      icon: <SunOutlined />,
      label: (
        <span className="theme-menu-label">
          <span>浅色模式</span>
          <span className="theme-menu-accessories">
            {themeMode === 'light' && <CheckOutlined style={{ color: accentColor }} />}
          </span>
        </span>
      ),
    },
    {
      key: 'dark',
      icon: <MoonOutlined />,
      label: (
        <span className="theme-menu-label">
          <span>深色模式</span>
          <span className="theme-menu-accessories">
            {themeMode === 'dark' && <CheckOutlined style={{ color: accentColor }} />}
          </span>
        </span>
      ),
    },
  ];

  const productItems: MenuProps['items'] = [
    {
      key: 'interaction',
      label: <a href="https://doc.weixin.qq.com/smartsheet/s3_AAQAPQYZAFICN3xLtVsT0ToqNJWfN?scode=AHwAKgetAAYDz0n0GJAAQAPQYZAFI&tab=OvVR5n" target="_blank" rel="noopener noreferrer" style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        交互设计工单表 ↗
      </a>,
    },
    {
      key: 'design',
      label: <a href="https://doc.weixin.qq.com/smartsheet/s3_AAQAPQYZAFICNxqYsCuA7Snq7P5Fa?scode=AHwAKgetAAYH7WR5jXAAQAPQYZAFI&tab=N6Vo1K" target="_blank" rel="noopener noreferrer" style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        平面设计工单表 ↗
      </a>,
    },
  ];

  const changeThemeMode = (newMode: ThemeMode) => {
    localStorage.setItem('themeMode', newMode);
    setThemeMode(newMode);
    void api.recordThemePreference(newMode);
  };

  const onThemeClick: MenuProps['onClick'] = ({ key }) => {
    changeThemeMode(key as ThemeMode);
  };

  /**
   * 姓名下拉里的管理功能。
   *
   * 这些入口原来平铺在导航栏上，运维登录后会占掉五六个位置，把搜索框挤窄、
   * 也让「这个系统的主要操作是什么」变得不清楚 —— 它们都是低频的管理动作，
   * 不该和高频的搜索、项目卡片抢同一条视觉带。收进姓名菜单之后导航栏只剩
   * 搜索、姓名、设计工单、主题四项。
   *
   * 待办数量用菜单项右侧的 Badge 保留，不能丢：运维需要在不展开菜单的情况下
   * 知道有没有待处理的事，所以按钮上另有一个汇总角标（见下方 pendingTotal）。
   */
  const userMenuItems: MenuProps['items'] = [
    ...(isAdmin || canViewGrants || (!!me?.needsUploadReview && !isAdmin) ? [
      {
        type: 'group' as const,
        label: '项目管理',
        children: [
          ...(isAdmin ? [
            { key: 'owner-assign', label: '指定负责人', icon: <TeamOutlined /> },
          ] : []),
          // 管理员，以及收到过访问申请的审批人（如项目负责人）都能进入
          ...(canViewGrants ? [
            {
              key: 'grants',
              label: <span className="mobile-menu-label">访问授权 <Badge count={me?.pendingGrants || 0} size="small" /></span>,
              icon: <SafetyCertificateOutlined />,
            },
          ] : []),
          ...(isAdmin ? [
            {
              key: 'pending-uploads',
              label: <span className="mobile-menu-label">上传审核 <Badge count={me?.pendingUploads || 0} size="small" /></span>,
              icon: <AuditOutlined />,
            },
          ] : []),
          // 外部账号要能查自己提交的进度。管理员已有「上传审核」，不重复给入口
          ...(me?.needsUploadReview && !isAdmin ? [
            { key: 'pending-uploads', label: '我提交的项目', icon: <AuditOutlined /> },
          ] : []),
        ],
      },
    ] : []),
    ...(isAdmin ? [
      {
        type: 'group' as const,
        label: '系统管理',
        children: [
          { key: 'accounts', label: '账号管理', icon: <IdcardOutlined /> },
          { key: 'appearance', label: '外观配置', icon: <BgColorsOutlined /> },
          { key: 'atmosphere', label: '氛围图配置', icon: <PictureOutlined /> },
          { key: 'settings', label: '设置中心', icon: <SettingOutlined /> },
          ...(isSuperAdmin ? [
            { key: 'admins', label: '管理员', icon: <KeyOutlined /> },
          ] : []),
          { key: 'logs', label: '系统日志', icon: <FileTextOutlined /> },
        ],
      },
    ] : []),
    {
      type: 'group' as const,
      label: '账号',
      children: [
        { key: 'logout', label: '退出登录', icon: <LogoutOutlined />, danger: true },
      ],
    },
  ];

  const applyThemeSchemeCatalog = useCallback((catalog: ThemeSchemeCatalog) => {
    setThemeSchemeCatalog(catalog);
    const active = catalog.schemes.find(scheme => scheme.id === catalog.activeSchemeId);
    if (active) {
      setActiveTheme({
        settings: normalizeThemeSettings(active.settings),
        assets: normalizeThemeAssets(active.assets),
      });
    }
  }, []);

  const openThemeWorkspace = (kind: 'appearance' | 'atmosphere') => {
    setPreviewTheme(null);
    setThemePreviewMode(currentTheme);
    setThemeWorkspaceCollapsed(false);
    void api.getThemeSchemeCatalog().then((res) => {
      if (!res.success || !res.data) {
        message.error(res.message || '加载外观方案失败');
        return;
      }
      applyThemeSchemeCatalog(res.data);
      setThemeWorkspaceKind(kind);
    });
  };

  const closeThemeWorkspace = () => {
    setPreviewTheme(null);
    setThemePreviewMode(null);
    setThemeWorkspaceKind(null);
    setThemeSchemeCatalog(null);
  };

  const onUserMenuClick: MenuProps['onClick'] = ({ key }) => {
    switch (key) {
      case 'owner-assign': setOwnerAssignVisible(true); break;
      case 'grants': setGrantsFocusProject(null); setGrantsVisible(true); break;
      case 'pending-uploads': setPendingUploadsVisible(true); break;
      case 'accounts': setAccountsVisible(true); break;
      case 'appearance': openThemeWorkspace('appearance'); break;
      case 'atmosphere': openThemeWorkspace('atmosphere'); break;
      case 'settings': setSettingsCenterVisible(true); break;
      case 'admins': setAdminManageVisible(true); break;
      case 'logs': setLogsVisible(true); break;
      case 'logout': handleLogout(); break;
    }
  };

  // 菜单收起来之后，待处理事项必须在按钮上仍然可见，否则管理员要靠主动点开
  // 菜单才知道有活儿 —— 那等于把提醒去掉了。访问授权的待办包含审批人自己收到的，
  // 所以非管理员的审批人也要汇总，上传审核仍然只属于管理员。
  const pendingTotal = (canViewGrants ? (me?.pendingGrants || 0) : 0)
    + (isAdmin ? (me?.pendingUploads || 0) : 0);

  const hasMobileManagementItems = isAdmin || canViewGrants || !!me?.needsUploadReview;
  const mobileMoreItems: MenuProps['items'] = [
    ...(isGuest ? [
      { key: 'login', label: '登录', icon: <LoginOutlined /> },
      { type: 'divider' as const },
    ] : []),
    ...(me ? [
      {
        key: 'notifications',
        label: <span className="mobile-menu-label">消息 <Badge count={notificationUnread} size="small" /></span>,
        icon: <BellOutlined />,
      },
      { type: 'divider' as const },
    ] : []),
    ...(isAdmin ? [
      { key: 'owner-assign', label: '指定负责人', icon: <TeamOutlined /> },
    ] : []),
    ...(canViewGrants ? [
      {
        key: 'grants',
        label: <span className="mobile-menu-label">访问授权 <Badge count={me?.pendingGrants || 0} size="small" /></span>,
        icon: <SafetyCertificateOutlined />,
      },
    ] : []),
    ...(isAdmin ? [
      {
        key: 'pending-uploads',
        label: <span className="mobile-menu-label">上传审核 <Badge count={me?.pendingUploads || 0} size="small" /></span>,
        icon: <AuditOutlined />,
      },
      { key: 'accounts', label: '账号管理', icon: <IdcardOutlined /> },
      { key: 'appearance', label: '外观配置', icon: <BgColorsOutlined /> },
      { key: 'atmosphere', label: '氛围图配置', icon: <PictureOutlined /> },
      { key: 'settings', label: '设置中心', icon: <SettingOutlined /> },
    ] : []),
    ...(isSuperAdmin ? [
      { key: 'admins', label: '管理员', icon: <KeyOutlined /> },
    ] : []),
    ...(me?.needsUploadReview && !isAdmin ? [
      { key: 'pending-uploads', label: '我提交的项目', icon: <AuditOutlined /> },
    ] : []),
    ...(isAdmin ? [
      { key: 'logs', label: '系统日志', icon: <FileTextOutlined /> },
    ] : []),
    ...(hasMobileManagementItems ? [{ type: 'divider' as const }] : []),
    {
      key: 'interaction-order',
      label: <a href="https://doc.weixin.qq.com/smartsheet/s3_AAQAPQYZAFICN3xLtVsT0ToqNJWfN?scode=AHwAKgetAAYDz0n0GJAAQAPQYZAFI&tab=OvVR5n" target="_blank" rel="noopener noreferrer">交互设计工单表 ↗</a>,
      icon: <AppstoreOutlined />,
    },
    {
      key: 'visual-order',
      label: <a href="https://doc.weixin.qq.com/smartsheet/s3_AAQAPQYZAFICNxqYsCuA7Snq7P5Fa?scode=AHwAKgetAAYH7WR5jXAAQAPQYZAFI&tab=N6Vo1K" target="_blank" rel="noopener noreferrer">平面设计工单表 ↗</a>,
      icon: <AppstoreOutlined />,
    },
    { type: 'divider' },
    { key: 'theme-auto', label: <span className="mobile-menu-label">跟随系统 {themeMode === 'auto' && <CheckOutlined style={{ color: accentColor }} />}</span>, icon: <AutoThemeIcon /> },
    { key: 'theme-light', label: <span className="mobile-menu-label">浅色模式 {themeMode === 'light' && <CheckOutlined style={{ color: accentColor }} />}</span>, icon: <SunOutlined /> },
    { key: 'theme-dark', label: <span className="mobile-menu-label">深色模式 {themeMode === 'dark' && <CheckOutlined style={{ color: accentColor }} />}</span>, icon: <MoonOutlined /> },
    ...(me ? [
      { type: 'divider' as const },
      { key: 'logout', label: '退出登录', icon: <LogoutOutlined />, danger: true },
    ] : []),
  ];

  const onMobileMoreClick: MenuProps['onClick'] = ({ key }) => {
    switch (key) {
      case 'login': redirectToLogin(); break;
      case 'notifications': openNotificationCenter(); break;
      case 'owner-assign': setOwnerAssignVisible(true); break;
      case 'grants': setGrantsFocusProject(null); setGrantsVisible(true); break;
      case 'pending-uploads': setPendingUploadsVisible(true); break;
      case 'accounts': setAccountsVisible(true); break;
      case 'appearance': openThemeWorkspace('appearance'); break;
      case 'atmosphere': openThemeWorkspace('atmosphere'); break;
      case 'settings': setSettingsCenterVisible(true); break;
      case 'admins': setAdminManageVisible(true); break;
      case 'logs': setLogsVisible(true); break;
      case 'theme-auto': changeThemeMode('auto'); break;
      case 'theme-light': changeThemeMode('light'); break;
      case 'theme-dark': changeThemeMode('dark'); break;
      case 'logout': handleLogout(); break;
    }
  };

  const getSortBase = (mode: SortMode) => mode.replace('_desc', '').replace('_asc', '');
  const isSortDesc = (mode: SortMode) => mode.endsWith('_desc');

  /**
   * 切换排序。
   *
   * 规则：点当前已激活的可切换项 → 反转方向；点别的项 → 用它的初始方向
   * （两个时间维度的初始方向都是降序，「最新的排最前」是列表类界面的默认预期）。
   * `default` 没有方向可反转，重复点击是空操作而不是切成升序。
   */
  const onSortChange = (value: SortMode) => {
    if (value === 'default') {
      if (sortMode !== 'default') {
        localStorage.setItem('sortMode', 'default');
        setSortMode('default');
      }
      return;
    }
    const newBase = getSortBase(value);
    const isSameBase = sortMode !== 'default' && getSortBase(sortMode) === newBase;
    const newMode = (isSameBase && isSortDesc(sortMode)
      ? `${newBase}_asc`
      : `${newBase}_desc`) as SortMode;
    localStorage.setItem('sortMode', newMode);
    setSortMode(newMode);
  };

  const SidebarContent = () => (
    <div style={{ padding: '16px 0' }}>
      {/* Product Line Filter */}
      <div style={{ padding: '0 16px', marginBottom: 8 }}>
        <Text style={{ color: textSecondary, fontSize: 11, textTransform: 'uppercase', letterSpacing: 0.5, fontWeight: 500 }}>
          产品线
        </Text>
      </div>

      <div
        onClick={() => { setSelectedProductLine(null); setDrawerVisible(false); }}
        className={`sider-item${!selectedProductLine ? ' sider-item-active' : ''}`}
        style={{
          padding: '8px 16px',
          cursor: 'pointer',
          background: !selectedProductLine ? accentSoft : 'transparent',
          color: !selectedProductLine ? accentColor : textColor,
          borderRadius: !selectedProductLine ? '0 8px 8px 0' : 0,
          display: 'flex',
          alignItems: 'center',
          gap: 8,
          fontSize: 13,
          fontWeight: !selectedProductLine ? 500 : 400,
          marginLeft: -16,
          paddingLeft: 24,
        }}
      >
        <span style={{ flex: 1 }}>全部产品</span>
        <Badge count={files.length} style={{ backgroundColor: badgeBg, color: textSecondary, fontSize: 10 }} />
      </div>

      {uniqueProductLines.map(pl => {
        const count = files.filter(f => f.productLine === pl).length;
        const plColors = (PRODUCT_LINES as Record<string, { color: string; bg: string }>)[pl];
        return (
          <div
            key={pl}
            onClick={() => { setSelectedProductLine(pl); setDrawerVisible(false); }}
            className={`sider-item${selectedProductLine === pl ? ' sider-item-active' : ''}`}
            style={{
              padding: '8px 16px',
              cursor: 'pointer',
              background: selectedProductLine === pl ? accentSoft : 'transparent',
              color: selectedProductLine === pl ? accentColor : textColor,
              borderRadius: selectedProductLine === pl ? '0 8px 8px 0' : 0,
              display: 'flex',
              alignItems: 'center',
              gap: 8,
              fontSize: 13,
              fontWeight: selectedProductLine === pl ? 500 : 400,
              marginLeft: -16,
              paddingLeft: 24,
            }}
          >
            {plColors && (
              <span style={{
                width: 8,
                height: 8,
                borderRadius: '50%',
                backgroundColor: plColors.color,
                flexShrink: 0,
              }} />
            )}
            <span style={{ flex: 1 }}>{pl}</span>
            <Badge count={count} style={{ backgroundColor: badgeBg, color: textSecondary, fontSize: 10 }} />
          </div>
        );
      })}

      {/* 负责人筛选 */}
      <div style={{ padding: '16px 16px 8px', marginTop: 8, borderTop: `1px solid ${borderColor}` }}>
        <Text style={{ color: textSecondary, fontSize: 11, textTransform: 'uppercase', letterSpacing: 0.5, fontWeight: 500 }}>
          负责人
        </Text>
      </div>

      <div
        onClick={() => { setSelectedOwner(null); setDrawerVisible(false); }}
        className={`sider-item${!selectedOwner ? ' sider-item-active' : ''}`}
        style={{
          padding: '8px 16px',
          cursor: 'pointer',
          background: !selectedOwner ? accentSoft : 'transparent',
          color: !selectedOwner ? accentColor : textColor,
          borderRadius: !selectedOwner ? '0 8px 8px 0' : 0,
          display: 'flex',
          alignItems: 'center',
          gap: 8,
          fontSize: 13,
          fontWeight: !selectedOwner ? 500 : 400,
          marginLeft: -16,
          paddingLeft: 24,
        }}
      >
        <GlobalOutlined />
        <span style={{ flex: 1 }}>全部</span>
        <Badge count={files.length} style={{ backgroundColor: badgeBg, color: textSecondary, fontSize: 10 }} />
      </div>

      {uniqueOwners.map(owner => {
        const active = selectedOwner === owner.id;
        const ownerless = owner.id === OWNERLESS;
        return (
          <div
            key={owner.id}
            /* 再次点击同一分组取消筛选 */
            onClick={() => { setSelectedOwner(active ? null : owner.id); setDrawerVisible(false); }}
            className={`sider-item${active ? ' sider-item-active' : ''}`}
            style={{
              padding: '8px 16px',
              cursor: 'pointer',
              background: active ? accentSoft : 'transparent',
              color: active ? accentColor : (ownerless ? textSecondary : textColor),
              borderRadius: active ? '0 8px 8px 0' : 0,
              display: 'flex',
              alignItems: 'center',
              gap: 8,
              fontSize: 13,
              fontWeight: active ? 500 : 400,
              marginLeft: -16,
              paddingLeft: 24,
            }}
          >
            {ownerless ? <InboxOutlined /> : <UserOutlined />}
            <Tooltip title={owner.name.length > 20 ? owner.name : ''}>
              <span style={{ flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {owner.name.length > 20 ? owner.name.slice(0, 20) + '…' : owner.name}
              </span>
            </Tooltip>
            <Badge count={owner.count} style={{ backgroundColor: badgeBg, color: textSecondary, fontSize: 10 }} />
          </div>
        );
      })}

      {/* 系统入口 */}
      <div style={{ padding: '16px 16px 8px', marginTop: 8, borderTop: `1px solid ${borderColor}` }}>
        <Text style={{ color: textSecondary, fontSize: 11, textTransform: 'uppercase', letterSpacing: 0.5, fontWeight: 500 }}>
          系统
        </Text>
      </div>
      <div
        onClick={() => { handleShowChangelog(); setDrawerVisible(false); }}
        className="sider-item"
        style={{
          padding: '8px 16px',
          cursor: 'pointer',
          color: textColor,
          display: 'flex',
          alignItems: 'center',
          gap: 8,
          fontSize: 13,
          marginLeft: -16,
          paddingLeft: 24,
        }}
      >
        <FileTextOutlined />
        <span style={{ flex: 1 }}>版本更新</span>
        <Text style={{ color: textSecondary, fontSize: 11 }}>v{version}</Text>
      </div>
    </div>
  );

  return (
    <ConfigProvider theme={theme}>
      {notificationContextHolder}
      <Layout
        className={`app-shell ${currentTheme === 'dark' ? 'theme-dark' : 'theme-light'}${themeWorkspaceKind !== null ? ` theme-workspace-active${themeWorkspaceCollapsed ? ' theme-workspace-is-collapsed' : ''}` : ''}`}
        style={{
          minHeight: '100vh',
          background: bgColor,
          // 供 CSS 里的侧边栏选中竖条取色，避免把强调色在两处各写一遍
          ['--wl-accent' as string]: accentColor,
        }}
      >
        {/* Fixed Header */}
        <Header className={`app-header${isSearchFocused ? ' is-search-focused' : ''}`} style={{
          background: headerBg,
          padding: '0 20px',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          position: 'fixed',
          top: 0,
          left: 0,
          right: 0,
          zIndex: 100,
          height: 66,
          // 深色导航使用真实的蓝黑投影，不再依赖亮蓝外发光。
          boxShadow: currentTheme === 'dark'
            ? '0 1px 2px rgba(2,7,18,0.72), 0 4px 12px rgba(2,8,24,0.45)'
            : '0 1px 2px rgba(20,32,61,0.03), 0 2px 8px rgba(20,32,61,0.06)',
        }}>
          {/* Mobile Menu Button */}
          <Button
            type="text"
            icon={<MenuOutlined style={{ fontSize: 20 }} />}
            onClick={() => setDrawerVisible(true)}
            className="mobile-menu-btn"
            style={{
              color: textColor,
              display: 'none',
              width: 44,
              minWidth: 44,
              height: 44,
              padding: 0,
            }}
          />

          {/* Left: Logo & Title (fixed width to span the sidebar area) */}
          <div
            className="header-brand"
            aria-label="原型极速分享平台"
            style={{ display: 'flex', alignItems: 'center', gap: 10, width: 200, flexShrink: 0 }}
          >
            <img src={logoUrl} alt="" style={{ height: 28, width: 'auto' }} />
            <span className="header-title" style={{ fontSize: 18, fontWeight: 600, color: palette.headerTitleColor, whiteSpace: 'nowrap' }}>
              原型极速分享平台
            </span>
          </div>

          {/* Center: Search — left edge aligned with project cards (sider 220 + padding 28) */}
          <div
            style={{
              flex: 1,
              maxWidth: 400,
              marginLeft: 28,
              marginRight: 24,
              display: 'flex',
              alignItems: 'center',
            }}
            className="header-search"
          >
            <Input
              prefix={<SearchOutlined style={{ color: textSecondary }} />}
              placeholder="搜索文件名..."
              value={searchText}
              onChange={(e) => setSearchText(e.target.value)}
              onFocus={() => setIsSearchFocused(true)}
              onBlur={() => setIsSearchFocused(false)}
              style={{
                width: '100%',
                height: 36,
                background: fillBg,
                border: 'none',
                borderRadius: 20,
              }}
              allowClear
            />
          </div>

          <div
            className="header-atmosphere-zone"
            style={navAtmosphere ? {
              justifyContent: themeAssetJustifyContent(navAtmosphere.positionX),
              alignItems: themeAssetAlignItems(navAtmosphere.positionY),
            } : undefined}
          >
            {!isMobile && navAtmosphere && (
              <img
                className="theme-atmosphere theme-header-atmosphere"
                src={navAtmosphere.url}
                alt=""
                aria-hidden="true"
                draggable={false}
                style={themeAssetImageStyle(navAtmosphere)}
              />
            )}
          </div>

          {/* Right: Desktop Menu */}
          <Space size={12} className="desktop-header-actions">
            {me && (
              <Badge className="nav-badge desktop-notification-badge" count={notificationUnread} size="small" offset={[-4, 4]}>
                <Button
                  type="text"
                  aria-label="消息中心"
                  onClick={openNotificationCenter}
                  style={{
                    color: textSecondary,
                    height: 36,
                    padding: '0 12px',
                    borderRadius: 8,
                    display: 'flex',
                    alignItems: 'center',
                    gap: 6,
                  }}
                >
                  <BellOutlined />
                  消息
                </Button>
              </Badge>
            )}
            {me && (
              <Dropdown
                menu={{ items: userMenuItems, onClick: onUserMenuClick }}
                trigger={['click']}
              >
                {/* 待办汇总角标挂在整个按钮上：管理入口收进菜单之后，
                    这是运维在不展开菜单时唯一还能看到「有待处理事项」的地方。 */}
                <Badge className="nav-badge" count={pendingTotal} size="small" offset={[-8, 4]}>
                <Button
                  type="text"
                  style={{ color: textSecondary, height: 36, padding: '0 12px', borderRadius: 8, display: 'flex', alignItems: 'center', gap: 6 }}
                >
                  <UserOutlined />
                  {me.name}
                  {me.department && (
                    <span style={{ fontSize: 12, opacity: 0.7 }}>· {me.department}</span>
                  )}
                  {me.accountKind === 'external' && (
                    <Badge count="外部" style={{ backgroundColor: '#fa8c16', fontSize: 10 }} />
                  )}
                  {me.source === 'emergency' && (
                    <Badge count="应急" style={{ backgroundColor: '#f5a623', fontSize: 10 }} />
                  )}
                  {isSuperAdmin && me.source !== 'emergency' && (
                    <Badge count="运维" style={{ backgroundColor: '#52c41a', fontSize: 10 }} />
                  )}
                  <DownOutlined style={{ fontSize: 10 }} />
                </Button>
                </Badge>
              </Dropdown>
            )}
            {/* 访客：与登录后的姓名菜单占同一个位置，登录前后导航栏布局不跳动 */}
            {isGuest && (
              <Button
                type="primary"
                icon={<LoginOutlined />}
                onClick={() => redirectToLogin()}
                style={{ height: 36, padding: '0 16px', borderRadius: 8 }}
              >
                登录
              </Button>
            )}

            <Dropdown menu={{ items: productItems }} trigger={['click']}>
              <Button type="text" style={{ color: textSecondary, height: 36, padding: '0 12px', borderRadius: 8, display: 'flex', alignItems: 'center', gap: 6 }}>
                <AppstoreOutlined />
                设计工单
                <MoreOutlined style={{ fontSize: 10 }} />
              </Button>
            </Dropdown>

            <Dropdown menu={{ items: themeItems, onClick: onThemeClick }} trigger={['click']}>
              <Button type="text" style={{ color: textColor, height: 36, padding: '0 12px', borderRadius: 8, display: 'flex', alignItems: 'center', gap: 6 }}>
                {themeIcon}
              </Button>
            </Dropdown>
          </Space>

          {/* Mobile: all permission-aware actions in one compact menu */}
          <div className="mobile-header-actions">
            <Dropdown
              menu={{ items: mobileMoreItems, onClick: onMobileMoreClick }}
              trigger={['click']}
              placement="bottomRight"
              overlayClassName="mobile-more-dropdown"
            >
              <Badge count={notificationUnread} size="small" offset={[-4, 5]}>
                <Button
                  type="text"
                  icon={<MoreOutlined style={{ fontSize: 22 }} />}
                  className="mobile-more-btn"
                  aria-label="更多功能"
                  style={{
                    color: textColor,
                    width: 44,
                    minWidth: 44,
                    height: 44,
                    padding: 0,
                  }}
                />
              </Badge>
            </Dropdown>
          </div>
        </Header>

        {/* Main Layout */}
        <div className="app-main-layout" style={{ display: 'flex', marginTop: 66 }}>
          {/* Left Sidebar */}
          <Sider
            width={220}
            style={{
              background: siderBg,
              borderRight: `1px solid ${borderColor}`,
              position: 'fixed',
              left: 0,
              top: 66,
              bottom: 0,
              overflow: 'auto',
              display: 'flex',
              flexDirection: 'column',
            }}
            className="desktop-sider"
          >
            <div style={{ flex: 1, overflow: 'auto' }}>
              <SidebarContent />
            </div>
          </Sider>

          {/* Mobile Filter Drawer */}
          <ResponsiveDrawer
            title="筛选上传者"
            placement="left"
            onClose={() => setDrawerVisible(false)}
            open={drawerVisible}
            styles={{ body: { padding: 0, background: siderBg } }}
            width={280}
          >
            <SidebarContent />
          </ResponsiveDrawer>

          {/* Right Content */}
          <Content style={{ marginLeft: 220, flex: 1, minHeight: 'calc(100vh - 66px)' }} className="main-content">
            {/* Mobile Search */}
            <div className="mobile-search" style={{ padding: '16px', background: headerBg, borderBottom: `1px solid ${borderColor}` }}>
              <div className="mobile-search-control">
                <Input
                  prefix={<SearchOutlined style={{ color: textSecondary }} />}
                  placeholder="搜索文件名..."
                  value={searchText}
                  onChange={(e) => setSearchText(e.target.value)}
                  onFocus={() => setIsSearchFocused(true)}
                  onBlur={() => setIsSearchFocused(false)}
                  style={{ background: fillBg, border: 'none', borderRadius: 20 }}
                  allowClear
                />
              </div>
            </div>

            {/* Content Area */}
            <div className="app-content-inner" style={{ padding: '24px 28px' }}>
              {/* Intro Card */}
              <div className="intro-card-shell">
                <Card
                  className="intro-card wl-card"
                  style={{
                    background: introGradient(palette, currentTheme === 'dark'),
                    borderRadius: palette.cardRadius,
                    color: introTextColor,
                  }}
                  bodyStyle={{ padding: '20px 24px', display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}
                >
                  <div>
                    <div style={{ fontSize: 18, fontWeight: 600, marginBottom: 8, color: introTextColor }}>欢迎使用天九共享·原型极速分享平台</div>
                    <div style={{ fontSize: 14, color: introTextColor, opacity: 0.5 }}>
                      上传AI生成的HTML原型文件，一键生成内网可访问链接，让团队成员即时预览、高效反馈，告别文件反复传输。
                    </div>
                  </div>
                  {/* Sort Options */}
                  <div className="intro-sort" style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0, marginLeft: 24 }}>
                    {([
                      { key: 'default', label: '默认排序' },
                      { key: 'init_desc', label: '创建时间' },
                      { key: 'update_desc', label: '更新时间' },
                    ] as { key: SortMode; label: string }[]).map(opt => {
                      const isActive = opt.key === 'default'
                        ? sortMode === 'default'
                        : sortMode !== 'default' && getSortBase(sortMode) === getSortBase(opt.key);
                      // 「默认排序」没有方向可言，不显示箭头
                      const arrow = (!isActive || opt.key === 'default')
                        ? ''
                        : (isSortDesc(sortMode) ? ' ↓' : ' ↑');
                      return (
                        <Button
                          key={opt.key}
                          size="small"
                          type={isActive ? 'primary' : 'text'}
                          className={`intro-sort-button ${isActive ? 'is-active' : 'is-idle'}`}
                          onClick={() => onSortChange(opt.key)}
                          style={{
                            borderRadius: 16,
                            padding: '2px 12px',
                            height: 28,
                            fontSize: 12,
                            // 未选中项的文字色跟随卡片文字：浅色底图上用深色，
                            // 深色底图上用浅色；背景和悬停反馈统一交给主题 CSS。
                            ...(isActive ? {} : { color: introSortTextColor }),
                          }}
                        >
                          {opt.label}{arrow}
                        </Button>
                      );
                    })}
                  </div>
                </Card>
              </div>

              {/* File Grid */}
              {loading ? (
                <div className="file-grid file-grid-skeleton" aria-label="项目列表加载中">
                  {[0, 1, 2].map(index => (
                    <Card
                      key={index}
                      className="file-card project-skeleton-card"
                      style={{ background: cardBg, borderRadius: palette.cardRadius }}
                      bodyStyle={{ padding: 16 }}
                    >
                      <Skeleton active title={{ width: '55%' }} paragraph={{ rows: 3 }} />
                    </Card>
                  ))}
                </div>
              ) : (
                /* 不设 overflow: hidden —— 它会把最外圈卡片的悬停阴影裁掉。
                   横向溢出的防护改在 CSS 里用 overflow-x: clip（只裁一个轴）。
                   padding 是给阴影留的呼吸位，否则贴着内容区边缘的那一圈
                   仍然会被视觉截断。 */
                <div style={{
                  display: 'grid',
                  gap: 16,
                  padding: 4,
                  width: '100%',
                  maxWidth: '100%',
                }} className="file-grid">
                  {/* Upload Card (First) - Direct drag & click upload */}
                  <div
                    onDragOver={handleDragOver}
                    onDragLeave={handleDragLeave}
                    onDrop={handleDrop}
                    onClick={() => {
                      if (isGuest) { redirectToLogin(); return; }
                      if (!newUpload) fileInputRef.current?.click();
                    }}
                    // 上传卡与项目卡共用静态阴影和悬停流光；拖拽或上传中
                    // 由状态类关闭装饰动画，让业务反馈保持最高优先级。
                    className={`file-card upload-card streamer-card${newUpload ? ' is-busy' : ''}${isDragging && !newUpload ? ' is-drop-target' : ''}`}
                    style={{
                      background: isDragging && !newUpload
                        ? accentStrong
                        : cardBg,
                      borderRadius: palette.cardRadius,
                      minHeight: 120,
                      cursor: newUpload ? 'progress' : 'pointer',
                      display: 'flex',
                      flexDirection: 'column',
                      alignItems: 'center',
                      justifyContent: 'center',
                      transition: 'all 0.2s ease',
                      // 流光层需要定位上下文
                      position: 'relative',
                    }}
                  >
                    {!isMobile && uploadCardAtmosphere && (
                      <div
                        className="theme-upload-card-atmosphere-box"
                        aria-hidden="true"
                        style={{
                          justifyContent: themeAssetJustifyContent(uploadCardAtmosphere.positionX),
                          alignItems: themeAssetAlignItems(uploadCardAtmosphere.positionY),
                        }}
                      >
                        <img
                          className="theme-atmosphere theme-upload-card-atmosphere"
                          src={uploadCardAtmosphere.url}
                          alt=""
                          draggable={false}
                          style={themeAssetImageStyle(uploadCardAtmosphere)}
                        />
                      </div>
                    )}
                    <input
                      ref={fileInputRef}
                      type="file"
                      accept=".html,.zip,.HTML,.ZIP"
                      onChange={handleFileInputChange}
                      style={{ display: 'none' }}
                    />
                    {newUpload ? (
                      <div style={{ width: '80%', textAlign: 'center' }}>
                        <div style={{
                          color: textColor,
                          fontSize: 12,
                          marginBottom: 6,
                          overflow: 'hidden',
                          textOverflow: 'ellipsis',
                          whiteSpace: 'nowrap',
                        }}>
                          {newUpload.name}
                        </div>
                        <Progress
                          percent={newUpload.percent}
                          status="active"
                          size="small"
                          showInfo={!newUpload.processing}
                        />
                        <div style={{ color: textSecondary, fontSize: 11, marginTop: 2 }}>
                          {newUpload.processing ? '上传完成，正在处理…' : `上传中 ${newUpload.percent}%`}
                        </div>
                      </div>
                    ) : isDragging ? (
                      <>
                        <InboxOutlined style={{ fontSize: 28, color: '#ffffff', marginBottom: 8 }} />
                        <div style={{ color: '#ffffff', fontSize: 13 }}>释放以上传</div>
                      </>
                    ) : (
                      <>
                        <PlusOutlined style={{ fontSize: 28, color: textSecondary, marginBottom: 8 }} />
                        <div style={{ color: cardTitleColor, fontSize: 13 }}>上传新项目</div>
                        <div style={{ color: urlColor, fontSize: 11, marginTop: 2 }}>
                          {isGuest
                            ? '登录后即可上传 HTML 或 ZIP 文件，点击前往登录'
                            : '点击或拖拽 HTML 或 ZIP 文件到此区域即可创建新项目'}
                        </div>
                      </>
                    )}
                  </div>

                  {filteredFiles.map(file => {
                    // 相对项目路径必须由当前浏览器入口解析；内部虚拟网络地址
                    // 不能作为可复制的局域网地址。
                    const fullUrl = new URL(file.url, window.location.origin || baseUrl).toString();
                    const isDragOver = draggingOverKey === file.key;
                    return (
                      <Card
                        key={file.key}
                        hoverable
                        onClick={() => handleCardClick(file)}
                        onDragOver={(e) => {
                          e.preventDefault();
                          e.stopPropagation();
                          setDraggingOverKey(file.key);
                        }}
                        onDragLeave={(e) => {
                          e.stopPropagation();
                          if (draggingOverKey === file.key) setDraggingOverKey(null);
                        }}
                        onDrop={(e) => {
                          e.preventDefault();
                          e.stopPropagation();
                          setDraggingOverKey(null);
                          const files = e.dataTransfer.files;
                          if (files && files.length > 0) {
                            const f = files[0];
                            if (isGuest) {
                              redirectToLogin();
                            } else if (!file.canManage) {
                              message.error(`${file.title}：暂无编辑权限`);
                            } else {
                              handleUploadNewVersion(file, f);
                            }
                          }
                        }}
                        className={`file-card project-card streamer-card${isDragOver ? ' is-drop-target' : ''}`}
                        style={{
                          background: cardBg,
                          borderRadius: palette.cardRadius,
                          cursor: 'pointer',
                          position: 'relative',
                        }}
                        bodyStyle={{ padding: 0, display: 'flex', flexDirection: 'column', height: '100%' }}
                      >
                        {/* Version upload progress banner */}
                        {versionUploads[file.key] && (
                          <div
                            onClick={(e) => e.stopPropagation()}
                            style={{
                              background: accentSoft,
                              padding: '5px 12px 2px',
                              borderRadius: '12px 12px 0 0',
                              flexShrink: 0,
                            }}
                          >
                            <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8, fontSize: 11, color: textSecondary }}>
                              <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                {versionUploads[file.key].name}
                              </span>
                              <span style={{ flexShrink: 0 }}>
                                {versionUploads[file.key].processing ? '处理中…' : `上传中 ${versionUploads[file.key].percent}%`}
                              </span>
                            </div>
                            <Progress
                              percent={versionUploads[file.key].percent}
                              status="active"
                              size="small"
                              showInfo={false}
                            />
                          </div>
                        )}

                        {/* Success tip banner */}
                        {successTip?.key === file.key && (
                          <div style={{
                            background: '#52c41a',
                            color: '#fff',
                            fontSize: 12,
                            padding: '4px 12px',
                            textAlign: 'center',
                            borderRadius: '12px 12px 0 0',
                            flexShrink: 0,
                          }}>
                            {successTip.message}
                          </div>
                        )}

                        {/* Card Header */}
                        <div
                          className="file-card-header"
                          // 标题与内容之间不再画分割线：卡片本身已经靠阴影
                          // 独立成块，内部再切一刀会把一张卡读成两张
                          style={{
                            padding: '14px 16px',
                            display: 'flex',
                            alignItems: 'center',
                            gap: 10,
                          }}
                        >
                          {/* 标题信息与管理操作分组，窄屏时操作区可独立换行。 */}
                          <div className="file-card-title-info" style={{ flex: 1, minWidth: 0, display: 'flex', alignItems: 'center', gap: 8 }}>
                            {/* 无访问授权的标记。放在标题前面而不是角落：用户需要
                                在点击之前就知道这个卡片点开会弹提示，而不是点了
                                才发现 */}
                            {/* 访客的 hasAccess 恒为 false，那是「未登录」而不是
                                「没授权」，不显示这个标记，免得每张卡都挂一个 */}
                            {!file.hasAccess && !isGuest && (
                              <Tooltip title="暂无访问权限，点击可申请授权">
                                <EyeInvisibleOutlined style={{
                                  color: '#fa8c16',
                                  fontSize: 13,
                                  flexShrink: 0,
                                }} />
                              </Tooltip>
                            )}
                            {file.productLine && (() => {
                              const pl = (file.productLine as keyof typeof PRODUCT_LINES);
                              const colors = PRODUCT_LINES[pl];
                              if (!colors) return null;
                              return (
                                <span style={{
                                  fontSize: 11,
                                  ...productTagStyle(colors),
                                  padding: '2px 8px',
                                  borderRadius: 4,
                                  flexShrink: 0,
                                }}>
                                  {file.productLine}
                                </span>
                              );
                            })()}
                            {/* 标题气泡同时承载描述：描述不再占卡片的一行，
                                但仍然要能看到，鼠标停在标题上即展开。 */}
                            <Tooltip
                              title={file.description ? (
                                <div>
                                  <div style={{ fontWeight: 500 }}>{file.title}</div>
                                  <div style={{ marginTop: 4, opacity: 0.85 }}>
                                    {file.description}
                                  </div>
                                </div>
                              ) : file.title}
                            >
                              <span style={{
                                fontWeight: 500,
                                fontSize: 14,
                                color: cardTitleColor,
                                overflow: 'hidden',
                                textOverflow: 'ellipsis',
                                whiteSpace: 'nowrap',
                                flex: 1,
                              }}>
                                {file.title}
                              </span>
                            </Tooltip>
                            {file.currentVersion && (
                              <Tooltip title="查看版本历史">
                                <span
                                  onClick={(e) => { e.stopPropagation(); handleShowVersions(file); }}
                                  style={{
                                    fontSize: 11,
                                    color: versionChipColor,
                                    background: versionChipBg,
                                    padding: '2px 6px',
                                    borderRadius: 4,
                                    flexShrink: 0,
                                    cursor: 'pointer',
                                  }}>
                                  {file.currentVersion}
                                </span>
                              </Tooltip>
                            )}
                          </div>
                          <div className="file-card-actions" style={{ display: 'flex', alignItems: 'center', flexShrink: 0 }}>
                            {/* Hidden per-card input for uploading a new version.
                                onClick stopPropagation prevents the programmatic
                                input.click() event from bubbling to the Card and
                                triggering handleCardClick (opening project detail). */}
                            <input
                              ref={(el) => { versionInputRefs.current[file.key] = el; }}
                              type="file"
                              accept=".html,.HTML,.zip,.ZIP"
                              style={{ display: 'none' }}
                              onClick={(e) => e.stopPropagation()}
                              onChange={(e) => {
                                const f = e.target.files?.[0];
                                if (f) {
                                  if (!file.canManage) {
                                    message.error(`${file.title}：暂无编辑权限`);
                                  } else {
                                    handleUploadNewVersion(file, f);
                                  }
                                }
                                e.target.value = '';
                              }}
                            />
                            {file.canManage && (
                              <Tooltip title="上传新版本">
                                <Button
                                  size="small"
                                  type="text"
                                  icon={<PlusOutlined />}
                                  onClick={(e) => { e.stopPropagation(); versionInputRefs.current[file.key]?.click(); }}
                                  style={{ color: cardMetaColor, flexShrink: 0 }}
                                />
                              </Tooltip>
                            )}
                            {file.canManage && (
                              <Tooltip title="编辑信息">
                                <Button
                                  size="small"
                                  type="text"
                                  icon={<EditOutlined />}
                                  onClick={(e) => { e.stopPropagation(); handleEdit(file); }}
                                  style={{ color: cardMetaColor, flexShrink: 0 }}
                                />
                              </Tooltip>
                            )}
                            {file.hasPassword && (
                              <Tooltip title={file.canManage ? '已加密，点击修改' : '已加密'}>
                                <Button
                                  size="small"
                                  type="text"
                                  icon={<LockOutlined />}
                                  onClick={(e) => { e.stopPropagation(); file.canManage && handleSetPassword(file); }}
                                  style={{ color: '#f5a623', flexShrink: 0, cursor: file.canManage ? 'pointer' : 'default' }}
                                />
                              </Tooltip>
                            )}
                            {file.canManage && !file.hasPassword && (
                              <Tooltip title="设置密码">
                                <Button
                                  size="small"
                                  type="text"
                                  icon={<UnlockOutlined />}
                                  onClick={(e) => { e.stopPropagation(); handleSetPassword(file); }}
                                  style={{ color: cardMetaColor, flexShrink: 0 }}
                                />
                              </Tooltip>
                            )}
                          </div>
                        </div>

                        {/* Drag overlay for version update */}
                        {isDragOver && (
                          <div
                            style={{
                              position: 'absolute',
                              inset: 0,
                              background: accentStrong,
                              borderRadius: palette.cardRadius,
                              display: 'flex',
                              flexDirection: 'column',
                              alignItems: 'center',
                              justifyContent: 'center',
                              zIndex: 10,
                              pointerEvents: 'none',
                            }}
                          >
                            <InboxOutlined style={{ fontSize: 28, color: '#ffffff' }} />
                            <div style={{ color: '#ffffff', fontSize: 13, marginTop: 8 }}>
                              释放以更新版本
                            </div>
                          </div>
                        )}

                        {/* Card Body */}
                        {/* 描述已移到标题气泡里，这里不再占一行 —— 描述长短
                            不一会让同一行网格里的卡片高度参差不齐。 */}
                        <div style={{ padding: '12px 16px' }}>
                          <div className="file-card-link-row" style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
                            {/* 网址不再挂气泡：它已经完整显示在卡片上（超长才
                                省略），再弹一个内容几乎相同的浮层只是干扰，
                                而且鼠标扫过卡片时会频繁触发。 */}
                            <div
                              className="file-card-link"
                              style={{
                                flex: 1,
                                minWidth: 0,
                                fontFamily: 'monospace',
                                fontSize: 11,
                                color: urlColor,
                                background: urlBg,
                                padding: '6px 10px',
                                borderRadius: 6,
                                overflow: 'hidden',
                                textOverflow: 'ellipsis',
                                whiteSpace: 'nowrap',
                              }}
                            >
                              {fullUrl}
                            </div>
                            <Tooltip title="复制链接">
                              <Button
                                className="file-card-link-action"
                                size="small"
                                icon={<CopyOutlined />}
                                onClick={(e) => { e.stopPropagation(); copyToClipboard(fullUrl); }}
                                style={{ color: copyIconColor, flexShrink: 0 }}
                              />
                            </Tooltip>
                            {file.canManage && (
                              <ResponsivePopconfirm
                                title="确认删除"
                                description={`删除「${file.title}」？`}
                                onConfirm={(e) => { e?.stopPropagation(); handleDelete(file); }}
                                onCancel={(e) => { e?.stopPropagation(); }}
                                okText="删除"
                                cancelText="取消"
                                okButtonProps={{ danger: true }}
                              >
                                <Button
                                  className="file-card-link-action"
                                  size="small"
                                  icon={<DeleteOutlined style={{ color: 'rgba(255, 77, 79, 0.7)' }} />}
                                  onClick={(e) => e.stopPropagation()}
                                  style={{ flexShrink: 0 }}
                                />
                              </ResponsivePopconfirm>
                            )}
                          </div>
                          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginTop: 8 }}>
                            <div style={{
                              fontSize: 11,
                              color: file.ownerId ? cardMetaColor : '#f5a623',
                              display: 'flex', alignItems: 'center', gap: 4,
                              minWidth: 0,
                            }}>
                              <UserOutlined style={{ fontSize: 10 }} />
                              <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                {file.ownerId ? (file.ownerName || file.ownerId) : '未指定负责人'}
                              </span>
                            </div>
                            {file.upload_time && (
                              <div style={{ fontSize: 11, color: cardMetaColor, opacity: 0.5 }}>
                                {formatUploadTime(file.upload_time)}
                              </div>
                            )}
                          </div>
                        </div>
                      </Card>
                    );
                  })}

                  {!loading && filteredFiles.length === 0 && !searchText && (
                    <Card
                      className="wl-card"
                      style={{
                        background: cardBg,
                        borderRadius: palette.cardRadius,
                        gridColumn: '1 / -1',
                      }}
                      bodyStyle={{ padding: '60px 20px', textAlign: 'center' }}
                    >
                      <Empty description="还没有上传任何文件，点击上方卡片开始上传" style={{ color: textSecondary }} />
                    </Card>
                  )}
                </div>
              )}
            </div>
          </Content>
        </div>
      </Layout>

      {/* Responsive Styles */}
      <style>{`
        html, body, #root {
          height: 100%;
          min-height: 100vh;
          min-height: 100dvh;
          margin: 0;
          padding: 0;
          background: ${bgColor} !important;
        }
        .ant-layout {
          min-height: 100vh !important;
          min-height: 100dvh !important;
          background: ${bgColor} !important;
        }
        .ant-layout-content {
          background: ${bgColor} !important;
        }
        @media (max-width: 768px) {
          .desktop-sider { display: none !important; }
          .main-content { margin-left: 0 !important; }
          .header-search { display: none !important; }
          .mobile-search { display: block !important; }
          .mobile-menu-btn { display: flex !important; }
        }
        @media (min-width: 769px) {
          .mobile-search { display: none !important; }
        }
        .file-card { display: flex !important; flex-direction: column !important; }
      `}</style>

      <EditModal
        visible={editVisible}
        file={editingFile}
        onClose={() => setEditVisible(false)}
        onSubmit={handleEditSubmit}
        key={editingFile?.key}
      />

      <PasswordModal
        visible={passwordModalVisible}
        currentPassword={passwordFile?.hasPassword ? '******' : null}
        onClose={() => setPasswordModalVisible(false)}
        onSubmit={handlePasswordSubmit}
        onClearPassword={handleClearPassword}
      />

      {/* Changelog Modal */}
      <ChangelogModal
        visible={changelogVisible}
        entries={changelogEntries}
        currentVersion={version}
        onClose={() => setChangelogVisible(false)}
      />

      {/* 管理员名单（运维）—— 候选来自已登录过本系统的用户 */}
      <ResponsiveDrawer
        title="管理员管理"
        open={adminManageVisible}
        onClose={() => setAdminManageVisible(false)}
        width={480}
      >
        <div style={{ marginTop: 8 }}>
          <div style={{ marginBottom: 20 }}>
            <Text style={{ color: textSecondary, fontSize: 12, display: 'block', marginBottom: 8 }}>
              添加普通管理员
            </Text>
            <Select
              showSearch
              placeholder="搜索并选择同事"
              style={{ width: '100%' }}
              optionFilterProp="label"
              value={null}
              onChange={(value: string) => handleAddAdmin(value)}
              options={directoryUsers
                .filter(u => !adminUsers.some(a => a.userId === u.userId))
                .map(u => ({ label: u.name, value: u.userId }))}
              notFoundContent="没有可添加的用户"
            />
            <Text style={{ color: textSecondary, fontSize: 11, display: 'block', marginTop: 6 }}>
              只能从登录过本系统的同事里选择。本系统未申请飞书通讯录权限，
              所以对方需要先用飞书登录一次才会出现在这里。
            </Text>
          </div>

          <div>
            <Text style={{ color: textSecondary, fontSize: 12, display: 'block', marginBottom: 8 }}>
              管理员列表
            </Text>
            {adminUsers.map(user => {
              const isSelf = user.userId === me?.userId;
              const isSuper = user.level === 'super';
              return (
                <div key={user.userId} style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '10px 0', borderBottom: `1px solid ${borderColor}` }}>
                  <div style={{ minWidth: 0 }}>
                    <UserOutlined style={{ marginRight: 8 }} />
                    <span style={{ color: textColor }}>{user.name}</span>
                    {isSuper && <Badge count="运维" style={{ backgroundColor: '#52c41a', fontSize: 10, marginLeft: 8 }} />}
                    {isSelf && <Badge status="success" text="当前" style={{ marginLeft: 8 }} />}
                    <div style={{ fontSize: 11, color: textSecondary, fontFamily: 'monospace', marginTop: 2 }}>
                      {user.userId}
                    </div>
                  </div>
                  {!isSelf && (
                    <ResponsivePopconfirm
                      title="移除管理员"
                      description={`将 ${user.name} 从管理员名单中移除？`}
                      okText="移除"
                      cancelText="取消"
                      okButtonProps={{ danger: true }}
                      onConfirm={() => handleDeleteAdmin(user.userId)}
                    >
                      <Button size="small" danger>移除</Button>
                    </ResponsivePopconfirm>
                  )}
                </div>
              );
            })}
            {adminUsers.length === 0 && <Text style={{ color: textSecondary }}>暂无管理员</Text>}
          </div>
        </div>
      </ResponsiveDrawer>

      {/* 无访问授权提示（点击 hasAccess 为 false 的卡片时弹出）*/}
      <AccessRequestModal
        open={accessModalOpen}
        denial={accessDenial}
        onClose={() => setAccessModalOpen(false)}
        onRequested={loadFiles}
      />

      <NotificationCenterDrawer
        open={notificationDrawerOpen}
        items={notificationItems}
        unreadCount={notificationUnread}
        loading={notificationLoading}
        selectedId={selectedNotificationId}
        page={notificationPage}
        pageSize={20}
        total={notificationTotal}
        onClose={() => setNotificationDrawerOpen(false)}
        onRefresh={() => { void loadNotifications(false, notificationPage); }}
        onSelect={(item) => openNotificationDetail(item)}
        onReadAll={() => { void markAllNotificationsRead(); }}
        onAction={handleNotificationAction}
        onPageChange={(page) => {
          setSelectedNotificationId(null);
          void loadNotifications(false, page);
        }}
      />

      {/* 管理员设置中心：只管理非敏感、可运行时调整的业务策略。 */}
      <SettingsCenterDrawer
        open={settingsCenterVisible}
        onClose={() => setSettingsCenterVisible(false)}
        onAccountsChanged={() => setAccountsRefreshKey(value => value + 1)}
      />

      {/* 账号管理：列表、资料与停用/启用处置。 */}
      <AccountsDrawer
        open={accountsVisible}
        onClose={() => setAccountsVisible(false)}
        currentUserId={me?.userId || ''}
        refreshKey={accountsRefreshKey}
      />

      {/* 外观配置：仅配色，实时预览（管理员）。 */}
      {themeWorkspaceKind === 'appearance' && themeSchemeCatalog && (
        <AppearanceSettingsWorkspace
          catalog={themeSchemeCatalog}
          initialMode={themePreviewMode || preferredTheme}
          collapsed={themeWorkspaceCollapsed}
          onCollapsedChange={setThemeWorkspaceCollapsed}
          onModeChange={setThemePreviewMode}
          onClose={closeThemeWorkspace}
          onPreview={setPreviewTheme}
          onCatalogChanged={applyThemeSchemeCatalog}
        />
      )}

      {/* 氛围图配置：仅 Logo/导航栏氛围图/上传新项目卡片背景，实时预览（管理员）。 */}
      {themeWorkspaceKind === 'atmosphere' && themeSchemeCatalog && (
        <AtmosphereSettingsWorkspace
          catalog={themeSchemeCatalog}
          collapsed={themeWorkspaceCollapsed}
          onCollapsedChange={setThemeWorkspaceCollapsed}
          onClose={closeThemeWorkspace}
          onPreview={setPreviewTheme}
          onCatalogChanged={applyThemeSchemeCatalog}
        />
      )}

      {/* 访问授权：管理员看全部；其他审批人只看与自己有关的项目。
          运维可处理全部待审批申请，其余人只能处理自己收到的 */}
      <GrantsDrawer
        open={grantsVisible}
        onClose={() => { setGrantsVisible(false); setGrantsFocusProject(null); }}
        files={files}
        canViewAll={isAdmin}
        focusProjectKey={grantsFocusProject}
        onChanged={() => { loadFiles(); loadMe(); }}
      />

      {/* 新项目上传审核：运维 / 管理员看全部并处理，外部账号看自己的进度 */}
      <PendingUploadsDrawer
        open={pendingUploadsVisible}
        onClose={() => setPendingUploadsVisible(false)}
        onChanged={() => { loadFiles(); loadMe(); }}
      />

      {/* 批量指定项目负责人（运维 / 管理员）*/}
      <OwnerAssignDrawer
        visible={ownerAssignVisible}
        files={files}
        users={directoryUsers}
        onClose={() => setOwnerAssignVisible(false)}
        onSubmit={handleAssignOwner}
      />

      {/* System Logs Drawer — any logged-in admin (super or regular) has equal access */}
      <LogsDrawer visible={logsVisible} onClose={() => setLogsVisible(false)} />

      {/* Version History Drawer */}
      <ResponsiveDrawer
        title={`版本历史 — ${versionFile?.title || ''}`}
        open={versionModalVisible}
        onClose={() => setVersionModalVisible(false)}
        width={520}
      >
        <div style={{ marginTop: 16 }}>
          {/* Version list - exclude current version */}
          <div>
            {Object.entries(versionList)
              .filter(([version]) => version !== currentVersion)
              .sort(([a], [b]) => {
                const numA = parseInt(a.replace('V', '')) || 0;
                const numB = parseInt(b.replace('V', '')) || 0;
                return numB - numA;
              })
              .map(([version, info]) => {
                const uploadDate = new Date(info.upload_time);
                const dateStr = `${uploadDate.getMonth() + 1}月${uploadDate.getDate()}日 ${String(uploadDate.getHours()).padStart(2, '0')}:${String(uploadDate.getMinutes()).padStart(2, '0')}`;
                return (
                  <div
                    key={version}
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      padding: '12px 0',
                      borderBottom: `1px solid ${borderColor}`,
                      gap: 8,
                    }}
                  >
                    <span style={{
                      width: 8,
                      height: 8,
                      borderRadius: '50%',
                      border: `2px solid #d9d9d9`,
                      flexShrink: 0,
                    }} />
                    <span style={{
                      fontWeight: 400,
                      color: textColor,
                      minWidth: 40,
                    }}>
                      {version}
                    </span>
                    <span style={{ flex: 1, fontSize: 12, color: textSecondary }}>
                      {dateStr} {info.owner_name ? `· ${info.owner_name}` : (info.uploader_ip ? `· ${info.uploader_ip}` : '')}
                    </span>
                    <Button size="small" onClick={() => window.open(`/versions/${versionFile?.path}/${version}`, '_blank')}>
                      预览
                    </Button>
                    {/* 恢复入口仅对有编辑权限的用户显示（上传者本人或已登录管理员）；
                        版本列表与预览本身无需权限，任何人可见 */}
                    {versionFile?.canManage && (
                      <Button size="small" onClick={() => handleRestoreVersion(version)}>
                        恢复此版本
                      </Button>
                    )}
                    {versionFile?.canManage && (
                      <ResponsivePopconfirm
                        title="确认删除"
                        description={`删除 ${version} 版本？`}
                        onConfirm={() => handleDeleteVersion(version)}
                        okText="删除"
                        cancelText="取消"
                        okButtonProps={{ danger: true }}
                      >
                        <Button size="small" danger>删除</Button>
                      </ResponsivePopconfirm>
                    )}
                  </div>
                );
              })}
            {Object.keys(versionList).filter(v => v !== currentVersion).length === 0 && (
              <div style={{ textAlign: 'center', padding: '40px 0', color: textSecondary }}>
                暂无历史版本
              </div>
            )}
          </div>
        </div>
      </ResponsiveDrawer>

    </ConfigProvider>
  );
}

export default App;
