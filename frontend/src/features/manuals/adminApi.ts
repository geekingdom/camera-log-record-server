// 管理端手册合同：与公开读取合同分离，正文和 base64 资源只在管理员编辑流程中出现。
import { getToken, idempotencyKey, request } from "../../shared/api";
import type { ManualFormat, ManualPage, ManualSummary } from "./api";

export interface AdminManualAsset { path: string; mime: string; size: number; url: string; data?: string }
export interface AdminManual extends ManualSummary { source: "markdown" | "upload"; size: number; body: string | null; contentUrl: string; uploadId?: string; assets: AdminManualAsset[] }
export interface ManualAssetInput { path: string; mime: string; data: string }
export interface ManualInput {
  title: string;
  format: ManualFormat;
  filename: string;
  body?: string | null;
  uploadId?: string;
  published: boolean;
  assets: ManualAssetInput[];
}

function query(page: number, pageSize: number, search: string) {
  const parameters = new URLSearchParams({ page: String(page), pageSize: String(pageSize) });
  if (search.trim()) parameters.set("search", search.trim());
  return parameters;
}

export const adminManualApi = {
  list(page = 1, pageSize = 20, search = "") {
    return request<ManualPage>(`/admin/manuals?${query(page, pageSize, search)}`);
  },
  detail(id: string) {
    return request<AdminManual>(`/admin/manuals/${encodeURIComponent(id)}`);
  },
  create(input: ManualInput, key = idempotencyKey()) {
    return request<AdminManual>("/admin/manuals", {
      method: "POST", headers: { "Idempotency-Key": key }, body: JSON.stringify(input),
    });
  },
  update(id: string, input: ManualInput, version: number) {
    return request<AdminManual>(`/admin/manuals/${encodeURIComponent(id)}`, {
      method: "PUT", body: JSON.stringify({ ...input, version }),
    });
  },
  remove(id: string, version: number) {
    return request<void>(`/admin/manuals/${encodeURIComponent(id)}?version=${encodeURIComponent(String(version))}`, { method: "DELETE" });
  },
  async upload(file: File, signal?: AbortSignal) {
    const token = getToken();
    const response = await fetch(`/api/v1/admin/manuals/uploads?${new URLSearchParams({ filename: file.name })}`, {
      method: "POST", headers: { Accept: "application/json", "Content-Type": "application/octet-stream", "X-Requested-With": "XMLHttpRequest", ...(token ? { Authorization: `Bearer ${token}` } : {}) }, body: file, credentials: "same-origin", signal,
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(typeof payload.detail === "string" ? payload.detail : typeof payload.message === "string" ? payload.message : `上传源文档失败 (${response.status})`);
    }
    return response.json() as Promise<{ id: string; filename: string; format: ManualFormat; size: number }>;
  },
};
