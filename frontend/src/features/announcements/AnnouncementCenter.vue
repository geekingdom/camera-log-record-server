<script setup lang="ts">
// 公告工作区复用既有合同；会话与编辑代际隔离，避免旧权限或旧请求覆盖当前界面。
import { ref, watch } from "vue";
import { ElMessage } from "element-plus";
import {
  CalendarClock,
  Eye,
  FileText,
  Image,
  Info,
  List,
  Send,
  Upload,
} from "lucide-vue-next";
import {
  announcements,
  type Announcement,
  type AnnouncementImageMime,
  type AnnouncementSummary,
} from "./api";
import AnnouncementContent from "./AnnouncementContent.vue";
const props = defineProps<{ userId: string; admin: boolean; ready: boolean }>();
const open = defineModel<boolean>({ default: false });
const items = ref<AnnouncementSummary[]>([]),
  total = ref(0),
  page = ref(1),
  loading = ref(false);
const detail = ref<Announcement>(),
  editor = ref(false),
  saving = ref(false),
  manage = ref(false);
const title = ref(""),
  body = ref(""),
  mode = ref("draft"),
  publishAt = ref(""),
  editing = ref<Announcement>();
const editorView = ref<"split" | "write" | "preview">("split");
const markdownInput = ref<HTMLInputElement>(),
  imageInput = ref<HTMLInputElement>();
const imageUploading = ref(false);
let sessionGeneration = 0,
  listGeneration = 0,
  detailGeneration = 0,
  editorGeneration = 0;
const error = (value: unknown) =>
  ElMessage.error(value instanceof Error ? value.message : "公告请求失败");
const formatShanghai = (value: string | null) =>
  value
    ? new Date(value).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai" })
    : "尚未发布";
const stateLabel = (value: AnnouncementSummary) =>
  value.state === "DRAFT"
    ? "草稿"
    : value.state === "SCHEDULED"
      ? "定时发布"
      : value.acknowledged
        ? "已知"
        : "未读";
const stateType = (value: AnnouncementSummary) =>
  value.state === "DRAFT"
    ? "info"
    : value.state === "SCHEDULED"
      ? "warning"
      : value.acknowledged
        ? "success"
        : "danger";
const modeDescription = () =>
  mode.value === "draft"
    ? "仅管理员可见，随时可以继续编辑"
    : mode.value === "now"
      ? "保存后立即向用户展示"
      : "将在选定时间自动发布";
