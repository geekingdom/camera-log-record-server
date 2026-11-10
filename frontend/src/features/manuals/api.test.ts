import { afterEach, describe, expect, it, vi } from "vitest";
import { publicManualApi } from "./api";

afterEach(() => vi.unstubAllGlobals());

describe("公开使用手册 API", () => {
  it("查询目录不附带认证并正确编码搜索和取消信号", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ items: [], total: 0, page: 2, pageSize: 20 })));
    vi.stubGlobal("fetch", fetchMock);
    const controller = new AbortController();
    await publicManualApi.list(2, 20, "部署 & 升级", controller.signal);
    const [url, init] = fetchMock.mock.calls[0];
    expect(new URL(url, "http://localhost").searchParams.get("search")).toBe("部署 & 升级");
    expect(init.signal).toBe(controller.signal);
    expect(new Headers(init.headers).has("Authorization")).toBe(false);
  });

  it("正文与资源 URL 对 ID 编码并保持公开内容端点", () => {
    expect(publicManualApi.contentUrl("manual/a")).toBe("/api/v1/manuals/manual%2Fa/content");
    expect(publicManualApi.assetBaseUrl("manual/a")).toBe("/api/v1/manuals/manual%2Fa/assets");
  });

  it("取消流式正文后不再交付后续数据块", async () => {
    const first = new TextEncoder().encode("第一段");
    const second = new TextEncoder().encode("第二段");
    const body = new ReadableStream<Uint8Array>({ start(controller) { controller.enqueue(first); controller.enqueue(second); controller.close(); } });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(body)));
    const controller = new AbortController();
    const chunks: string[] = [];
    await expect(publicManualApi.streamMarkdown("/api/v1/manuals/one/content", chunk => {
      chunks.push(chunk);
      controller.abort();
    }, controller.signal)).rejects.toMatchObject({ name: "AbortError" });
    expect(chunks).toEqual(["第一段"]);
  });
});
