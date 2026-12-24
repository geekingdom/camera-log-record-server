<script setup lang="ts">
// 根协调层只保存会话、页签和列表数据；具体编辑器与业务动作下沉到 feature 目录。
import { computed, onBeforeUnmount, onMounted, provide, ref } from "vue";
import {
  RefreshCw,
  Plus,
  Search,
} from "lucide-vue-next";
import { ElMessage } from "element-plus";
import zhCn from "element-plus/es/locale/lang/zh-cn";
import { api } from "../shared/api";
import { requireAdmissionAvailability } from "../shared/admission";
import type { Resource, Task, Template } from "../shared/types";
import { taskStatusLabels } from "../features/tasks/taskStatus";
import AsyncView from "../shared/AsyncView.vue";
import { permissionKey } from "../shared/permissions";
import { canManageSharedResourceRecord } from "../shared/ownership";
import LoginPanel from "../features/auth/LoginPanel.vue";
import PasswordChangeDialog from "../features/auth/PasswordChangeDialog.vue";
import { usePlatformSession } from "../features/auth/usePlatformSession";
import AppNavigation from "./AppNavigation.vue";
import { useWorkspaceCollections } from "./useWorkspaceCollections";
import { DEFAULT_WORKSPACE, useWorkspaceNavigation } from "./useWorkspaceNavigation";
import { visibleWorkspaceNavigation } from "./workspaceNavigation";
import { usePendingRegistrationCount } from "../shared/composables/usePendingRegistrationCount";

const loadTaskOverview = () => import("../features/tasks/TaskOverview.vue");
const loadTaskList = () => import("../features/tasks/TaskList.vue");
const loadAnnouncementCenter = () => import("../features/announcements/AnnouncementCenter.vue");
const announcementsOpen = ref(false);
const lockTaskResource = ref(false);
// 编辑器预选资源与列表查询范围独立，取消新建不能改变后台列表。
const taskEditorInitialResource = ref<Resource>();
const loadTaskEditor = () => import("../features/tasks/TaskEditor.vue");
const loadTemplateList = () => import("../features/templates/TemplateList.vue");
const loadTemplateEditor = () => import("../features/templates/TemplateEditor.vue");
const loadNodeList = () => import("../features/nodes/NodeList.vue");
const loadLogsWorkspace = () => import("../features/logs/LogsWorkspace.vue");
const loadAccessManager = () => import("../features/access/AccountWorkspace.vue");
const loadAuditWorkspace = () => import("../features/audit/AuditWorkspace.vue");
const loadSettingsManager = () => import("../features/settings/SettingsManager.vue");
const loadResourceWorkspace = () => import("../features/resources/ResourceWorkspace.vue");
const loadDashboardWorkspace = () => import("../features/dashboard/DashboardWorkspace.vue");
const loadApiReferenceWorkspace = () => import("../features/api/ApiReferenceWorkspace.vue");
const sidebarCollapsed = ref(
  localStorage.getItem("camera-log-sidebar-collapsed") === "true",
);
function toggleSidebar() {
  sidebarCollapsed.value = !sidebarCollapsed.value;
  try {
    localStorage.setItem(
      "camera-log-sidebar-collapsed",
      String(sidebarCollapsed.value),
    );
  } catch {
    /* 浏览器禁用存储时本次布局切换仍然有效。 */
  }
}
const selectedWorkspace = ref("config");
const selectedLogTask = ref("");
const activeTab = ref(window.location.hash.slice(1) || DEFAULT_WORKSPACE),
  taskEditorOpen = ref(false),
  templateEditorOpen = ref(false);
const {
  authenticated,
  busy,
  restoring,
  restoreError,
  user,
  passwordOpen,
  passwordSaving,
  generation: sessionGeneration,
  login,
  retryRestore,
  logout,
  changePassword,
  start: startSession,
  stop: stopSession,
} = usePlatformSession({
  loadInitial: async (sessionUser) => {
    // 任务列表与资源列表一致，初始显示当前用户有读取权限的全部对象；
    // “仅查看自己”才显式收窄为本人创建或被共享资源上的任务。
    taskShowAll.value = true;
    taskOnlyMine.value = false;
    taskCreatedBy.value = "";
    await Promise.all([
      hasScope("tasks:read") && loadTasks(),
      hasScope("templates:read") && loadTemplates(),
      sessionUser.isAdmin && loadNodes(),
    ]);
  },
  clearWorkspace: () => {
    collections.clear();
    taskEditorOpen.value = false;
    taskEditorInitialResource.value = undefined;
    lockTaskResource.value = false;
    templateEditorOpen.value = false;
    selectedTemplate.value = undefined;
    selectedResource.value = undefined;
    selectedTask.value = undefined;
    selectedLogTask.value = "";
    activeTab.value = "dashboard";
  },
  refreshWorkspace: async () => {
    navigation.requestRefresh();
  },
});
const hasScope = (scope?: string) =>
  !scope ||
  Boolean(
    user.value?.scopes.includes("*") || user.value?.scopes.includes(scope),
  );
