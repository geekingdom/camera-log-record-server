// 节点看板的纯展示判断集中于此；资源遥测时效与服务端健康结论保持独立。
import type { Node, NodeHealth, NodeTelemetry } from "../../shared/types";
import { toRaw } from "vue";
import { writeLatencyLimitMs } from "../../shared/nodeWriteLatency";

export { writeLatencyLimitMs } from "../../shared/nodeWriteLatency";

export const HEARTBEAT_STALE_MS = 30_000;
export const TELEMETRY_STALE_MS = 15_000;
const CLOCK_SKEW_TOLERANCE_MS = 2_000;
const snapshots = new WeakMap<Node, { serverTime: number; receivedAt: number }>();

function timestamp(value?: string | null) {
  const parsed = value ? new Date(value).getTime() : Number.NaN;
  return Number.isFinite(parsed) ? parsed : undefined;
}

/** 收到新响应时锚定服务端时间；Vue 代理与原对象共享同一计时快照。 */
export function anchorNodeSnapshot(node: Node): Node {
  const serverTime = timestamp(node.assessedAt);
  if (serverTime !== undefined) snapshots.set(toRaw(node), { serverTime, receivedAt: performance.now() });
  else snapshots.delete(toRaw(node));
  return node;
}

/** 页面未刷新时仍按单调时间老化，浏览器校时不会让节点突然上下线。 */
function snapshotTime(node: Node, fallback: number) {
  const snapshot = snapshots.get(toRaw(node));
  return snapshot ? snapshot.serverTime + Math.max(0, performance.now() - snapshot.receivedAt) : fallback;
}

/** 节点心跳采用服务端三十秒阈值，并容忍两秒时钟偏差。 */
export function nodeOnline(node: Node, current = Date.now()) {
  current = snapshotTime(node, current);
  const reportedAt = timestamp(node.heartbeat);
  return reportedAt !== undefined && current - reportedAt >= -CLOCK_SKEW_TOLERANCE_MS && current - reportedAt <= HEARTBEAT_STALE_MS;
}

/** 遥测采用服务端十五秒阈值；过期数据只保留服务端健康原因，不作为资源仪表。 */
export function currentTelemetry(node: Node, current = Date.now()): NodeTelemetry | undefined {
  current = snapshotTime(node, current);
  const telemetry = node.telemetry;
  const sampledAt = timestamp(telemetry?.sampledAt);
  if (!telemetry || sampledAt === undefined || current - sampledAt < -CLOCK_SKEW_TOLERANCE_MS || current - sampledAt > TELEMETRY_STALE_MS) return undefined;
  return telemetry;
}

/** 健康由服务端即时合成，隔离和磁盘等原因不能被旧遥测隐藏。 */
export function currentHealth(node: Node): NodeHealth | undefined {
  return node.health;
}

/** 仅采信当前阈值生成的 Worker 结论；配置变更后的旧心跳继续按最慢会话回退。 */
export function writeAdmissionBlocked(node: Node) {
  const limit = writeLatencyLimitMs(node);
  return typeof node.writeAdmission?.blocked === "boolean" && Number.isInteger(node.writeAdmission.limitMs) && node.writeAdmission.limitMs === limit
    ? node.writeAdmission.blocked
    : Number(node.writeLatencyMs ?? 0) > limit;
}

/** 仅以现有的准入信号判断是否可接收新任务，不擅自推导调度评分。 */
export function nodeAdmissible(node: Node, current = Date.now()) {
  const capacity = Number(node.capacity ?? 0);
  const activeTasks = Number(node.activeTasks ?? 0) + Number(node.cleanupTasks ?? 0);
  const telemetry = currentTelemetry(node, current);
  const pressured = Number(node.diskPercent ?? 0) >= 90 || writeAdmissionBlocked(node) ||
    Number(telemetry?.cpuPercent ?? 0) >= 95 || Number(telemetry?.memoryPercent ?? 0) >= 95;
  return nodeOnline(node, current) && node.accepting === true && !node.isolated && !node.configurationMismatch &&
    currentHealth(node)?.status !== "CRITICAL" && !pressured && capacity > activeTasks;
}

/** 需要人工关注的节点包括失联、配置不一致和服务端给出的告警/严重健康状态。 */
export function nodeAbnormal(node: Node, current = Date.now()) {
  if (!nodeOnline(node, current) || node.configurationMismatch) return true;
  return ["WARNING", "CRITICAL", "OFFLINE"].includes(String(currentHealth(node)?.status));
}

export function percentage(value?: number | null) {
  if (!Number.isFinite(value)) return undefined;
  return Math.max(0, Math.min(100, Number(value!.toFixed(1))));
}

export function formatBytes(value?: number | null) {
  if (!Number.isFinite(value) || value! < 0) return "暂无数据";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let amount = value!;
  let index = 0;
  while (amount >= 1024 && index < units.length - 1) { amount /= 1024; index += 1; }
  return `${amount >= 100 || index === 0 ? Math.round(amount) : amount.toFixed(1)} ${units[index]}`;
}

export function formatRate(value?: number | null) {
  const formatted = formatBytes(value);
  return formatted === "暂无数据" ? formatted : `${formatted}/s`;
}

/** 网络按十进制比特率展示，与连接工具比较；存储及采集吞吐仍使用字节。 */
export function formatNetworkRate(value?: number | null) {
  if (!Number.isFinite(value) || value! < 0) return "暂无数据";
  return `${(value! * 8 / 1_000_000).toFixed(2)} Mb/s`;
}

export function formatLatency(node: Node) {
  const samples = Number(node.writeLatencySamples ?? 0);
  const pending = Number(node.writeLatencyPendingMs ?? 0);
  const latency = Math.max(Number(node.writeLatencyMs ?? 0), pending);
  if (!samples && !pending) return "暂无数据";
  if (latency < 1000) return `${Math.round(latency)} ms`;
  if (latency < 60_000) return `${(latency / 1000).toFixed(1)} s`;
  return `${(latency / 60_000).toFixed(1)} min`;
}
