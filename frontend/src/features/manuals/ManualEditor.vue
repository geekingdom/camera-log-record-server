<script setup lang="ts">
// 手册编辑器将本地文件先完整校验再进入草稿；保存失败不重置表单，CAS 冲突由服务端原样提示。
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import { idempotencyKey } from "../../shared/api";
import { Eye, FileText, Image, Send, Upload } from "lucide-vue-next";
import AnnouncementContent from "../announcements/AnnouncementContent.vue";
import type { ManualFormat } from "./api";
import { adminManualApi, type AdminManual, type ManualAssetInput } from "./adminApi";
import { MANUAL_BODY_LIMIT, prepareManualAssets, readManualSource, validateManualDocument, type ManualUploadAsset } from "./upload";

const open = defineModel<boolean>({ required: true });
const props = defineProps<{ manual?: AdminManual }>();
const emit = defineEmits<{ saved: [] }>();
const documentInput = ref<HTMLInputElement>();
const directoryInput = ref<HTMLInputElement>();
const imageInput = ref<HTMLInputElement>();
const saving = ref(false);
const uploading = ref(false);
const upload = ref<{ id: string; filename: string; format: ManualFormat; size: number }>();
const sourceUploadId = ref<string>();
const pendingMarkdownFile = ref<File>();
const title = ref("");
const filename = ref("manual.md");
const format = ref<ManualFormat>("markdown");
const body = ref("");
const published = ref(false);
const assets = ref<ManualUploadAsset[]>([]);
const editorView = ref<"write" | "split" | "preview">("split");
let editorGeneration = 0;
let uploadController: AbortController | undefined;
let createAttempt: { body: string; key: string } | undefined;
let htmlPreviewUrl = "";
let uploadedHtmlPreviewUrl = "";

function dataUrl(asset: ManualUploadAsset) { return `data:${asset.mime};base64,${asset.data}`; }
function replaceLocalPaths(value: string) {
  const byPath = new Map(assets.value.map((asset) => [asset.path, dataUrl(asset)]));
  return value.replace(/(!\[[^\]]*\]\()([^\s)]+)([^)]*\))/g, (all, before, path, after) => byPath.get(path) ? `${before}${byPath.get(path)}${after}` : all);
}
const previewMarkdown = computed(() => replaceLocalPaths(body.value));
const previewHtml = computed(() => {
  const content = body.value.replace(/(src\s*=\s*["'])([^"']+)(["'])/gi, (all, before, path, after) => {
    const asset = assets.value.find((value) => value.path === path);
    return asset ? `${before}${dataUrl(asset)}${after}` : all;
  });
  if (htmlPreviewUrl) URL.revokeObjectURL(htmlPreviewUrl);
  htmlPreviewUrl = URL.createObjectURL(new Blob([content], { type: "text/html;charset=utf-8" }));
  return htmlPreviewUrl;
});

function reset(manual?: AdminManual) {
  editorGeneration += 1;
  uploadController?.abort();
  createAttempt = undefined;
  saving.value = false;
  uploading.value = false;
  if (uploadedHtmlPreviewUrl) URL.revokeObjectURL(uploadedHtmlPreviewUrl);
  uploadedHtmlPreviewUrl = "";
  upload.value = undefined;
  sourceUploadId.value = manual?.source === "upload" ? manual.uploadId : undefined;
  pendingMarkdownFile.value = undefined;
  title.value = manual?.title ?? "";
  filename.value = manual?.filename ?? "manual.md";
  format.value = manual?.format ?? "markdown";
  body.value = manual?.body ?? "";
  published.value = manual?.published ?? false;
  // 详情中仅在管理员合同下返回 data；历史资源没有 data 时仍可保存正文，但须重新上传目录后才可替换资源。
  assets.value = (manual?.assets ?? []).flatMap((asset) => asset.data ? [{ path: asset.path, mime: asset.mime, size: asset.size, data: asset.data }] : []);
}

watch(() => [open.value, props.manual] as const, ([visible, manual]) => {
  if (visible) reset(manual);
  else { editorGeneration += 1; uploadController?.abort(); }
});
onBeforeUnmount(() => { editorGeneration += 1; uploadController?.abort(); if (htmlPreviewUrl) URL.revokeObjectURL(htmlPreviewUrl); if (uploadedHtmlPreviewUrl) URL.revokeObjectURL(uploadedHtmlPreviewUrl); });

