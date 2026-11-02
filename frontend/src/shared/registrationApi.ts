// 注册申请与管理员审批接口独立于登录会话，申请成功绝不写入令牌或建立登录状态。
import { request } from "./api";

export type RegistrationStatus = "PENDING" | "APPROVED" | "REJECTED";
export interface RegistrationApplication {
  displayName: string;
  username: string;
  password: string;
  confirmPassword: string;
}
export interface RegistrationRequest {
  id: string;
  status: RegistrationStatus;
  displayName: string;
  username: string;
  createdAt: string;
  updatedAt: string;
  version: number;
  reviewedAt: string | null;
  reviewedBy: string | null;
  reason: string | null;
  permissionsExpiresOn: string | null;
  scopes: string[];
}
export interface RegistrationRequestPage {
  items: RegistrationRequest[];
  page: number;
  pageSize: number;
  total: number;
}
export interface RegistrationFilters {
  status?: RegistrationStatus;
  search?: string;
  username?: string;
  displayName?: string;
  start?: string;
  end?: string;
}
export interface RegistrationReview {
  version: number;
  decision: "APPROVE" | "REJECT";
  scopes?: string[];
  permissionsExpiresOn?: string | null;
  reason?: string;
}
function query(page: number, pageSize: number, filters: RegistrationFilters) {
  const params = new URLSearchParams({
    page: String(page),
    pageSize: String(pageSize),
  });
  Object.entries(filters).forEach(([key, value]) => {
    if (value) params.set(key, value);
  });
  return params;
}
export const registrationApi = {
  apply: (body: RegistrationApplication) =>
    request<{ id: string; status: "PENDING"; createdAt: string }>(
      "/auth/registrations",
      { method: "POST", body: JSON.stringify(body) },
    ),
  list: (
    page = 1,
    pageSize = 20,
    filters: RegistrationFilters = {},
    signal?: AbortSignal,
  ) =>
    request<RegistrationRequestPage>(
      `/users/registration-requests?${query(page, pageSize, filters)}`,
      { signal },
    ),
  review: (id: string, body: RegistrationReview) =>
    request<RegistrationRequest>(
      `/users/registration-requests/${encodeURIComponent(id)}/review`,
      { method: "POST", body: JSON.stringify(body) },
    ),
};
