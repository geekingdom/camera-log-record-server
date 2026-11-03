<script setup lang="ts">
// 实时日志只暂停本地视图；连接、去重和有界接收始终继续运行。
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import { AArrowDown, AArrowUp, LocateFixed, Pause, Play, Send, Trash2, FileSearch, Search } from "lucide-vue-next";
import { ElMessage, ElNotification } from "element-plus";
import "element-plus/es/components/notification/style/css";
import { api, getToken } from "../../shared/api";
import { settingsApi, type CommonCommand } from "../settings/api";
import type { Task } from "../../shared/types";
import {
  LiveLogBuffer,
  type LiveLogFrame,
  type LiveLogRange,
} from "../../shared/composables/liveLogBuffer";
import { websocketUrl } from "../../shared/websocketUrl";
import LiveLogRanges from "./LiveLogRanges.vue";
import LogFindBar from "./LogFindBar.vue";
import LogText from "./LogText.vue";
import { LiveLogSearch, type LiveLogSearchMatch } from "./liveLogSearch";
import { appendCommandHistory, commandSuggestionItems, readCommandHistory, writeCommandHistory } from "./liveCommandHistory";
import { shouldReconnectLiveSocket } from "./liveSocketClose";

const props = defineProps<{ taskId: string; userId?: string; canSend?: boolean }>();
const emit = defineEmits<{ history: [] }>();
const buffer = new LiveLogBuffer();
const lines = ref<string[]>([]);
const connected = ref(false);
const closedForStoppedTask = ref(false);
const connectionLabel = computed(() => {
  if (connected.value) return "实时连接中";
  return closedForStoppedTask.value ? "任务已停止，实时日志已关闭" : "正在重连";
});
const taskState = ref<Task>();
let debugNotice: ReturnType<typeof ElNotification> | undefined;
let lastDebugNotice = "";
// 状态轮询只在错误状态变化时通知，关闭通知不改变设备命令通道的实际限制。
function showDebugNotice(state: Task) {
  const key = state.debugError || state.commandBlocked
    ? JSON.stringify([state.debugError, state.commandBlocked]) : "";
  if (key === lastDebugNotice) return;
  lastDebugNotice = key;
  debugNotice?.close();
  debugNotice = undefined;
  if (!key) return;
  debugNotice = ElNotification({
    title: state.commandBlocked ? "命令通道尚未恢复，日志采集继续" : "调试切换失败，普通命令与日志采集继续",
    message: state.debugError || "设备命令通道尚未恢复，请稍后重试。",
    type: "warning", position: "top-right", duration: 10000, showClose: true,
    customClass: "live-debug-notification",
  });
}
let stateTimer: ReturnType<typeof setTimeout> | undefined;
let stateGeneration = 0;
// 控制通道与实时接收独立显示，命令阻断不能使日志订阅断开。
async function readTaskState(current: number) {
  try {
    const state = await api.task(props.taskId);
    if (current === stateGeneration) {
      taskState.value = state;
      showDebugNotice(state);
      // 已停止任务的 1000 是终态；同一任务再次启动时由状态读取显式恢复订阅。
      if (closedForStoppedTask.value && !state.deletedAt && state.desiredState === "RUNNING" &&
        state.version !== stoppedTaskVersion) {
        closedForStoppedTask.value = false;
        stoppedTaskVersion = undefined;
        generation += 1;
        window.clearTimeout(retry);
        socket = undefined;
        openSocket(generation);
      }
    }
  } catch { /* 短时状态请求失败不影响已建立的日志订阅。 */ }
  finally {
    if (current === stateGeneration) stateTimer = setTimeout(() => void readTaskState(current), 3000);
  }
}
const command = ref("");
const commandInput = ref<{ $el?: HTMLElement }>();
const commandHistory = ref<string[]>([]);
const commonCommands = ref<CommonCommand[]>([]);
const commandHistoryIndex = ref(-1);
const commandDraft = ref("");
const sending = ref(false);
const composing = ref(false);
const gaps = ref(0);
const omitted = ref(0);
const missingRanges = ref<LiveLogRange[]>([]);
const droppedRangeCount = ref(0);
const rangesOpen = ref(false);
const scrollTop = ref(0);
const pausedView = ref(false);
const follow = ref(true);
const findOpen = ref(false);
const findQuery = ref("");
const activeMatchIndex = ref(0);
const search = new LiveLogSearch();
const matches = ref<LiveLogSearchMatch[]>([]);
let searchTimer: number | undefined;
const SEARCH_LINES_PER_SLICE = 250;
const fontSize = ref(12);
const consoleRef = ref<HTMLElement>();
const rowHeight = 24;
const viewportHeight = ref(264);
const overscan = 8;
const first = computed(() =>
  Math.max(0, Math.floor(scrollTop.value / rowHeight) - overscan),
);
const last = computed(() =>
  Math.min(
    lines.value.length,
    first.value + Math.ceil(viewportHeight.value / rowHeight) + overscan * 2,
  ),
);
// buffer 保留原始行与 offset；只为当前虚拟视口生成去终端控制码的显示文本。
const visible = computed(() => lines.value.slice(first.value, last.value));
const matchesTruncated = computed(() => {
  // search 本身不是响应式对象；依赖命中数组才能让 1000 上限提示随分片扫描立即更新。
  void matches.value.length;
  return search.truncated;
});
const activeMatch = computed(() => matches.value[activeMatchIndex.value]);
const commandCandidates = computed(() => commandSuggestionItems(commandHistory.value, command.value, commonCommands.value));
const topSpacer = computed(() => ({
  height: String(first.value * rowHeight) + "px",
}));
const bottomSpacer = computed(() => ({
  height: String((lines.value.length - last.value) * rowHeight) + "px",
}));
let socket: WebSocket | undefined;
let generation = 0;
let retry: number | undefined;
let stoppedTaskVersion: number | undefined;
let localTransportFailure = false;
let syncTimer: number | undefined;
let forceViewRefresh = false;
let displaySettingsTimer: number | undefined;
let displaySettingsGeneration = 0;
const DEFAULT_LIVE_LOG_BUFFER_MIB = 10;

