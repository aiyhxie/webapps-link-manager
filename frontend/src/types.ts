/**
 * 类型定义模块
 *
 * 主要类型：
 * - FileInfo: 文件信息结构
 * - ApiResponse: API 统一响应格式
 * - StatusResponse: 服务器状态响应格式
 *
 * 产品线配置：
 * - PRODUCT_LINES: 产品线颜色映射（用于 UI 显示）
 * - PRODUCT_LINE_OPTIONS: 产品线选项列表
 */

// 文件信息结构
export interface FileInfo {
  key: string;           // 文件唯一标识，格式为 "file:路径" 或 "manual:URL"
  path: string;          // 文件相对路径
  title: string;         // 显示标题
  description: string;   // 文件描述
  ownerId: string;       // 负责人标识（邮箱派生），空字符串表示未指定负责人
  ownerName: string;     // 负责人姓名（优先取用户档案最新值，否则用快照）
  uploader_ip?: string | null;  // 上传来源 IP —— 仅供审计展示，不参与权限判定；访客不下发
  upload_time: string | null;  // 上传时间（ISO 格式，当前版本的上传时间）
  init_upload_time: string | null;  // 初始上传时间（首次创建的时间）
  isDir: boolean;        // 是否为目录（预留）
  url: string;           // 访问 URL（gateway 形态下为预览域绝对地址）
  canManage: boolean;    // 当前用户是否可管理此项目（负责人本人或管理员）
  hasAccess: boolean;    // 是否可访问项目内容。为 false 时卡片可见但打不开，
                         // 需要经项目负责人或运维授权（GRANT_SCOPE 决定适用范围）
  productLine?: string;  // 产品线分类
  hasPassword?: boolean; // 是否有密码保护
  currentVersion?: string; // 当前版本号，如 "V3"
  // 当前登录用户近 3 天打开该项目的次数（每个人都不一样），默认排序的第一权重。
  // 后端按项目键聚合，见 server/access_stats.py。
  recentViews?: number;
}

// 版本信息
export interface VersionInfo {
  upload_time: string;
  uploader_ip: string;
  owner_id?: string;    // 该版本的上传者飞书 UserID
  owner_name?: string;  // 该版本上传者姓名快照
}

// 版本列表响应
export interface VersionsResponse {
  current_version: string;
  versions: Record<string, VersionInfo>;
}

// 系统版本更新记录
export interface ChangelogEntry {
  version: string;
  date: string;
  changelog: string;
  type: string;  // "feature" | "security" | "fix" | "other"
}

// 审计日志类别。admin 仅用于已验证运维对管理员名单的增删改。
export type AuditCategory =
  | 'project'
  | 'login'
  | 'register'
  | 'admin'
  | 'management'
  | 'access';

// 审计日志条目
export interface LogEntry {
  time: string;
  category: AuditCategory;
  action: string;
  actor_id: string;     // 稳定身份主键：邮箱派生标识 / emergency:账号 / anonymous
  actor_name: string;   // 展示名
  actor_email: string;  // 操作者邮箱（actor_id 是摘要，看不出是谁）
  actor: string;        // 兼容字段，取 actor_name，为空时取 IP
  ip: string;
  target: string;
  detail: string;
}

// 当前登录者
export interface CurrentUser {
  userId: string;
  name: string;
  email: string;
  department: string;
  accountKind: string;      // "internal" | "external"
  stage: string;            // "active" | "profile_pending"
  isAdmin: boolean;
  isSuperAdmin: boolean;
  source: string;           // "email" | "emergency"
  accountExpiresAt: number; // UTC 秒级时间戳，0 表示不限
  // 是否显示「访问授权」入口：管理员，或收到过访问申请的审批人（如项目负责人）
  canViewGrants?: boolean;
  // 当前账号「自己能处理」的待审批授权数：运维为全部待审批，其他人只是自己收到的
  pendingGrants?: number;
  pendingUploads?: number;  // 待审核上传数（仅运维 / 管理员）
  needsUploadReview?: boolean;  // 本账号上传新项目是否要走审核（外部账号为真）
}

// 用户档案条目（「指定负责人」「添加管理员」的候选来源）
export interface DirectoryUser {
  userId: string;
  name: string;
  email: string;
  department: string;
  accountKind: string;
  disabled: boolean;
  firstLoginAt: string;
  lastLoginAt: string;
}

