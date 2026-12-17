/**
 * API 封装模块
 *
 * 认证方式（邮箱验证码登录）：
 * - 身份凭据只走浏览器 Cookie（HttpOnly），前端拿不到也不保存任何 token
 * - 所有请求带 credentials: 'same-origin'
 * - 不发送任何自定义身份头 —— 把凭据放在 localStorage 意味着任何上传到本平台
 *   的 HTML 原型都能用 JS 读走它并冒充管理员操作
 * - 收到 401 时统一跳转登录入口，同一页面生命周期内只跳一次
 *   例外是 getMe：后登录模式下未登录访客也能浏览项目列表，/api/me 的 401
 *   表示「当前是访客」，交给页面切换到访客视图，不跳转
 * - 收到 403 + needProfile 时跳资料完善页（半登录态）
 *
 * 登录页与资料完善页是服务端渲染的独立页面（server/templates/login.html），
 * 不在本 SPA 内：未登录的人不该为了看一个两步表单先下载整个管理端 bundle。
 *
 * API 分类：
 * - 身份：getMe, logout, getDirectoryUsers
 * - 项目：getFiles, uploadFile, updateFile, deleteFile, assignOwner
 * - 版本：getVersions, uploadNewVersion, restoreVersion, deleteVersion
 * - 密码：checkFileSession, checkPassword
 * - 授权：getProjectAccess, requestProjectAccess, getGrants, addGrants, revokeGrant
 * - 账号：getAccounts, disableAccount, enableAccount, updateAccount,
 *         getAccountTtl, setAccountTtl
 * - 上传审核：getPendingUploads, approvePendingUpload, rejectPendingUpload
 * - 管理员：getAdmins, addAdmin, removeAdmin
 * - 系统：getStatus, getChangelog, getLogs
 */

import type {
  FileInfo, ApiResponse, VersionsResponse, ChangelogEntry, LogEntry,
  CurrentUser, DirectoryUser, AdminEntry, AccountEntry, AccountTtlSettings,
  RuntimePolicyInput, RuntimePolicySettings, SmtpRecheckResult,
  GrantEntry, GrantSummary, AccessDenial, PendingUpload, ThemeSettings,
  UserProfileDetail, NotificationListResult,
} from './types';

const API_BASE = '/api';
const LOGIN_PATH = '/auth/login';
const PROFILE_PATH = '/auth/profile';

/** 遗留的管理员 Token 键 —— 应用加载时清理掉，避免旧凭据残留在浏览器里 */
const LEGACY_TOKEN_KEYS = ['adminToken'];

export function clearLegacyCredentials(): void {
  try {
    LEGACY_TOKEN_KEYS.forEach(k => localStorage.removeItem(k));
  } catch {
    // localStorage 不可用（隐私模式等）时忽略即可
  }
}

/**
 * 401 只跳转一次。
 * 首屏往往并发发出多个请求，若每个 401 都触发跳转，会连续 replace 多次，
 * 把浏览器历史搞乱，也可能打断正在进行的跳转。
 */
let redirecting = false;

/** 登录入口地址。returnTo 缺省为当前页面，登录完成后回到这里 */
export function loginUrl(returnTo?: string): string {
  const target = returnTo ?? (window.location.pathname + window.location.search);
  return `${LOGIN_PATH}?return_to=${encodeURIComponent(target)}`;
}

export function redirectToLogin(returnTo?: string): void {
  if (redirecting) return;
  redirecting = true;
  clearLegacyCredentials();
  window.location.href = loginUrl(returnTo);
}

/** 半登录态：邮箱已验证但还没填姓名部门，除资料完善外一律 403 */
export function redirectToProfile(): void {
  if (redirecting) return;
  redirecting = true;
  const returnTo = encodeURIComponent(window.location.pathname + window.location.search);
  window.location.href = `${PROFILE_PATH}?return_to=${returnTo}`;
}

/**
 * 统一请求入口：带 Cookie、401 跳登录、403+needProfile 跳资料完善。
 *
 * 403 只在带 needProfile 标记时跳转 —— 普通的权限不足（无授权、非运维）也是
 * 403，那些要交给调用方按业务处理，不能一律跳走。
 */
