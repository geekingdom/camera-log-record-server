<script setup lang="ts">
// 任务列表负责生命周期按钮的可用性与同任务防重复提交，不持有任务详情状态。
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import { CirclePause, CirclePlay, CircleStop, Edit3, Info, RotateCcw, Trash2 } from "lucide-vue-next";
import { ElMessage } from "element-plus";
import { vViewportTableScroll } from "../../shared/viewportTableScroll";
import { api } from "../../shared/api";
import { confirmAction } from "../../shared/confirm";
import type { Task } from "../../shared/types";
import AsyncView from "../../shared/AsyncView.vue";
import { applicableTaskActions, availableTaskActions, type TaskAction } from "./taskActions";
import { taskRuntimeStatusHint, taskRuntimeStatusLabel, taskStatusTone } from "./taskStatus";
import { canManageSharedResourceRecord } from "../../shared/ownership";
import { runSequentially, type BulkOperationEntry } from "../../shared/bulkOperations";
import CreatorFilter from "../../shared/CreatorFilter.vue";
import BlockedRestartDialog from "./BlockedRestartDialog.vue";
import { sshTargetLabel } from "./sshTarget";

const loadTaskDiagnostics = () => import("./TaskDiagnostics.vue");

const props = defineProps<{ items: Task[]; loading: boolean; canWrite?: boolean; canControl?: boolean; permissionsExpired?: boolean; userId?: string; isAdmin?: boolean; createdBy?: string; showAll?: boolean; onlyMine?: boolean; includeDeleted?: boolean; selectionKey?: string }>();
const emit = defineEmits<{ edit: [Task]; view: [Task]; changed: []; filters: [filters: { createdBy: string; showAll: boolean; onlyMine: boolean; includeDeleted: boolean }]; sort: [sort: { sortBy?: string; sortOrder?: "asc" | "desc" }] }>();
const pendingIds = ref(new Set<string>());
const diagnosticId = ref<string>();
const diagnosticsOpen = ref(false);
const blockedRestartTask = ref<Task>();
const selected = ref<Task[]>([]), selectedIds = ref(new Set<string>()), applying = ref(false), deleting = ref(false), results = ref<BulkOperationEntry[]>([]), deleteResults = ref<BulkOperationEntry[]>([]);
const table = ref<{ clearSelection: () => void; toggleRowSelection: (row: Task, selected?: boolean) => void }>();
let pageGeneration = 0, selectionGeneration = 0, mounted = true, restoringSelection = false;
// 轮询替换任务对象后仍按 ID 选择新快照，不保留打开弹窗时的过期错误。
const diagnosticTask = computed(() => props.items.find(task => task.id === diagnosticId.value));
function showDiagnostics(task: Task) {
  diagnosticId.value = task.id;
  diagnosticsOpen.value = true;
}
const desiredLabels: Record<string, string> = {
  STOPPED: "停止",
  RUNNING: "运行",
  PAUSED: "暂停",
  WAITING_DEVICE: "等待设备",
};
const protocolLabels: Record<string, string> = {
  SSH: "SSH",
  TELNET_DEVICE: "Telnet 设备",
  TELNET_SERIAL: "Telnet 串口",
};
const taskActions: TaskAction[] = ["start", "reschedule", "restart", "stop", "pause", "resume"];

