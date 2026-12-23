import { afterEach, describe, expect, it, vi } from "vitest";
import { settingsApi } from "./api";

afterEach(() => vi.unstubAllGlobals());

describe("节点 Worker 重启 API", () => {
  it("以幂等键提交受控重启，并按节点和请求标识查询持久状态", async () => {
    vi.stubGlobal("crypto", { randomUUID: () => "restart-key" });
    vi.stubGlobal("sessionStorage", { getItem: () => null });
    const response = { requestId: "restart/1", nodeId: "node/a", status: "ACCEPTED", error: null, updatedAt: null };
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify(response), { status: 202 }))
      .mockResolvedValueOnce(new Response(JSON.stringify(response)));
    vi.stubGlobal("fetch", fetch);
    const abort = new AbortController();

    await settingsApi.startWorkerRestart("node/a", "restart-key", abort.signal);
    await settingsApi.workerRestart("node/a", "restart/1", abort.signal);

    expect(fetch.mock.calls[0][0]).toBe("/api/v1/admin/nodes/node%2Fa/worker-restarts");
    expect(fetch.mock.calls[0][1]).toEqual(expect.objectContaining({ method: "POST" }));
    expect(new Headers(fetch.mock.calls[0][1].headers).get("Idempotency-Key")).toBe("restart-key");
    expect(fetch.mock.calls[0][1].signal).toBe(abort.signal);
    expect(fetch.mock.calls[1][0]).toBe("/api/v1/admin/nodes/node%2Fa/worker-restarts/restart%2F1");
    expect(fetch.mock.calls[1][1].signal).toBe(abort.signal);
  });
});

describe("节点准入 API", () => {
  it("停用仅以版本和准入状态提交，避免覆盖其它节点配置", async () => {
    vi.stubGlobal("crypto", { randomUUID: () => "admission-key" });
    vi.stubGlobal("sessionStorage", { getItem: () => null });
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ id: "node/a", accepting: false, version: 2 })));
    vi.stubGlobal("fetch", fetch);

    await settingsApi.updateNode("node/a", { version: 1, accepting: false });

    expect(fetch.mock.calls[0][0]).toBe("/api/v1/admin/nodes/node%2Fa");
    expect(fetch.mock.calls[0][1]).toEqual(expect.objectContaining({ method: "PATCH" }));
    expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({ version: 1, accepting: false });
    expect(new Headers(fetch.mock.calls[0][1].headers).get("Idempotency-Key")).toBe("admission-key");
  });
});
