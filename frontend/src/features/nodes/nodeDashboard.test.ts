import { describe, expect, it, vi } from "vitest";
import { reactive } from "vue";
import type { Node } from "../../shared/types";
import { anchorNodeSnapshot, currentHealth, currentTelemetry, formatNetworkRate, formatRate, nodeAbnormal, nodeAdmissible, nodeOnline, writeLatencyLimitMs } from "./nodeDashboard";

it("网络单位按每字节八比特换算，不把MiB与Mb混用", () => {
  expect(formatNetworkRate(1_250_000)).toBe("10.00 Mb/s");
  expect(formatRate(1_250_000)).toBe("1.2 MiB/s");
  expect(formatNetworkRate(512 * 1024)).toBe("4.19 Mb/s");
  expect(formatNetworkRate()).toBe("暂无数据");
});

const now = Date.parse("2026-09-10T00:00:00.000Z");
const activeNode: Node = {
  id: "collector-a", heartbeat: new Date(now - 1_000).toISOString(), accepting: true, capacity: 8, activeTasks: 2,
  telemetry: { sampledAt: new Date(now - 1_000).toISOString(), scope: "HOST", cpuPercent: 42, memoryPercent: 61 },
  health: { status: "HEALTHY", reasons: [] },
};

describe("节点看板状态", () => {
  it("服务器快照不受浏览器时钟偏移影响，停止刷新后仍会过期", () => {
    const clock = vi.spyOn(performance, "now").mockReturnValue(1000);
    try {
      const node = reactive(anchorNodeSnapshot({ ...activeNode, assessedAt: new Date(now).toISOString() }));
      expect(nodeOnline(node, now + 8 * 3600_000)).toBe(true);
      expect(currentTelemetry(node, now - 8 * 3600_000)).toBeDefined();
      clock.mockReturnValue(17_000);
      expect(currentTelemetry(node, now)).toBeUndefined();
      expect(nodeOnline(node, now)).toBe(true);
      clock.mockReturnValue(32_000);
      expect(nodeOnline(node, now)).toBe(false);
    } finally { clock.mockRestore(); }
  });
  it("只把新鲜心跳与未满容量的节点计入在线和可准入", () => {
    expect(nodeOnline(activeNode, now)).toBe(true);
    expect(nodeAdmissible(activeNode, now)).toBe(true);
    expect(nodeAdmissible({ ...activeNode, activeTasks: 8 }, now)).toBe(false);
    expect(nodeAdmissible({ ...activeNode, activeTasks: 0, cleanupTasks: 8 }, now)).toBe(false);
    expect(nodeAdmissible({ ...activeNode, activeTasks: 0, cleanupTasks: 1 }, now)).toBe(true);
  });
  it("过期遥测不展示资源指标，但保留服务端即时健康原因", () => {
    const stale = { ...activeNode, telemetry: { ...activeNode.telemetry, sampledAt: new Date(now - 16_000).toISOString() }, health: { status: "CRITICAL", reasons: ["节点已隔离"] } };
    expect(currentTelemetry(stale, now)).toBeUndefined();
    expect(currentHealth(stale)).toEqual({ status: "CRITICAL", reasons: ["节点已隔离"] });
  });
  it("离线和严重健康均为异常，速率缺失不回填零值", () => {
    expect(nodeAbnormal({ ...activeNode, heartbeat: new Date(now - 31_000).toISOString() }, now)).toBe(true);
    expect(nodeAbnormal({ ...activeNode, health: { status: "CRITICAL", reasons: ["内存不足"] } }, now)).toBe(true);
    expect(formatRate()).toBe("暂无数据");
  });
  it("UNKNOWN 采样范围保持可解析，服务端未知健康状态不擅自改写", () => {
    const node = { ...activeNode, telemetry: { ...activeNode.telemetry, scope: "UNKNOWN" }, health: { status: "UNKNOWN", reasons: ["网络速率尚未形成连续采样"] } };
    expect(currentTelemetry(node, now)?.scope).toBe("UNKNOWN");
    expect(currentHealth(node)).toEqual(node.health);
  });
  it("服务端硬阻断和同一阈值资源压力不能被旧准入字段绕过", () => {
    expect(nodeAdmissible({ ...activeNode, isolated: true }, now)).toBe(false);
    expect(nodeAdmissible({ ...activeNode, health: { status: "CRITICAL", reasons: ["节点已隔离"] } }, now)).toBe(false);
    expect(nodeAdmissible({ ...activeNode, telemetry: { ...activeNode.telemetry, cpuPercent: 95 } }, now)).toBe(false);
    expect(nodeAdmissible({ ...activeNode, diskPercent: 90 }, now)).toBe(false);
  });
  it("写入延迟使用节点自身限制，历史缺省值保持 200 ms", () => {
    expect(writeLatencyLimitMs(activeNode)).toBe(200);
    expect(nodeAdmissible({ ...activeNode, writeLatencyMs: 200 }, now)).toBe(true);
    expect(nodeAdmissible({ ...activeNode, writeLatencyMs: 201 }, now)).toBe(false);
    expect(writeLatencyLimitMs({ ...activeNode, writeLatencyLimitMs: 600 })).toBe(600);
    expect(nodeAdmissible({ ...activeNode, writeLatencyLimitMs: 600, writeLatencyMs: 599 }, now)).toBe(true);
    expect(nodeAdmissible({ ...activeNode, writeLatencyLimitMs: 600, writeLatencyMs: 601 }, now)).toBe(false);
  });
  it("优先使用写入准入结论，但旧节点仍按最坏会话延迟回退", () => {
    const isolatedSlow = {
      ...activeNode, writeLatencyMs: 17_700, writeLatencyLimitMs: 200,
      writeAdmission: { blocked: false, scope: "SESSION" as const, reason: "ISOLATED_SLOW_SESSIONS", limitMs: 200,
        slowSessions: 2, normalSessions: 98, activeSessions: 100 },
    };
    expect(nodeAdmissible(isolatedSlow, now)).toBe(true);
    expect(nodeAdmissible({ ...isolatedSlow, writeAdmission: { ...isolatedSlow.writeAdmission, blocked: true, scope: "NODE" as const, reason: "EXECUTOR_SATURATED" } }, now)).toBe(false);
    expect(nodeAdmissible({ ...isolatedSlow, writeLatencyLimitMs: 500 }, now)).toBe(false);
    expect(nodeAdmissible({ ...activeNode, writeLatencyMs: 17_700 }, now)).toBe(false);
  });
});