function label(value: string | undefined, labels: Record<string, string>) {
  return labels[value ?? ""] ?? value ?? "未知";
}
function busy(task: Task) {
  return pendingIds.value.has(task.id);
}
function owns(task: Task) { return props.permissionsExpired ? task.createdBy === props.userId : canManageSharedResourceRecord(props.userId, props.isAdmin, task.createdBy, task.resourceSharedUserIds); }
function canEdit(task: Task) { return Boolean(owns(task) && (props.canWrite || props.permissionsExpired)); }
function canDelete(task: Task) { return Boolean(canEdit(task) && (props.canControl || props.permissionsExpired)); }
function showsAction(task: Task, action: TaskAction) {
  return !task.resourceDeleted && availableTaskActions(task).includes(action);
}
function selectable(task?: Task) { return Boolean(task && !task.deletedAt && !task.resourceDeleted && props.canControl && owns(task)); }
function batchDeletable(task?: Task) { return Boolean(selectable(task) && props.canWrite && task?.version != null); }
const deletableSelected = computed(() => selected.value.filter(batchDeletable));
function clearSelection() { selectionGeneration += 1; selected.value = []; selectedIds.value = new Set(); table.value?.clearSelection(); }
function replaceSelection(items: Task[]) {
  const next = items.filter(selectable);
  selected.value = next;
  selectedIds.value = new Set(next.map(item => item.id));
  selectionGeneration += 1;
}
function sameSelectedIds(ids: Set<string>, items: Task[]) {
  return ids.size === items.length && items.every(item => ids.has(item.id));
}
function updateSelection(items: Task[]) {
  if (restoringSelection) return;
  const next = items.filter(selectable);
  // 自动替换 data 时 Element Plus 可能先报告空选择；显式 select/select-all
  // 会直接走 updateExplicitSelection，因此这里不能将刷新过程误判为用户取消。
  if (!next.length && selectedIds.value.size) return;
  replaceSelection(next);
}
function updateExplicitSelection(items: Task[]) {
  if (!restoringSelection) replaceSelection(items);
}
// 自动刷新可替换或删除当前页对象；只有真实查询上下文变化才失效用户选择。下方
// watcher 会按 ID 绑定最新行版本，删除或失权对象自然不再参与批量操作。
watch(() => props.selectionKey, () => { pageGeneration += 1; clearSelection(); });
async function reconcileSelection(items: Task[]) {
  const ids = new Set(selectedIds.value);
  const current = items.filter(item => ids.has(item.id) && selectable(item));
  if (current.length === selected.value.length && current.every((item, index) => item === selected.value[index])) return;
  selected.value = current;
  selectedIds.value = new Set(current.map(item => item.id));
  const restoreGeneration = selectionGeneration;
  await nextTick();
  if (restoreGeneration !== selectionGeneration || !sameSelectedIds(selectedIds.value, current)) return;
  restoringSelection = true;
  current.forEach(item => table.value?.toggleRowSelection(item, true));
  await nextTick();
  setTimeout(() => { restoringSelection = false; }, 0);
}
watch(() => props.items, items => {
  void reconcileSelection(items);
});
watch(
  () => [props.userId, props.isAdmin, props.canWrite, props.canControl, props.permissionsExpired],
  () => { void reconcileSelection(props.items); },
);
function applicable(action: TaskAction) { return applicableTaskActions(selected.value, action); }
function actionLabel(action: TaskAction) { return ({ start: "启动", reschedule: "重新调度", restart: "重新启动", stop: "停止", pause: "暂停", resume: "继续" } as const)[action]; }
function openBlockedRestart(task: Task) {
  if (!props.canControl || !owns(task) || busy(task) || !showsAction(task, "restart")) return;
  blockedRestartTask.value = task;
}
async function applySelected(action: TaskAction) {
  if (applying.value || deleting.value || !selected.value.length) return;
  const generation = pageGeneration;
  const classified = applicable(action);
  if (!classified.applicable.length) return ElMessage.warning(`已选任务中没有可${actionLabel(action)}的任务，已跳过 ${classified.skipped.length} 项`);
  const frozenApplicable = classified.applicable.map(({ id, name, version }) => ({ id, name, version }));
  const frozenSkipped = classified.skipped.map(({ id, name }) => ({ id, name }));
  if (!await confirmAction(`将提交${actionLabel(action)}请求：适用 ${frozenApplicable.length} 项，跳过 ${frozenSkipped.length} 项。任务状态会由节点异步完成。`, "确认批量任务操作")) return;
  if (!mounted || pageGeneration !== generation) return;
  applying.value = true; results.value = [];
  const skipped = frozenSkipped.map(item => ({ ...item, status: "skipped" as const }));
  const submitted = await runSequentially(frozenApplicable, async (id) => {
    if (action === "restart") await api.restartBlocked(id);
    else if (action === "reschedule") await api.reschedule(id);
    else await api.operation(id, action);
  }, {
    shouldContinue: () => mounted && pageGeneration === generation,
    onProgress: entries => { results.value = [...skipped, ...entries]; },
  });
  results.value = [...skipped, ...submitted]; applying.value = false;
  const retained = new Set(results.value.filter(item => item.status !== "success").map(item => item.id));
  selected.value = props.items.filter(item => retained.has(item.id) && selectable(item));
  selectedIds.value = new Set(selected.value.map(item => item.id));
  await nextTick(); table.value?.clearSelection(); selected.value.forEach(item => table.value?.toggleRowSelection(item, true));
  if (submitted.some(item => item.status === "success")) emit("changed");
}
function matchesSelection(snapshot: Array<Pick<Task, "id" | "version">>) {
  return snapshot.length === selected.value.length
    && snapshot.every((item, index) => item.id === selected.value[index]?.id && item.version === selected.value[index]?.version);
}
function deleteSnapshotAllowed(snapshot: Array<Pick<Task, "id" | "version">>) {
  return Boolean(props.canWrite && props.canControl && matchesSelection(snapshot)
    && selected.value.every(batchDeletable));
}
function pendingDeletionStillAllowed(item: Pick<Task, "id" | "version">) {
  return Boolean(props.canWrite && props.canControl && selected.value.some(task =>
    task.id === item.id && task.version === item.version && batchDeletable(task),
  ));
}
// 确认框开启后仍复核选中快照，防止筛选、轮询或用户改选后删除已确认但已过期的任务集合。
async function removeSelected() {
  if (deleting.value || applying.value || !deletableSelected.value.length) return;
  const generation = pageGeneration;
  const selectionRevision = selectionGeneration;
  const selectionSnapshot = selected.value.map(({ id, version }) => ({ id, version }));
  const current = deletableSelected.value.map(({ id, name, version }) => ({ id, name, version }));
  const names = current.map(item => `“${item.name}”`).join("、");
  if (!await confirmAction(`确认删除 ${current.length} 个采集任务：${names}？任务将停止采集并从默认列表隐藏。已有日志及下载文件仍按原保留期保留，已分享的下载链接不因删除任务而失效。`, "确认批量删除采集任务")) return;
  if (!mounted || pageGeneration !== generation || !deleteSnapshotAllowed(selectionSnapshot)) return;
  deleting.value = true;
  deleteResults.value = [];
  const submitted = await runSequentially(current, async (id, version) => {
    await api.deleteTask(id, version);
  }, {
    shouldContinue: item => mounted && pageGeneration === generation
      && selectionGeneration === selectionRevision && pendingDeletionStillAllowed(item),
    onProgress: entries => { deleteResults.value = entries; },
  });
  deleteResults.value = submitted;
  deleting.value = false;
  const retained = new Set(submitted.filter(item => item.status !== "success").map(item => item.id));
  selected.value = props.items.filter(item => retained.has(item.id) && batchDeletable(item));
  selectedIds.value = new Set(selected.value.map(item => item.id));
  await nextTick();
  table.value?.clearSelection();
  selected.value.forEach(item => table.value?.toggleRowSelection(item, true));
  if (submitted.some(item => item.status === "success")) emit("changed");
}
function applyFilters(change: Partial<{ createdBy: string; showAll: boolean; onlyMine: boolean; includeDeleted: boolean }>) { emit("filters", { createdBy: props.createdBy || "", showAll: Boolean(props.showAll), onlyMine: Boolean(props.onlyMine), includeDeleted: Boolean(props.includeDeleted), ...change }); }
function changeSort({ prop, order }: { prop: string; order: "ascending" | "descending" | null }) {
  emit("sort", { sortBy: order ? prop : undefined, sortOrder: order === "ascending" ? "asc" : order === "descending" ? "desc" : undefined });
}
onBeforeUnmount(() => { mounted = false; pageGeneration += 1; });
// pendingIds 以任务 ID 隔离，避免某一行提交操作时误禁用其它任务。
async function state(
  task: Task,
  action: "start" | "reschedule" | "stop" | "pause" | "resume",
) {
  if (!props.canControl || deleting.value || !owns(task) || busy(task)) return;
  const label = actionLabel(action);
  const detail = action === "reschedule" ? "将保留原有定时命令预算，只重新提交等待调度的运行意图" : "";
  if (!await confirmAction(`确认${label}任务“${task.name}”吗？${detail}`, "确认任务操作")) return;
  pendingIds.value = new Set(pendingIds.value).add(task.id);
  try {
    if (action === "reschedule") await api.reschedule(task.id);
    else await api.operation(task.id, action);
    ElMessage.success(`${task.name} 操作请求已提交`);
    emit("changed");
  } catch (error) {
    const message = error instanceof Error ? error.message : "操作失败";
    ElMessage.error(`${message}（任务 ID: ${task.id}）`);
  } finally {
    const next = new Set(pendingIds.value);
    next.delete(task.id);
    pendingIds.value = next;
  }
}
// 删除提交绑定已确认的任务版本，轮询不会改变用户确认的目标。
async function remove(task: Task) {
  if (!canDelete(task) || deleting.value || task.deletedAt || task.resourceDeleted || busy(task) || task.version == null) return;
  const { id, name, version } = task;
  if (!await confirmAction(`确认删除任务“${name}”吗？任务将停止采集并从默认列表隐藏。已有日志及下载文件仍按原保留期保留，已分享的下载链接不因删除任务而失效。`, "确认删除采集任务")) return;
  if (!mounted || busy(task)) return;
  pendingIds.value = new Set(pendingIds.value).add(id);
  try {
    await api.deleteTask(id, version);
    ElMessage.success(`任务“${name}”已删除，日志继续按保留期保存`);
    emit("changed");
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : "删除任务失败");
  } finally {
    const next = new Set(pendingIds.value); next.delete(id); pendingIds.value = next;
  }
}
const rows = computed(() => props.items);
</script>