const append = (value: string) => {
  body.value += value;
};
function clearSession() {
  ++listGeneration;
  ++detailGeneration;
  ++editorGeneration;
  items.value = [];
  total.value = 0;
  page.value = 1;
  detail.value = undefined;
  editor.value = false;
  editing.value = undefined;
  title.value = "";
  body.value = "";
  mode.value = "draft";
  publishAt.value = "";
  manage.value = false;
  saving.value = false;
  imageUploading.value = false;
  loading.value = false;
  open.value = false;
}
watch(
  () => [props.userId, props.admin, props.ready] as const,
  async ([id, _admin, ready]) => {
    const current = ++sessionGeneration;
    clearSession();
    if (!id || !ready) return;
    try {
      const result = await announcements.latest();
      if (
        current === sessionGeneration &&
        result.item &&
        !result.item.acknowledged
      )
        detail.value = result.item;
    } catch (value) {
      if (current === sessionGeneration) error(value);
    }
  },
  { immediate: true },
);
async function load() {
  if (!props.userId || !props.ready) return;
  const current = ++listGeneration,
    session = sessionGeneration;
  loading.value = true;
  try {
    const result = await announcements.list(
      page.value,
      manage.value && props.admin,
    );
    if (
      current === listGeneration &&
      session === sessionGeneration &&
      open.value
    ) {
      items.value = result.items;
      total.value = result.total;
    }
  } catch (value) {
    if (current === listGeneration && session === sessionGeneration)
      error(value);
  } finally {
    if (current === listGeneration && session === sessionGeneration)
      loading.value = false;
  }
}
watch([open, page, manage], () => {
  if (open.value) void load();
});
function newAnnouncement() {
  ++editorGeneration;
  editing.value = undefined;
  title.value = "";
  body.value = "";
  mode.value = "draft";
  publishAt.value = "";
  editorView.value = "split";
  saving.value = false;
  imageUploading.value = false;
  editor.value = true;
}
async function edit(item: AnnouncementSummary) {
  const current = ++editorGeneration,
    session = sessionGeneration;
  try {
    const full = await announcements.detail(item.id);
    if (
      current !== editorGeneration ||
      session !== sessionGeneration ||
      !props.admin
    )
      return;
    editing.value = full;
    title.value = full.title;
    body.value = full.body;
    mode.value = full.state === "PUBLISHED" ? "now" : full.publishAt ? "scheduled" : "draft";
    publishAt.value = full.publishAt ?? "";
    editorView.value = "split";
    editor.value = true;
  } catch (value) {
    if (current === editorGeneration && session === sessionGeneration)
      error(value);
  }
}
async function showDetail(item: AnnouncementSummary) {
  const current = ++detailGeneration,
    session = sessionGeneration;
  try {
    const full = await announcements.detail(item.id);
    if (current === detailGeneration && session === sessionGeneration)
      detail.value = full;
  } catch (value) {
    if (current === detailGeneration && session === sessionGeneration)
      error(value);
  }
}
function closeEditor() {
  editor.value = false;
}
function invalidateEditor() {
  ++editorGeneration;
  saving.value = false;
  imageUploading.value = false;
}
async function save() {
  if (saving.value) return;
  if (!title.value.trim() || !body.value.trim())
    return ElMessage.warning("请填写标题和公告正文");
  if (mode.value === "scheduled" && !publishAt.value)
    return ElMessage.warning("请选择发布时间");
  const session = sessionGeneration,
    current = editorGeneration,
    previous = editing.value;
  saving.value = true;
  try {
    await announcements.save(
      {
        title: title.value,
        body: body.value,
        publishAt:
          mode.value === "draft"
            ? null
            : mode.value === "now"
              // 已发布公告的纯编辑不应重写发布时间，否则会改变排序且可能误触已知逻辑。
              ? previous?.state === "PUBLISHED"
                ? previous.publishAt
                : new Date().toISOString()
              : new Date(publishAt.value).toISOString(),
        ...(previous ? { version: previous.version } : {}),
      },
      previous?.id,
    );
    if (session !== sessionGeneration || current !== editorGeneration) return;
    editor.value = false;
    ElMessage.success("公告已保存");
    await load();
  } catch (value) {
    if (session === sessionGeneration && current === editorGeneration) error(value);
  } finally {
    if (session === sessionGeneration && current === editorGeneration) saving.value = false;
  }
}
async function acknowledge() {
  if (!detail.value) return;
  const id = detail.value.id,
    session = sessionGeneration;
  saving.value = true;
  try {
    await announcements.acknowledge(id);
    if (session !== sessionGeneration) return;
    if (detail.value?.id === id) detail.value = undefined;
    if (open.value) await load();
  } catch (value) {
    if (session === sessionGeneration) error(value);
  } finally {
    if (session === sessionGeneration) saving.value = false;
  }
}
async function importMarkdown(event: Event) {
  const input = event.target as HTMLInputElement,
    file = input.files?.[0];
  if (!file) return;
  const session = sessionGeneration,
    current = editorGeneration,
    text = await file.text();
  if (
    session !== sessionGeneration ||
    current !== editorGeneration ||
    !editor.value
  )
    return;
  if (text.length > 1_000_000)
    return ElMessage.warning("Markdown文档不能超过100万字符");
  body.value = text;
  input.value = "";
}
async function insertImage(event: Event) {
  const input = event.target as HTMLInputElement,
    file = input.files?.[0];
  if (!file) return;
  const allowedTypes = ["image/png", "image/jpeg", "image/gif", "image/webp"];
  if (!allowedTypes.includes(file.type) || file.size > 1_048_576)
    return ElMessage.warning(
      "请选择不超过1MiB的PNG/JPEG/GIF/WebP图片",
    );
  const session = sessionGeneration,
    current = editorGeneration;
  imageUploading.value = true;
  try {
    const dataUrl = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => typeof reader.result === "string" ? resolve(reader.result) : reject(new Error("图片读取失败"));
      reader.onerror = () => reject(new Error("图片读取失败"));
      reader.readAsDataURL(file);
    });
    const image = await announcements.uploadImage(dataUrl.split(",", 2)[1] ?? "", file.type as AnnouncementImageMime);
    if (session !== sessionGeneration || current !== editorGeneration || !editor.value) return;
    body.value += `\n![图片](${image.url})\n`;
  } catch (value) {
    if (session === sessionGeneration && current === editorGeneration) error(value);
  } finally {
    if (session === sessionGeneration && current === editorGeneration) imageUploading.value = false;
    input.value = "";
  }
}
</script>
<template>
  <el-dialog
    v-model="open"
    title="历史公告"
    width="min(1060px, 95vw)"
    class="announcement-history-dialog"
    destroy-on-close
  >
    <div class="announcement-history-head">
      <div>
        <span class="announcement-kicker"><List :size="14" /> 公告中心</span>
        <h2>历史公告</h2>
        <p>查看已发布信息，管理员可管理草稿与定时发布。</p>
      </div>
      <div v-if="admin" class="announcement-history-actions">
        <el-switch
          v-model="manage"
          active-text="管理视图"
          @change="page = 1"
        /><el-button type="primary" :icon="FileText" @click="newAnnouncement"
          >新增公告</el-button
        >
      </div>
    </div>
    <el-table
      :data="items"
      v-loading="loading"
      class="announcement-table"
      @row-click="showDetail"
      ><el-table-column prop="title" label="公告标题" min-width="300"
        ><template #default="{ row }"
          ><button
            class="announcement-title-cell"
            @click.stop="showDetail(row)"
          >
            <strong>{{ row.title }}</strong
            ><small>更新于 {{ formatShanghai(row.updatedAt) }}</small>
          </button></template
        ></el-table-column
      ><el-table-column label="发布时间" min-width="180"
        ><template #default="{ row }"
          ><span class="announcement-time">{{
            formatShanghai(row.publishAt)
          }}</span></template
        ></el-table-column
      ><el-table-column label="状态" width="112"
        ><template #default="{ row }"
          ><el-tag :type="stateType(row)" effect="plain">{{
            stateLabel(row)
          }}</el-tag></template
        ></el-table-column
      ><el-table-column v-if="admin" label="操作" width="80"
        ><template #default="{ row }"
          ><el-button link type="primary" @click.stop="edit(row)"
            >编辑</el-button
          ></template
        ></el-table-column
      ></el-table
    >
    <el-pagination
      v-model:current-page="page"
      :total="total"
      :page-size="20"
      layout="prev, pager, next, total"
    />
  </el-dialog>
  <el-dialog
    :model-value="Boolean(detail)"
    width="min(920px, 95vw)"
    class="announcement-detail-dialog"
    @update:model-value="
      (value: boolean) => {
        if (!value) detail = undefined;
      }
    "
    ><template #header
      ><div class="announcement-detail-heading">
        <div>
          <span class="announcement-kicker"><Info :size="14" /> 平台公告</span>
          <h2>{{ detail?.title ?? "平台公告" }}</h2>
        </div>
        <el-tag :type="detail ? stateType(detail) : 'info'" effect="plain">{{
          detail ? stateLabel(detail) : ""
        }}</el-tag>
      </div></template
    >
    <section v-if="detail" class="announcement-detail-body">
      <dl class="announcement-meta">
        <div>
          <dt>发布时间</dt>
          <dd>{{ formatShanghai(detail.publishAt) }}</dd>
        </div>
        <div>
          <dt>最后更新</dt>
          <dd>{{ formatShanghai(detail.updatedAt) }}</dd>
        </div>
      </dl>
      <div class="announcement-prose">
        <AnnouncementContent :body="detail.body" />
      </div>
    </section>
    <template #footer
      ><div class="announcement-detail-footer">
        <span v-if="detail?.state === 'PUBLISHED'">{{
          detail?.acknowledged
            ? "已记录本公告已知状态"
            : "确认后不会再次自动弹出此公告"
        }}</span
        ><span v-else>仅管理员可查看未发布公告</span>
        <div>
          <el-button @click="detail = undefined">关闭</el-button
          ><el-button
            v-if="detail?.state === 'PUBLISHED' && !detail.acknowledged"
            type="primary"
            :loading="saving"
            @click="acknowledge"
            >我已知晓</el-button
          >
        </div>
      </div></template
    ></el-dialog
  >
  <el-dialog
    v-model="editor"
    :title="editing ? '编辑公告' : '新增公告'"
    width="min(1280px, 96vw)"
    class="announcement-editor-dialog"
    :close-on-click-modal="false"
    @closed="invalidateEditor"
    ><section
      class="announcement-editor-workbench"
      :class="`editor-view-${editorView}`"
    >
      <header class="announcement-editor-top">
        <div>
          <span class="announcement-kicker"
            ><FileText :size="14" /> 公告工作区</span
          >
          <h2>{{ editing ? "调整公告内容与发布安排" : "起草一则平台公告" }}</h2>
          <p>支持 Markdown、受限图片和 Mermaid 图表；保存时按发布方式处理。</p>
        </div>
        <el-tag
          :type="
            mode === 'draft'
              ? 'info'
              : mode === 'scheduled'
                ? 'warning'
                : 'success'
          "
          effect="plain"
          >{{
            mode === "draft"
              ? "草稿"
              : mode === "scheduled"
                ? "定时"
                : "立即发布"
          }}</el-tag
        >
      </header>
      <div class="announcement-editor-main">
        <section class="announcement-editor-form">
          <div class="announcement-section-label">基础信息</div>
          <el-form label-position="top" :disabled="saving"
            ><el-form-item label="公告标题"
              ><el-input
                v-model="title"
                maxlength="200"
                show-word-limit
                aria-label="公告标题"
                placeholder="输入清晰、可扫描的公告标题" /></el-form-item
          ></el-form>
        </section>
        <aside class="announcement-editor-status">
          <div class="announcement-section-label">发布设置</div>
          <el-radio-group v-model="mode" class="announcement-publish-options"
            ><el-radio value="draft"
              ><span>保存草稿</span><small>仅管理员可见</small></el-radio
            ><el-radio value="now"
              ><span>立即发布</span><small>保存后立即展示</small></el-radio
            ><el-radio value="scheduled"
              ><span>定时发布</span><small>按上海时区发布</small></el-radio
            ></el-radio-group
          ><el-date-picker
            v-if="mode === 'scheduled'"
            v-model="publishAt"
            type="datetime"
            value-format="YYYY-MM-DDTHH:mm:ss"
            placeholder="选择发布时间"
            aria-label="发布时间"
          />
          <p class="announcement-mode-help">
            <CalendarClock :size="14" /> {{ modeDescription() }}
          </p>
        </aside>
      </div>
      <section class="announcement-composer">
        <div class="announcement-composer-head">
          <div>
            <div class="announcement-section-label">公告正文</div>
            <p>最多 1,000,000 个字符。图像不超过 1MiB。</p>
          </div>
          <div class="announcement-view-switch" aria-label="编辑器显示模式">
            <el-button
              :type="editorView === 'write' ? 'primary' : 'default'"
              text
              @click="editorView = 'write'"
              >编辑</el-button
            ><el-button
              :type="editorView === 'split' ? 'primary' : 'default'"
              text
              @click="editorView = 'split'"
              >分栏</el-button
            ><el-button
              :type="editorView === 'preview' ? 'primary' : 'default'"
              text
              @click="editorView = 'preview'"
              >预览</el-button
            >
          </div>
        </div>
        <div class="announcement-editor-toolbar">
          <el-tooltip content="导入 Markdown 文件"
            ><el-button
              :icon="Upload"
              aria-label="导入Markdown"
              @click="markdownInput?.click()"
              >导入 Markdown</el-button
            ></el-tooltip
          ><el-tooltip content="插入不超过 1MiB 的图片"
            ><el-button
              :icon="Image"
              aria-label="插入图片"
              :loading="imageUploading"
              :disabled="saving || imageUploading"
              @click="imageInput?.click()"
              >插入图片</el-button
            ></el-tooltip
          ><span class="toolbar-separator" /><el-button
            text
            @click="append('\n## 标题\n')"
            >标题</el-button
          ><el-button text @click="append('**加粗文字**')">加粗</el-button
          ><el-button text @click="append('\n- 列表项目\n')">列表</el-button
          ><el-button
            text
            @click="
              append('\n```mermaid\nflowchart LR\n  A[开始] --> B[完成]\n```\n')
            "
            >流程图</el-button
          ><input
            ref="markdownInput"
            class="announcement-file-input"
            type="file"
            accept=".md,.markdown,text/markdown"
            @change="importMarkdown"
          /><input
            ref="imageInput"
            class="announcement-file-input"
            type="file"
            accept="image/png,image/jpeg,image/gif,image/webp"
            @change="insertImage"
          />
        </div>
        <div class="announcement-edit">
          <section class="announcement-write-pane">
            <div class="announcement-pane-title">
              <span>Markdown</span
              ><small>{{ body.length.toLocaleString() }} / 1,000,000</small>
            </div>
            <el-input
              v-model="body"
              type="textarea"
              :rows="18"
              maxlength="1000000"
              resize="none"
              aria-label="公告Markdown正文"
              placeholder="使用 Markdown 编写公告正文..."
            />
          </section>
          <section class="announcement-preview-pane">
            <div class="announcement-pane-title">
              <span><Eye :size="14" /> 阅读预览</span><small>安全渲染</small>
            </div>
            <div v-if="body" class="announcement-preview-content">
              <AnnouncementContent :body="body" />
            </div>
            <div v-else class="announcement-preview-empty">
              <Eye :size="24" /><strong>预览将在这里显示</strong
              ><span>开始撰写正文后，可即时检查阅读效果。</span>
            </div>
          </section>
        </div>
      </section>
    </section>
    <template #footer
      ><div class="announcement-editor-footer">
        <span>{{ modeDescription() }}</span>
        <div>
          <el-button :disabled="saving" @click="closeEditor">取消</el-button
          ><el-button
            type="primary"
            :icon="Send"
            :loading="saving"
            @click="save"
            >保存公告</el-button
          >
        </div>
      </div></template
    ></el-dialog
  >