const error = (value: unknown) =>
  ElMessage.error(value instanceof Error ? value.message : "请求失败");
const collections = useWorkspaceCollections({
  user,
  sessionGeneration,
  can: hasScope,
  api,
  onError: error,
});
const {
  tasks,
  templates,
  nodes,
  totals,
  page,
  pageSize,
  templatePage,
  taskSearch,
  taskStatus,
  taskCreatedBy,
  taskShowAll,
  taskOnlyMine,
  taskIncludeDeleted,
  taskSortBy,
  taskSortOrder,
  taskSelectionKey,
  templateCreatedBy,
  templateShowAll,
  templateIncludeDeleted,
  templateSelectionKey,
  selectedResource,
  lastUpdated,
  loadTasks,
  loadTemplates,
  loadNodes,
} = collections;
provide(permissionKey, {
  can: (scope: string) => Boolean(user.value && hasScope(scope)),
  resource: () => Boolean(user.value),
  allResources: () => Boolean(user.value),
});
const visibleNavigation = computed(() =>
  visibleWorkspaceNavigation(user.value)
    .map(item => item.key === "access" && !user.value?.isAdmin ? { ...item, label: "我的服务账号" } : item),
);
const {
  pendingRegistrations,
  refresh: refreshPendingRegistrations,
  start: startPendingRegistrationCount,
  stop: stopPendingRegistrationCount,
} = usePendingRegistrationCount({
  authenticated,
  user,
  sessionGeneration,
});
const selectedTask = ref<Task>(),
  selectedTemplate = ref<Template>();
