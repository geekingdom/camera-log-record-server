<script setup lang="ts">
// 注册申请审批：筛选切换只取消列表读取；已经提交的审批逐项保留确定、失败或待核对结果。
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import { Check, RefreshCw, Search, X } from "lucide-vue-next";
import { ElMessage } from "element-plus";
import { ApiError, usersApi } from "../../shared/api";
import {
  registrationApi,
  type RegistrationFilters,
  type RegistrationRequest,
} from "../../shared/registrationApi";
import {
  permissionGroups,
  type PermissionDirectoryItem,
} from "./userManagerPermissions";

const emit = defineEmits<{ changed: [] }>();
const rows = ref<RegistrationRequest[]>([]),
  total = ref(0),
  page = ref(1),
  loading = ref(false),
  reviewing = ref(false),
  selected = ref<string[]>([]);
const filters = reactive<RegistrationFilters>({
  status: "PENDING",
  search: "",
  username: "",
  displayName: "",
  start: "",
  end: "",
});
const scopes = ref<PermissionDirectoryItem[]>([]),
  reviewOpen = ref(false),
  target = ref<RegistrationRequest[]>(),
  decision = ref<"APPROVE" | "REJECT">("APPROVE");
const form = reactive({
  scopes: [] as string[],
  expiryMode: "permanent" as "permanent" | "date",
  permissionsExpiresOn: null as string | null,
  reason: "",
});
const batchResults = ref<
  {
    username: string;
    state: "SUCCESS" | "FAILED" | "STOPPED";
    message: string;
  }[]
>([]);
let listGeneration = 0,
  listAbort: AbortController | undefined,
  disposed = false;
const fixedScopes = computed(() => permissionGroups(scopes.value).fixed),
  additionalScopes = computed(() => permissionGroups(scopes.value).additional);