// 管理员名单条目
export interface AdminEntry {
  userId: string;
  name: string;
  email: string;
  level: string;        // "super" | "normal"
  createdAt: string;
}

// 账号列表条目（运维的「账号管理」界面）
export interface AccountEntry {
  userId: string;
  email: string;
  name: string;
  department: string;
  accountKind: string;      // "internal" | "external"
  accountExpiresAt: number;
  daysRemaining: number;
  disabled: boolean;
  usable: boolean;
  // "ok" | "expired" | "disabled"。expired 可由本人重新登录自助恢复，
  // disabled 只能由管理员解除；普通管理员仍不能处理管理员账号，别混用 usable 判断。
  status: string;
  profileComplete: boolean;
  // 管理员角色仅向运维下发；普通管理员管理账号时不会收到这两个字段。
  isAdmin?: boolean;
  adminLevel?: string;
  firstLoginAt: string;
  lastLoginAt: string;
  lastActiveAt: string;     // 最后一次成功访问系统的时间（访问即视为登录）
  lastActiveDay: string;    // 最后活跃日 "YYYY-MM-DD"，续期节流用的就是它
}

export type ThemeMode = 'light' | 'dark' | 'auto';

export type ThemeAssetSlot =
  | 'logo'
  | 'navAtmosphere'
  | 'uploadCardAtmosphere';

export type ThemeAssetPositionX = 'left' | 'center' | 'right';
export type ThemeAssetPositionY = 'top' | 'center' | 'bottom';

/**
 * 后端只下发已绑定在方案上的受控 WebP 引用；不保存原文件名、磁盘路径或 URL 输入。
 * positionX/positionY/scale 只在支持定位的槛位（navAtmosphere、
 * uploadCardAtmosphere）上出现；logo 不支持定位/缩放，后端不会下发这些字段。
 * scale 为 0~200 的整数百分比，直接相对图片原始像素尺寸缩放（100 = 原始
 * 尺寸，50 = 缩小一半，200 = 放大一倍）；超出展示区域的部分由容器裁切。
 */
export interface ThemeAsset {
  id: string;
  url: string;
  width: number;
  height: number;
  positionX?: ThemeAssetPositionX;
  positionY?: ThemeAssetPositionY;
  scale?: number;
}

export interface ThemeAssets {
  logo: ThemeAsset | null;
  navAtmosphere: ThemeAsset | null;
  uploadCardAtmosphere: ThemeAsset | null;
}

export interface ThemePalette {
  primary: string;
  pageBg: string;
  headerBg: string;
  siderBg: string;
  cardBg: string;
  elevatedBg: string;
  inputBg: string;
  textPrimary: string;
  textSecondary: string;
  textTertiary: string;
  border: string;
  split: string;
  accentSoft: string;
  accentStrong: string;
  urlText: string;
  urlBg: string;
  cardTitle: string;
  cardMeta: string;
  versionChipBg: string;
  versionChipText: string;
  textOnBrand: string;
  headerTitleColor: string;
  introGradientColors: string[];
  streamerColors: string[];
  headerGlowColors: string[];
  cardRadius: number;
  controlRadius: number;
  shadowStrength: number;
  streamerSpeed: number;
}

export interface ThemeSettings {
  schemaVersion: number;
  revision: number;
  light: ThemePalette;
  dark: ThemePalette;
  updatedAt?: string;
  updatedBy?: string;
}

/** 当前活跃主题接口的附加资源；管理员 catalog 则将资源放在 ThemeScheme 层。 */
export interface ActiveThemeSettings extends ThemeSettings {
  schemeId: string;
  assets: ThemeAssets;
}

export interface ThemePreview {
  settings: ThemeSettings;
  assets: ThemeAssets;
}

// 一个外观方案始终同时包含浅色与深色两套 palette；用户的 light/dark/auto
// 选择仍是个人显示偏好，不会切换全站方案。
export interface ThemeScheme {
  id: string;
  name: string;
  settings: ThemeSettings;
  assets: ThemeAssets;
  createdAt?: string;
  updatedAt?: string;
}

export interface ThemeSchemeCatalog {
  schemaVersion: number;
  revision: number;
  activeSchemeId: string;
  schemes: ThemeScheme[];
  updatedAt?: string;
}