async function importDocument(event: Event) {
  const file = (event.target as HTMLInputElement).files?.[0];
  if (!file || saving.value || uploading.value) return;
  const current = editorGeneration;
  try {
    validateManualDocument(file);
    uploading.value = true;
    uploadController?.abort();
    uploadController = new AbortController();
    const uploaded = await adminManualApi.upload(file, uploadController.signal);
    if (current !== editorGeneration) return;
    upload.value = uploaded;
    sourceUploadId.value = uploaded.id;
    filename.value = uploaded.filename;
    format.value = uploaded.format;
    body.value = "";
    pendingMarkdownFile.value = uploaded.format === "markdown" && file.size <= MANUAL_BODY_LIMIT ? file : undefined;
    if (uploadedHtmlPreviewUrl) URL.revokeObjectURL(uploadedHtmlPreviewUrl);
    uploadedHtmlPreviewUrl = uploaded.format === "html" ? URL.createObjectURL(file) : "";
    if (!title.value.trim()) title.value = file.name.replace(/\.(md|markdown|html?|xhtml)$/i, "");
  } catch (error) { if (current === editorGeneration) ElMessage.error(error instanceof Error ? error.message : "导入源文档失败"); }
  finally { if (current === editorGeneration) uploading.value = false; }
  (event.target as HTMLInputElement).value = "";
}

/** 用户主动选择时才读取小 Markdown；大文档始终保持原始上传，不占用正文编辑内存。 */
async function loadMarkdownForEditing() {
  const file = pendingMarkdownFile.value;
  if (!file || saving.value || uploading.value) return;
  const current = editorGeneration;
  try {
    const content = await readManualSource(file);
    if (current !== editorGeneration) return;
    body.value = content;
    sourceUploadId.value = undefined;
    upload.value = undefined;
    pendingMarkdownFile.value = undefined;
    ElMessage.success("已加载到在线 Markdown 编辑器");
  } catch (error) { ElMessage.error(error instanceof Error ? error.message : "加载 Markdown 失败"); }
}

async function importDirectory(event: Event) {
  const files = Array.from((event.target as HTMLInputElement).files ?? []);
  if (!files.length || saving.value || uploading.value) return;
  const current = editorGeneration;
  try {
    const next = await prepareManualAssets(files);
    if (current !== editorGeneration) return;
    assets.value = next;
    ElMessage.success(`已导入 ${next.length} 张配图，保留原有相对路径`);
  } catch (error) { ElMessage.error(error instanceof Error ? error.message : "导入配图失败"); }
  (event.target as HTMLInputElement).value = "";
}

async function insertImage(event: Event) {
  const file = (event.target as HTMLInputElement).files?.[0];
  if (!file || saving.value || uploading.value) return;
  const current = editorGeneration;
  try {
    if (format.value !== "markdown") throw new Error("HTML 手册只能通过源文档和配图目录整体替换");
    const [asset] = await prepareManualAssets([file]);
    if (!asset || current !== editorGeneration) return;
    if (assets.value.some((item) => item.path === asset.path)) throw new Error(`配图路径重复：${asset.path}`);
    const next = [...assets.value, asset];
    assets.value = next;
    body.value += `${body.value ? "\n\n" : ""}![${file.name}](${asset.path})`;
  } catch (error) { ElMessage.error(error instanceof Error ? error.message : "插入配图失败"); }
  (event.target as HTMLInputElement).value = "";
}

