import { afterEach, describe, expect, it, vi } from "vitest";
import { createNodeRestartController, type WorkerRestartRequest } from "./nodeRestart";

const accepted: WorkerRestartRequest = {
  requestId: "restart-1", nodeId: "node-a", status: "ACCEPTED", error: null, updatedAt: "2026-11-16T00:00:00Z",
};

afterEach(() => vi.unstubAllGlobals());

describe("节点 Worker 重启状态", () => {
  it("确认取消时不提交重启请求", async () => {
    const start = vi.fn();
    const controller = createNodeRestartController("node-a", { start, get: vi.fn() });

    await controller.request(false);

    expect(start).not.toHaveBeenCalled();
    expect(controller.status.value).toBeNull();
  });

  it("提交失败时不伪报成功", async () => {
    const controller = createNodeRestartController("node-a", {
      start: vi.fn().mockRejectedValue(new Error("节点请求被拒绝")), get: vi.fn(),
    });

    await controller.request(true);

    expect(controller.error.value).toBe("节点请求被拒绝");
    expect(controller.status.value).toBeNull();
    expect(controller.completed.value).toBe(false);
  });

  it("仅在异步查询到 COMPLETED 后显示完成", async () => {
    vi.useFakeTimers();
    const get = vi.fn()
      .mockResolvedValueOnce(accepted)
      .mockResolvedValueOnce({ ...accepted, status: "COMPLETED", updatedAt: "2026-11-16T00:00:02Z" });
    const controller = createNodeRestartController("node-a", { start: vi.fn().mockResolvedValue(accepted), get });

    await controller.request(true);
    expect(controller.completed.value).toBe(false);
    expect(controller.status.value).toBe("ACCEPTED");

    await vi.advanceTimersByTimeAsync(1_000);
    expect(controller.completed.value).toBe(true);
    expect(controller.status.value).toBe("COMPLETED");
    controller.stop();
    vi.useRealTimers();
  });

  it("重复点击时复用同一个在途提交", async () => {
    let resolve!: (value: WorkerRestartRequest) => void;
    const start = vi.fn(() => new Promise<WorkerRestartRequest>(done => { resolve = done; }));
    const controller = createNodeRestartController("node-a", { start, get: vi.fn() });

    const first = controller.request(true);
    const second = controller.request(true);
    resolve(accepted);
    await Promise.all([first, second]);

    expect(start).toHaveBeenCalledOnce();
    controller.stop();
  });

  it("查询失败时保留请求编号供刷新后继续查询", async () => {
    vi.useFakeTimers();
    const controller = createNodeRestartController("node-a", {
      start: vi.fn().mockResolvedValue(accepted), get: vi.fn().mockRejectedValue(new Error("查询暂时失败")),
    });

    await controller.request(true);
    await Promise.resolve();
    await Promise.resolve();
    expect(controller.requestId.value).toBe("restart-1");
    expect(controller.error.value).toBe("查询暂时失败");
    controller.stop();
    vi.useRealTimers();
  });

  it("查询超时后中止读取并允许用保留请求编号重试", async () => {
    vi.useFakeTimers();
    let firstSignal: AbortSignal | undefined;
    const get = vi.fn()
      .mockImplementationOnce((_nodeId: string, _requestId: string, signal?: AbortSignal) => {
        firstSignal = signal;
        return new Promise<WorkerRestartRequest>(() => {});
      })
      .mockResolvedValueOnce({ ...accepted, status: "COMPLETED" as const });
    const controller = createNodeRestartController("node-a", { start: vi.fn().mockResolvedValue(accepted), get });

    await controller.request(true);
    await vi.advanceTimersByTimeAsync(10_000);
    await Promise.resolve();
    await Promise.resolve();

    expect(firstSignal?.aborted).toBe(true);
    expect(controller.requestId.value).toBe("restart-1");
    expect(controller.polling.value).toBe(false);
    expect(controller.error.value).toContain("超时");

    controller.retry();
    await vi.advanceTimersByTimeAsync(0);
    await Promise.resolve();
    expect(controller.completed.value).toBe(true);
    controller.stop();
    vi.useRealTimers();
  });

  it("停止时取消后续轮询且忽略迟到查询结果", async () => {
    vi.useFakeTimers();
    let resolve!: (value: WorkerRestartRequest) => void;
    const get = vi.fn(() => new Promise<WorkerRestartRequest>(done => { resolve = done; }));
    const controller = createNodeRestartController("node-a", { start: vi.fn().mockResolvedValue(accepted), get });

    await controller.request(true);
    controller.stop();
    resolve({ ...accepted, status: "COMPLETED" });
    await Promise.resolve();
    await vi.advanceTimersByTimeAsync(5_000);

    expect(controller.status.value).toBe("ACCEPTED");
    expect(get).toHaveBeenCalledOnce();
    vi.useRealTimers();
  });

  it("从刷新后的节点未终态请求恢复查询", async () => {
    const get = vi.fn().mockResolvedValue({ ...accepted, status: "COMPLETED" as const });
    const controller = createNodeRestartController("node-a", { start: vi.fn(), get }, accepted);

    await new Promise(resolve => setTimeout(resolve, 0));

    expect(get).toHaveBeenCalledWith("node-a", "restart-1", expect.any(AbortSignal));
    expect(controller.completed.value).toBe(true);
    controller.stop();
  });

  it("卸载后的迟到提交不能恢复轮询", async () => {
    let resolve!: (value: WorkerRestartRequest) => void;
    const get = vi.fn();
    const controller = createNodeRestartController("node-a", {
      start: vi.fn(() => new Promise<WorkerRestartRequest>(done => { resolve = done; })), get,
    });

    const submitting = controller.request(true);
    controller.stop();
    resolve(accepted);
    await submitting;

    expect(controller.requestId.value).toBeNull();
    expect(get).not.toHaveBeenCalled();
  });

  it("提交网络失败后使用同一幂等键重试", async () => {
    vi.stubGlobal("crypto", { randomUUID: () => "kept-key" });
    const start = vi.fn()
      .mockRejectedValueOnce(new Error("网络中断"))
      .mockResolvedValueOnce(accepted);
    const controller = createNodeRestartController("node-a", { start, get: vi.fn() });

    await controller.request(true);
    await controller.request(true);

    expect(start).toHaveBeenNthCalledWith(1, "node-a", "kept-key", expect.any(AbortSignal));
    expect(start).toHaveBeenNthCalledWith(2, "node-a", "kept-key", expect.any(AbortSignal));
    controller.stop();
  });

  it("提交超时后中止请求、保留幂等键且忽略迟到结果", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("crypto", { randomUUID: () => "kept-timeout-key" });
    let resolveLate!: (value: WorkerRestartRequest) => void;
    let firstSignal: AbortSignal | undefined;
    const start = vi.fn()
      .mockImplementationOnce((_id: string, _key: string, signal?: AbortSignal) => {
        firstSignal = signal;
        return new Promise<WorkerRestartRequest>(done => { resolveLate = done; });
      })
      .mockResolvedValueOnce(accepted);
    const controller = createNodeRestartController("node-a", { start, get: vi.fn().mockResolvedValue(accepted) });

    const first = controller.request(true);
    await vi.advanceTimersByTimeAsync(10_000);
    await first;

    expect(firstSignal?.aborted).toBe(true);
    expect(controller.submitting.value).toBe(false);
    expect(controller.error.value).toContain("超时");

    await controller.request(true);
    expect(start).toHaveBeenNthCalledWith(1, "node-a", "kept-timeout-key", expect.any(AbortSignal));
    expect(start).toHaveBeenNthCalledWith(2, "node-a", "kept-timeout-key", expect.any(AbortSignal));

    resolveLate({ ...accepted, status: "FAILED", error: "旧请求迟到" });
    await Promise.resolve();
    expect(controller.status.value).toBe("ACCEPTED");
    controller.stop();
    vi.useRealTimers();
  });

  it("列表刷新恢复请求时取消旧提交并解除提交状态", async () => {
    let resolveLate!: (value: WorkerRestartRequest) => void;
    let signal: AbortSignal | undefined;
    const start = vi.fn((_id: string, _key: string, value?: AbortSignal) => {
      signal = value;
      return new Promise<WorkerRestartRequest>(done => { resolveLate = done; });
    });
    const controller = createNodeRestartController("node-a", {
      start, get: vi.fn().mockResolvedValue(accepted),
    });

    const submitting = controller.request(true);
    controller.resume(accepted);
    await submitting;

    expect(signal?.aborted).toBe(true);
    expect(controller.submitting.value).toBe(false);
    expect(controller.status.value).toBe("ACCEPTED");
    resolveLate({ ...accepted, status: "FAILED", error: "旧响应" });
    await Promise.resolve();
    expect(controller.status.value).toBe("ACCEPTED");
    controller.stop();
  });
});
