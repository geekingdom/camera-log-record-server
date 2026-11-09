<script setup lang="ts">
// 节点趋势只绘制平台真实历史桶；缺口通过 null 断线，不把缺数据解释为离线或零负载。
import { nextTick, onBeforeUnmount, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import * as echarts from "echarts/core";
import { LineChart } from "echarts/charts";
import { DataZoomComponent, GridComponent, LegendComponent, TooltipComponent } from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
import { api } from "../../shared/api";
import type { Node, NodeHistoryResponse } from "../../shared/types";
import NodeHistoryDatePicker from "./NodeHistoryDatePicker.vue";

echarts.use([LineChart, DataZoomComponent, GridComponent, LegendComponent, TooltipComponent, CanvasRenderer]);
const open = defineModel<boolean>({ required: true });
const props = defineProps<{ node?: Node }>();
const chartElement = ref<HTMLElement>();
const loading = ref(false);
const error = ref("");
const history = ref<NodeHistoryResponse>();
const metricGroup = ref("capacity");
type Preset = "1h" | "1d" | "3d" | "7d" | "custom";
const preset = ref<Preset>("1h");
// 选择器输出上海墙钟字符串，避免浏览器本地时区影响 API 的无偏移时间合同。
const selectedRange = ref<[string, string] | null>(null);
const calendarAnchor = ref(new Date());
// 所有指标组共用绝对时间窗口，避免各组数据密度不同导致百分比缩放落在不同分钟。
const axisWindow = ref<{ start?: number; end?: number }>({});
let chart: echarts.ECharts | undefined;
let observer: ResizeObserver | undefined;
let controller: AbortController | undefined;
let generation = 0;

function time(value: string) { return new Date(value).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false }); }
function pointsWithGaps(value: (point: NonNullable<typeof history.value>["points"][number]) => number | null) {
  const points = history.value?.points ?? []; const interval = (history.value?.intervalMinutes ?? 1) * 60_000;
  const result: Array<[number, number | null]> = [];
  for (const point of points) {
    const at = new Date(point.bucket).getTime();
    const previous = result.at(-1)?.[0];
    if (previous !== undefined && at - previous > interval * 1.5) result.push([previous + interval, null]);
    result.push([at, value(point)]);
  }
  return result;
}
function zoomRange() {
  return axisWindow.value.start === undefined || axisWindow.value.end === undefined
    ? { start: 0, end: 100 } : { startValue: axisWindow.value.start, endValue: axisWindow.value.end };
}
function historyBounds() {
  const times = (history.value?.points ?? []).map(point => new Date(point.bucket).getTime()).filter(Number.isFinite);
  return { low: Math.min(...times), high: Math.max(...times) };
}
/** Canvas 内置滚轮在窄屏浏览器可能被页面滚动接管，容器统一把真实滚轮映射到同一绝对时间窗口。 */
function zoomWithWheel(event: WheelEvent) {
  const { low, high } = historyBounds();
  if (!Number.isFinite(low) || !Number.isFinite(high) || low >= high) return;
  const start = axisWindow.value.start ?? low;
  const end = axisWindow.value.end ?? high;
  const duration = end - start;
  const nextDuration = Math.max(60_000, Math.min(high - low, duration * (event.deltaY > 0 ? 0.8 : 1.25)));
  const midpoint = (start + end) / 2;
  axisWindow.value = { start: Math.max(low, midpoint - nextDuration / 2), end: Math.min(high, midpoint + nextDuration / 2) };
  chart?.setOption({ dataZoom: [{ type: "inside", ...zoomRange() }, { type: "slider", ...zoomRange() }] });
}
function selectedHistoryQuery() {
  if (preset.value !== "custom" || !selectedRange.value) {
    const hours = preset.value === "1d" ? 24 : preset.value === "3d" ? 72 : preset.value === "7d" ? 168 : 1;
    const end = new Date();
    return { start: new Date(end.getTime() - hours * 60 * 60_000).toISOString(), end: end.toISOString() };
  }
  return { start: selectedRange.value[0].replace(" ", "T"), end: selectedRange.value[1].replace(" ", "T") };
}
function shanghaiWallInstant(value: string) {
  const match = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})$/.exec(value);
  if (!match) return Number.NaN;
  const [, year, month, day, hour, minute, second] = match.map(Number);
  return Date.UTC(year, month - 1, day, hour - 8, minute, second);
}
function validSelectedRange() {
  const value = selectedRange.value;
  if (!value) return true;
  const [start, end] = value.map(shanghaiWallInstant);
  return Number.isFinite(start) && Number.isFinite(end) && start < end && end <= Date.now() && end - start <= 7 * 24 * 60 * 60_000;
}
function storageRole(role: string) { return (point: NonNullable<typeof history.value>["points"][number]) => point.storage.find(item => item.roles.includes(role))?.percent ?? null; }
function healthState(point: NonNullable<typeof history.value>["points"][number]) { return ({ OFFLINE: 0, UNKNOWN: 1, CRITICAL: 2, WARNING: 3, HEALTHY: 4 }[point.health ?? ""] ?? null); }
function render() {
  if (!chartElement.value || !history.value) return;
  chart ??= echarts.init(chartElement.value);
  const numeric = (key: "activeTasks" | "capacity" | "writeLatencyMs" | "cpuPercent" | "memoryPercent" | "diskPercent", name: string, axis: number, step?: "end") => ({
    name, type: "line", yAxisIndex: axis, showSymbol: true, symbolSize: 4, connectNulls: false,
    step, data: pointsWithGaps(point => point[key] ?? null),
  });
  const disk = (role: string, name: string) => ({ name, type: "line", yAxisIndex: 0, showSymbol: true, symbolSize: 4, connectNulls: false, data: pointsWithGaps(storageRole(role)) });
  const states = ["离线", "未知", "严重", "警告", "健康"];
  const groups = {
    capacity: { axis: { name: "任务数", min: 0, minInterval: 1 }, series: [numeric("activeTasks", "运行任务", 0), numeric("capacity", "任务容量", 0, "end")] },
    resources: { axis: { name: "使用率 %", min: 0, max: 100 }, series: [numeric("cpuPercent", "CPU %", 0), numeric("memoryPercent", "内存 %", 0),
      disk("log", "日志盘 %"), disk("archiveScratch", "归档暂存盘 %"), disk("archiveSpool", "归档清单盘 %"), disk("downloadTemp", "下载临时盘 %"), disk("downloadOutput", "下载输出盘 %")] },
    latency: { axis: { name: "延迟 ms", min: 0 }, series: [numeric("writeLatencyMs", "写入延迟", 0)] },
    status: { axis: { name: "状态", min: 0, max: 4, interval: 1, axisLabel: { formatter: (value: number) => states[value] ?? "" } }, series: [
      { name: "健康状态", type: "line", step: "end", showSymbol: true, symbolSize: 4, connectNulls: false, data: pointsWithGaps(healthState) },
      { name: "在线", type: "line", step: "end", showSymbol: true, symbolSize: 4, connectNulls: false, data: pointsWithGaps(point => point.online == null ? null : point.online ? 1 : 0) },
      { name: "新任务准入", type: "line", step: "end", showSymbol: true, symbolSize: 4, connectNulls: false, data: pointsWithGaps(point => point.accepting == null ? null : point.accepting ? 1 : 0) }],
    },
  };
  const selected = groups[metricGroup.value as keyof typeof groups];
  chart.setOption({ animation: false, grid: { left: 48, right: 18, top: 68, bottom: 72 }, legend: { type: "scroll", top: 4 },
    tooltip: { trigger: "axis", valueFormatter: (value: string | number) => value == null ? "缺失" : String(value) },
    xAxis: { type: "time", axisLabel: { hideOverlap: true, formatter: (value: number) => new Date(value).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }) } },
    yAxis: { type: "value", ...selected.axis }, dataZoom: [{ type: "inside", zoomOnMouseWheel: true, ...zoomRange() }, { type: "slider", height: 16, bottom: 12, ...zoomRange() }], series: selected.series,
  }, true);
  chart.off("datazoom");
  chart.on("datazoom", (event: unknown) => {
    const change = ((event as { batch?: Array<{ start?: number; end?: number; startValue?: number; endValue?: number }> }).batch?.[0])
      ?? event as { start?: number; end?: number; startValue?: number; endValue?: number };
    const { low, high } = historyBounds();
    if (!Number.isFinite(low) || !Number.isFinite(high)) return;
    axisWindow.value = {
      start: change.startValue ?? (change.start === undefined ? undefined : low + (high - low) * change.start / 100),
      end: change.endValue ?? (change.end === undefined ? undefined : low + (high - low) * change.end / 100),
    };
  });
  observer ??= new ResizeObserver(() => chart?.resize());
  observer.observe(chartElement.value);
}
async function load() {
  const node = props.node;
  if (!open.value || !node) return;
  const current = ++generation;
  controller?.abort(); controller = new AbortController(); loading.value = true; error.value = "";
  // 切换范围会卸载画布；先释放旧实例并等 DOM 更新，不能向已移除画布复用 ECharts 实例。
  dispose(); history.value = undefined; await nextTick();
  try {
    const result = await api.nodeHistory(node.id, selectedHistoryQuery(), controller.signal);
    if (current !== generation || !open.value) return;
    axisWindow.value = {}; history.value = result; await nextTick(); render();
  } catch (reason) {
    if (current === generation && (reason as Error).name !== "AbortError") error.value = (reason as Error).message || "加载节点历史失败";
  } finally { if (current === generation) loading.value = false; }
}
function applySelectedRange() {
  if (!validSelectedRange()) { ElMessage.warning("时间范围必须早于当前时刻且不超过 7 天"); return; }
  preset.value = "custom";
  axisWindow.value = {}; void load();
}
function applyPreset() { selectedRange.value = null; axisWindow.value = {}; void load(); }
watch(metricGroup, () => { if (open.value) render(); });
watch(selectedRange, () => { if (preset.value === "custom" && selectedRange.value) applySelectedRange(); });
function dispose() { observer?.disconnect(); observer = undefined; chart?.dispose(); chart = undefined; }
watch(() => [open.value, props.node?.id], () => {
  if (open.value) { preset.value = "1h"; selectedRange.value = null; calendarAnchor.value = new Date(); void load(); }
  else { generation += 1; controller?.abort(); dispose(); }
}, { immediate: true });
onBeforeUnmount(() => { generation += 1; controller?.abort(); dispose(); });
</script>

