<script setup lang="ts">
// Markdown默认不信任HTML；图表开启strict隔离，异步结果只提交给当前正文。
import { nextTick, ref, watch } from "vue";
import { Marked, type Tokens } from "marked";
import DOMPurify from "dompurify";
const props = defineProps<{ body: string }>();
const root = ref<HTMLElement>();
const html = ref("");
let generation = 0;

/** 将未经 Markdown 语法表达的 HTML 一律作为正文显示，避免未知标签被净化器静默移除。 */
function escapeHtml(text: string) {
  return text.replace(
    /[&<>"']/g,
    (character) =>
      ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;",
      })[character] ?? character,
  );
}

// 独立实例只覆盖原始 HTML 的处理；不能向 parse 传入不完整 renderer，否则会丢失段落等默认渲染器。
const announcementMarkdown = new Marked({
  breaks: true,
  renderer: {
    html({ text }: Tokens.HTML | Tokens.Tag) {
      return escapeHtml(text);
    },
  },
});

watch(
  () => props.body,
  async (body) => {
    const current = ++generation;
    let rendered: string;
    try {
      rendered = await announcementMarkdown.parse(body);
    } catch {
      if (current !== generation) return;
      html.value = "<p class=\"announcement-render-error\">公告内容暂时无法显示，请检查 Markdown 语法后重试。</p>";
      return;
    }
    if (current !== generation) return;
    html.value = DOMPurify.sanitize(rendered, {
      FORBID_TAGS: ["style", "iframe", "form", "input", "video", "audio"],
      FORBID_ATTR: ["style"],
    });
    await nextTick();
    if (current !== generation || !root.value) return;
    const blocks = Array.from(
      root.value.querySelectorAll("code.language-mermaid"),
    );
    if (!blocks.length) return;
    const { default: mermaid } = await import("mermaid");
    // 使用原生 SVG 文本节点，避免 strict 图表在净化后依赖 foreignObject 而只剩空图形。
    mermaid.initialize({
      startOnLoad: false,
      securityLevel: "strict",
      htmlLabels: false,
      maxTextSize: 30000,
    });
    for (const [index, block] of blocks.entries()) {
      if (current !== generation) return;
      try {
        const { svg } = await mermaid.render(
          `announcement-${crypto.randomUUID?.() ?? Date.now()}-${index}`,
          block.textContent ?? "",
        );
        if (current !== generation || !block.isConnected) return;
        const container = document.createElement("div");
        container.className = "announcement-diagram";
        container.innerHTML = DOMPurify.sanitize(svg, {
          USE_PROFILES: { svg: true, svgFilters: true },
        });
        block.parentElement?.replaceWith(container);
      } catch {
        // 保留原始代码，错误图表不影响正文与其它图表。
        block.parentElement?.setAttribute(
          "title",
          "图表语法无法解析，显示源代码",
        );
      }
    }
  },
  { immediate: true },
);
</script>
<template>
  <article ref="root" class="announcement-content" v-html="html" />
</template>
<style scoped>
.announcement-content {
  line-height: 1.75;
  overflow-wrap: anywhere;
}
.announcement-content :deep(img),
.announcement-content :deep(svg) {
  max-width: 100%;
  height: auto;
}
.announcement-content :deep(p) {
  white-space: pre-wrap;
}
.announcement-content :deep(.announcement-render-error) {
  color: #a4671c;
}
.announcement-content :deep(pre) {
  overflow-x: auto;
  overflow-y: hidden;
  padding: 12px;
  background: #f3f6f7;
  border-radius: 6px;
  white-space: pre-wrap;
}
.announcement-content :deep(pre code) {
  display: block;
  min-width: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.announcement-content :deep(table) {
  display: block;
  overflow: auto;
  border-collapse: collapse;
}
.announcement-content :deep(td),
.announcement-content :deep(th) {
  padding: 6px 10px;
  border: 1px solid #dce5e7;
}
</style>
