<script setup lang="ts">
// 资源是设备身份入口；软删除后仍可进入所属任务查询和下载历史日志。
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import { Activity, Archive, ChartLine, Edit3, Eye, FileArchive, History, KeyRound, Network, Plus, Search, Server, Trash2 } from "lucide-vue-next";
import { vViewportTableScroll } from "../../shared/viewportTableScroll";
import { api } from "../../shared/api";
import { requireAdmissionAvailability } from "../../shared/admission";
import { confirmAction } from "../../shared/confirm";
import type { Resource, ResourceKind, ResourceMonitorState } from "../../shared/types";
import AsyncView from "../../shared/AsyncView.vue";
import { canManageOwnedRecord, canManageSharedResourceRecord } from "../../shared/ownership";
import type { BulkOperationEntry } from "../../shared/bulkOperations";
import CreatorFilter from "../../shared/CreatorFilter.vue";
import ResourceBatchDelete from "./ResourceBatchDelete.vue";

const loadResourceEditor = () => import("./ResourceEditor.vue");
const loadCoredumpFiles = () => import("../coredumps/CoredumpFiles.vue");
const loadAuthenticationRecords = () => import("./AuthenticationRecordsDialog.vue");
const loadResourceMetrics = () => import("./ResourceMetricsDialog.vue");

