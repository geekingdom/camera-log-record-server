// 公开手册请求不复用带认证和全局 401 跳转的共享请求层，访客可直接阅读已发布内容。

export type ManualFormat = "markdown" | "html";

export interface ManualSummary {
  id: string;
  title: string;
  format: ManualFormat;
  filename: string;
  published: boolean;
  createdAt: string;
  updatedAt: string;
  version: number;
  /** markdown 为编辑器正文，upload 为原始上传文档；上传正文始终由 contentUrl 流式读取。 */
  source: "markdown" | "upload";
  size: number;
  contentUrl: string;
}

export interface ManualAsset { path: string; mime: string; size: number; url: string }
export interface Manual extends ManualSummary { body: string | null; assets: ManualAsset[] }
export interface ManualPage { items: ManualSummary[]; total: number; page: number; pageSize: number }

export class PublicManualApiError extends Error {
  constructor(public status: number, message: string) { super(message); }
}

async function publicRequest<T>(path: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(`/api/v1${path}`, {
    headers: { Accept: "application/json" },
    credentials: "same-origin",
    signal,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    const message = typeof body.detail === "string" ? body.detail
      : typeof body.message === "string" ? body.message : `读取使用手册失败 (${response.status})`;
    throw new PublicManualApiError(response.status, message);
  }
  return response.json() as Promise<T>;
}

async function publicContentRequest(url: string, signal?: AbortSignal) {
  const response = await fetch(url, { headers: { Accept: "text/markdown, text/plain;q=0.9" }, credentials: "same-origin", signal });
  if (!response.ok) throw new PublicManualApiError(response.status, `读取使用手册正文失败 (${response.status})`);
  if (!response.body) throw new Error("浏览器不支持流式读取使用手册正文");
  return response.body;
}

function throwIfAborted(signal?: AbortSignal) {
  if (signal?.aborted) throw new DOMException("使用手册正文读取已取消", "AbortError");
}

export const publicManualApi = {
  list(page = 1, pageSize = 20, search = "", signal?: AbortSignal) {
    const query = new URLSearchParams({ page: String(page), pageSize: String(pageSize) });
    if (search.trim()) query.set("search", search.trim());
    return publicRequest<ManualPage>(`/manuals?${query}`, signal);
  },
  detail(id: string, signal?: AbortSignal) {
    return publicRequest<Manual>(`/manuals/${encodeURIComponent(id)}`, signal);
  },
  contentUrl(id: string) {
    return `/api/v1/manuals/${encodeURIComponent(id)}/content`;
  },
  assetBaseUrl(id: string) {
    return `/api/v1/manuals/${encodeURIComponent(id)}/assets`;
  },
  /** 上传 Markdown 以流读取，避免将最多 128MiB 的原文一次放入 JS 字符串和 DOM。 */
  async streamMarkdown(contentUrl: string, onChunk: (chunk: string) => void | Promise<void>, signal?: AbortSignal) {
    const reader = (await publicContentRequest(contentUrl, signal)).getReader();
    const decoder = new TextDecoder("utf-8", { fatal: true });
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        throwIfAborted(signal);
        if (value) await onChunk(decoder.decode(value, { stream: true }));
      }
      throwIfAborted(signal);
      const tail = decoder.decode();
      if (tail) await onChunk(tail);
    } finally {
      // 解码或渲染回调失败同样中止网络流，不能只在显式取消时释放传输。
      await reader.cancel().catch(() => undefined);
      reader.releaseLock();
    }
  },
};