function liveLogContentBudgetBytes(value: unknown) {
  const mib = Number(value);
  // 服务端约束为 1 至 100；读取异常时维持默认预算，不能因配置响应阻塞实时接收。
  const safeMiB = Number.isInteger(mib) && mib >= 1 && mib <= 100
    ? mib : DEFAULT_LIVE_LOG_BUFFER_MIB;
  return safeMiB * 1024 * 1024;
}

// 配置收缩只淘汰最旧本地内容，cursor、offset 和 socket 均保持；暂停仍生效，但旧快照必须同步裁剪。
async function refreshDisplaySettings(current: number) {
  try {
    const settings = await settingsApi.display();
    if (current !== displaySettingsGeneration) return;
    forceViewRefresh = buffer.setContentBudgetBytes(
      liveLogContentBudgetBytes(settings.liveLogBufferMiB),
    ) || forceViewRefresh;
    scheduleSync();
  } catch {
    // 临时读取失败继续沿用当前预算；日志通道和用户权限状态均由各自链路处理。
  } finally {
    if (current === displaySettingsGeneration)
      displaySettingsTimer = window.setTimeout(() => void refreshDisplaySettings(current), 30_000);
  }
}

function startDisplaySettingsRefresh() {
  displaySettingsGeneration += 1;
  window.clearTimeout(displaySettingsTimer);
  void refreshDisplaySettings(displaySettingsGeneration);
}
let commonCommandsGeneration = 0;
async function loadCommonCommands() {
  const current = ++commonCommandsGeneration;
  try {
    const first = await settingsApi.commonCommands();
    if (current !== commonCommandsGeneration) return;
    const pages = Array.from(
      { length: Math.ceil(first.total / first.pageSize) - 1 },
      (_, index) => settingsApi.commonCommands(index + 2, first.pageSize),
    );
    const rest = await Promise.all(pages);
    // 多页读取期间焦点或任务切换会启动新代次，旧分页不得重新加入已禁用命令。
    if (current !== commonCommandsGeneration) return;
    commonCommands.value = [...first.items, ...rest.flatMap(result => result.items)];
  }
  catch { if (current === commonCommandsGeneration) commonCommands.value = []; }
}
function selectCommandCandidate(value: string) {
  command.value = value; commandHistoryIndex.value = -1;
  void nextTick(() => commandInput.value?.$el?.querySelector("input")?.focus());
}