const resourceWorkspace = ref<InstanceType<typeof AsyncView>>();
// 静默刷新供轮询使用，避免网络暂态在用户未操作时反复弹出错误消息。
async function refresh(quiet = false) {
  const refreshGeneration = sessionGeneration.value;
  if (!authenticated.value || busy.value || user.value?.mustChangePassword)
    return;
  if (!quiet) busy.value = true;
  try {
    if (activeTab.value === "dashboard")
      return;
    else if (activeTab.value === "resources")
      await resourceWorkspace.value?.reload(quiet);
    else if (activeTab.value === "tasks") await loadTasks();
    else if (activeTab.value === "templates") await loadTemplates();
    else if (activeTab.value === "nodes") await loadNodes();
  } catch (value) {
    if (!quiet) error(value);
  } finally {
    if (!quiet && refreshGeneration === sessionGeneration.value) busy.value = false;
  }
}
// 只允许当前页面最后一次预检打开配置，防止较慢响应覆盖新选择的资源或编辑操作。
let taskOpenGeneration = 0;
async function createTask(resource?: Resource) {
  if (!hasScope("tasks:create") || resource?.deletedAt) return;
  const currentSession = sessionGeneration.value;
  const request = ++taskOpenGeneration;
  const tab = activeTab.value;
  const current = () => currentSession === sessionGeneration.value && request === taskOpenGeneration
    && tab === activeTab.value && authenticated.value;
  try {
    await requireAdmissionAvailability();
  } catch (value) {
    if (current()) error(value);
    return;
  }
  if (!current()) return;
  lockTaskResource.value = Boolean(resource);
  taskEditorInitialResource.value = resource;
  selectedWorkspace.value = "config";
  selectedTask.value = undefined;
  taskEditorOpen.value = true;
  if (hasScope("templates:read")) void loadTemplates().catch(error);
}
const navigation = useWorkspaceNavigation({
  activeTab,
  available: visibleNavigation,
  page,
  pageSize,
  selectedResource,
  resetTaskFilters: collections.resetTaskFilters,
  authenticated,
  sessionUser: user,
  busy,
  readHash: () => window.location.hash.slice(1),
  writeHash: (key) => {
    const next = `#${key}`;
    if (window.location.hash !== next) window.history.replaceState(null, "", next);
  },
  refresh: (quiet) => refresh(quiet),
  onError: error,
});
const { activeNavigationLabel, navigate, restoreWorkspaceFromHash, syncWorkspaceHash } = navigation;
function viewResourceTasks(resource: Resource) {
  navigation.viewResourceTasks(resource);
}
function editTask(task: Task) {
  ++taskOpenGeneration;
  const retainedOwner = Boolean(user.value?.permissionsExpired && task.createdBy === user.value.id);
  if ((!hasScope("tasks:write") && !retainedOwner) || !owns(task) || task.deletedAt || task.resourceDeleted) return;
  selectedWorkspace.value = "config";
  selectedTask.value = task;
  taskEditorInitialResource.value = undefined;
  lockTaskResource.value = false;
  taskEditorOpen.value = true;
  if (hasScope("templates:read")) void loadTemplates().catch(error);
}
function owns(item: { createdBy?: string; resourceSharedUserIds?: string[] }) {
  return canManageSharedResourceRecord(user.value?.id, user.value?.isAdmin, item.createdBy, item.resourceSharedUserIds);
}
function viewTask(task: Task) {
  selectedLogTask.value = task.id;
  activeTab.value = "logs";
}
function viewDashboardResources() {
  if (hasScope("tasks:read")) activeTab.value = "resources";
}
function viewDashboardTasks() {
  if (hasScope("tasks:read")) navigate("tasks");
}
function viewDashboardNodes() {
  if (user.value?.isAdmin) activeTab.value = "nodes";
}
function createTemplate() {
  selectedTemplate.value = undefined;
  templateEditorOpen.value = true;
}
function editTemplate(template: Template) {
  selectedTemplate.value = template;
  templateEditorOpen.value = true;
}
function applyTaskFilters() {
  page.value = 1;
  navigation.requestRefresh();
}
function applyTaskOwnershipFilters(filters: { createdBy: string; showAll: boolean; onlyMine: boolean; includeDeleted: boolean }) {
  taskCreatedBy.value = filters.createdBy;
  taskShowAll.value = filters.showAll;
  taskOnlyMine.value = filters.onlyMine;
  taskIncludeDeleted.value = filters.includeDeleted;
  page.value = 1;
  navigation.requestRefresh();
}
function applyTaskSort(sort: { sortBy?: string; sortOrder?: "asc" | "desc" }) {
  taskSortBy.value = sort.sortBy;
  taskSortOrder.value = sort.sortOrder;
  page.value = 1;
  navigation.requestRefresh();
}
function applyTemplateFilters(filters: {
  createdBy: string;
  showAll: boolean;
  includeDeleted: boolean;
}) {
  templateCreatedBy.value = filters.createdBy;
  templateShowAll.value = filters.showAll;
  templateIncludeDeleted.value = filters.includeDeleted;
  templatePage.value = 1;
  navigation.requestRefresh();
}
let timer: ReturnType<typeof setInterval>;
onMounted(() => {
  syncWorkspaceHash();
  startSession();
  startPendingRegistrationCount();
  window.addEventListener("hashchange", restoreWorkspaceFromHash);
  timer = setInterval(() => navigation.requestRefresh(true), 5000);
});
onBeforeUnmount(() => {
  clearInterval(timer);
  window.removeEventListener("hashchange", restoreWorkspaceFromHash);
  stopPendingRegistrationCount();
  stopSession();
});
</script>
<template>
  <el-config-provider :locale="zhCn">
    <main
      class="shell"
      :class="{
        'is-authenticated': authenticated,
        'sidebar-collapsed': sidebarCollapsed,
      }"
    >
      <AppNavigation
        :authenticated="authenticated"
        :items="visibleNavigation"
        :active-tab="activeTab"
        :sidebar-collapsed="sidebarCollapsed"
        :pending-registrations="pendingRegistrations"
        :display-name="user?.displayName"
        :last-updated="lastUpdated"
        @open-announcements="announcementsOpen = true"
        @navigate="navigate"
        @toggle-sidebar="toggleSidebar"
        @open-password="passwordOpen = true"
        @logout="logout"
      >
        <LoginPanel v-if="!authenticated" :busy="busy" :restoring="restoring" :restore-error="restoreError" :login="login" :retry-restore="retryRestore" />
        <section v-else-if="!user?.mustChangePassword" class="workspace" :class="{ 'logs-workspace-shell': activeTab === 'logs' }">
          <div v-if="restoreError" class="workspace-recovery-error" role="alert">
            <span>初始资料加载失败：{{ restoreError }}</span>
            <el-button size="small" :loading="restoring" @click="retryRestore">重试</el-button>
          </div>
          <el-empty
            v-if="activeTab === 'empty'"
            description="当前账号没有可用的平台权限"
          />
          <div v-if="activeTab !== 'dashboard'" class="page-head">
            <h1>
              {{ activeNavigationLabel }}
            </h1>
            <div>
              <el-tooltip
                v-if="
                  ['resources', 'tasks', 'templates', 'nodes'].includes(
                    activeTab,
                  )
                "
                content="刷新列表"
                ><el-button
                  :icon="RefreshCw"
                  aria-label="刷新列表"
                  @click="navigation.requestRefresh()" /></el-tooltip
              ><el-button
                v-if="
                  (activeTab === 'templates' && hasScope('templates:write')) ||
                  (activeTab === 'tasks' &&
                    hasScope('tasks:create') &&
                    !selectedResource?.deletedAt)
                "
                type="primary"
                :icon="Plus"
                @click="activeTab === 'tasks' ? createTask() : createTemplate()"
                >新建{{ activeTab === "tasks" ? "任务" : "模板" }}</el-button
              >
            </div>
          </div>
          <AsyncView
            v-if="activeTab === 'dashboard'"
            :loader="loadDashboardWorkspace"
            :component-props="{
              canOpenResources: hasScope('tasks:read'),
              canOpenTasks: hasScope('tasks:read'),
              canOpenNodes: Boolean(user?.isAdmin),
            }"
            :listeners="{ openResources: viewDashboardResources, openTasks: viewDashboardTasks, openNodes: viewDashboardNodes }"
          />
          <template v-else-if="activeTab === 'tasks'">
            <AsyncView
              :loader="loadTaskOverview"
              :component-props="{
                tasks,
                total: totals.tasks,
                nodes: totals.nodes,
              }"
            />
            <div class="list-heading">
              <h2>
                {{
                  selectedResource
                    ? selectedResource.name + " · 采集任务"
                    : "全部采集任务"
                }}
              </h2>
              <span>{{ totals.tasks }} 条记录</span
              ><el-button
                v-if="selectedResource"
                text
                @click="
                  selectedResource = undefined;
                  applyTaskFilters();
                "
                >查看全部任务</el-button
              >
            </div>
            <div class="task-filters">
              <el-input
                v-model="taskSearch"
                clearable
                placeholder="搜索任务名称或 IP"
                aria-label="搜索任务名称或 IP"
                :prefix-icon="Search"
                @keyup.enter="applyTaskFilters"
              /><el-select
                v-model="taskStatus"
                clearable
                placeholder="全部状态"
                aria-label="按状态筛选"
                @change="applyTaskFilters"
                ><el-option
                  v-for="(label, value) in taskStatusLabels"
                  :key="value"
                  :label="label"
                  :value="value" /></el-select
              ><el-button @click="applyTaskFilters">筛选</el-button>
            </div>
            <AsyncView
              :loader="loadTaskList"
              :component-props="{
                items: tasks,
                loading: busy,
                canWrite: hasScope('tasks:write'),
                permissionsExpired: user?.permissionsExpired,
                canControl: hasScope('tasks:control'),
                userId: user?.id,
                isAdmin: user?.isAdmin,
                createdBy: taskCreatedBy,
                showAll: taskShowAll,
                onlyMine: taskOnlyMine,
                includeDeleted: taskIncludeDeleted,
                selectionKey: taskSelectionKey,
              }"
              :listeners="{
                edit: editTask,
                view: viewTask,
                changed: () => navigation.requestRefresh(),
                filters: applyTaskOwnershipFilters,
                sort: applyTaskSort,
              }"
            />
          </template>
          <AsyncView
            v-else-if="activeTab === 'resources'"
            ref="resourceWorkspace"
            :loader="loadResourceWorkspace"
            :component-props="{
              canWrite: hasScope('resources:write'),
              permissionsExpired: user?.permissionsExpired,
              canCreate: hasScope('resources:create'),
              canCreateTask: hasScope('tasks:create'),
              canControl: hasScope('tasks:control'),
              userId: user?.id,
              isAdmin: user?.isAdmin,
            }"
            :listeners="{ tasks: viewResourceTasks, createTask }"
          />
          <AsyncView
            v-else-if="activeTab === 'templates'"
            :loader="loadTemplateList"
            :component-props="{
              items: templates,
              canWrite: hasScope('templates:write'),
              userId: user?.id,
              isAdmin: user?.isAdmin,
              createdBy: templateCreatedBy,
              showAll: templateShowAll,
              includeDeleted: templateIncludeDeleted,
              selectionKey: templateSelectionKey,
            }"
            :listeners="{ edit: editTemplate, changed: () => navigation.requestRefresh(), filters: applyTemplateFilters }"
          />
          <AsyncView
            v-else-if="activeTab === 'nodes'"
            :loader="loadNodeList"
            :component-props="{ items: nodes, loading: busy }"
          />
          <AsyncView
            v-else-if="activeTab === 'logs'"
            :loader="loadLogsWorkspace"
            :component-props="{
              modelValue: selectedLogTask,
              canDownload: hasScope('logs:download'),
              canSend: hasScope('commands:send'),
              userId: user?.id,
              isAdmin: user?.isAdmin,
            }"
            :listeners="{
              'update:modelValue': (value: string) => (selectedLogTask = value),
            }"
          />
          <AsyncView
            v-else-if="activeTab === 'api-reference'"
            :loader="loadApiReferenceWorkspace"
          />
          <AsyncView
            v-else-if="activeTab === 'access'"
            :loader="loadAccessManager"
            :component-props="{ isAdmin: Boolean(user?.isAdmin), currentUser: user, pendingRegistrations }"
            :listeners="{ refreshPendingRegistrations }"
          />
          <AsyncView
            v-else-if="activeTab === 'audit'"
            :loader="loadAuditWorkspace"
          />
          <AsyncView
            v-else-if="activeTab === 'settings'"
            :loader="loadSettingsManager"
          />
          <el-pagination
            v-if="activeTab === 'templates'"
            v-model:current-page="templatePage"
            :page-size="100"
            :total="totals.templates"
            layout="total, prev, pager, next"
          />
          <el-pagination
            v-if="activeTab === 'tasks'"
            v-model:current-page="page"
            v-model:page-size="pageSize"
            :total="totals.tasks"
            :page-sizes="[20, 50, 100]"
            layout="total, prev, pager, next"
          />
        </section>
        <footer v-if="authenticated && activeTab !== 'logs'" class="workspace-footer">
          <span>设备日志记录平台</span><span>SSH / Telnet</span>
        </footer>
      </AppNavigation>
    </main>
      <AsyncView v-if="authenticated && user" :loader="loadAnnouncementCenter"
        :component-props="{ modelValue: announcementsOpen, userId: user.id, admin: user.isAdmin, ready: !user.mustChangePassword }"
        :listeners="{ 'update:modelValue': (value: boolean) => (announcementsOpen = value) }" />
    <AsyncView
      v-if="taskEditorOpen"
      overlay
      :loader="loadTaskEditor"
      :component-props="{
        modelValue: taskEditorOpen,
        task: selectedTask,
        initialWorkspace: selectedWorkspace,
        initialResource: taskEditorInitialResource,
        lockInitialResource: lockTaskResource,
        templates,
        canEdit: !selectedTask || owns(selectedTask),
        permissionsExpired: user?.permissionsExpired,
        userId: user?.id,
      }"
      :listeners="{
        'update:modelValue': (value: boolean) => (taskEditorOpen = value),
        saved: () => navigation.requestRefresh(),
      }"
    />
    <AsyncView
      v-if="templateEditorOpen"
      overlay
      :loader="loadTemplateEditor"
      :component-props="{
        modelValue: templateEditorOpen,
        template: selectedTemplate,
        userId: user?.id,
        isAdmin: user?.isAdmin,
      }"
      :listeners="{
        'update:modelValue': (value: boolean) => (templateEditorOpen = value),
        saved: () => navigation.requestRefresh(),
      }"
    />
  </el-config-provider>
  <PasswordChangeDialog
    :open="passwordOpen"
    :required="Boolean(user?.mustChangePassword)"
    :saving="passwordSaving"
    :change-password="changePassword"
    @update:open="passwordOpen = $event"
    @logout="logout"
  />
</template>
<style scoped>
.workspace-recovery-error { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px; padding: 10px 12px; border: 1px solid var(--el-color-warning-light-5); background: var(--el-color-warning-light-9); color: var(--el-color-warning-dark-2); }
</style>