function resetForm() {
  form.scopes = [];
  form.expiryMode = "permanent";
  form.permissionsExpiresOn = null;
  form.reason = "";
}
async function load() {
  const current = ++listGeneration;
  listAbort?.abort();
  listAbort = new AbortController();
  loading.value = true;
  try {
    const result = await registrationApi.list(
      page.value,
      20,
      filters,
      listAbort.signal,
    );
    if (disposed || current !== listGeneration) return;
    rows.value = result.items;
    total.value = result.total;
  } catch (error) {
    if (
      current === listGeneration &&
      !(error instanceof DOMException && error.name === "AbortError")
    )
      ElMessage.error(
        error instanceof Error ? error.message : "读取注册申请失败",
      );
  } finally {
    if (current === listGeneration) loading.value = false;
  }
}
async function loadPermissions() {
  try {
    const result = await usersApi.permissions();
    if (!disposed) scopes.value = result.scopes;
  } catch (error) {
    if (!disposed)
      ElMessage.error(
        error instanceof Error ? error.message : "读取权限目录失败",
      );
  }
}
function applyFilters() {
  page.value = 1;
  void load();
}
function openReview(items: RegistrationRequest[], next: "APPROVE" | "REJECT") {
  if (!items.length) return ElMessage.warning("请选择待审批申请");
  target.value = items.filter((item) => item.status === "PENDING");
  if (!target.value.length) return ElMessage.warning("选择中没有待审批申请");
  decision.value = next;
  resetForm();
  reviewOpen.value = true;
}
function reviewBody(
  item: RegistrationRequest,
  frozen: {
    scopes: string[];
    expiry: string | null;
    reason: string;
    decision: "APPROVE" | "REJECT";
  },
) {
  return {
    version: item.version,
    decision: frozen.decision,
    ...(frozen.decision === "APPROVE"
      ? { scopes: frozen.scopes, permissionsExpiresOn: frozen.expiry }
      : {}),
    ...(frozen.reason ? { reason: frozen.reason } : {}),
  } as const;
}
async function submitReview() {
  if (reviewing.value || disposed) return;
  const frozen = target.value ?? [];
  if (!frozen.length) return;
  if (
    decision.value === "APPROVE" &&
    form.expiryMode === "date" &&
    !form.permissionsExpiresOn
  )
    return ElMessage.warning("请选择额外权限截止日期");
  reviewing.value = true;
  reviewOpen.value = false;
  batchResults.value = [];
  const frozenInput = {
    decision: decision.value,
    scopes: [...form.scopes],
    expiry: form.expiryMode === "date" ? form.permissionsExpiresOn : null,
    reason: form.reason.trim(),
  };
  const results: string[] = [];
  for (const item of frozen) {
    if (disposed) return;
    try {
      await registrationApi.review(item.id, reviewBody(item, frozenInput));
      if (disposed) return;
      batchResults.value.push({
        username: item.username,
        state: "SUCCESS",
        message: "已完成",
      });
      results.push(`${item.username}：已完成`);
    } catch (error) {
      if (disposed) return;
      const message =
        error instanceof ApiError && error.status === 409
          ? "状态已变化，需刷新核对"
          : "请求结果需刷新核对";
      batchResults.value.push({
        username: item.username,
        state: "FAILED",
        message,
      });
      results.push(`${item.username}：${message}`);
    }
  }
  if (disposed) return;
  const failed = results.filter((result) => !result.endsWith("已完成")).length;
  ElMessage[failed ? "warning" : "success"](results.join("；"));
  reviewing.value = false;
  target.value = undefined;
  await load();
  emit("changed");
}
onMounted(() => {
  void Promise.all([load(), loadPermissions()]);
});
onBeforeUnmount(() => {
  disposed = true;
  listGeneration += 1;
  listAbort?.abort();
});
</script>
<template>
  <section class="registration-manager">
    <div class="access-toolbar">
      <h2>注册申请</h2>
      <div class="toolbar-actions">
        <el-button
          :icon="RefreshCw"
          circle
          aria-label="刷新注册申请"
          :loading="loading"
          @click="load"
        /><el-button
          type="success"
          :icon="Check"
          :disabled="!selected.length || reviewing"
          @click="
            openReview(
              rows.filter((row) => selected.includes(row.id)),
              'APPROVE',
            )
          "
          >批量批准</el-button
        ><el-button
          type="danger"
          :icon="X"
          :disabled="!selected.length || reviewing"
          @click="
            openReview(
              rows.filter((row) => selected.includes(row.id)),
              'REJECT',
            )
          "
          >批量拒绝</el-button
        >
      </div>
    </div>
    <el-form class="access-filter-grid registration-filter-grid" @submit.prevent="applyFilters">
      <el-form-item label="状态">
        <el-select v-model="filters.status" clearable placeholder="全部" aria-label="按申请状态筛选">
          <el-option label="待审批" value="PENDING" />
          <el-option label="已批准" value="APPROVED" />
          <el-option label="已拒绝" value="REJECTED" />
        </el-select>
      </el-form-item>
      <el-form-item label="综合查询">
        <el-input v-model="filters.search" clearable aria-label="综合查询注册申请" />
      </el-form-item>
      <el-form-item label="用户名">
        <el-input v-model="filters.username" clearable aria-label="按用户名筛选注册申请" />
      </el-form-item>
      <el-form-item label="显示名称">
        <el-input v-model="filters.displayName" clearable aria-label="按显示名称筛选注册申请" />
      </el-form-item>
      <el-form-item class="date-range-filter" label="申请时间">
        <div class="date-range-controls">
          <el-date-picker
            v-model="filters.start"
            type="datetime"
            aria-label="申请开始时间"
            value-format="YYYY-MM-DDTHH:mm:ss+08:00"
          />
          <span aria-hidden="true">至</span>
          <el-date-picker
            v-model="filters.end"
            type="datetime"
            aria-label="申请结束时间"
            value-format="YYYY-MM-DDTHH:mm:ss+08:00"
          />
        </div>
      </el-form-item>
      <div class="filter-actions">
        <el-button type="primary" native-type="submit" :icon="Search">查询</el-button>
      </div>
    </el-form>
    <el-alert
      v-if="batchResults.length"
      title="最近一批审批结果"
      type="info"
      :closable="false"
      class="batch-results"
      ><ul>
        <li v-for="result in batchResults" :key="result.username">
          <el-tag
            :type="
              result.state === 'SUCCESS'
                ? 'success'
                : result.state === 'FAILED'
                  ? 'danger'
                  : 'info'
            "
            >{{
              result.state === "SUCCESS"
                ? "已完成"
                : result.state === "FAILED"
                  ? "需核对"
                  : "已停止"
            }}</el-tag
          >
          {{ result.username }}：{{ result.message }}
        </li>
      </ul></el-alert
    >
    <el-table
      v-loading="loading"
      :data="rows"
      row-key="id"
      @selection-change="
        (items: RegistrationRequest[]) =>
          (selected = items.map((item) => item.id))
      "
      ><el-table-column
        type="selection"
        width="48"
        :selectable="(row: RegistrationRequest) => row.status === 'PENDING'"
      /><el-table-column label="申请人" min-width="160"
        ><template #default="{ row }"
          ><strong>{{ row.displayName }}</strong
          ><span class="access-id">{{ row.username }}</span></template
        ></el-table-column
      ><el-table-column label="状态" width="100"
        ><template #default="{ row }"
          ><el-tag
            :type="
              row.status === 'PENDING'
                ? 'warning'
                : row.status === 'APPROVED'
                  ? 'success'
                  : 'info'
            "
            >{{
              row.status === "PENDING"
                ? "待审批"
                : row.status === "APPROVED"
                  ? "已批准"
                  : "已拒绝"
            }}</el-tag
          ></template
        ></el-table-column
      ><el-table-column label="申请时间" min-width="180"
        ><template #default="{ row }">{{
          row.createdAt
        }}</template></el-table-column
      ><el-table-column label="审批说明" min-width="160"
        ><template #default="{ row }">{{
          row.reason || "-"
        }}</template></el-table-column
      ><el-table-column label="操作" width="120" fixed="right"
        ><template #default="{ row }"
          ><el-button
            text
            type="success"
            :disabled="row.status !== 'PENDING' || reviewing"
            @click="openReview([row], 'APPROVE')"
            >批准</el-button
          ><el-button
            text
            type="danger"
            :disabled="row.status !== 'PENDING' || reviewing"
            @click="openReview([row], 'REJECT')"
            >拒绝</el-button
          ></template
        ></el-table-column
      ></el-table
    >
    <el-pagination
      v-model:current-page="page"
      :page-size="20"
      :total="total"
      layout="total, prev, pager, next"
      @current-change="load"
    />
    <el-dialog
      v-model="reviewOpen"
      :title="decision === 'APPROVE' ? '批准注册申请' : '拒绝注册申请'"
      width="min(560px,94vw)"
      :close-on-click-modal="!reviewing"
      ><p>
        本次将处理 {{ target?.length ?? 0 }} 项申请。{{
          decision === "APPROVE"
            ? "默认角色为普通用户，仅授予固定基础权限。"
            : ""
        }}
      </p>
      <el-form label-position="top"
        ><template v-if="decision === 'APPROVE'"
          ><el-form-item label="固定基础权限"
            ><el-tag
              v-for="scope in fixedScopes"
              :key="scope.value"
              type="info"
              >{{ scope.label }}</el-tag
            ></el-form-item
          ><el-form-item label="额外功能权限"
            ><el-select
              v-model="form.scopes"
              multiple
              filterable
              style="width: 100%"
              ><el-option
                v-for="scope in additionalScopes"
                :key="scope.value"
                :label="scope.label"
                :value="scope.value" /></el-select></el-form-item
          ><el-form-item label="额外权限有效期"
            ><el-radio-group v-model="form.expiryMode"
              ><el-radio value="permanent">长期</el-radio
              ><el-radio value="date">指定截止日</el-radio></el-radio-group
            ><el-date-picker
              v-if="form.expiryMode === 'date'"
              v-model="form.permissionsExpiresOn"
              type="date"
              value-format="YYYY-MM-DD"
              placeholder="选择截止日期"
              style="width: 100%; margin-top: 8px" /></el-form-item></template
        ><el-form-item
          :label="
            decision === 'REJECT' ? '拒绝理由（可选）' : '审批说明（可选）'
          "
          ><el-input
            v-model="form.reason"
            type="textarea" /></el-form-item></el-form
      ><template #footer
        ><el-button :disabled="reviewing" @click="reviewOpen = false"
          >取消</el-button
        ><el-button
          :type="decision === 'APPROVE' ? 'success' : 'danger'"
          :loading="reviewing"
          @click="submitReview"
          >确认{{ decision === "APPROVE" ? "批准" : "拒绝" }}</el-button
        ></template
      ></el-dialog
    >
  </section>