<template>
  <div class="table-actions"><CreatorFilter v-if="props.showAll" :model-value="props.createdBy || ''" @change="(value: string) => applyFilters({ createdBy: value })" /><el-checkbox :model-value="Boolean(props.showAll)" @change="(value: boolean | string | number) => applyFilters({ showAll: Boolean(value), onlyMine: !Boolean(value), createdBy: '' })">查看全部</el-checkbox><el-checkbox :model-value="Boolean(props.onlyMine)" @change="(value: boolean | string | number) => applyFilters({ onlyMine: Boolean(value), showAll: !Boolean(value), createdBy: '' })">仅查看自己</el-checkbox><el-checkbox :model-value="Boolean(props.includeDeleted)" @change="(value: boolean | string | number) => applyFilters({ includeDeleted: Boolean(value) })">包含已删除任务</el-checkbox><el-button v-for="action in taskActions" :key="action" :disabled="!selected.length || applying || deleting" :loading="applying" @click="applySelected(action)">批量{{ actionLabel(action) }} ({{ applicable(action).applicable.length }}/{{ selected.length }})</el-button><el-button type="danger" :icon="Trash2" :disabled="!deletableSelected.length || applying || deleting" :loading="deleting" @click="removeSelected">删除已选 {{ deletableSelected.length ? `(${deletableSelected.length})` : "" }}</el-button></div>
  <div v-if="results.length" class="bulk-operation-result" aria-live="polite"><p>已提交 {{ results.filter(item => item.status === 'success').length }} 项控制请求；失败 {{ results.filter(item => item.status === 'error').length }} 项；跳过 {{ results.filter(item => item.status === 'skipped').length }} 项。</p><ul><li v-for="item in results" :key="item.id">{{ item.name }}：{{ item.status === 'success' ? '已提交控制请求' : item.status === 'error' ? `失败${item.error ? `（${item.error}）` : ''}` : '跳过' }}</li></ul></div>
  <div v-if="deleteResults.length" class="bulk-delete-result" aria-live="polite"><p>已删除 {{ deleteResults.filter(item => item.status === 'success').length }} 项；失败 {{ deleteResults.filter(item => item.status === 'error').length }} 项；未执行 {{ deleteResults.filter(item => item.status === 'skipped').length }} 项。</p><ul><li v-for="item in deleteResults" :key="item.id">{{ item.name }}：{{ item.status === 'success' ? '已删除，日志按保留期保存' : item.status === 'error' ? `删除失败${item.error ? `（${item.error}）` : ''}` : '未执行' }}</li></ul></div>
  <el-table
    v-viewport-table-scroll ref="table"
    scrollbar-always-on
    v-loading="props.loading"
    :data="rows"
    row-key="id"
    reserve-selection
    @select="updateExplicitSelection"
    @select-all="updateExplicitSelection"
    @selection-change="updateSelection"
    @sort-change="changeSort"
    class="data-table"
    empty-text="暂无任务"
  >
    <el-table-column type="selection" width="48" :selectable="selectable" />
    <el-table-column label="任务" prop="name" sortable="custom" min-width="220"
      ><template #default="{ row }"
        ><button class="task-name" @click="emit('view', row)" :aria-label="`查看实时打印 · ${row.name}`">{{ row.name }}</button>
        <small class="task-id">ID: {{ row.id }}</small></template
      ></el-table-column
    >
    <el-table-column label="创建人" min-width="130"><template #default="{ row }">{{ row.createdByName || row.createdBy || "未知" }}</template></el-table-column>
    <el-table-column label="连接" prop="connection" sortable="custom" min-width="200"
      ><template #default="{ row }"
        ><el-tag size="small" effect="plain">{{
          protocolLabels[row.protocol] ?? row.protocol
        }}<template v-if="row.protocol === 'SSH'"> · {{ sshTargetLabel(row.sshTarget) }}</template></el-tag
        ><span class="connection-address"
          >{{ row.ip }}:{{ row.port }}</span
        ></template
      ></el-table-column
    >
    <el-table-column label="状态" prop="status" sortable="custom" width="120"
      ><template #default="{ row }"
        ><el-tooltip :disabled="!taskRuntimeStatusHint(row)" :content="taskRuntimeStatusHint(row)"
          ><el-tag
            size="small"
            :type="row.deletedAt ? 'info' : taskStatusTone(row.status)"
            >{{ row.deletedAt ? "已删除" : taskRuntimeStatusLabel(row) }}</el-tag
          ></el-tooltip
        ></template
      ></el-table-column
    >
    <el-table-column label="期望状态" prop="desiredState" sortable="custom" width="120"
      ><template #default="{ row }">{{
        label(row.desiredState, desiredLabels)
      }}</template></el-table-column
    >
    <el-table-column label="创建时间" prop="createdAt" sortable="custom" min-width="180"><template #default="{ row }">{{ row.createdAt ? new Date(row.createdAt).toLocaleString('zh-CN', { hour12: false, timeZone: 'Asia/Shanghai' }) : '-' }}</template></el-table-column>
    <el-table-column v-if="props.includeDeleted" label="任务删除时间" min-width="180"><template #default="{ row }">{{ row.deletedAt ? new Date(row.deletedAt).toLocaleString('zh-CN', { hour12: false, timeZone: 'Asia/Shanghai' }) : '-' }}</template></el-table-column>
    <el-table-column label="资源删除时间" prop="resourceDeletedAt" sortable="custom" min-width="180"><template #default="{ row }">{{ row.resourceDeletedAt ? new Date(row.resourceDeletedAt).toLocaleString('zh-CN', { hour12: false, timeZone: 'Asia/Shanghai' }) : '-' }}</template></el-table-column>
    <el-table-column label="备注" prop="description" min-width="240" show-overflow-tooltip><template #default="{ row }">{{ row.description || "-" }}</template></el-table-column>
    <el-table-column label="操作" width="250" fixed="right"
      ><template #default="{ row }">
        <el-tooltip v-if="canDelete(row) && !row.deletedAt && !row.resourceDeleted" content="删除任务，保留历史日志"><el-button text type="danger" :icon="Trash2" aria-label="删除采集任务" :disabled="busy(row) || deleting || applying || row.version == null" @click="remove(row)" /></el-tooltip>
        <el-tooltip :content="`查看任务状态 · ID: ${row.id}`">
          <el-button text :icon="Info" aria-label="查看任务状态" @click="showDiagnostics(row)" />
        </el-tooltip>
        <el-tooltip v-if="canEdit(row) && !row.resourceDeleted && !row.deletedAt" :content="`编辑任务 · ID: ${row.id}`"
          ><el-button
            text
            :icon="Edit3"
            aria-label="编辑任务"
            :disabled="busy(row)"
            @click="emit('edit', row)"
        /></el-tooltip>
        <el-tooltip v-if="props.canControl && owns(row) && showsAction(row, 'start')" :content="`启动任务 · ID: ${row.id}`"
          ><el-button
            text
            type="success"
            :icon="CirclePlay"
            aria-label="启动任务"
            :disabled="busy(row)"
            @click="state(row, 'start')"
        /></el-tooltip>
        <el-tooltip v-if="props.canControl && owns(row) && showsAction(row, 'reschedule')" content="等待调度：保留原有命令预算并重新提交调度"
          ><el-button
            text
            type="warning"
            :icon="RotateCcw"
            aria-label="重新调度任务"
            :disabled="busy(row)"
            @click="state(row, 'reschedule')"
        /></el-tooltip>
        <el-tooltip v-if="props.canControl && owns(row) && showsAction(row, 'restart')" :content="`重新启动任务 · ID: ${row.id}`"
          ><el-button
            text
            type="warning"
            :icon="RotateCcw"
            aria-label="重新启动任务"
            :disabled="busy(row)"
            @click="openBlockedRestart(row)"
        /></el-tooltip>
        <el-tooltip v-if="props.canControl && owns(row) && showsAction(row, 'stop')" :content="`停止任务 · ID: ${row.id}`"
          ><el-button
            text
            type="danger"
            :icon="CircleStop"
            aria-label="停止任务"
            :disabled="busy(row)"
            @click="state(row, 'stop')"
        /></el-tooltip>
        <el-tooltip v-if="props.canControl && owns(row) && showsAction(row, 'pause')" :content="`暂停任务 · ID: ${row.id}`"
          ><el-button
            text
            :icon="CirclePause"
            aria-label="暂停任务"
            :disabled="busy(row)"
            @click="state(row, 'pause')"
        /></el-tooltip>
        <el-tooltip v-if="props.canControl && owns(row) && showsAction(row, 'resume')" :content="`继续任务 · ID: ${row.id}`"
          ><el-button
            text
            :icon="CirclePlay"
            aria-label="继续任务"
            :disabled="busy(row)"
            @click="state(row, 'resume')"
        /></el-tooltip> </template
    ></el-table-column>
  </el-table>
  <AsyncView
    v-if="diagnosticsOpen"
    overlay
    :loader="loadTaskDiagnostics"
    :component-props="{ modelValue: diagnosticsOpen, task: diagnosticTask }"
    :listeners="{ 'update:modelValue': (value: boolean) => diagnosticsOpen = value }"
  />
  <BlockedRestartDialog
    v-if="blockedRestartTask"
    v-model="blockedRestartTask"
    :is-admin="props.isAdmin"
    @submitted="emit('changed')"
  />
</template>
