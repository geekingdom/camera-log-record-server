<script setup lang="ts">
// 管理列表只在父组件授权后装配；每次操作以当前版本提交，避免迟到保存覆盖较新的手册。
import { onBeforeUnmount, onMounted, ref } from "vue";
import { ElMessage } from "element-plus";
import { Edit3, FilePlus2, RefreshCw, Search, Trash2 } from "lucide-vue-next";
import { confirmAction } from "../../shared/confirm";
import type { AdminManual } from "./adminApi";
import { adminManualApi } from "./adminApi";
import type { ManualSummary } from "./api";
import ManualEditor from "./ManualEditor.vue";

const emit = defineEmits<{ changed: [] }>();
const items = ref<ManualSummary[]>([]);
const total = ref(0);
const page = ref(1);
const search = ref("");
const loading = ref(false);
const editor = ref(false);
const editing = ref<AdminManual>();
let generation = 0;
let mounted = true;
const time = (value: string) => new Date(value).toLocaleString("zh-CN", { hour12: false, timeZone: "Asia/Shanghai" });

async function load(nextPage = page.value) {
  const current = ++generation;
  loading.value = true;
  try {
    const result = await adminManualApi.list(nextPage, 20, search.value);
    if (current !== generation) return;
    page.value = result.page; items.value = result.items; total.value = result.total;
  } catch (error) { if (current === generation) ElMessage.error(error instanceof Error ? error.message : "读取使用手册失败"); }
  finally { if (current === generation) loading.value = false; }
}
function create() { editing.value = undefined; editor.value = true; }
async function edit(row: ManualSummary) {
  const current = ++generation;
  try {
    const detail = await adminManualApi.detail(row.id);
    if (mounted && current === generation) { editing.value = detail; editor.value = true; }
  } catch (error) { if (mounted && current === generation) ElMessage.error(error instanceof Error ? error.message : "读取使用手册详情失败"); }
}
async function remove(row: ManualSummary) {
  if (!await confirmAction(`确认删除使用手册“${row.title}”？此操作不可恢复。`, "删除使用手册")) return;
  try { await adminManualApi.remove(row.id, row.version); ElMessage.success("使用手册已删除"); await load(page.value); emit("changed"); }
  catch (error) { ElMessage.error(error instanceof Error ? error.message : "删除失败"); }
}
function saved() { void load(page.value); emit("changed"); }
onMounted(() => { void load(); });
onBeforeUnmount(() => { mounted = false; generation += 1; });
</script>

<template>
  <section class="manual-manager">
    <header><div><span>内容管理</span><h2>使用手册</h2><p>维护草稿、发布状态和随正文保存的配图目录。</p></div><el-button type="primary" :icon="FilePlus2" @click="create">新建手册</el-button></header>
    <div class="manual-actions"><el-input v-model="search" clearable placeholder="按标题或文件名搜索" aria-label="搜索使用手册" @keyup.enter="load(1)"><template #prefix><Search :size="16" /></template></el-input><el-button :icon="Search" :loading="loading" @click="load(1)">搜索</el-button><el-tooltip content="刷新列表"><el-button :icon="RefreshCw" circle aria-label="刷新使用手册" @click="load(page)" /></el-tooltip></div>
    <el-table :data="items" v-loading="loading" class="manual-table" empty-text="暂无使用手册"><el-table-column prop="title" label="手册" min-width="220"><template #default="{ row }"><strong>{{ row.title }}</strong><small>{{ row.filename }}</small></template></el-table-column><el-table-column label="格式" width="110"><template #default="{ row }"><el-tag size="small" effect="plain">{{ row.format === 'markdown' ? 'Markdown' : 'HTML' }}</el-tag></template></el-table-column><el-table-column label="状态" width="110"><template #default="{ row }"><el-tag :type="row.published ? 'success' : 'info'" size="small" effect="plain">{{ row.published ? '已发布' : '草稿' }}</el-tag></template></el-table-column><el-table-column label="更新时间" min-width="175"><template #default="{ row }">{{ time(row.updatedAt) }}</template></el-table-column><el-table-column label="操作" width="120" fixed="right"><template #default="{ row }"><el-tooltip content="编辑"><el-button text :icon="Edit3" :aria-label="`编辑 ${row.title}`" @click="edit(row)" /></el-tooltip><el-tooltip content="删除"><el-button text type="danger" :icon="Trash2" :aria-label="`删除 ${row.title}`" @click="remove(row)" /></el-tooltip></template></el-table-column></el-table>
    <el-pagination v-if="total > 20" :current-page="page" :page-size="20" :total="total" layout="prev, pager, next, total" @current-change="load" />
    <ManualEditor v-model="editor" :manual="editing" @saved="saved" />
  </section>
</template>

<style scoped>
.manual-manager { min-width:0; }.manual-manager header,.manual-actions { display:flex; justify-content:space-between; align-items:center; gap:12px; }.manual-manager header { margin-bottom:18px; }.manual-manager header span { color:#08776b; font-size:12px; font-weight:700; }.manual-manager h2 { margin:3px 0; font-size:20px; color:#203336; }.manual-manager p { margin:0; color:#68797c; font-size:13px; }.manual-actions { margin-bottom:12px; justify-content:flex-start; }.manual-actions .el-input { max-width:420px; }.manual-table strong,.manual-table small { display:block; }.manual-table small { margin-top:3px; color:#718083; font-size:12px; }.manual-manager :deep(.el-pagination) { justify-content:flex-end; margin-top:14px; } @media (max-width:620px) { .manual-manager header { align-items:flex-start; flex-direction:column; }.manual-actions .el-input { max-width:none; }.manual-table :deep(.el-table__cell) { padding:9px 0; } }
</style>