async function save() {
  if (saving.value || uploading.value) return;
  const current = editorGeneration;
  if (!title.value.trim() || !filename.value.trim() || (!upload.value && !body.value.trim() && !props.manual)) return ElMessage.warning("请填写标题并上传有效的源文档");
  if (body.value.length > MANUAL_BODY_LIMIT) return ElMessage.warning("手册正文不能超过 1,000,000 个字符");
  const input = { title: title.value.trim(), filename: filename.value.trim(), format: format.value, body: sourceUploadId.value ? null : body.value, uploadId: sourceUploadId.value, published: published.value, assets: assets.value.map(({ path, mime, data }): ManualAssetInput => ({ path, mime, data })) };
  saving.value = true;
  try {
    if (props.manual) await adminManualApi.update(props.manual.id, input, props.manual.version);
    else {
      // 网络失败后同一草稿重试复用幂等键；内容改变才是新的创建意图。
      const serialized = JSON.stringify(input);
      if (!createAttempt || createAttempt.body !== serialized) createAttempt = { body: serialized, key: idempotencyKey() };
      await adminManualApi.create(input, createAttempt.key);
    }
    if (current !== editorGeneration) return;
    ElMessage.success(input.published ? "使用手册已发布" : "使用手册草稿已保存");
    open.value = false;
    emit("saved");
  } catch (error) { if (current === editorGeneration) ElMessage.error(error instanceof Error ? error.message : "保存失败，当前输入已保留"); }
  finally { if (current === editorGeneration) saving.value = false; }
}
</script>

<template>
  <el-dialog v-model="open" :title="props.manual ? '编辑使用手册' : '新建使用手册草稿'" width="min(1320px, 96vw)" class="manual-editor-dialog" :close-on-click-modal="false">
    <section class="manual-editor">
      <header><div><span class="manual-kicker"><FileText :size="14" /> 使用手册工作区</span><h2>{{ props.manual ? '维护内容与发布状态' : '从草稿开始整理使用手册' }}</h2></div><el-tag :type="published ? 'success' : 'info'" effect="plain">{{ published ? '已发布' : '草稿' }}</el-tag></header>
      <div class="manual-meta">
        <el-form label-position="top"><el-form-item label="手册标题" required><el-input v-model="title" maxlength="200" show-word-limit /></el-form-item></el-form>
        <el-form label-position="top"><el-form-item label="发布状态"><el-switch v-model="published" active-text="发布给所有用户" inactive-text="仅管理员草稿" /></el-form-item></el-form>
        <div class="manual-file"><span>源文档</span><strong>{{ filename }}</strong><el-button :icon="Upload" :loading="uploading" :disabled="saving || uploading" @click="documentInput?.click()">上传替换</el-button></div>
      </div>
      <section class="manual-composer">
        <div class="manual-composer-head"><div><span>正文与预览</span><small>Markdown 可在线编辑；HTML 仅允许上传替换并在沙箱内预览。</small></div><div><el-button :type="editorView === 'write' ? 'primary' : 'default'" text @click="editorView = 'write'">编辑</el-button><el-button :type="editorView === 'split' ? 'primary' : 'default'" text @click="editorView = 'split'">分栏</el-button><el-button :type="editorView === 'preview' ? 'primary' : 'default'" text @click="editorView = 'preview'">预览</el-button></div></div>
        <div class="manual-toolbar"><el-button :icon="Upload" @click="documentInput?.click()">导入 .md / .html</el-button><el-button v-if="pendingMarkdownFile" @click="loadMarkdownForEditing">加载到在线编辑</el-button><el-button :icon="Image" @click="directoryInput?.click()">上传配图目录</el-button><el-button v-if="format === 'markdown'" :icon="Image" @click="imageInput?.click()">插入单张配图</el-button><span>目录选择保留相对路径；选择 images 目录时正文直接写 <code>images/文件名</code>，不会重复拼接目录。</span></div>
        <div class="manual-panes" :class="`view-${editorView}`"><section class="manual-write"><div><b>{{ format === 'markdown' ? 'Markdown' : 'HTML 源文档' }}</b><small>{{ body.length.toLocaleString() }} / 1,000,000</small></div><el-input v-if="format === 'markdown' && !sourceUploadId" v-model="body" type="textarea" :rows="20" maxlength="1000000" resize="none" aria-label="手册Markdown正文" placeholder="使用 Markdown 编写使用手册..." /><div v-else class="html-readonly"><FileText :size="26" /><strong>{{ format === 'html' ? 'HTML 不支持在线文本编辑' : '已上传原始 Markdown 文档' }}</strong><span>{{ format === 'html' ? '请上传替换源文档；当前版本仍可在右侧安全预览。' : '大文档不读入浏览器内存；如需在线编辑，请新建 Markdown 草稿。' }}</span></div></section><section class="manual-preview"><div><b><Eye :size="14" /> 阅读预览</b><small>发布前检查排版和配图</small></div><AnnouncementContent v-if="format === 'markdown' && body" :body="previewMarkdown" /><iframe v-else-if="format === 'html' && body" :src="previewHtml" title="使用手册 HTML 预览" sandbox="" /><iframe v-else-if="format === 'html' && uploadedHtmlPreviewUrl" :src="uploadedHtmlPreviewUrl" title="待保存 HTML 预览" sandbox="" /><iframe v-else-if="props.manual && !upload && props.manual.source === 'upload'" :src="props.manual.contentUrl" title="已保存使用手册预览" sandbox="" /><p v-else class="empty-preview">原始文档会在保存后提供预览；在线 Markdown 草稿可即时预览。</p></section></div>
      </section>
      <input ref="documentInput" class="hidden-input" type="file" accept=".md,.markdown,.html,.htm,.xhtml,text/markdown,text/html" @change="importDocument" /><input ref="directoryInput" class="hidden-input" type="file" accept="image/png,image/jpeg,image/gif,image/webp" webkitdirectory directory multiple @change="importDirectory" /><input ref="imageInput" class="hidden-input" type="file" accept="image/png,image/jpeg,image/gif,image/webp" @change="insertImage" />
    </section>
    <template #footer><el-button :disabled="saving" @click="open = false">取消</el-button><el-button type="primary" :icon="Send" :loading="saving" :disabled="uploading" @click="save">{{ published ? '保存并发布' : '保存草稿' }}</el-button></template>
  </el-dialog>
