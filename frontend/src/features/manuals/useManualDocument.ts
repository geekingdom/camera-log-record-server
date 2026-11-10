// 纯文档阅读使用独立的初次流与回读流，翻阅淘汰页不会中止后续正文索引。
import { computed, onBeforeUnmount, ref, watch, type Ref } from "vue";
import { publicManualApi, type Manual } from "./api";
import { MarkdownPageStream } from "./markdownPageStream";

export function useManualDocument(manualId: Ref<string | undefined>) {
  const detail = ref<Manual>();
  const loading = ref(false);
  const error = ref("");
  const markdownPage = ref(0);
  const streaming = ref(false);
  const replaying = ref(false);
  const contentLoading = computed(() => streaming.value || replaying.value);
  const contentComplete = ref(false);
  const pageCount = ref(0);
  const cache = new Map<number, string>();
  const cacheRevision = ref(0);
  const cacheLimit = 9;
  let generation = 0;
  let abort: AbortController | undefined;
  let replayAbort: AbortController | undefined;
  const currentMarkdownPage = computed(() => {
    cacheRevision.value;
    return cache.get(markdownPage.value) ?? "";
  });

  function keepPage(index: number, value: string) {
    cache.set(index, value);
    while (cache.size > cacheLimit) {
      const oldest = [...cache.keys()].find(key => key !== markdownPage.value);
      if (oldest === undefined) break;
      cache.delete(oldest);
    }
    cacheRevision.value += 1;
  }

  async function replayPage(target: number, manual: Manual, current: number, controller: AbortController) {
    const pages = new MarkdownPageStream();
    let index = 0;
    const valid = () => current === generation && replayAbort === controller && !controller.signal.aborted;
    function consume(values: string[]) {
      for (const value of values) {
        if (!valid()) return;
        if (index++ === target) {
          keepPage(target, value);
          // 目标页已恢复即关闭回读流，不重复下载其后的全部大文件。
          controller.abort();
          return;
        }
      }
    }
    try {
      await publicManualApi.streamMarkdown(manual.contentUrl || publicManualApi.contentUrl(manual.id), async chunk => {
        if (!valid()) return;
        consume(pages.push(chunk));
        await new Promise<void>(resolve => window.setTimeout(resolve, 0));
      }, controller.signal);
      consume(pages.finish());
    } catch (value) {
      if (valid()) error.value = value instanceof Error ? value.message : "使用手册正文暂时无法读取";
    } finally {
      if (current === generation && replayAbort === controller) replaying.value = false;
    }
  }

  function showPage(target: number) {
    if (target < 0 || target >= pageCount.value || !detail.value) return;
    markdownPage.value = target;
    replayAbort?.abort();
    replaying.value = false;
    if (cache.has(target)) return;
    const controller = new AbortController();
    replayAbort = controller;
    replaying.value = true;
    void replayPage(target, detail.value, generation, controller);
  }

  async function load(id: string | undefined) {
    abort?.abort();
    replayAbort?.abort();
    const controller = new AbortController();
    abort = controller;
    const current = ++generation;
    loading.value = Boolean(id);
    error.value = "";
    detail.value = undefined;
    cache.clear();
    cacheRevision.value += 1;
    pageCount.value = 0;
    markdownPage.value = 0;
    streaming.value = false;
    replaying.value = false;
    contentComplete.value = false;
    if (!id) return;
    try {
      const manual = await publicManualApi.detail(id, controller.signal);
      if (current !== generation) return;
      detail.value = manual;
      loading.value = false;
      if (manual.format === "html") {
        window.location.replace(manual.contentUrl || publicManualApi.contentUrl(manual.id));
        return;
      }
      if (manual.source !== "upload") {
        keepPage(0, manual.body ?? "");
        pageCount.value = 1;
        contentComplete.value = true;
        return;
      }
      streaming.value = true;
      const pages = new MarkdownPageStream();
      await publicManualApi.streamMarkdown(manual.contentUrl || publicManualApi.contentUrl(id), async chunk => {
        if (current !== generation) return;
        for (const value of pages.push(chunk)) {
          if (current !== generation) return;
          keepPage(pageCount.value++, value);
          if (pageCount.value % 4 === 0) await new Promise<void>(resolve => window.setTimeout(resolve, 0));
        }
      }, controller.signal);
      if (current !== generation) return;
      for (const value of pages.finish()) keepPage(pageCount.value++, value);
      contentComplete.value = true;
    } catch (value) {
      if (current !== generation || controller.signal.aborted) return;
      error.value = value instanceof Error ? value.message : "使用手册正文暂时无法读取";
    } finally {
      if (current === generation) {
        loading.value = false;
        streaming.value = false;
      }
    }
  }

  watch(manualId, id => { void load(id); }, { immediate: true });
  onBeforeUnmount(() => { generation += 1; abort?.abort(); replayAbort?.abort(); });
  return {
    detail, loading, error, markdownPage, currentMarkdownPage, contentLoading, contentComplete, pageCount,
    hasPage: (index: number) => cache.has(index),
    previousPage: () => showPage(markdownPage.value - 1),
    nextPage: () => showPage(markdownPage.value + 1),
  };
}