const emit = defineEmits<{ tasks: [Resource]; createTask: [Resource] }>();
const props = defineProps<{ canWrite?: boolean; canCreate?: boolean; canCreateTask?: boolean; canControl?: boolean; permissionsExpired?: boolean; userId?: string; isAdmin?: boolean }>();
const resources = ref<Resource[]>([]); const total = ref(0); const page = ref(1); const search = ref(""); const kind = ref<ResourceKind | undefined>();
const model = ref("");
const subSerialNumber = ref("");
// 空值表示不限制；字符串保留 API 布尔查询的 true/false 原值。
const hasCoredumps = ref<"true" | "false" | undefined>();
const loading = ref(false); const editorOpen = ref(false); let generation = 0;
let createGeneration = 0;
const refreshError = ref("");
let hasLoaded = false;
let activeLoad: { key: string; controller: AbortController; promise: Promise<void> } | undefined;
const coredumpOpen = ref(false), coredumpResource = ref<Resource>();
const authenticationRecordsOpen = ref(false), authenticationRecordsResource = ref<Resource>();
const metricsOpen = ref(false), metricsResource = ref<Resource>();
const includeDeleted = ref(false), selectedResource = ref<Resource>(), lastLoadedAt = ref("");
const showAll = ref(true);
const onlyMine = ref(false);
const createdBy = ref("");
const sortBy = ref<string>();
const sortOrder = ref<"asc" | "desc">();
const deleting = ref(new Set<string>());
const authenticating = ref(new Set<string>());
const selected = ref<Resource[]>([]);
const selectedIds = ref(new Set<string>());
const batchDeleting = ref(false);
const selectionGeneration = ref(0);
const table = ref<{ clearSelection: () => void; toggleRowSelection: (row: Resource, selected?: boolean) => void }>();
let restoringSelection = false;
const narrowViewport = ref(false);
const narrowViewportQuery = window.matchMedia("(max-width: 767px)");
function syncViewport(event?: MediaQueryListEvent) {
  // 窄屏不固定操作列，避免固定列覆盖资源身份和网络地址。
  narrowViewport.value = event?.matches ?? narrowViewportQuery.matches;
}
const labels: Record<ResourceKind, string> = { HIKVISION_NETWORK: "海康网络设备", SERIAL_SERVER: "串口服务器" };
function kindLabel(value: ResourceKind) { return labels[value]; }
function kindIcon(value: ResourceKind) { return value === "HIKVISION_NETWORK" ? Network : Server; }
const networkCount = computed(() => resources.value.filter(resource => resource.kind === "HIKVISION_NETWORK").length);
const serialServerCount = computed(() => resources.value.filter(resource => resource.kind === "SERIAL_SERVER").length);
const deletedOnPage = computed(() => resources.value.filter(resource => resource.deletedAt).length);
function load(quiet = false, force = false): Promise<void> {
  const filters = {
      search: search.value.trim() || undefined,
      model: model.value.trim() || undefined,
      subSerialNumber: subSerialNumber.value.trim() || undefined,
      kind: kind.value,
      hasCoredumps: hasCoredumps.value,
      includeDeleted: includeDeleted.value ? "true" : undefined,
      createdBy: showAll.value ? createdBy.value || undefined : undefined,
      mine: onlyMine.value ? ("true" as const) : undefined,
      sortBy: sortBy.value,
      sortOrder: sortOrder.value,
  };
  const key = JSON.stringify({ page: page.value, filters });
  // 同一快照共享读取；筛选变化时取消旧请求，旧响应不能回写当前列表。
  if (!force && activeLoad?.key === key) return activeLoad.promise;
  activeLoad?.controller.abort();
  const controller = new AbortController();
  const current = ++generation;
  const showLoading = !quiet || !hasLoaded;
  if (showLoading) loading.value = true;
  refreshError.value = "";
  const pending = (async () => {
    try {
      const data = await api.resources(page.value, 20, filters, controller.signal);
      if (current !== generation) return;
      resources.value = data.items;
      total.value = data.total;
      hasLoaded = true;
      lastLoadedAt.value = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    } catch (error) {
      if (current !== generation || controller.signal.aborted) return;
      const message = error instanceof Error ? error.message : "读取资源失败";
      if (quiet && hasLoaded) refreshError.value = `后台更新失败：${message}，当前列表保持不变`;
      else ElMessage.error(message);
    }
    finally {
      if (current === generation) loading.value = false;
      if (activeLoad?.controller === controller) activeLoad = undefined;
    }
  })();
  activeLoad = { key, controller, promise: pending };
  return pending;
}
function clearSelection(invalidate = false) {
  if (invalidate) selectionGeneration.value += 1;
  selected.value = []; selectedIds.value = new Set(); table.value?.clearSelection();
}
function filter() { clearSelection(true); if (page.value === 1) void load(); else page.value = 1; }
function changeSort({ prop, order }: { prop: string; order: "ascending" | "descending" | null }) {
  sortBy.value = order ? prop : undefined;
  sortOrder.value = order === "ascending" ? "asc" : order === "descending" ? "desc" : undefined;
  filter();
}
function changeScope(value: boolean | string | number) {
  showAll.value = Boolean(value);
  onlyMine.value = !showAll.value;
  createdBy.value = "";
  filter();
}
function changeOnlyMine(value: boolean | string | number) {
  onlyMine.value = Boolean(value);
  showAll.value = !onlyMine.value;
  createdBy.value = "";
  filter();
}
function formatDate(value?: string | null) {
  return value ? new Date(value).toLocaleString("zh-CN", { hour12: false, timeZone: "Asia/Shanghai" }) : "-";
}
function healthLabel(value?: Resource["healthStatus"]) {
  return ({ ONLINE: "当前连通", AUTH_FAILED: "HTTP 凭据失效", OFFLINE: "设备离线", ERROR: "认证检查异常" }[value ?? ""] ?? "尚未检查");
}
function healthTone(value?: Resource["healthStatus"]) {
  return ({ ONLINE: "success", AUTH_FAILED: "danger", OFFLINE: "warning", ERROR: "danger" }[value ?? ""] ?? "info");
}
const monitorStateLabels: Record<string, string> = {
  DISABLED: "未启用", WAITING: "等待采集", CHECKING: "检查中", HEALTHY: "正常",
  FAILED: "异常", STALE: "已超时", PARTIAL: "部分异常", PENDING_CONFIRMATION: "待确认",
};
function monitorState(resource: Resource, field: "coredumpMonitorState" | "resourceMonitorState", enabled: "enableCoredumpMonitor" | "enableResourceMonitor"): ResourceMonitorState {
  // 支持 API 灰度升级：旧响应没有聚合状态时，只依据已保存开关说明尚待服务端确认，不伪造正常状态。
  return resource[field] ?? (resource[enabled] ? "PENDING_CONFIRMATION" : "DISABLED");
}
function monitorLabel(value: ResourceMonitorState) { return monitorStateLabels[value] ?? "待确认"; }
function monitorTone(value: ResourceMonitorState) {
  return ({ DISABLED: "info", WAITING: "warning", CHECKING: "", HEALTHY: "success", FAILED: "danger", STALE: "warning", PARTIAL: "warning" }[value] ?? "info");
}
function coredumpMonitorReason(resource: Resource) {
  return monitorState(resource, "coredumpMonitorState", "enableCoredumpMonitor") === "FAILED"
    ? (resource.coredumpMonitorReason || "设备挂载检查失败") : "";
}
function owns(resource?: Resource) { return Boolean(resource && canManageOwnedRecord(props.userId, props.isAdmin, resource.createdBy)); }
function expiredOwn(resource?: Resource) { return Boolean(resource && props.permissionsExpired && resource.createdBy === props.userId); }
function permitted(resource?: Resource) { return Boolean(resource && (expiredOwn(resource) || (props.canWrite && canManageSharedResourceRecord(props.userId, props.isAdmin, resource.createdBy, resource.sharedUserIds)))); }
function canAuthenticate(resource?: Resource) {
  return Boolean(resource && resource.kind === "HIKVISION_NETWORK" && !resource.deletedAt && permitted(resource) && props.canControl);
}
function canDelete(resource?: Resource) { return Boolean(resource && !resource.deletedAt && owns(resource) && (expiredOwn(resource) || (props.canWrite && props.canControl))); }
function canBulkDelete(resource?: Resource) { return Boolean(!batchDeleting.value && canDelete(resource)); }
function replaceSelection(items: Resource[]) {
  const next = items.filter(canBulkDelete);
  selected.value = next;
  selectedIds.value = new Set(next.map(resource => resource.id));
  selectionGeneration.value += 1;
}
function sameSelectedIds(ids: Set<string>, items: Resource[]) {
  return ids.size === items.length && items.every(item => ids.has(item.id));
}
function updateSelection(items: Resource[]) {
  if (restoringSelection) return;
  const next = items.filter(canBulkDelete);
  // Element Plus 在替换 data 时可能先发出空选择；这不是用户取消，必须等待
  // 最新资源对象恢复后再更新，否则自动刷新会丢失批量选择。
  if (!next.length && selectedIds.value.size) return;
  replaceSelection(next);
}
// select/select-all 是表格复选框（含键盘激活）的明确用户意图；不能以整表
// pointerdown 推断操作，否则普通点击会污染下一次自动刷新产生的空选择事件。
function updateExplicitSelection(items: Resource[]) {
  if (!restoringSelection) replaceSelection(items);
}
function canCreateTask(resource: Resource) { return Boolean(props.canCreateTask && !resource.deletedAt); }
async function edit(resource?: Resource) {
  if (resource) {
    createGeneration += 1;
    if (!permitted(resource)) return;
  }
  if (!resource) {
    const current = ++createGeneration;
    try {
      await requireAdmissionAvailability();
    } catch (error) {
      if (current === createGeneration) ElMessage.warning(error instanceof Error ? error.message : "当前没有可接入的采集节点");
      return;
    }
    if (current !== createGeneration) return;
  }
  selectedResource.value = resource;
  editorOpen.value = true;
}
/**
 * 网络资源完成认证并创建成功后才在此询问是否继续建任务。权限仍以当前会话为准：
 * 取消只保留已创建资源；确认则复用资源列表的锁定入口，不能让新任务改绑其它资源。
 */