async function request<T>(
  path: string,
  init: RequestInit = {},
  options: { allowAnonymous?: boolean } = {},
): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, { credentials: 'same-origin', ...init });
  } catch {
    return { success: false, message: '网络请求失败' } as unknown as T;
  }
  if (res.status === 401) {
    if (!options.allowAnonymous) redirectToLogin();
    return { success: false, message: '未登录', needLogin: true } as unknown as T;
  }
  let parsed: T;
  try {
    parsed = await res.json() as T;
  } catch {
    return { success: false, message: `请求失败（HTTP ${res.status}）` } as unknown as T;
  }
  if (res.status === 403 && (parsed as { needProfile?: boolean })?.needProfile) {
    redirectToProfile();
  }
  return parsed;
}

const jsonInit = (method: string, body?: unknown): RequestInit => ({
  method,
  headers: { 'Content-Type': 'application/json' },
  ...(body === undefined ? {} : { body: JSON.stringify(body) }),
});

/** 上传进度回调：percent 为已发送字节的百分比 */
export type UploadProgressHandler = (percent: number) => void;

/**
 * 用 XMLHttpRequest 上传以便上报进度（fetch 没有上传进度事件）。
 * withCredentials 让 Cookie 随之发送，与 fetch 的 same-origin 行为一致。
 */
function postFileWithProgress<T>(
  url: string,
  file: File,
  onProgress?: UploadProgressHandler,
): Promise<T> {
  return new Promise((resolve) => {
    const formData = new FormData();
    formData.append('file', file);

    const xhr = new XMLHttpRequest();
    xhr.open('POST', url);
    xhr.withCredentials = true;

    if (onProgress) {
      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable && e.total > 0) {
          onProgress(Math.round((e.loaded / e.total) * 100));
        }
      };
      // 字节已全部发出，服务端开始解压/写盘
      xhr.upload.onload = () => onProgress(100);
    }

    xhr.onload = () => {
      if (xhr.status === 401) {
        redirectToLogin();
        resolve({ success: false, message: '未登录' } as unknown as T);
        return;
      }
      try {
        resolve(JSON.parse(xhr.responseText) as T);
      } catch {
        const message = xhr.status === 413
          ? '文件过大，超出上传上限'
          : `上传失败（HTTP ${xhr.status}）`;
        resolve({ success: false, message } as unknown as T);
      }
    };
    xhr.onerror = () => resolve({ success: false, message: '网络错误，上传失败' } as unknown as T);
    xhr.onabort = () => resolve({ success: false, message: '上传已取消' } as unknown as T);

    xhr.send(formData);
  });
}