</template>
<style scoped>
.registration-manager {
  min-width: 0;
}
.access-toolbar,
.toolbar-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.access-toolbar {
  justify-content: space-between;
  margin-bottom: 20px;
}
.access-toolbar h2 {
  margin: 0;
}
.access-id {
  display: block;
  color: #829095;
  font-size: 12px;
}
.access-filter-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  align-items: end;
  gap: 12px;
  margin-bottom: 12px;
}
.access-filter-grid :deep(.el-form-item) {
  margin: 0;
  min-width: 0;
}
.access-filter-grid :deep(.el-input),
.access-filter-grid :deep(.el-select),
.access-filter-grid :deep(.el-date-editor) {
  width: 100%;
}
.date-range-filter {
  grid-column: span 2;
}
.date-range-controls {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
  align-items: center;
  gap: 8px;
}
.filter-actions {
  display: flex;
  align-items: end;
  min-height: 32px;
}
.filter-actions :deep(.el-button) {
  margin-left: 0;
  min-width: 88px;
}
.batch-results {
  margin-bottom: 12px;
}
.batch-results ul {
  margin: 6px 0 0;
  padding-left: 18px;
}
@media (max-width: 540px) {
  .access-toolbar {
    align-items: flex-start;
    flex-direction: column;
  }
  .toolbar-actions,
  .access-filter-grid {
    width: 100%;
  }
  .access-filter-grid {
    grid-template-columns: minmax(0, 1fr);
  }
  .date-range-filter {
    grid-column: auto;
  }
  .date-range-controls {
    grid-template-columns: minmax(0, 1fr);
  }
  .date-range-controls > span {
    display: none;
  }
  .filter-actions :deep(.el-button) {
    flex: 1;
  }
}
</style>