export interface ProfileProject {
  key: string;
  title: string;
  productLine: string;
  ownerId: string;
  ownerName: string;
  currentVersion: string;
  createdAt: string;
  updatedAt: string;
  versionsUploaded: number;
  lastViewedAt?: string;
  views?: number;
  recentViews?: number;
}

export interface UserProfileDetail {
  account: AccountEntry;
  summary: {
    ownedProjects: number;
    createdProjects: number;
    maintainedProjects: number;
    grants: number;
    pendingUploads: number;
  };
  ownedProjects: ProfileProject[];
  createdProjects: ProfileProject[];
  maintainedProjects: ProfileProject[];
  recentViews: ProfileProject[];
  persona: {
    totals: Record<string, number>;
    windows: Record<string, { activeDays: number; events: number; views: number; uploads: number }>;
    trend: { date: string; events: number; views: number; uploads: number }[];
    recentEvents: { time: string; type: string; projectKey?: string; context?: string }[];
    themePreference: { mode: string; counts: Record<string, number> };
    retention: { rawDays: number; aggregateDays: number };
    incomplete: boolean;
  };
  grants: GrantEntry[];
  uploadReviews: {
    title: string; originalName: string; kind: string; status: string;
    createdAt: string; decidedAt: string; decidedBy: string; publishedKeys: string[];
  }[];
  possibleRoles: { role: string; confidence: number; evidence: string[] }[];
  graph: {
    nodes: { id: string; type: string; label: string; projectKey?: string; primary?: boolean }[];
    edges: { source: string; target: string; relation: string; status?: string; projectKey?: string }[];
    label: string;
    incomplete: boolean;
  };
}

// 账号有效期设置（任一资料已完善的管理员可读写）
export interface AccountTtlSettings {
  internalDays: number;
  externalDays: number;
  minDays: number;
  maxDays: number;
  envDefaults: { internalDays: number; externalDays: number };
  // 仅在带试算参数查询时返回：按新天数会有多少个当前可用的账号立即失效
  impact?: {
    affected: number;
    samples: { userId: string; email: string; name: string; accountKind: string }[];
  };
}

export interface RuntimePolicyInput {
  internalEmailDomains: string[];
  grantScope: 'external' | 'all';
  externalUploadReview: boolean;
  pendingUploadTtlDays: number;
  pendingUploadMaxPerUser: number;
  previewSandbox: boolean;
  // 后登录模式：开启后未登录访客可浏览首页与项目列表，打开项目、上传等再登录
  guestBrowse: boolean;
}

export interface RuntimePolicySettings extends RuntimePolicyInput {
  schemaVersion: number;
  revision: number;
  updatedAt?: string;
  envDefaults: RuntimePolicyInput;
  limits: {
    maxInternalEmailDomains: number;
    pendingUploadTtlDays: { min: number; max: number };
    pendingUploadMaxPerUser: { min: number; max: number };
  };
  // gateway 双域名部署已有更强的隔离，服务端会忽略该开关。
  previewSandboxAvailable: boolean;
  previewSandboxEffective: boolean;
  // gateway 形态下 Nginx 先于应用要求登录，此开关不生效
  guestBrowseAvailable: boolean;
  accountSync?: { reclassified: number; recalculated: number };
  accountSyncWarning?: string;
}

export interface SmtpRecheckAccount {
  slot: number;
  role: string;
  authentication: 'passed' | 'failed';
  accountState: 'cleared' | 'unchanged';
}

export interface SmtpRecheckResult {
  checked: number;
  passed: number;
  failed: number;
  cleared: number;
  accounts?: SmtpRecheckAccount[];
}

// 授权记录（按项目视角 / 按用户视角共用）
export interface GrantEntry {
  projectKey: string;
  projectTitle?: string;    // 仅按用户视角时返回
  userId: string;
  email: string;
  name: string;
  department: string;
  accountKind: string;
  status: string;           // "pending" | "approved" | "rejected" | "revoked"
  effective: boolean;
  requestedAt: string;
  decidedAt: string;
  decidedBy: string;
  channel: string;          // "email" | "admin"
  expiresAt: number;
  // 当前操作者能否处理这条待审批申请（仅 ?project= 明细返回）。
  // 决定按钮是「前往处理」还是「查看」；真正的权限仍由服务端在签发处理链接时校验。
  canDecide?: boolean;
  // 当前操作者能否撤销这条授权（管理员或项目负责人）。
  canRevoke?: boolean;
}