export const api = {
  // ── 身份 ──────────────────────────────────────────────────────────────────
  /**
   * 当前登录者。未登录时返回 `needLogin: true` 而**不跳转** —— 后登录模式下
   * 访客可以先浏览项目列表，由页面决定显示「登录」入口。
   */
  getMe(): Promise<ApiResponse<CurrentUser> & { needLogin?: boolean }> {
    return request(`${API_BASE}/me`, {}, { allowAnonymous: true });
  },

  // ── 站内消息 ──────────────────────────────────────────────────────────────
  getNotifications(status: 'all' | 'unread' = 'all', page = 1, pageSize = 20):
    Promise<ApiResponse<NotificationListResult>> {
    const qs = new URLSearchParams({
      status, page: String(page), pageSize: String(pageSize),
    });
    return request(`${API_BASE}/notifications?${qs.toString()}`);
  },

  getNotificationUnreadCount(): Promise<ApiResponse<{ count: number }>> {
    return request(`${API_BASE}/notifications/unread-count`);
  },

  markNotificationRead(messageId: string): Promise<ApiResponse> {
    return request(
      `${API_BASE}/notifications/${encodeURIComponent(messageId)}/read`,
      jsonInit('PUT'));
  },

  markAllNotificationsRead(): Promise<ApiResponse<{ changed: number }>> {
    return request(`${API_BASE}/notifications/read-all`, jsonInit('PUT'));
  },

  logout(): Promise<ApiResponse> {
    return request('/auth/logout', jsonInit('POST'));
  },

  getDirectoryUsers(): Promise<ApiResponse<DirectoryUser[]>> {
    return request(`${API_BASE}/users`);
  },

  // ── 项目 ──────────────────────────────────────────────────────────────────
  getFiles(): Promise<ApiResponse<FileInfo[]>> {
    return request(`${API_BASE}/files`);
  },

  /**
   * 上传新项目。
   *
   * `pending` 为真表示文件进了待审隔离区而不是已发布 —— 外部邮箱账号的新项目
   * 走这条路。调用方必须区分对待，否则用户会以为项目已经上线。
   */
  uploadFile(file: File, onProgress?: UploadProgressHandler): Promise<
    ApiResponse<{ key?: string; keys?: string[] }> & { pending?: boolean; pendingId?: string }
  > {
    return postFileWithProgress(`${API_BASE}/files/upload`, file, onProgress);
  },

  updateFile(key: string, data: { title?: string; description?: string; productLine?: string; password?: string }): Promise<ApiResponse> {
    return request(`${API_BASE}/files/${encodeURIComponent(key)}`, jsonInit('PUT', data));
  },

  deleteFile(key: string): Promise<ApiResponse> {
    return request(`${API_BASE}/files/${encodeURIComponent(key)}`, { method: 'DELETE' });
  },

  /** 批量指定负责人（运维）。全有或全无：任一项目不存在则整批不改动 */
  assignOwner(keys: string[], ownerId: string): Promise<ApiResponse & { ownerName?: string }> {
    return request(`${API_BASE}/projects/owner`, jsonInit('POST', { keys, ownerId }));
  },

  // ── 密码 ──────────────────────────────────────────────────────────────────
  checkFileSession(key: string): Promise<ApiResponse & { hasAccess?: boolean; hasPassword?: boolean }> {
    return request(`${API_BASE}/files/${encodeURIComponent(key)}/session`);
  },

  checkPassword(key: string, password: string): Promise<ApiResponse> {
    return request(`${API_BASE}/files/${encodeURIComponent(key)}/password`,
      jsonInit('POST', { password }));
  },

  // ── 版本 ──────────────────────────────────────────────────────────────────
  getVersions(key: string): Promise<ApiResponse & { data?: VersionsResponse }> {
    return request(`${API_BASE}/files/${encodeURIComponent(key)}/versions`);
  },

  uploadNewVersion(key: string, file: File, onProgress?: UploadProgressHandler): Promise<ApiResponse & { version?: string }> {
    return postFileWithProgress(`${API_BASE}/files/${encodeURIComponent(key)}/versions`, file, onProgress);
  },

  restoreVersion(key: string, version: string): Promise<ApiResponse> {
    return request(`${API_BASE}/files/${encodeURIComponent(key)}/versions/${version}/restore`,
      { method: 'PUT' });
  },

  deleteVersion(key: string, version: string): Promise<ApiResponse> {
    return request(`${API_BASE}/files/${encodeURIComponent(key)}/versions/${version}`,
      { method: 'DELETE' });
  },

  // ── 项目访问授权 ──────────────────────────────────────────────────────────
  /** 查询当前用户对某项目的授权状态（卡片点击前的判定） */
  getProjectAccess(key: string): Promise<ApiResponse & { hasAccess?: boolean; denial?: AccessDenial }> {
    return request(`${API_BASE}/projects/${encodeURIComponent(key)}/access`);
  },

  /** 发起授权申请，服务端会给审批人发邮件 */
  requestProjectAccess(key: string): Promise<ApiResponse & { requestStatus?: string; hasAccess?: boolean }> {
    return request(`${API_BASE}/projects/${encodeURIComponent(key)}/access-request`,
      jsonInit('POST'));
  },

  /** 授权总览（按项目聚合）。管理员看全部，其他审批人只看与自己有关的项目 */
  getGrantSummary(): Promise<ApiResponse<GrantSummary[]>> {
    return request(`${API_BASE}/grants`);
  },

  /** 某项目的授权明细（管理员、该项目负责人或被列为审批人的账号） */
  getGrantsByProject(key: string): Promise<ApiResponse<GrantEntry[]>> {
    return request(`${API_BASE}/grants?project=${encodeURIComponent(key)}`);
  },

  /** 某用户被授权的项目（仅管理员） */
  getGrantsByUser(userId: string): Promise<ApiResponse<GrantEntry[]>> {
    return request(`${API_BASE}/grants?user=${encodeURIComponent(userId)}`);
  },

  /**
   * 为一条自己能处理的待审批申请换取处理链接（与审批邮件里的「前往处理」同一个
   * 确认页）。返回的是站内相对路径，用当前域名打开即可，不依赖邮件里的域名配置。
   * 失败时 message 为具体原因（已被处理 / 无权处理等）。
   */
  getGrantApprovalLink(projectKey: string, userId: string):
    Promise<ApiResponse & { path?: string }> {
    return request(`${API_BASE}/grants/approval-link`,
      jsonInit('POST', { projectKey, userId }));
  },

  /** 直接授权（仅管理员）。全有或全无：任一项目不存在则整批不生效 */
  addGrants(userId: string, projectKeys: string[]): Promise<ApiResponse & { granted?: number }> {
    return request(`${API_BASE}/grants`, jsonInit('POST', { userId, projectKeys }));
  },

  revokeGrant(key: string, userId: string): Promise<ApiResponse> {
    return request(
      `${API_BASE}/grants/${encodeURIComponent(key)}/${encodeURIComponent(userId)}`,
      { method: 'DELETE' });
  },

  // ── 账号管理（仅运维）────────────────────────────────────────────────────
  getAccounts(): Promise<ApiResponse<AccountEntry[]>> {
    return request(`${API_BASE}/accounts`);
  },

  getAccountDetail(userId: string): Promise<ApiResponse<UserProfileDetail>> {
    return request(`${API_BASE}/accounts/${encodeURIComponent(userId)}`);
  },

  // 这里没有「延长有效期」：账号到期后本人重新用邮箱验证码登录即可恢复，
  // 管理员代做没有意义。要拦人用 disableAccount，那一档不可自助绕过。

  disableAccount(userId: string): Promise<ApiResponse> {
    return request(`${API_BASE}/accounts/${encodeURIComponent(userId)}/disable`,
      jsonInit('POST'));
  },

  enableAccount(userId: string): Promise<ApiResponse> {
    return request(`${API_BASE}/accounts/${encodeURIComponent(userId)}/enable`,
      jsonInit('POST'));
  },

  updateAccount(userId: string, data: { name: string; department: string }): Promise<ApiResponse> {
    return request(`${API_BASE}/accounts/${encodeURIComponent(userId)}`,
      jsonInit('PUT', data));
  },

  /**
   * 账号有效期设置。
   *
   * 传入 probe 时服务端额外返回影响试算（按这个天数会有多少人立刻失效），
   * 但**不改动**任何配置 —— 这是个纯读接口，用于保存前的二次确认。
   */
  getAccountTtl(probe?: { internalDays: number; externalDays: number }):
    Promise<ApiResponse<AccountTtlSettings>> {
    if (!probe) return request(`${API_BASE}/settings/account-ttl`);
    const qs = new URLSearchParams({
      internalDays: String(probe.internalDays),
      externalDays: String(probe.externalDays),
    });
    return request(`${API_BASE}/settings/account-ttl?${qs.toString()}`);
  },

  setAccountTtl(data: { internalDays: number; externalDays: number }):
    Promise<ApiResponse<AccountTtlSettings & { recalculated: number }>> {
    return request(`${API_BASE}/settings/account-ttl`, jsonInit('PUT', data));
  },

  /** 非敏感业务策略。服务端只向已登录管理员返回，不包含 SMTP 与签名密钥。 */
  getRuntimePolicy(): Promise<ApiResponse<RuntimePolicySettings>> {
    return request(`${API_BASE}/settings/runtime-policy`);
  },

  setRuntimePolicy(data: RuntimePolicyInput & { expectedRevision: number }):
    Promise<ApiResponse<RuntimePolicySettings>> {
    return request(`${API_BASE}/settings/runtime-policy`, jsonInit('PUT', data));
  },

  recheckSmtpAccounts(): Promise<ApiResponse<SmtpRecheckResult>> {
    return request(`${API_BASE}/settings/smtp/recheck`, jsonInit('POST'));
  },

  getThemeSettings(): Promise<ApiResponse<import('./types').ActiveThemeSettings>> {
    return request(`${API_BASE}/settings/theme`);
  },

  setThemeSettings(settings: ThemeSettings): Promise<ApiResponse<import('./types').ActiveThemeSettings>> {
    return request(`${API_BASE}/settings/theme`, jsonInit('PUT', {
      schemaVersion: settings.schemaVersion,
      expectedRevision: settings.revision,
      light: settings.light,
      dark: settings.dark,
    }));
  },

  resetThemeSettings(expectedRevision: number): Promise<ApiResponse<import('./types').ActiveThemeSettings>> {
    return request(`${API_BASE}/settings/theme/reset`,
      jsonInit('POST', { expectedRevision }));
  },

  /** 仅管理员可管理；首次读取会把现有主题迁移为“默认外观方案”。 */
  getThemeSchemeCatalog(): Promise<ApiResponse<import('./types').ThemeSchemeCatalog>> {
    return request(`${API_BASE}/settings/theme-schemes`);
  },

  createThemeScheme(data: { name: string; copyFromId: string; expectedRevision: number }):
    Promise<ApiResponse<import('./types').ThemeSchemeCatalog>> {
    return request(`${API_BASE}/settings/theme-schemes`, jsonInit('POST', data));
  },

  renameThemeScheme(schemeId: string, name: string, expectedRevision: number):
    Promise<ApiResponse<import('./types').ThemeSchemeCatalog>> {
    return request(`${API_BASE}/settings/theme-schemes/${encodeURIComponent(schemeId)}`,
      jsonInit('PATCH', { name, expectedRevision }));
  },

  updateThemeSchemeSettings(schemeId: string, settings: ThemeSettings, expectedRevision: number):
    Promise<ApiResponse<import('./types').ThemeSchemeCatalog>> {
    return request(`${API_BASE}/settings/theme-schemes/${encodeURIComponent(schemeId)}/settings`,
      jsonInit('PUT', {
        schemaVersion: settings.schemaVersion,
        expectedRevision,
        light: settings.light,
        dark: settings.dark,
      }));
  },

  uploadThemeSchemeAsset(
    schemeId: string,
    slot: import('./types').ThemeAssetSlot,
    file: File,
    expectedRevision: number,
    // positionY 仅支持纵向定位的槛位需要；scale 缺省时后端按 100%（原始尺寸）
    // 处理，调用方不传即可，后端也不会因缺失这些字段而报错。
    position?: {
      positionX: import('./types').ThemeAssetPositionX;
      positionY?: import('./types').ThemeAssetPositionY;
      scale?: number;
    },
  ): Promise<ApiResponse<import('./types').ThemeSchemeCatalog>> {
    const formData = new FormData();
    formData.append('file', file);
    formData.append('expectedRevision', String(expectedRevision));
    if (position) {
      formData.append('positionX', position.positionX);
      if (position.positionY) formData.append('positionY', position.positionY);
      if (position.scale !== undefined) formData.append('scale', String(position.scale));
    }
    // 不手工写 Content-Type，浏览器会补上带 boundary 的 multipart 值。
    return request(`${API_BASE}/settings/theme-schemes/${encodeURIComponent(schemeId)}/assets/${slot}`,
      { method: 'POST', body: formData });
  },

  /**
   * scale 缺省（undefined）时后端保留该槛位当前已保存的比例值不变；调整九宫格
   * 定位与拖动缩放滑块是两个独立操作，各自只提交自己改动的维度。
   */
  updateThemeSchemeAssetPosition(
    schemeId: string,
    slot: Exclude<import('./types').ThemeAssetSlot, 'logo'>,
    positionX: import('./types').ThemeAssetPositionX,
    positionY: import('./types').ThemeAssetPositionY | undefined,
    expectedRevision: number,
    scale?: number,
  ): Promise<ApiResponse<import('./types').ThemeSchemeCatalog>> {
    return request(`${API_BASE}/settings/theme-schemes/${encodeURIComponent(schemeId)}/assets/${slot}`,
      jsonInit('PATCH', { positionX, positionY, expectedRevision, scale }));
  },

  deleteThemeSchemeAsset(
    schemeId: string,
    slot: import('./types').ThemeAssetSlot,
    expectedRevision: number,
  ): Promise<ApiResponse<import('./types').ThemeSchemeCatalog>> {
    return request(`${API_BASE}/settings/theme-schemes/${encodeURIComponent(schemeId)}/assets/${slot}`,
      jsonInit('DELETE', { expectedRevision }));
  },

  activateThemeScheme(schemeId: string, expectedRevision: number):
    Promise<ApiResponse<import('./types').ThemeSchemeCatalog>> {
    return request(`${API_BASE}/settings/theme-schemes/${encodeURIComponent(schemeId)}/activate`,
      jsonInit('POST', { expectedRevision }));
  },

  deleteThemeScheme(schemeId: string, expectedRevision: number):
    Promise<ApiResponse<import('./types').ThemeSchemeCatalog>> {
    return request(`${API_BASE}/settings/theme-schemes/${encodeURIComponent(schemeId)}`,
      jsonInit('DELETE', { expectedRevision }));
  },

  recordThemePreference(mode: 'light' | 'dark' | 'auto'): Promise<ApiResponse> {
    return request(`${API_BASE}/me/theme`, jsonInit('POST', { mode }));
  },

  // ── 新项目上传审核 ────────────────────────────────────────────────────────
  /** 待审列表。服务端按角色裁剪：运维看全部，上传者只看自己的 */
  getPendingUploads(): Promise<ApiResponse<PendingUpload[]> & { isReviewer?: boolean }> {
    return request(`${API_BASE}/pending-uploads`);
  },

  approvePendingUpload(pendingId: string): Promise<ApiResponse & { keys?: string[] }> {
    return request(`${API_BASE}/pending-uploads/${encodeURIComponent(pendingId)}/approve`,
      jsonInit('POST'));
  },

  rejectPendingUpload(pendingId: string, reason: string): Promise<ApiResponse> {
    return request(`${API_BASE}/pending-uploads/${encodeURIComponent(pendingId)}/reject`,
      jsonInit('POST', { reason }));
  },

  /**
   * 待审文件的下载地址。返回 URL 而不是发请求 —— 让浏览器自己走下载流程，
   * 前端不碰这些字节（它们是未经审核的任意内容）。
   */
  pendingUploadDownloadUrl(pendingId: string): string {
    return `${API_BASE}/pending-uploads/${encodeURIComponent(pendingId)}/download`;
  },

  // ── 管理员名单 ────────────────────────────────────────────────────────────
  getAdmins(): Promise<ApiResponse<AdminEntry[]>> {
    return request(`${API_BASE}/admins`);
  },

  addAdmin(userId: string): Promise<ApiResponse> {
    return request(`${API_BASE}/admins`, jsonInit('POST', { userId }));
  },

  removeAdmin(userId: string): Promise<ApiResponse> {
    return request(`${API_BASE}/admins/${encodeURIComponent(userId)}`,
      { method: 'DELETE' });
  },

  // ── 系统 ──────────────────────────────────────────────────────────────────
  getStatus(): Promise<ApiResponse & { version?: string; authMode?: string }> {
    return request(`${API_BASE}/status`);
  },

  getChangelog(): Promise<ApiResponse & { data?: ChangelogEntry[]; current_version?: string }> {
    return request(`${API_BASE}/changelog`);
  },

  getLogs(params: {
    q?: string; actor?: string; actorId?: string; ip?: string;
    category?: string; actionType?: string; page?: number; pageSize?: number;
  }): Promise<ApiResponse & { logs?: LogEntry[]; total?: number; page?: number; pageSize?: number }> {
    const qs = new URLSearchParams();
    if (params.q) qs.set('q', params.q);
    if (params.actor) qs.set('actor', params.actor);
    if (params.actorId) qs.set('actor_id', params.actorId);
    if (params.ip) qs.set('ip', params.ip);
    if (params.category) qs.set('category', params.category);
    if (params.actionType) qs.set('action_type', params.actionType);
    qs.set('page', String(params.page || 1));
    qs.set('pageSize', String(params.pageSize || 100));
    return request(`${API_BASE}/logs?${qs.toString()}`);
  },
};