</template>
<style scoped>
.announcement-kicker {
  display: flex;
  align-items: center;
  gap: 6px;
  color: #08776b;
  font-size: 11px;
  font-weight: 650;
  letter-spacing: 0.04em;
}
.announcement-history-head,
.announcement-editor-top,
.announcement-composer-head,
.announcement-detail-heading,
.announcement-detail-footer,
.announcement-editor-footer {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
}
.announcement-history-head {
  margin-bottom: 20px;
}
.announcement-history-head h2,
.announcement-editor-top h2 {
  margin: 7px 0 5px;
  color: #253838;
  font-size: 20px;
}
.announcement-history-head p,
.announcement-editor-top p,
.announcement-composer-head p {
  color: #758488;
  font-size: 12px;
  line-height: 1.55;
}
.announcement-history-actions {
  display: flex;
  align-items: center;
  gap: 16px;
  flex: 0 0 auto;
}
.announcement-table {
  border: 1px solid #dfe8e8;
  border-radius: 6px;
  overflow: hidden;
  --el-table-header-bg-color: #f7faf9;
  --el-table-row-hover-bg-color: #f1f8f5;
}
.announcement-title-cell {
  display: grid;
  gap: 4px;
  width: 100%;
  border: 0;
  padding: 0;
  background: transparent;
  color: #2b3e40;
  text-align: left;
  cursor: pointer;
}
.announcement-title-cell strong {
  font-size: 13px;
  overflow-wrap: anywhere;
}
.announcement-title-cell small,
.announcement-time {
  color: #7b898d;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}
.announcement-detail-dialog {
  display: flex;
  flex-direction: column;
  max-height: 88vh;
  margin: 6vh auto !important;
}
.announcement-detail-dialog :deep(.el-dialog__body) {
  overflow: hidden;
}
.announcement-detail-heading {
  padding-right: 28px;
}
.announcement-detail-heading > div {
  min-width: 0;
}
.announcement-detail-heading h2 {
  margin: 7px 0 0;
  color: #263a3b;
  font-size: 20px;
  line-height: 1.4;
  overflow-wrap: anywhere;
}
.announcement-detail-body {
  min-width: 0;
}
.announcement-meta {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 1px;
  margin: 0 0 18px;
  border: 1px solid #dce8e6;
  background: #dce8e6;
}
.announcement-meta > div {
  min-width: 0;
  padding: 11px 14px;
  background: #f7fbfa;
}
.announcement-meta dt {
  color: #76868a;
  font-size: 11px;
}
.announcement-meta dd {
  margin: 4px 0 0;
  color: #314447;
  font-size: 12px;
  overflow-wrap: anywhere;
}
.announcement-prose {
  max-height: min(55vh, 570px);
  overflow: auto;
  padding: 2px 12px 4px 0;
}
.announcement-detail-footer {
  align-items: center;
}
.announcement-detail-footer > span,
.announcement-editor-footer > span {
  color: #738287;
  font-size: 12px;
  line-height: 1.45;
}
.announcement-detail-footer > div,
.announcement-editor-footer > div {
  display: flex;
  flex: 0 0 auto;
  gap: 8px;
}
:global(.announcement-editor-dialog .el-dialog__body) {
  min-height: 0;
  padding-top: 8px;
  overflow-y: auto;
}

:global(.announcement-editor-dialog) {
  display: flex;
  flex-direction: column;
  max-height: 92vh;
  margin: 4vh auto !important;
}

:global(.announcement-editor-dialog .el-dialog__footer) {
  flex: 0 0 auto;
}
.announcement-editor-workbench {
  display: grid;
  gap: 22px;
}
.announcement-editor-top {
  padding-bottom: 18px;
  border-bottom: 1px solid #e2ebea;
}
.announcement-editor-top > div {
  min-width: 0;
}
.announcement-editor-main {
  display: grid;
  grid-template-columns: minmax(0, 1.55fr) minmax(240px, 0.85fr);
  gap: 20px;
  align-items: start;
}
.announcement-editor-form,
.announcement-editor-status {
  min-width: 0;
  padding: 18px;
  border: 1px solid #dce8e6;
  background: #fcfefd;
}
.announcement-editor-status {
  background: #f6fbf9;
}
.announcement-section-label {
  color: #587174;
  font-size: 11px;
  font-weight: 650;
  letter-spacing: 0.04em;
  text-transform: uppercase;
}
.announcement-editor-form :deep(.el-form-item) {
  margin: 10px 0 0;
}
.announcement-publish-options {
  display: grid;
  gap: 10px;
  margin-top: 12px;
}
.announcement-publish-options :deep(.el-radio) {
  display: grid;
  grid-template-columns: 18px 1fr;
  align-items: start;
  height: auto;
  margin: 0;
}
.announcement-publish-options :deep(.el-radio__label) {
  display: grid;
  gap: 2px;
  padding-left: 7px;
}
.announcement-publish-options small {
  color: #7a898d;
  font-size: 11px;
}
.announcement-editor-status :deep(.el-date-editor) {
  width: 100%;
  margin-top: 14px;
}
.announcement-mode-help {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 14px 0 0;
  color: #5e7776;
  font-size: 11px;
  line-height: 1.45;
}
.announcement-composer {
  border: 1px solid #dce8e6;
  background: #fff;
}
.announcement-composer-head {
  align-items: center;
  padding: 15px 18px 12px;
  border-bottom: 1px solid #e8efed;
}
.announcement-composer-head p {
  margin-top: 4px;
}
.announcement-view-switch {
  display: flex;
  flex: 0 0 auto;
  gap: 2px;
  padding: 3px;
  border: 1px solid #e0e9e7;
  background: #f7faf9;
}
.announcement-view-switch .el-button {
  min-width: 44px;
  min-height: 28px;
  padding: 4px 8px;
}
.announcement-editor-toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  padding: 9px 14px;
  border-bottom: 1px solid #e8efed;
  background: #fbfdfc;
}
.announcement-editor-toolbar .el-button {
  min-height: 30px;
}
.toolbar-separator {
  width: 1px;
  height: 20px;
  margin: 0 4px;
  background: #dfe8e6;
}
.announcement-file-input {
  position: fixed;
  width: 1px;
  height: 1px;
  opacity: 0;
  pointer-events: none;
}
.announcement-edit {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  min-height: 430px;
}
.announcement-write-pane,
.announcement-preview-pane {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.announcement-write-pane {
  border-right: 1px solid #e8efed;
}
.announcement-pane-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 42px;
  padding: 0 14px;
  border-bottom: 1px solid #edf2f1;
  color: #485e61;
  font-size: 12px;
  font-weight: 600;
}
.announcement-pane-title span {
  display: flex;
  align-items: center;
  gap: 6px;
}
.announcement-pane-title small {
  color: #8a989c;
  font-weight: 400;
  font-variant-numeric: tabular-nums;
}
.announcement-write-pane :deep(.el-textarea),
.announcement-write-pane :deep(.el-textarea__inner) {
  height: 100%;
  min-height: 386px;
}
.announcement-write-pane :deep(.el-textarea__inner) {
  border: 0;
  border-radius: 0;
  padding: 15px;
  background: #fbfcfc;
  box-shadow: none;
  font:
    12px/1.7 ui-monospace,
    SFMono-Regular,
    Menlo,
    monospace;
}
.announcement-preview-content {
  height: 386px;
  padding: 14px 18px;
  overflow: auto;
}
.announcement-preview-empty {
  display: grid;
  place-content: center;
  justify-items: center;
  flex: 1;
  min-height: 386px;
  gap: 9px;
  padding: 24px;
  color: #8b999c;
  text-align: center;
}
.announcement-preview-empty svg {
  color: #87b8af;
}
.announcement-preview-empty strong {
  color: #62777a;
  font-size: 13px;
}
.announcement-preview-empty span {
  font-size: 12px;
}
.editor-view-write .announcement-preview-pane,
.editor-view-preview .announcement-write-pane {
  display: none;
}
.editor-view-write .announcement-edit,
.editor-view-preview .announcement-edit {
  grid-template-columns: minmax(0, 1fr);
}
.editor-view-write .announcement-write-pane {
  border-right: 0;
}
.announcement-editor-footer {
  align-items: center;
}
.announcement-editor-footer > span {
  min-width: 0;
}
.announcement-editor-footer > div {
  white-space: nowrap;
}
@media (max-width: 700px) {
  .announcement-history-head,
  .announcement-editor-top,
  .announcement-composer-head,
  .announcement-detail-footer,
  .announcement-editor-footer {
    align-items: stretch;
    flex-direction: column;
  }
  .announcement-history-actions {
    justify-content: space-between;
    flex-wrap: wrap;
  }
  .announcement-history-actions .el-switch {
    flex: 1 1 120px;
  }
  .announcement-history-actions .el-button {
    flex: 1 1 120px;
  }
  .announcement-table :deep(.el-table__cell) {
    padding-left: 0;
    padding-right: 0;
  }
  .announcement-table :deep(.el-table__header-wrapper th:nth-child(2)),
  .announcement-table :deep(.el-table__body-wrapper td:nth-child(2)) {
    display: none;
  }
  .announcement-detail-heading {
    gap: 8px;
    padding-right: 22px;
  }
  .announcement-detail-heading h2 {
    font-size: 17px;
  }
  .announcement-meta {
    grid-template-columns: 1fr;
  }
  .announcement-prose {
    max-height: 47vh;
  }
  .announcement-detail-footer > div,
  .announcement-editor-footer > div {
    justify-content: flex-end;
  }
  .announcement-editor-main {
    grid-template-columns: 1fr;
    gap: 12px;
  }
  .announcement-editor-form,
  .announcement-editor-status {
    padding: 14px;
  }
  .announcement-composer-head {
    gap: 10px;
  }
  .announcement-view-switch {
    align-self: stretch;
  }
  .announcement-view-switch .el-button {
    flex: 1;
  }
  .announcement-edit {
    grid-template-columns: 1fr;
    min-height: 370px;
  }
  .announcement-write-pane {
    border-right: 0;
    border-bottom: 1px solid #e8efed;
  }
  .announcement-write-pane :deep(.el-textarea),
  .announcement-write-pane :deep(.el-textarea__inner),
  .announcement-preview-content,
  .announcement-preview-empty {
    min-height: 310px;
    height: 310px;
  }
  .announcement-editor-toolbar {
    padding: 8px 10px;
  }
  .toolbar-separator {
    display: none;
  }
}
</style>