async function handleResourceSaved(created?: Resource) {
  await load(false, true);
  if (!created || created.kind !== "HIKVISION_NETWORK" || !canCreateTask(created)) return;
  if (!(await confirmAction(`海康网络资源“${created.name}”已保存并完成认证。现在为该资源新建采集任务吗？`, "新建采集任务"))) return;
  emit("createTask", created);
}
function viewCoredumps(resource: Resource) { coredumpResource.value = resource; coredumpOpen.value = true; }
function viewAuthenticationRecords(resource: Resource) { authenticationRecordsResource.value = resource; authenticationRecordsOpen.value = true; }
/** 资源列表已由读取权限过滤，趋势入口不要求资源配置写权限。 */
function viewMetrics(resource: Resource) { metricsResource.value = resource; metricsOpen.value = true; }
async function remove(resource: Resource) {
  if (!canDelete(resource)) return;
  if (batchDeleting.value || deleting.value.has(resource.id)) return;
  deleting.value = new Set(deleting.value).add(resource.id);
  try {
    const latest = await api.resource(resource.id);
    if (latest.deletedAt) { await load(false, true); return; }
    const count = latest.taskCount ?? 0, unsettled = latest.unsettledTaskCount ?? 0;
    const message = count
      ? `资源“${latest.name}”关联 ${count} 个采集任务，其中 ${unsettled} 个尚未收束。删除后将停止并软删除所有关联任务，已有日志文件保留，可继续查询和下载。确认删除？`
      : `确认删除资源“${latest.name}”？资源及关联任务将标记为已删除，已有日志文件保留。`;
    const ownerNotice = !props.isAdmin && count ? "关联任务若由其他用户创建，服务端将拒绝本次删除。" : "";
    if (!(await confirmAction(`${message}${ownerNotice}`, "确认删除设备资源"))) return;
    await api.deleteResource(latest.id, latest.version ?? 1);
    ElMessage.success("资源已标记删除，已有日志保留");
    await load(false, true);
  } catch (error) { ElMessage.error(error instanceof Error ? error.message : "删除资源失败"); }
  finally { const next = new Set(deleting.value); next.delete(resource.id); deleting.value = next; }
}
async function authenticate(resource: Resource) {
  if (!canAuthenticate(resource) || authenticating.value.has(resource.id)) return;
  if (!(await confirmAction(`确认立即认证设备资源“${resource.name}”？将使用已保存的 HTTP 凭据检查设备并更新认证状态；失败可能停止关联采集任务。`, "确认设备认证"))) return;
  authenticating.value = new Set(authenticating.value).add(resource.id);
  try {
    await api.authenticateSavedResource(resource.id);
    ElMessage.success(`设备资源“${resource.name}”认证成功`);
    await load(false, true);
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : "设备认证失败");
    // 手动认证失败同样由服务端更新健康状态与关联任务，列表必须立即反映最终状态。
    await load(false, true);
  } finally {
    const next = new Set(authenticating.value); next.delete(resource.id); authenticating.value = next;
  }
}
async function completeBatch(entries: BulkOperationEntry[]) {
  const failed = new Set(entries.filter(entry => entry.status !== "success").map(entry => entry.id));
  await load(false, true);
  selected.value = resources.value.filter(resource => failed.has(resource.id) && canBulkDelete(resource));
  selectedIds.value = new Set(selected.value.map(resource => resource.id));
  await nextTick();
  table.value?.clearSelection();
  selected.value.forEach(resource => table.value?.toggleRowSelection(resource, true));
}
async function reconcileSelection(items: Resource[], invalidate = false) {
  // 批量删除运行中仍须保留既有选择；canBulkDelete 会因运行态变为 false，
  // 这里只检查实际删除权限，避免一次普通轮询意外清空已冻结的提交范围。
  const current = items.filter(resource => selectedIds.value.has(resource.id) && canDelete(resource));
  if (current.length === selected.value.length && current.every((item, index) => item === selected.value[index])) return;
  selected.value = current;
  selectedIds.value = new Set(current.map(resource => resource.id));
  if (invalidate) selectionGeneration.value += 1;
  const restoreGeneration = selectionGeneration.value;
  await nextTick();
  // 筛选、分页或新的明确选择可在渲染批次之间发生。旧协程只能恢复仍属于
  // 同一选择代次且 ID 集合未变化的行，不能把旧查询的复选状态写回新页面。
  if (restoreGeneration !== selectionGeneration.value || !sameSelectedIds(selectedIds.value, current)) return;
  restoringSelection = true;
  table.value?.clearSelection();
  current.forEach(resource => table.value?.toggleRowSelection(resource, true));
  await nextTick();
  setTimeout(() => { restoringSelection = false; }, 0);
}
watch(resources, items => {
  void reconcileSelection(items);
});
// 权限和有效期由会话刷新异步下发，即使列表数据未换页，也必须立即剔除
// 失去批量删除资格的资源，避免确认框继续使用已失效的操作范围。
watch(
  () => [props.userId, props.isAdmin, props.canWrite, props.canControl, props.permissionsExpired],
  () => { void reconcileSelection(resources.value, true); },
);
watch(page, () => { clearSelection(true); void load(); });
watch(() => [props.userId, props.isAdmin], ([userId, isAdmin], previous) => {
  createGeneration += 1;
  if (previous && (userId !== previous[0] || isAdmin !== previous[1])) {
    showAll.value = true;
    onlyMine.value = false;
    createdBy.value = "";
    filter();
  }
});
onMounted(() => {
  syncViewport();
  narrowViewportQuery.addEventListener("change", syncViewport);
  void load();
});
onBeforeUnmount(() => {
  createGeneration += 1;
  generation += 1;
  activeLoad?.controller.abort();
  activeLoad = undefined;
  narrowViewportQuery.removeEventListener("change", syncViewport);
  clearSelection(true);
});
defineExpose({ reload: load });
</script>
<template>
  <section class="resource-summary" aria-label="设备资源概况">
    <div class="resource-summary-title"><span class="resource-summary-icon"><Server :size="20" /></span><div><h2>设备资源目录</h2><p>上次刷新 {{ lastLoadedAt || '--:--:--' }}<span v-if="refreshError" class="resource-refresh-error"> · {{ refreshError }}</span></p></div></div>
    <div class="resource-stat"><span>资源总数</span><strong>{{ total.toLocaleString() }}</strong><small>当前筛选</small></div>
    <div class="resource-stat"><span>本页网络设备</span><strong class="resource-stat-active">{{ networkCount.toLocaleString() }}</strong><small>当前页资源</small></div>
    <div class="resource-stat"><span>本页串口服务器</span><strong>{{ serialServerCount.toLocaleString() }}</strong><small>{{ deletedOnPage }} 项已删除</small></div>
  </section>
  <div class="resource-toolbar" role="search">
    <div class="resource-filter-fields">
    <el-input v-model="search" aria-label="搜索资源" placeholder="搜索名称或 IP" :prefix-icon="Search" clearable @keyup.enter="filter" />
    <el-input v-model="model" aria-label="设备型号" placeholder="设备型号" clearable maxlength="256" @clear="filter" @keyup.enter="filter" />
    <el-input v-model="subSerialNumber" aria-label="设备序列号" placeholder="设备序列号" clearable maxlength="256" @clear="filter" @keyup.enter="filter" />
    <el-select v-model="kind" aria-label="按资源类型筛选" clearable placeholder="全部资源" @change="filter"><el-option label="海康网络设备" value="HIKVISION_NETWORK" /><el-option label="串口服务器" value="SERIAL_SERVER" /></el-select>
    <el-select v-model="hasCoredumps" aria-label="按 coredump 文件筛选" clearable placeholder="Coredump 文件" @change="filter"><el-option label="存在文件" value="true" /><el-option label="无文件" value="false" /></el-select>
    <CreatorFilter v-if="showAll" v-model="createdBy" @change="filter" />
    </div>
    <div class="resource-toolbar-footer">
      <div class="resource-filter-options">
        <el-checkbox :model-value="showAll" @change="changeScope">查看全部</el-checkbox>
        <el-checkbox :model-value="onlyMine" @change="changeOnlyMine">仅查看自己</el-checkbox>
        <el-checkbox v-model="includeDeleted" @change="filter">包含已删除资源</el-checkbox>
      </div>
      <div class="resource-filter-actions">
        <el-button :icon="Search" @click="filter">筛选</el-button>
        <ResourceBatchDelete :items="selected" :disabled="batchDeleting" :selection-generation="selectionGeneration" @processing="batchDeleting = $event" @completed="completeBatch" />
        <el-button v-if="props.canCreate" type="primary" :icon="Plus" @click="edit()">新建资源</el-button>
      </div>
    </div>
  </div>
  <el-table v-viewport-table-scroll ref="table" row-key="id" reserve-selection :data="resources" v-loading="loading" scrollbar-always-on class="data-table resource-table" empty-text="暂无设备资源" @select="updateExplicitSelection" @select-all="updateExplicitSelection" @selection-change="updateSelection" @sort-change="changeSort">
    <el-table-column type="selection" width="48" :selectable="canBulkDelete" />
    <el-table-column label="资源身份" prop="identity" sortable="custom" min-width="250"><template #default="{ row }"><div class="resource-identity"><span class="resource-kind-icon" :class="row.kind === 'HIKVISION_NETWORK' ? 'network' : 'serial'"><component :is="kindIcon(row.kind)" :size="17" /></span><div><strong>{{ row.name }}</strong><div class="resource-type-line"><span>{{ kindLabel(row.kind) }}</span><el-tag v-if="row.deletedAt" type="info" size="small">已删除 · 日志保留</el-tag></div></div></div></template></el-table-column>
    <el-table-column label="网络地址" prop="ip" sortable="custom" min-width="165"><template #default="{ row }"><span class="resource-ip">{{ row.ip }}</span><small class="resource-subtle">{{ row.kind === 'HIKVISION_NETWORK' ? 'HTTP 设备入口' : 'Telnet 串口入口' }}</small></template></el-table-column>
    <el-table-column label="设备身份" prop="deviceIdentity" sortable="custom" min-width="270"><template #default="{ row }"><div class="resource-device-meta"><strong>{{ row.model || (row.kind === 'SERIAL_SERVER' ? '串口服务器' : '-') }}</strong><span>序列号 {{ row.subSerialNumber || '-' }}</span><span>软件 {{ row.softwareVersion || '-' }}</span></div></template></el-table-column>
    <el-table-column label="设备认证" prop="health" sortable="custom" min-width="175"><template #default="{ row }"><template v-if="row.kind === 'HIKVISION_NETWORK'"><el-tag :type="healthTone(row.healthStatus)" size="small">{{ healthLabel(row.healthStatus) }}</el-tag><small class="resource-subtle">检查 {{ formatDate(row.healthCheckedAt) }}</small></template><span v-else>-</span></template></el-table-column>
    <el-table-column label="任务" prop="tasks" sortable="custom" width="120" align="right"><template #default="{ row }"><div class="resource-task-count"><strong>{{ row.taskCount ?? 0 }}</strong><span><Activity :size="13" />{{ row.activeTaskCount ?? 0 }} 采集中</span></div></template></el-table-column>
    <el-table-column label="Coredump 挂载状态" min-width="145" align="center" header-align="center">
      <template #default="{ row }">
        <el-tooltip v-if="row.kind === 'HIKVISION_NETWORK'" :disabled="!coredumpMonitorReason(row)"
                    :content="coredumpMonitorReason(row)" :show-after="150">
          <el-tag :type="monitorTone(monitorState(row, 'coredumpMonitorState', 'enableCoredumpMonitor'))" size="small">
            {{ monitorLabel(monitorState(row, 'coredumpMonitorState', 'enableCoredumpMonitor')) }}
          </el-tag>
        </el-tooltip>
        <span v-else>-</span>
      </template>
    </el-table-column>
    <el-table-column label="CPU 与内存监控状态" min-width="155" align="center" header-align="center">
      <template #default="{ row }">
        <el-tag v-if="row.kind === 'HIKVISION_NETWORK'"
                :type="monitorTone(monitorState(row, 'resourceMonitorState', 'enableResourceMonitor'))" size="small">
          {{ monitorLabel(monitorState(row, 'resourceMonitorState', 'enableResourceMonitor')) }}
        </el-tag>
        <span v-else>-</span>
      </template>
    </el-table-column>
    <el-table-column label="创建用户" prop="creator" sortable="custom" min-width="130"><template #default="{ row }">{{ row.createdByName || row.createdBy || "未知" }}</template></el-table-column>
    <el-table-column label="创建时间（北京时间）" prop="createdAt" sortable="custom" min-width="180"><template #default="{ row }">{{ formatDate(row.createdAt) }}</template></el-table-column>
    <el-table-column label="删除时间（北京时间）" prop="deletedAt" sortable="custom" min-width="180"><template #default="{ row }">{{ formatDate(row.deletedAt) }}</template></el-table-column>
    <el-table-column label="备注" prop="description" min-width="240" show-overflow-tooltip><template #default="{ row }">{{ row.description || "-" }}</template></el-table-column>
    <el-table-column label="操作" width="364" :fixed="narrowViewport ? false : 'right'"><template #default="{ row }"><div class="resource-actions">
      <el-button text type="primary" :icon="row.deletedAt ? Archive : Eye" @click="emit('tasks', row)">{{ row.deletedAt ? '查看历史日志' : '查看任务' }}</el-button>
      <el-tooltip v-if="row.kind === 'HIKVISION_NETWORK'" content="查看认证记录"><el-button text :icon="History" aria-label="查看认证记录" @click="viewAuthenticationRecords(row)" /></el-tooltip>
      <el-tooltip v-if="canAuthenticate(row)" content="立即认证设备"><el-button text :icon="KeyRound" aria-label="立即认证设备" :loading="authenticating.has(row.id)" :disabled="authenticating.has(row.id)" @click="authenticate(row)" /></el-tooltip>
      <el-tooltip v-if="row.kind === 'HIKVISION_NETWORK'" :content="row.hasCoredumps ? '查看 coredump 文件（当前存在文件）' : '查看 coredump 文件'"><span class="coredump-file-control"><el-button text :icon="FileArchive" :aria-label="row.hasCoredumps ? '查看 coredump 文件，当前存在文件' : '查看 coredump 文件'" @click="viewCoredumps(row)" /><i v-if="row.hasCoredumps" class="coredump-presence-dot" aria-hidden="true" /></span></el-tooltip>
      <el-tooltip v-if="row.kind === 'HIKVISION_NETWORK' && (row.enableResourceMonitor || row.deletedAt)" content="查看 CPU 与内存趋势"><el-button text :icon="ChartLine" aria-label="查看 CPU 与内存趋势" @click="viewMetrics(row)" /></el-tooltip>
      <el-tooltip v-if="canCreateTask(row)" content="新建采集任务"><el-button text type="primary" :icon="Plus" aria-label="新建采集任务" @click="emit('createTask', row)" /></el-tooltip>
      <el-tooltip v-if="!row.deletedAt && permitted(row)" content="编辑资源"><el-button text :icon="Edit3" aria-label="编辑资源" @click="edit(row)" /></el-tooltip>
      <el-tooltip v-if="canDelete(row)" content="删除资源"><el-button text type="danger" :icon="Trash2" aria-label="删除资源" :disabled="batchDeleting || deleting.has(row.id)" @click="remove(row)" /></el-tooltip>
    </div></template></el-table-column>
  </el-table>
  <el-pagination v-model:current-page="page" :page-size="20" :total="total" layout="total, prev, pager, next" />
  <AsyncView
    v-if="editorOpen"
    overlay
    :loader="loadResourceEditor"
    :component-props="{ modelValue: editorOpen, resource: selectedResource, canEdit: !selectedResource || permitted(selectedResource), permissionsExpired: props.permissionsExpired }"
    :listeners="{ 'update:modelValue': (value: boolean) => editorOpen = value, saved: handleResourceSaved }"
  />
  <AsyncView v-if="coredumpOpen" overlay :loader="loadCoredumpFiles"
    :component-props="{ modelValue: coredumpOpen, resource: coredumpResource }"
    :listeners="{ 'update:modelValue': (value: boolean) => coredumpOpen = value }" />
  <AsyncView v-if="authenticationRecordsOpen" overlay :loader="loadAuthenticationRecords"
    :component-props="{ modelValue: authenticationRecordsOpen, resource: authenticationRecordsResource }"
    :listeners="{ 'update:modelValue': (value: boolean) => authenticationRecordsOpen = value }" />
  <AsyncView v-if="metricsOpen" overlay :loader="loadResourceMetrics"
    :component-props="{ modelValue: metricsOpen, resource: metricsResource }"
    :listeners="{ 'update:modelValue': (value: boolean) => metricsOpen = value }" />
