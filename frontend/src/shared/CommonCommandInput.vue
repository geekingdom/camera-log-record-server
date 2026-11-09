<script setup lang="ts">
// 常用命令输入：保留任意自定义文本，同时按当前字面输入查询启用的全局快捷命令。
import { onBeforeUnmount, ref } from "vue";
import { api, type CommonCommandSuggestion } from "./api";

const value = defineModel<string>({ required: true });
const emit = defineEmits<{ submit: [KeyboardEvent] }>();
const props = withDefaults(defineProps<{ ariaLabel: string; placeholder?: string }>(), {
  placeholder: "输入命令",
});

const composing = ref(false);
const suggestions = ref<Suggestion[]>([]);
let generation = 0;
let abort: AbortController | undefined;

type Suggestion = CommonCommandSuggestion;

// 请求编号与取消信号共同隔离旧输入的迟到响应及组件卸载后的异步回写。
async function fetchSuggestions(query: string, done: (items: Suggestion[]) => void) {
  const current = ++generation;
  abort?.abort();
  if (composing.value || !query.trim()) {
    suggestions.value = [];
    done([]);
    return;
  }
  abort = new AbortController();
  try {
    const page = await api.commonCommands(query, abort.signal);
    if (current === generation) {
      suggestions.value = page.items.map(({ id, command, description }) => ({ id, command, description }));
      done(suggestions.value);
    }
  } catch (error) {
    if (current === generation && !(error instanceof DOMException && error.name === "AbortError")) {
      suggestions.value = [];
      done([]);
    }
  }
}
function selectSuggestion(item: Suggestion) {
  ++generation;
  abort?.abort();
  suggestions.value = [];
  value.value = item.command;
}
function completeComposition() {
  composing.value = false;
}
function handleEnter(event: KeyboardEvent) {
  // Element Plus 可能在事件冒泡到此处前关闭 Teleport 弹层，故以当前查询候选而非可见状态阻止草稿提交。
  if (!event.isComposing && !composing.value && !suggestions.value.length) emit("submit", event);
}
onBeforeUnmount(() => {
  ++generation;
  abort?.abort();
});
</script>

<template>
  <el-autocomplete
    v-model="value"
    :aria-label="props.ariaLabel"
    :placeholder="props.placeholder"
    :fetch-suggestions="fetchSuggestions"
    value-key="command"
    :trigger-on-focus="false"
    clearable
    @select="selectSuggestion"
    @compositionstart="composing = true"
    @compositionend="completeComposition"
    @keydown.enter="handleEnter"
  >
    <template #default="{ item }">
      <div class="common-command-option">{{ item.command }}</div>
      <small v-if="item.description">{{ item.description }}</small>
    </template>
  </el-autocomplete>
</template>

<style scoped>
.common-command-option { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
small { display: block; overflow: hidden; color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.35; text-overflow: ellipsis; white-space: nowrap; }
</style>
