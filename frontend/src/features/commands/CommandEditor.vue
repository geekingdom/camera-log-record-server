<script setup lang="ts">
// 可复用命令编辑器：输入草稿独立于已保存数组，回车遵守中文输入法 composition 状态。
import { ref } from "vue";
import { ElMessage } from "element-plus";
import { Plus, Trash2, ArrowUp, ArrowDown } from "lucide-vue-next";
import type { InitialCommand, ScheduledCommand } from "../../shared/types";
import CommonCommandInput from "../../shared/CommonCommandInput.vue";
import { confirmAndRemoveItem } from "./removeCommand";
const initial = defineModel<InitialCommand[]>("initialCommands", {
  required: true,
});
const scheduled = defineModel<ScheduledCommand[]>("scheduledCommands", {
  required: true,
});
const draft = ref(""),
  composing = ref(false);
// 仅在非组合输入阶段接收回车，避免中文候选词确认时意外增加命令。
function addInitial(event?: KeyboardEvent) {
  if (composing.value || event?.isComposing) return;
  event?.preventDefault();
  if (!draft.value.trim()) return;
  if (/[\r\n\0]/.test(draft.value))
    return ElMessage.warning("每项必须为一条单行命令");
  initial.value = [
    ...initial.value,
    {
      command: draft.value,
      newline: "\n",
      delaySeconds: 0,
      prompt: null,
      timeoutSeconds: 30,
    },
  ];
  draft.value = "";
}
function move(index: number, step: number) {
  const items = [...initial.value],
    target = index + step;
  if (target < 0 || target >= items.length) return;
  [items[index], items[target]] = [items[target], items[index]];
  initial.value = items;
}
function removeInitial(item: InitialCommand) {
  return confirmAndRemoveItem(
    initial,
    item,
    "确认删除这条初始化命令吗？",
    "确认删除初始化命令",
  );
}
function removeScheduled(item: ScheduledCommand) {
  return confirmAndRemoveItem(
    scheduled,
    item,
    "确认删除这条定时命令吗？",
    "确认删除定时命令",
  );
}
function validate() {
  if (scheduled.value.some(item => /outputopen|outputclose/i.test(item.command))) {
    ElMessage.warning("定时命令禁止包含outputOpen或outputClose（含分号组合命令）");
    return false;
  }
  if (draft.value.trim()) {
    ElMessage.warning("初始化命令输入框还有未添加的内容，请回车添加或清空");
    return false;
  }
  if (
    [...initial.value, ...scheduled.value].some(
      (item) => !item.command.trim() || /[\r\n\0]/.test(item.command),
    )
  ) {
    ElMessage.warning("命令必须为非空单行文本");
    return false;
  }
  if (
    scheduled.value.some(
      (item) =>
        !Number.isInteger(item.totalExecutions) ||
        item.totalExecutions < 1 ||
        !Number.isInteger(item.intervalSeconds) ||
        item.intervalSeconds < 1,
    )
  ) {
    ElMessage.warning("执行总次数和间隔秒数必须为正整数");
    return false;
  }
  return true;
}
defineExpose({ validate });
</script>
<template>
  <h3>初始化命令</h3>
  <div v-for="(item, index) in initial" :key="index" class="initial-row">
    <span class="command-number">{{ index + 1 }}</span>
    <CommonCommandInput
      v-model="item.command"
      :ariaLabel="'初始化命令 ' + (index + 1)"
    />
    <el-tooltip content="上移"
      ><el-button
        :icon="ArrowUp"
        :disabled="index === 0"
        aria-label="上移"
        @click="move(index, -1)"
    /></el-tooltip>
    <el-tooltip content="下移"
      ><el-button
        :icon="ArrowDown"
        :disabled="index === initial.length - 1"
        aria-label="下移"
        @click="move(index, 1)"
    /></el-tooltip>
    <el-tooltip content="删除"
      ><el-button
        :icon="Trash2"
        aria-label="删除初始化命令"
        @click="removeInitial(item)"
    /></el-tooltip>
  </div>
  <div class="command-entry">
    <CommonCommandInput
      v-model="draft"
      ariaLabel="新增初始化命令"
      placeholder="初始化命令"
      @submit="addInitial"
    />
    <el-button :icon="Plus" aria-label="添加初始化命令" @click="addInitial()" />
  </div>
  <el-collapse v-if="initial.length"
    ><el-collapse-item title="初始化高级设置" name="advanced">
      <div v-for="(item, index) in initial" :key="index" class="advanced-row">
        <span class="advanced-number">命令 {{ index + 1 }}</span>
        <label class="advanced-field"><el-tooltip content="可选。等待设备后续输出包含此文本；留空不等待提示符。按字面匹配，不是正则表达式。"><span>提示符匹配（可选）</span></el-tooltip>
        <el-input v-model="item.prompt" placeholder="例如 #" :aria-label="`初始化命令 ${index + 1} 提示符`" /></label>
        <label class="advanced-field"><el-tooltip content="当前命令处理结束后、发送下一条初始化命令前的等待时间。0 表示不额外等待。"><span>发送后延时（秒）</span></el-tooltip>
        <el-input-number
          v-model="item.delaySeconds"
          :min="0"
          :max="3600"
          :aria-label="`初始化命令 ${index + 1} 发送后延时秒数`"
        /></label>
        <label class="advanced-field"><el-tooltip content="配置提示符时，等待该提示符的最长时间；留空提示符时此项不生效。"><span>提示符等待超时（秒）</span></el-tooltip>
        <el-input-number
          v-model="item.timeoutSeconds"
          :min="1"
          :max="3600"
          :aria-label="`初始化命令 ${index + 1} 等待超时秒数`"
        /></label>
      </div> </el-collapse-item
  ></el-collapse>
  <h3>定时命令</h3>
  <div
    v-for="(item, index) in scheduled"
    :key="index"
    class="schedule-edit-row"
  >
    <el-form-item label="命令"
      ><CommonCommandInput v-model="item.command" :ariaLabel="`定时命令 ${index + 1}`"
    /></el-form-item>
    <el-form-item label="执行总次数"
      ><el-input-number
        v-model="item.totalExecutions"
        :min="1"
        :precision="0"
        controls-position="right"
    /></el-form-item>
    <el-form-item label="间隔（秒）"
      ><el-input-number
        v-model="item.intervalSeconds"
        :min="1"
        :precision="0"
        controls-position="right"
    /></el-form-item>
    <el-tooltip content="删除"
      ><el-button
        :icon="Trash2"
        aria-label="删除定时命令"
        @click="removeScheduled(item)"
    /></el-tooltip>
  </div>
  <el-button
    :icon="Plus"
    @click="
      scheduled = [
        ...scheduled,
        { command: '', totalExecutions: 1, intervalSeconds: 60 },
      ]
    "
    >添加定时命令</el-button
  >