</template>
<style scoped>
/* 按工具栏实际可用宽度换行，侧栏折叠与窄屏都不能压缩按钮或覆盖相邻控件。 */
.resource-toolbar { display: flex; flex-direction: column; align-items: stretch; gap: 10px; }
.resource-refresh-error { color: var(--el-color-warning); }
.resource-filter-fields { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(180px, 100%), 1fr)); gap: 10px; min-width: 0; }
.resource-filter-fields > .el-input, .resource-filter-fields > .el-select, .resource-filter-fields > :deep(.creator-filter) { width: 100%; min-width: 0; }
.resource-filter-fields :deep(.creator-filter .el-select) { width: 100%; }
.resource-toolbar-footer, .resource-filter-options, .resource-filter-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; min-width: 0; }
.resource-toolbar-footer { justify-content: space-between; gap: 10px 16px; }
.resource-filter-actions { margin-left: auto; max-width: 100%; }
.resource-filter-actions :deep(.el-button) { flex-shrink: 0; margin-left: 0; }
.resource-filter-actions :deep(.resource-batch-delete) { flex-wrap: wrap; max-width: 100%; }
.resource-filter-actions :deep(.bulk-delete-result) { max-width: 320px; }
@media (max-width: 480px) { .resource-filter-actions { margin-left: 0; } }
.resource-actions { display: flex; align-items: center; gap: 2px; white-space: nowrap; }
.resource-actions :deep(.el-button + .el-button) { margin-left: 0; }
/* 红点完全位于图标按钮的固定点击区内，避免表格单元格裁掉外伸徽标。 */
.coredump-file-control { position: relative; display: inline-flex; width: 32px; height: 32px; flex: 0 0 32px; }
.coredump-file-control :deep(.el-button) { width: 32px; height: 32px; padding: 0; }
.coredump-presence-dot { position: absolute; top: 4px; right: 4px; width: 8px; height: 8px; border-radius: 50%; background: var(--el-color-danger); pointer-events: none; }
</style>