// 授权总览（按项目聚合，`GET /api/grants` 不带参数时返回）
export interface GrantSummary {
  projectKey: string;
  projectTitle: string;
  ownerName: string;
  pending: number;          // 该项目全部待审批数
  myPending?: number;       // 其中当前操作者自己能处理的数量
  approved: number;
  total: number;
}

// 待审的新项目上传（外部账号上传会先进隔离区）
export interface PendingUpload {
  pendingId: string;
  uploaderId: string;
  uploaderName: string;
  uploaderEmail: string;
  uploaderDepartment: string;
  originalName: string;
  kind: string;             // "html" | "zip"
  size: number;
  sha256: string;
  title: string;
  description: string;
  entries: string[];        // ZIP 内文件清单（截断）
  entryCount: number;
  invalidZip: boolean;
  status: string;           // pending | processing | approved | rejected | expired
  createdAt: string;
  expiresAt: number;
  daysRemaining: number;
  decidedAt: string;
  decidedBy: string;
  decidedChannel: string;
  rejectReason: string;
  publishedKeys: string[];
}

// 无访问授权时服务端给出的结构化拒绝信息
export interface AccessDenial {
  projectKey: string;
  projectTitle: string;
  approverName: string;
  requestStatus: string;    // "" | "pending" | "rejected" | "revoked"
  canRequest: boolean;
}

// API 统一响应格式
export interface ApiResponse<T = unknown> {
  success: boolean;
  message?: string;
  data?: T;
  baseUrl?: string;
  token?: string;
}

// 服务器状态响应格式
export interface StatusResponse {
  success: boolean;
  status: string;
  ip: string;
  port: number;
  webappsDir: string;
  version: string;
}

// 产品线颜色配置
export const PRODUCT_LINES: Record<string, { color: string; bg: string }> = {
  // 康字头 → 健康浅绿
  '康老板AI医生': { color: '#27AE60', bg: '#E8F8EF' },
  '康老板健康': { color: '#27AE60', bg: '#E8F8EF' },
  '康老板商城': { color: '#27AE60', bg: '#E8F8EF' },
  '康店代理商': { color: '#27AE60', bg: '#E8F8EF' },
  '康管家': { color: '#27AE60', bg: '#E8F8EF' },
  // 老板云、老板帮 → 浅蓝
  '老板云': { color: '#5E8AE6', bg: '#EEF3FD' },
  '老板帮': { color: '#5E8AE6', bg: '#EEF3FD' },
  // 旅途管家 → 浅蓝
  '旅途管家': { color: '#5E8AE6', bg: '#EEF3FD' },
  // 幸福绩效 → 蓝色
  '幸福绩效': { color: '#2D5BDA', bg: '#EBF0FC' },
  // 数智化、企座、自搭云、创业天使 → 浅紫
  '数智化': { color: '#9575CD', bg: '#EDE7F6' },
  '企座': { color: '#9575CD', bg: '#EDE7F6' },
  '自搭云': { color: '#9575CD', bg: '#EDE7F6' },
  '创业天使': { color: '#9575CD', bg: '#EDE7F6' },
  // 飞联天下 → 浅红
  '飞联天下': { color: '#E96C78', bg: '#FEF1F2' },
  // 加速中心 → 浅红
  '加速中心': { color: '#E96C78', bg: '#FEF1F2' },
  // 会议系统 → 橙色
  '会议系统': { color: '#DAA557', bg: '#FDF6EC' },
};

export const PRODUCT_LINE_OPTIONS = Object.keys(PRODUCT_LINES);

// 持久化站内消息
export type NotificationActionType = 'none' | 'project' | 'changelog' | 'grants';

export interface NotificationEntry {
  id: string;
  type: 'system_release' | 'project_version' | 'related_project'
    | 'grant_request' | 'upload_success' | 'version_success';
  title: string;
  summary: string;
  detail: string;
  createdAt: string;
  readAt: string | null;
  action: {
    type: NotificationActionType;
    projectKey?: string;
    // 仅访问申请类消息携带：申请人标识。前端据此向服务端换取处理链接，
    // 消息本身不保存任何审批令牌。
    applicantId?: string;
  };
}

export interface NotificationListResult {
  items: NotificationEntry[];
  page: number;
  pageSize: number;
  total: number;
  unreadCount: number;
}