// 每 100ms 批量复制一次数组，避免高频帧逐条触发虚拟列表重算。
function scheduleSync() {
  if (syncTimer) return;
  syncTimer = window.setTimeout(async () => {
    syncTimer = undefined;
    gaps.value = buffer.gaps;
    omitted.value = buffer.omitted;
    // 范围列表独立于暂停视图刷新；读取窗口自行冻结选中的范围终点。
    missingRanges.value = buffer.missingRanges.map(range => ({ ...range }));
    droppedRangeCount.value = buffer.droppedRangeCount;
    // 查找时冻结显示快照，接收器和 buffer 仍继续写入，防止无命中时每 100ms 热重扫。
    if (pausedView.value || Boolean(findQuery.value)) {
      if (!forceViewRefresh) return;
    }
    forceViewRefresh = false;
    lines.value = buffer.lines;
    await nextTick();
    if (activeMatchIndex.value >= matches.value.length) activeMatchIndex.value = 0;
    if (follow.value && !pausedView.value)
      consoleRef.value?.scrollTo({ top: consoleRef.value.scrollHeight });
  }, 100);
}
function scanSearchSlice() {
  searchTimer = undefined;
  if (!findQuery.value) return;
  const pending = search.scan(SEARCH_LINES_PER_SLICE);
  matches.value = search.matches.slice();
  if (activeMatchIndex.value >= matches.value.length) activeMatchIndex.value = 0;
  if (pending) searchTimer = window.setTimeout(scanSearchSlice, 0);
}
function beginSearch() {
  window.clearTimeout(searchTimer);
  if (!findQuery.value) { matches.value = []; return; }
  lines.value = buffer.lines;
  search.begin(lines.value, findQuery.value);
  scanSearchSlice();
}
function close() {
  generation += 1;
  window.clearTimeout(retry);
  window.clearTimeout(syncTimer);
  retry = undefined;
  syncTimer = undefined;
  forceViewRefresh = false;
  closedForStoppedTask.value = false;
  stoppedTaskVersion = undefined;
  socket?.close();
  socket = undefined;
  connected.value = false;
}
function resetForTask() {
  buffer.reset();
  lines.value = [];
  gaps.value = 0;
  omitted.value = 0;
  missingRanges.value = [];
  droppedRangeCount.value = 0;
  rangesOpen.value = false;
  scrollTop.value = 0;
  pausedView.value = false;
  follow.value = true;
  findOpen.value = false;
  findQuery.value = "";
  activeMatchIndex.value = 0;
}
function socketUrl() {
  return websocketUrl(`/api/v1/tasks/${encodeURIComponent(props.taskId)}/logs`, location);
}
// generation 防止旧任务的延迟 socket 回调污染新任务视图；cursor 用于断线恢复。
function openSocket(current: number) {
  localTransportFailure = false;
  socket = new WebSocket(socketUrl());
  socket.onopen = () => {
    if (current !== generation) return;
    // Cookie 会话同源建立后无需在帧中重复发送凭据；保留 Bearer 工具兼容值。
    socket?.send(JSON.stringify({ token: getToken(), cursor: buffer.cursor }));
    connected.value = true;
    closedForStoppedTask.value = false;
  };
  socket.onmessage = ({ data }) => {
    if (current !== generation) return;
    try {
      buffer.ingest(JSON.parse(data) as LiveLogFrame);
      scheduleSync();
    } catch {
      // 忽略格式不完整的传输帧。
    }
  };
  socket.onclose = ({ code }) => {
    if (current !== generation) return;
    connected.value = false;
    socket = undefined;
    const retryAfterLocalFailure = localTransportFailure;
    localTransportFailure = false;
    if (!shouldReconnectLiveSocket(code, retryAfterLocalFailure)) {
      closedForStoppedTask.value = true;
      stoppedTaskVersion = taskState.value?.version;
      return;
    }
    retry = window.setTimeout(() => openSocket(current), 1000);
  };
  socket.onerror = () => {
    if (current === generation) {
      localTransportFailure = true;
      socket?.close();
    }
  };
}
function connect() {
  close();
  resetForTask();
  closedForStoppedTask.value = false;
  stoppedTaskVersion = undefined;
  openSocket(generation);
}
function toggleView() {
  pausedView.value = !pausedView.value;
  if (!pausedView.value) scheduleSync();
}
function clearView() {
  buffer.clearView();
  lines.value = [];
  gaps.value = 0;
  omitted.value = 0;
  missingRanges.value = [];
  droppedRangeCount.value = 0;
  rangesOpen.value = false;
  scrollTop.value = 0;
}
function followLatest() {
  follow.value = true;
  findQuery.value = "";
  scheduleSync();
}
function onScroll(event: Event) {
  const target = event.target as HTMLElement;
  scrollTop.value = target.scrollTop;
  follow.value =
    target.scrollHeight - target.clientHeight - target.scrollTop <
    rowHeight * 2;
}
async function send() {
  const value = command.value.trim();
  if (!props.canSend || taskState.value?.deletedAt || taskState.value?.resourceDeleted || sending.value || !value) return;
  if (taskState.value?.commandBlocked && value !== "debug") return ElMessage.warning("命令通道尚未恢复，日志采集仍在继续");
  const current = ++commandGeneration;
  sending.value = true;
  try {
    await api.command(props.taskId, {
      command: value,
      newline: "\n",
      delaySeconds: 0,
      prompt: null,
      timeoutSeconds: 30,
    });
    if (current !== commandGeneration) return;
    commandHistory.value = appendCommandHistory(commandHistory.value, value);
    writeCommandHistory(props.userId, props.taskId, commandHistory.value);
    command.value = "";
    commandHistoryIndex.value = -1;
    ElMessage.success("命令已提交");
  } catch (error) { if (current === commandGeneration) ElMessage.error(error instanceof Error ? error.message : "命令发送失败"); }
  finally { if (current === commandGeneration) sending.value = false; }
}
let commandGeneration = 0;
function locate(delta: number) {
  if (!matches.value.length) return;
  activeMatchIndex.value = (activeMatchIndex.value + delta + matches.value.length) % matches.value.length;
  const match = matches.value[activeMatchIndex.value];
  consoleRef.value?.scrollTo({ top: match.line * rowHeight });
}
function closeFind() { findQuery.value = ""; findOpen.value = false; activeMatchIndex.value = 0; scheduleSync(); }
function onCommandKeydown(event: KeyboardEvent) {
  if (composing.value || event.isComposing || event.keyCode === 229) return;
  if (event.key === "Enter") { event.preventDefault(); void send(); return; }
  if (!commandHistory.value.length || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
  event.preventDefault();
  if (commandHistoryIndex.value < 0) commandDraft.value = command.value;
  commandHistoryIndex.value = event.key === "ArrowUp"
    ? Math.min(commandHistoryIndex.value + 1, commandHistory.value.length - 1)
    : Math.max(commandHistoryIndex.value - 1, -1);
  command.value = commandHistoryIndex.value < 0 ? commandDraft.value : commandHistory.value[commandHistoryIndex.value];
}
watch(() => props.taskId, connect, { immediate: true });
watch(() => props.taskId, startDisplaySettingsRefresh, { immediate: true });
watch(() => props.taskId, () => void loadCommonCommands(), { immediate: true });
watch(() => props.taskId, () => {
  debugNotice?.close();
  debugNotice = undefined;
  lastDebugNotice = "";
  clearTimeout(stateTimer);
  taskState.value = undefined;
  void readTaskState(++stateGeneration);
}, { immediate: true });
watch(() => [props.userId, props.taskId], () => {
  commandGeneration += 1;
  sending.value = false;
  command.value = "";
  commandDraft.value = "";
  commandHistoryIndex.value = -1;
  commandHistory.value = readCommandHistory(props.userId, props.taskId);
}, { immediate: true });
watch(findQuery, async () => {
  activeMatchIndex.value = 0;
  beginSearch();
  await nextTick();
  if (findQuery.value) locate(0); else scheduleSync();
});
// 日志窗高度随抽屉/工作台变化，虚拟列表按实际高度计算，避免放大后底部空白。
const resize = new ResizeObserver(entries => {
  viewportHeight.value = entries[0]?.contentRect.height ?? 264;
});
watch(consoleRef, (current, previous) => {
  if (previous) resize.unobserve(previous);
  if (current) resize.observe(current);
});
onBeforeUnmount(() => { debugNotice?.close(); stateGeneration++; commandGeneration++; commonCommandsGeneration++; displaySettingsGeneration++; clearTimeout(stateTimer); clearTimeout(displaySettingsTimer); clearTimeout(searchTimer); resize.disconnect(); close(); });
</script>
<template>
  <section class="form-section runtime runtime-terminal">
    <div class="section-heading runtime-heading">
      <h2>运行日志</h2>
      <div class="log-tools">
        <el-tag :type="connected ? 'success' : 'info'">{{ connectionLabel }}</el-tag>
        <el-tooltip :content="pausedView ? '继续视图' : '暂停视图'"
          ><el-button
            text
            :icon="pausedView ? Play : Pause"
            :aria-label="pausedView ? '继续视图' : '暂停视图'"
            @click="toggleView"
        /></el-tooltip>
        <el-tooltip :content="follow ? '正在跟随最新日志' : '跟随最新日志'"
          ><el-button
            text
            :icon="LocateFixed"
            aria-label="跟随最新日志"
            :type="follow ? 'primary' : 'default'"
            @click="followLatest"
        /></el-tooltip>
        <el-tooltip content="清空本地视图"
          ><el-button
            text
            :icon="Trash2"
            aria-label="清空本地视图"
            @click="clearView"
        /></el-tooltip>
        <el-tooltip content="减小字号"><el-button text :icon="AArrowDown" aria-label="减小字号" :disabled="fontSize <= 10" @click="fontSize -= 1" /></el-tooltip>
        <el-tooltip content="增大字号"><el-button text :icon="AArrowUp" aria-label="增大字号" :disabled="fontSize >= 18" @click="fontSize += 1" /></el-tooltip>
        <el-tooltip content="查找"><el-button text :icon="Search" aria-label="查找日志" :type="findOpen ? 'primary' : 'default'" @click="findOpen = true" /></el-tooltip>
      </div>
    </div>
    <LogFindBar v-if="findOpen" v-model="findQuery" :current="matches.length ? activeMatchIndex + 1 : 0" :total="matches.length" :truncated="matchesTruncated" @previous="locate(-1)" @next="locate(1)" @close="closeFind" />
    <p v-if="gaps || omitted || missingRanges.length" class="log-gap">
      <span v-if="gaps">检测到 {{ gaps }} 个传输缺口。</span>
      <span v-if="omitted">本地内容预算已移出 {{ omitted }} 行较早日志。</span>
      <span v-if="!gaps && !omitted">有日志已移出本地视图。</span>
      <el-button :icon="FileSearch" @click="rangesOpen = true">查看省略范围</el-button>
      <el-button :icon="FileSearch" @click="emit('history')">查看原始日志</el-button>
    </p>
    <div ref="consoleRef" class="log-console virtual-log terminal-console" :style="{ fontSize: `${fontSize}px` }" @scroll="onScroll">
      <div :style="topSpacer" />
      <div
        v-for="(line, index) in visible"
        :key="first + index"
        class="log-line"
      >
        <LogText :text="line" :query="findQuery" :active-start="activeMatch?.line === first + index ? activeMatch.start : undefined" />
      </div>
      <div :style="bottomSpacer" />
    </div>
    <div class="manual-command">
      <div class="command-entry">
        <el-input ref="commandInput" v-model="command" :disabled="!props.canSend || Boolean(taskState?.deletedAt || taskState?.resourceDeleted) || sending" placeholder="输入手工命令" aria-label="输入手工命令" @focus="loadCommonCommands" @input="commandHistoryIndex = -1" @compositionstart="composing = true" @compositionend="composing = false" @keydown="onCommandKeydown" />
        <div v-if="command.trim() && commandCandidates.length" class="command-suggestions" role="listbox">
          <button v-for="item in commandCandidates" :key="item.command" type="button" role="option" @click="selectCommandCandidate(item.command)"><span>{{ item.command }}</span><small v-if="item.description">{{ item.description }}</small></button>
        </div>
      </div>
      <el-button v-if="props.canSend" type="primary" :icon="Send" :loading="sending" :disabled="Boolean(taskState?.deletedAt || taskState?.resourceDeleted) || sending || !command.trim() || (taskState?.commandBlocked && command.trim() !== 'debug')" @click="send">发送</el-button>
    </div>
    <LiveLogRanges v-model="rangesOpen" :task-id="props.taskId" :ranges="missingRanges" :dropped-count="droppedRangeCount" @history="emit('history')" />
  </section>
</template>
<style scoped>
.runtime-terminal { display: flex; flex: 1 1 auto; flex-direction: column; height: min(680px, 70dvh); min-height: 360px; padding: 8px 0 0; border-top: 0; }
.runtime-heading { flex: 0 0 auto; margin-bottom: 0; }
.runtime-heading h2 { font-size: 13px; }
.log-tools { display: flex; align-items: center; gap: 2px; }
.log-gap { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.log-gap .el-button + .el-button { margin-left: 0; }
.terminal-console { flex: 1 1 auto; min-height: 0; height: auto; margin: 8px 0; padding: 4px 0; border-radius: 3px; background: #151719; border-color: #30353b; color: #dce1e6; }
.manual-command { flex: 0 0 auto; align-items: flex-start; min-width: 0; }
.command-entry { position: relative; flex: 1; min-width: 0; }
.command-suggestions { position: relative; margin-top: 2px; max-height: 120px; overflow: auto; border: 1px solid #3c5148; background: #17221e; }
.command-suggestions button { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; width: 100%; padding: 5px 8px; border: 0; background: transparent; color: #d6e6de; font: 12px ui-monospace, SFMono-Regular, Menlo, monospace; text-align: left; }.command-suggestions span, .command-suggestions small { min-width: 0; overflow-wrap: anywhere; }.command-suggestions small { color: #9dafa8; font: 12px system-ui, sans-serif; }
.command-suggestions button:hover, .command-suggestions button:focus-visible { background: #294237; outline: none; }
.log-tools { flex-wrap: wrap; }
.log-tools .el-button + .el-button { margin-left: 0; }
@media (max-width: 520px) {
  .runtime-heading { gap: 4px; }
  .log-tools { width: 100%; }
  .log-tools .el-button { padding: 7px; }
}
</style>

<style>
/* 通知挂载在body上，独立约束窄屏宽度和长诊断正文，不能挤压实时日志布局。 */
.live-debug-notification { width: min(440px, calc(100vw - 32px)); box-sizing: border-box; }
.live-debug-notification .el-notification__group { min-width: 0; }
.live-debug-notification .el-notification__title { padding-right: 16px; overflow-wrap: anywhere; }
.live-debug-notification .el-notification__content { max-height: min(240px, 40dvh); overflow: auto; text-align: left; overflow-wrap: anywhere; }
</style>
