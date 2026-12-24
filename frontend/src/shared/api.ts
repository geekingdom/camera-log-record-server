// 统一 API 边界：负责认证、幂等键、字段白名单和可关联服务端日志的错误信息。
import type {
  LogFile,
  CommandExecution,
  CoredumpExport,
  DownloadHistoryItem,
  SearchIndexStatus,
  CoredumpFile,
  CoredumpMonitorStatus,
  CommandExecutionPage,
  InitialCommand,
  LogHour,
  Node,
  NodeHistoryDates,
  NodeHistoryResponse,
  Page,
  Resource,
  ResourceAuthentication,
  AuthenticationRecord,
  AuthenticationRecordResult,
  DefaultTemplateSnapshot,
  DefaultTemplateUpdate,
  DashboardSnapshot,
  CursorPage,
  ResourceAuthType,
  ResourceKind,
  ResourceMetricsPage,
  Task,
  Template,
} from "./types";

const base = "/api/v1";
const tokenKey = "camera-log-record-token";
export const getToken = () => sessionStorage.getItem(tokenKey) ?? "";
export const setToken = (token: string) =>
  sessionStorage.setItem(tokenKey, token.trim());
export const clearToken = () => sessionStorage.removeItem(tokenKey);
export const idempotencyKey = (): string => {
  if (typeof globalThis.crypto.randomUUID === "function") return globalThis.crypto.randomUUID();
  // 内网HTTP不提供randomUUID，但getRandomValues可用；保留UUIDv4随机性及格式。
  const bytes = globalThis.crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6]! & 0x0f) | 0x40;
  bytes[8] = (bytes[8]! & 0x3f) | 0x80;
  const hex = Array.from(bytes, value => value.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
};
export type UserRole = "SUPER_ADMIN" | "ADMIN" | "USER";
/** 会话与用户目录共用的账号快照；role 为配置角色，effectiveRole 为截至当前上海自然日的生效角色。 */
export interface SessionUser { id: string; username: string; displayName: string; isAdmin: boolean; scopes: string[]; enabled: boolean; mustChangePassword: boolean; role?: UserRole; effectiveRole?: UserRole; permissionsExpiresOn?: string | null; permissionsExpired?: boolean; /** 仅登录、当前身份和改密响应提供；用户目录中的其它用户没有该请求专属状态。 */ hasActiveServiceToken?: boolean; version?: number; builtin?: boolean; createdAt?: string; deletedAt?: string | null; }
export interface UserPage { items: SessionUser[]; total: number; page: number; pageSize: number; }
export interface IpPolicy { version: number; enabled: boolean; clientIp: string; rules: { label: string; network: string; scopes: string[] }[]; }
export interface LogGapFragment { fileId: string; sessionId?: string; start: number; end: number; }
export interface LogGapCatalog { items: LogGapFragment[]; nextCursor: string | null; unrecoverable: { reason: string; message: string }[]; }
/** 当前登录用户可否将新资源或任务交给正常采集节点。reason 为服务端中文说明。 */
export interface AdmissionAvailability { available: boolean; reason: string; }
/** 编辑器补全只消费全局命令的公开文本与说明，不耦合管理员配置的版本字段。 */
export interface CommonCommandSuggestion { id: string; command: string; description: string; }

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public requestId?: string,
    public code?: string,
    /** 保留服务端逐项失败详情，批量操作可映射回原始行而非只显示全局错误。 */
    public details?: unknown,
  ) {
    super(requestId ? `${message}（请求 ID: ${requestId}）` : message);
  }
}
// 所有 REST 请求经过此处，避免各功能模块遗漏 Bearer Token 或请求 ID 错误提示。
export async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  headers.set("Accept", "application/json");
  if (init.body) headers.set("Content-Type", "application/json");
  if (init.method && init.method !== "GET" && init.method !== "HEAD") headers.set("X-Requested-With", "XMLHttpRequest");
  const token = getToken();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  const response = await fetch(`${base}${path}`, { ...init, headers, credentials: "same-origin" });
  if (!response.ok) {
    if (response.status === 401 && response.headers.get("x-auth-required") === "true") window.dispatchEvent(new Event("auth-required"));
    let message = response.statusText;
    let code: string | undefined;
    let details: unknown;
    try {
      const body = await response.json();
      message =
        body.message ??
        (typeof body.detail === "string" ? body.detail : undefined) ??
        body.detail?.message ??
        body.error?.message ??
        body.error ??
        JSON.stringify(body);
      code = typeof body.code === "string" ? body.code
        : typeof body.detail?.code === "string" ? body.detail.code
          : typeof body.error?.code === "string" ? body.error.code : undefined;
      details = body.details ?? body.detail?.details ?? body.error?.details;
    } catch {
      /* text response */
    }
    throw new ApiError(
      response.status,
      message || `请求失败 (${response.status})`,
      response.headers.get("x-request-id") ??
      response.headers.get("request-id") ??
        undefined,
      code,
      details,
    );
  }
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}
export const authApi = {
  login: async (username: string, password: string) => { clearToken(); return request<{ user: SessionUser }>("/auth/login", { method: "POST", body: JSON.stringify({ username, password }) }); },
  /** 仅恢复已有会话时设定边界，避免本机服务未就绪导致登录页永久停在恢复态。 */
  me: async () => {
    const controller = new AbortController();
    const timeout = globalThis.setTimeout(() => controller.abort(), 10_000);
    try {
      return await request<{ user: SessionUser }>("/auth/me", { signal: controller.signal });
    } catch (value) {
      if (controller.signal.aborted) throw new Error("恢复登录会话超时，请重试");
      throw value;
    } finally {
      globalThis.clearTimeout(timeout);
    }
  },
  logout: () => request<void>("/auth/logout", { method: "POST" }),
  password: (currentPassword: string, newPassword: string) => request<{ user: SessionUser }>("/auth/password", { method: "POST", body: JSON.stringify({ currentPassword, newPassword }) }),
};
export interface UserFilters { [key: string]: string | undefined; search?: string; role?: UserRole; enabled?: "true" | "false"; }
export interface BatchUserResult { id: string; status: "SUCCEEDED" | "FAILED"; code?: string; message?: string; user?: SessionUser; }
export const usersApi = {
  list: (page = 1, pageSize = 20, filters: UserFilters = {}) => request<UserPage>(`/users${query(page, pageSize, filters)}`),
  permissions: () => request<{ scopes: { value: string; label: string; fixed?: boolean }[] }>("/users/permissions"),
  shareTargets: (page = 1, pageSize = 100) => request<Page<Pick<SessionUser, "id" | "username" | "displayName">>>(`/users/share-targets${query(page, pageSize)}`),
  create: (body: Pick<SessionUser, "username" | "displayName" | "scopes" | "enabled" | "role" | "permissionsExpiresOn"> & { password: string }) => request<SessionUser>("/users", { method: "POST", body: JSON.stringify(body) }),
  update: (id: string, body: Partial<Pick<SessionUser, "displayName" | "scopes" | "enabled" | "role" | "permissionsExpiresOn">> & { version: number }) => request<SessionUser>(`/users/${encodeURIComponent(id)}`, { method: "PATCH", body: JSON.stringify(body) }),
  resetPassword: (id: string, password: string, version: number) => request<void>(`/users/${encodeURIComponent(id)}/reset-password`, { method: "POST", body: JSON.stringify({ password, version }) }),
  disable: (id: string, version: number, resourceAction?: "DELETE" | "TRANSFER", targetUserId?: string) => {
    const params = new URLSearchParams({ version: String(version) });
    if (resourceAction) params.set("resourceAction", resourceAction);
    if (targetUserId) params.set("targetUserId", targetUserId);
    return request<void>(`/users/${encodeURIComponent(id)}?${params}`, { method: "DELETE" });
  },
  batch: (body: { action: "RESET_PASSWORD"; items: { id: string; version: number }[]; password: string } | { action: "UPDATE_STATUS"; items: { id: string; version: number }[]; enabled: boolean } | { action: "UPDATE_PERMISSIONS"; items: { id: string; version: number }[]; scopes: string[]; permissionsExpiresOn: string | null }) => request<{ items: BatchUserResult[] }>("/users/batch", { method: "POST", body: JSON.stringify(body) }),
};
export const ipPolicyApi = { get: () => request<IpPolicy>("/admin/ip-policy"), update: (body: IpPolicy) => request<IpPolicy>("/admin/ip-policy", { method: "PATCH", body: JSON.stringify(body) }) };
const query = (
  page = 1,
  pageSize = 20,
  filters: Record<string, string | undefined> = {},
) => {
  const params = new URLSearchParams({
    page: String(page),
    pageSize: String(pageSize),
  });
  Object.entries(filters).forEach(([key, value]) => {
    if (value) params.set(key, value);
  });
  return `?${params}`;
};
// 写入任务时仅发送后端允许的配置字段，防止列表/详情中的运行时字段被回写。
const taskFields = [
  "name",
  "description",
  "protocol",
  "sshTarget",
  "ip",
  "port",
  "username",
  "password",
  "useResourceCredentials",
  "initialCommands",
  "scheduledCommands",
  "sourceTemplateId",
  "sourceTemplateVersion",
  "encoding",
  "loginPrompt",
  "passwordPrompt",
  "resourceId",
  "serialServerResourceId",
  "clearPassword",
];
const templateFields = [
  "name",
  "description",
  "initialCommands",
  "scheduledCommands",
  "sharedWith",
  "sharedWithAll",
];
function pick(source: object, fields: string[]) {
  return Object.fromEntries(
    Object.entries(source).filter(
      ([key, value]) => fields.includes(key) && value !== undefined,
    ),
  );
}
export const api = {
  admissionAvailability: () => request<AdmissionAvailability>("/admission/availability"),
  /** 任务与模板编辑器按当前输入查询启用的全局常用命令，供用户选择或继续自定义。 */
  commonCommands: (queryText: string, signal?: AbortSignal) => {
    const params = new URLSearchParams({ page: "1", pageSize: "20" });
    if (queryText.trim()) params.set("query", queryText.trim());
    return request<Page<CommonCommandSuggestion>>(`/common-commands?${params}`, { signal });
  },
  /** 资源看板只接受受限自然日与窗口长度，后端按当前用户读取权限过滤汇总。 */
  dashboard: (days: 7 | 14 | 30, date: string) => request<DashboardSnapshot>(
    `/dashboard?${new URLSearchParams({ days: String(days), date })}`,
  ),
  resources: (
    page?: number,
    pageSize?: number,
    filters?: { search?: string; model?: string; subSerialNumber?: string; kind?: ResourceKind; includeDeleted?: string; createdBy?: string; mine?: "true"; hasCoredumps?: "true" | "false"; sortBy?: string; sortOrder?: "asc" | "desc" },
    signal?: AbortSignal,
  ) => request<Page<Resource>>(`/resources${query(page, pageSize, filters)}`, { signal }),
  resource: (id: string) => request<Resource>(`/resources/${id}`),
  /** 按上海自然月查询有采样的日期，不读取整月指标明细。 */
  resourceMetricDates: (resourceId: string, month: string) => request<{ days: string[] }>(`/resources/${encodeURIComponent(resourceId)}/resource-metric-dates?month=${encodeURIComponent(month)}`),
  /** 监控历史按资源读取；仅拼接已定义参数，避免把 undefined 送入服务端。 */
  resourceMetrics: (resourceId: string, filters: {
    start?: string;
    end?: string;
    limit?: number;
    cursor?: string;
  } = {}) => {
    const params = new URLSearchParams();
    if (filters.start !== undefined) params.set("start", filters.start);
    if (filters.end !== undefined) params.set("end", filters.end);
    if (filters.limit !== undefined) params.set("limit", String(filters.limit));
    if (filters.cursor !== undefined) params.set("cursor", filters.cursor);
    return request<ResourceMetricsPage>(
      `/resources/${encodeURIComponent(resourceId)}/resource-metrics?${params}`,
    );
  },
  updateResource: (id: string, resource: object) => request<Resource>(`/resources/${id}`, {
    method: "PATCH", body: JSON.stringify(resource),
  }),
  deleteResource: (id: string, version: number) => request<Resource>(`/resources/${id}?version=${version}`, {
    method: "DELETE",
  }),
  authenticateResource: (input: {
    name: string;
    kind: ResourceKind;
    ip: string;
    username: string;
    password: string;
    authType: ResourceAuthType;
  }, resourceId?: string) =>
    request<ResourceAuthentication>(resourceId ? `/resources/${resourceId}/authenticate` : "/resources/authenticate", {
      method: "POST",
      headers: { "Idempotency-Key": idempotencyKey() },
      body: JSON.stringify(input),
    }),
  /** 资源列表只触发服务端使用已保存密文凭据的认证，绝不将密码读回浏览器。 */
  authenticateSavedResource: (resourceId: string) => request<ResourceAuthentication>(
    `/resources/${encodeURIComponent(resourceId)}/authenticate`, { method: "POST" },
  ),
  authenticationRecords: (resourceId: string, page = 1, filters?: {
    result?: AuthenticationRecordResult;
    start?: string;
    end?: string;
    identityChanged?: "true" | "false";
  }) => request<Page<AuthenticationRecord>>(
    `/resources/${encodeURIComponent(resourceId)}/authentication-records${query(page, 20, filters)}`,
  ),
  // 游标首屏必须保留 `cursor=`，不能复用会忽略空字符串的通用 query()。
  authenticationRecordsCursor: (resourceId: string, cursor: string, filters?: {
    result?: AuthenticationRecordResult;
    start?: string;
    end?: string;
    identityChanged?: "true" | "false";
  }) => {
    const params = new URLSearchParams({ pageSize: "20", cursor });
    Object.entries(filters ?? {}).forEach(([key, value]) => {
      if (value !== undefined) params.set(key, value);
    });
    return request<CursorPage<AuthenticationRecord>>(
      `/resources/${encodeURIComponent(resourceId)}/authentication-records?${params}`,
    );
  },
  coredumps: (resourceId: string, page = 1, pageSize = 50, filters?: {
    name?: string; receivedFrom?: string; receivedTo?: string;
  }) => request<Page<CoredumpFile>>(`/resources/${encodeURIComponent(resourceId)}/coredumps${query(page, pageSize, filters)}`),
  coredumpMonitor: (resourceId: string) => request<CoredumpMonitorStatus>(
    `/resources/${encodeURIComponent(resourceId)}/coredump-monitor`,
  ),
  createCoredumpExport: (fileIds: string[], allowPartial = false) => request<CoredumpExport>("/coredump-exports", {
    method: "POST", headers: { "Idempotency-Key": idempotencyKey() }, body: JSON.stringify({ fileIds, allowPartial }),
  }),
  coredumpExport: (id: string) => request<CoredumpExport>(`/coredump-exports/${encodeURIComponent(id)}`),
  cancelCoredumpExport: (id: string) => request<void>(`/coredump-exports/${encodeURIComponent(id)}`, { method: "DELETE" }),
  coredumpDownloadUrl: (id: string, exportFile = false) => {
    const prefix = exportFile ? "/coredump-exports" : "/coredumps";
    return `${base}${prefix}/${encodeURIComponent(id)}/content`;
  },
  createResource: (resource: {
    name: string;
    kind: ResourceKind;
    ip: string;
    description?: string | null;
    username?: string;
    password?: string;
    authType?: ResourceAuthType;
    enableCoredumpMonitor?: boolean;
    enableResourceMonitor?: boolean;
    sharedUserIds?: string[];
  }) =>
    request<Resource>("/resources", {
      method: "POST",
      headers: { "Idempotency-Key": idempotencyKey() },
      body: JSON.stringify(resource),
    }),
  createResourcesBatch: (items: {
    name: string;
    kind: "HIKVISION_NETWORK";
    ip: string;
    description?: string | null;
    username: string;
    password: string;
    authType: ResourceAuthType;
    enableCoredumpMonitor: boolean;
    enableResourceMonitor: boolean;
    sharedUserIds?: string[];
  }[], key: string) => request<{ items: Resource[] }>("/resources/batch", {
    method: "POST", headers: { "Idempotency-Key": key }, body: JSON.stringify({ items }),
  }),
  // 列表筛选通过后端分页完成，避免只搜索当前页造成“找不到”错觉。
  tasks: (
    page?: number,
    pageSize?: number,
    filters?: { search?: string; status?: string; resourceId?: string; createdBy?: string; mine?: "true"; includeDeleted?: string; sortBy?: string; sortOrder?: "asc" | "desc" },
  ) => request<Page<Task>>(`/tasks${query(page, pageSize, filters)}`),
  task: (id: string) => request<Task>(`/tasks/${id}`),
  createTask: (
    task: Omit<Task, "id" | "version" | "status" | "desiredState">,
    autoStart: boolean,
  ) =>
    request<Task>(`/tasks`, {
      method: "POST",
      headers: { "Idempotency-Key": idempotencyKey() },
      body: JSON.stringify({ ...pick(task, taskFields), autoStart }),
    }),
  updateTask: (id: string, task: Partial<Task> & { version: number }) =>
    request<Task>(`/tasks/${id}`, {
      method: "PATCH",
      headers: { "Idempotency-Key": idempotencyKey() },
      body: JSON.stringify(pick(task, [...taskFields, "version"])),
    }),
  deleteTask: (id: string, version: number) => request<unknown>(`/tasks/${encodeURIComponent(id)}?version=${version}`, { method: "DELETE" }),
  operation: (id: string, action: "start" | "stop" | "pause" | "resume") =>
    request<unknown>(`/tasks/${id}/${action}`, {
      method: "POST",
      headers: { "Idempotency-Key": idempotencyKey() },
    }),
  /** 等待调度的无归属运行任务复用启动接口重新提交调度，服务端保持原定时命令预算。 */
  reschedule: (id: string) => request<unknown>(`/tasks/${id}/start?reschedule=true`, {
    method: "POST",
    headers: { "Idempotency-Key": idempotencyKey() },
  }),
  restartBlocked: (id: string, body: { confirmIsolation?: boolean; evidence?: string } = {}) =>
    request<unknown>(`/tasks/${id}/restart`, {
      method: "POST",
      headers: { "Idempotency-Key": idempotencyKey() },
      body: JSON.stringify(body),
    }),
  operationStatus: (id: string) => request<{ status?: string; phase?: string }>(`/operations/${id}`),
  logHours: (id: string, date?: string, page = 1) => request<Page<LogHour>>(`/tasks/${id}/log-hours${query(page, 24, { date })}`),
  logDays: (id: string, month: string) => request<{ days: string[] }>(`/tasks/${id}/log-days?month=${encodeURIComponent(month)}`),
  // 缺口阅读器关闭或切换任务时取消读取，避免失效查询继续占用连接。
  fileContent: (id: string, offset = 0, limit = 65536, signal?: AbortSignal) => request<{ fileId: string; sessionId?: string; data: string; nextOffset: number }>(`/log-files/${id}/content?offset=${offset}&limit=${limit}`, { signal }),
  // 未知实时 gap 仅用前后可靠锚点查询已保存目录；正文仍按每个 fileId 的权限边界读取。
  taskGapCatalog: (taskId: string, anchors: { beforeFileId: string; beforeOffset: number; beforeSessionId: string; afterFileId: string; afterOffset: number; afterSessionId: string }, cursor?: string, signal?: AbortSignal) => {
    const params = new URLSearchParams({ ...Object.fromEntries(Object.entries(anchors).map(([key, value]) => [key, String(value)])), limit: "100" });
    if (cursor) params.set("cursor", cursor);
    return request<LogGapCatalog>(`/tasks/${encodeURIComponent(taskId)}/log-gap-catalog?${params}`, { signal });
  },
  logFile: (id: string) => request<LogFile>(`/log-files/${encodeURIComponent(id)}`),
  command: (id: string, command: InitialCommand) =>
    request<CommandExecution>(`/tasks/${id}/commands`, {
      method: "POST",
      headers: { "Idempotency-Key": idempotencyKey() },
      body: JSON.stringify(command),
    }),
  executions: (id: string, page = 1, filters?: { commandId?: string; kind?: "MANUAL" | "SCHEDULED" }) =>
    request<CommandExecutionPage>(`/tasks/${id}/command-executions${query(page, 50, filters)}`),
  templates: (page?: number, pageSize?: number, filters: Record<string, string | undefined> = {}) =>
    request<Page<Template>>(`/command-templates${query(page, pageSize, filters)}`),
  /** 默认模板不受当前分页影响，创建任务和模板管理均读取同一服务端快照。 */
  defaultTemplate: async () => {
    const controller = new AbortController();
    const timeout = globalThis.setTimeout(() => controller.abort(), 10_000);
    try {
      return await request<DefaultTemplateSnapshot>("/command-templates/default", { signal: controller.signal });
    } catch (error) {
      if (controller.signal.aborted) throw new Error("读取平台默认模板超时，请重试");
      throw error;
    } finally {
      globalThis.clearTimeout(timeout);
    }
  },
  updateDefaultTemplate: async (body: DefaultTemplateUpdate) => {
    const controller = new AbortController();
    const timeout = globalThis.setTimeout(() => controller.abort(), 10_000);
    try {
      return await request<DefaultTemplateSnapshot>("/command-templates/default", {
        method: "PUT",
        body: JSON.stringify(body),
        signal: controller.signal,
      });
    } catch (error) {
      // 服务端可能已完成 CAS 写入但响应丢失；调用方必须刷新当前快照，不能将其当作确定失败。
      if (controller.signal.aborted) throw new Error("更新平台默认模板超时，结果未确认，正在刷新当前状态。");
      throw error;
    } finally {
      globalThis.clearTimeout(timeout);
    }
  },
  template: (id: string) => request<Template>(`/command-templates/${id}`),
  createTemplate: (template: Omit<Template, "id" | "version">) =>
    request<Template>("/command-templates", {
      method: "POST",
      headers: { "Idempotency-Key": idempotencyKey() },
      body: JSON.stringify(pick(template, templateFields)),
    }),
  updateTemplate: (
    id: string,
    template: Partial<Template> & { version: number },
  ) =>
    request<Template>(`/command-templates/${id}`, {
      method: "PATCH",
      headers: { "Idempotency-Key": idempotencyKey() },
      body: JSON.stringify(pick(template, [...templateFields, "version"])),
    }),
  deleteTemplate: (id: string, version: number) =>
    request<void>(`/command-templates/${id}?version=${version}`, {
      method: "DELETE",
    }),
  nodes: (page?: number, pageSize?: number) =>
    request<Page<Node>>(`/nodes${query(page, pageSize)}`),
  nodeHistory: (id: string, range: { days: number } | { presetMinutes: number } | { start: string; end: string } = { days: 7 }, signal?: AbortSignal) =>
    request<NodeHistoryResponse>(`/nodes/${encodeURIComponent(id)}/history?${new URLSearchParams("days" in range ? { days: String(range.days) } : "presetMinutes" in range ? { presetMinutes: String(range.presetMinutes) } : range)}`, { signal }),
  nodeHistoryDates: (id: string, month: string, signal?: AbortSignal) =>
    request<NodeHistoryDates>(`/nodes/${encodeURIComponent(id)}/history-dates?${new URLSearchParams({ month })}`, { signal }),
  download: (taskId: string, hourIds: string[], allowPartial: boolean) =>
    request<{ id: string }>("/downloads", {
      method: "POST",
      headers: { "Idempotency-Key": idempotencyKey() },
      body: JSON.stringify({ taskId, hourIds, allowPartial }),
    }),
  downloadStatus: (id: string) =>
    request<{
      id: string;
      status: string;
      filename?: string;
      progress?: number;
      error?: string;
      partialExport?: boolean;
      unavailableSources?: import("./types").UnavailableSource[];
      /** 单作业详情保留完整分卷数组，供列表摘要按需展开。 */
      artifactLogSegments?: DownloadHistoryItem["artifactLogSegments"];
      artifactLogSegmentCount?: number;
    }>(`/downloads/${id}`),
  taskDownloads: (taskId: string, page = 1) =>
    request<Page<DownloadHistoryItem>>(`/tasks/${encodeURIComponent(taskId)}/downloads${query(page, 20)}`),
  searchIndexStatus: (taskId: string, start: string, end: string) =>
    request<SearchIndexStatus>(`/tasks/${encodeURIComponent(taskId)}/search-index-status?${new URLSearchParams({ start, end })}`),
  search: (taskId: string, keyword: string, start?: string, end?: string) =>
    request<{ id: string }>("/log-searches", {
      method: "POST",
      headers: { "Idempotency-Key": idempotencyKey() },
      body: JSON.stringify({ taskId, keyword, start, end }),
    }),
  searchResults: (id: string, page = 1) =>
    request<Page<Record<string, unknown>>>(`/log-searches/${id}/results${query(page, 100)}`),
  searchStatus: (id: string) =>
    request<{
      id: string;
      status: string;
      progress?: number;
      error?: string;
      truncated?: boolean;
      resultCount?: number;
    }>(`/log-searches/${id}?includeResults=false`),
  cancelJob: (id: string, kind: "downloads" | "log-searches") =>
    request<void>(`/${kind}/${id}`, { method: "DELETE" }),
  downloadContentUrl: (id: string) => `${base}/downloads/${encodeURIComponent(id)}/content`,
};