<template>
  <el-dialog v-model="open" :title="`${node?.name || node?.id || '节点'} 运维趋势`" width="min(1040px, calc(100vw - 24px))" destroy-on-close>
    <p class="history-note">{{ history ? `${time(history.start)} 至 ${time(history.end)}，${history.intervalMinutes} 分钟聚合；空缺表示未采到可信历史，不代表离线或零值。` : '正在读取平台历史快照。' }}</p>
    <div class="history-range-tools"><el-radio-group v-model="preset" aria-label="节点趋势快捷时间范围" @change="applyPreset"><el-radio-button value="1h">近 1 小时</el-radio-button><el-radio-button value="1d">近 1 天</el-radio-button><el-radio-button value="3d">近 3 天</el-radio-button><el-radio-button value="7d">近 7 天</el-radio-button><el-radio-button value="custom">自定义</el-radio-button></el-radio-group><NodeHistoryDatePicker v-if="preset === 'custom' && node" v-model="selectedRange" :node-id="node.id" :anchor="calendarAnchor" /></div>
    <el-radio-group v-model="metricGroup" class="history-groups" aria-label="趋势指标分组">
      <el-radio-button value="capacity">任务容量</el-radio-button><el-radio-button value="status">在线与健康</el-radio-button>
      <el-radio-button value="resources">CPU / 内存 / 磁盘</el-radio-button><el-radio-button value="latency">写入延迟</el-radio-button>
    </el-radio-group>
    <p v-if="metricGroup === 'status'" class="history-note">健康等级：0 离线、1 未知、2 严重、3 警告、4 健康；在线和新任务准入：1 是、0 否。</p>
    <el-alert v-if="error" type="error" :closable="false" :title="error" />
    <div v-loading="loading" class="history-chart"><el-empty v-if="history && !history.points.length && !loading" description="所选时间范围没有可信节点历史" /><div v-else-if="history && !error" ref="chartElement" class="history-chart-canvas" role="img" :aria-label="`节点趋势图：${metricGroup}`" :data-zoom-start="axisWindow.start" :data-zoom-end="axisWindow.end" @wheel.capture.prevent="zoomWithWheel" /></div>
  </el-dialog>
</template>

<style scoped>
.history-groups { display: flex; flex-wrap: wrap; gap: 4px; margin-bottom: 12px; }
.history-range-tools { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
.history-note { margin: 0 0 12px; color: #66787b; font-size: 12px; line-height: 1.55; }.history-chart { min-height: 330px; }.history-chart-canvas { width: 100%; height: 390px; } @media (max-width: 700px) { .history-chart { min-height: 270px; }.history-chart-canvas { height: 300px; } }
</style>