</template>
<style scoped>
.initial-row,
.command-entry,
.advanced-row {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-bottom: 8px;
}
.advanced-row { display: grid; grid-template-columns: 60px minmax(0, 1fr) 170px 180px; align-items: end; }
.advanced-field { display: flex; flex-direction: column; min-width: 0; gap: 6px; font-size: 12px; color: #526367; }
.advanced-field .el-input-number { width: 100%; min-width: 0; }
.advanced-number { align-self: center; font-size: 12px; color: #526367; }
.initial-row .el-input,
.command-entry .el-input,
.initial-row :deep(.el-autocomplete),
.command-entry :deep(.el-autocomplete) {
  flex: 1;
  min-width: 0;
}
.command-number {
  width: 20px;
  flex-shrink: 0;
  color: #647067;
}
.schedule-edit-row {
  display: grid;
  grid-template-columns: minmax(150px, 1fr) 150px 150px 36px;
  gap: 8px;
  align-items: center;
}
.initial-row .el-button + .el-button {
  margin-left: 0;
}
@media (max-width: 640px) {
  .schedule-edit-row {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  }
  .schedule-edit-row .el-form-item { min-width: 0; }
  .schedule-edit-row .el-input-number { width: 100%; min-width: 0; }
  .schedule-edit-row .el-form-item:first-child {
    grid-column: 1/-1;
  }
  .advanced-row {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  }
  .advanced-number, .advanced-field:first-of-type { grid-column: 1 / -1; }
}
</style>