</template>

<style scoped>
.manual-editor { color: #25373a; }.manual-editor header,.manual-meta,.manual-composer-head,.manual-panes > section > div:first-child { display:flex; align-items:center; justify-content:space-between; gap:16px; }.manual-editor h2 { margin:4px 0 0; font-size:20px; }.manual-kicker { display:flex; align-items:center; gap:6px; color:#08776b; font-size:12px; font-weight:700; }.manual-meta { align-items:start; margin:20px 0; padding:14px; background:#f5f8f7; border:1px solid #dce8e5; border-radius:6px; }.manual-meta .el-form { flex:1; }.manual-meta :deep(.el-form-item) { margin-bottom:0; }.manual-file { min-width:230px; display:grid; gap:4px; }.manual-file span,.manual-file strong,.manual-composer-head small,.manual-panes small { font-size:12px; color:#657579; }.manual-composer { border:1px solid #dce8e5; border-radius:6px; overflow:hidden; }.manual-composer-head { padding:12px 14px; background:#f8fbfa; }.manual-composer-head small { display:block; margin-top:3px; }.manual-toolbar { display:flex; gap:8px; flex-wrap:wrap; align-items:center; padding:10px 14px; border-block:1px solid #dce8e5; }.manual-toolbar span { font-size:12px; color:#657579; }.manual-panes { display:grid; grid-template-columns:1fr 1fr; min-height:480px; }.manual-panes > section { min-width:0; padding:14px; }.manual-write { border-right:1px solid #dce8e5; }.manual-panes > section > div:first-child { min-height:25px; margin-bottom:10px; }.manual-write :deep(.el-textarea__inner) { min-height:410px !important; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; line-height:1.65; }.manual-preview { overflow:auto; background:#fff; }.manual-preview iframe { width:100%; height:410px; border:0; }.html-readonly,.empty-preview { min-height:410px; display:flex; flex-direction:column; align-items:center; justify-content:center; gap:10px; background:#f8faf9; color:#657579; text-align:center; }.html-readonly strong { color:#384b4e; }.hidden-input { display:none; }.view-write { grid-template-columns:1fr; }.view-write .manual-preview,.view-preview .manual-write { display:none; }.view-preview { grid-template-columns:1fr; }.view-preview .manual-preview { min-height:480px; } @media (max-width:760px) { .manual-editor header,.manual-meta,.manual-composer-head { align-items:flex-start; flex-direction:column; }.manual-meta { gap:12px; }.manual-meta .el-form { width:100%; }.manual-panes { grid-template-columns:1fr; }.manual-write { border-right:0; border-bottom:1px solid #dce8e5; }.manual-toolbar { align-items:flex-start; }.manual-toolbar span { width:100%; } }
</style>
