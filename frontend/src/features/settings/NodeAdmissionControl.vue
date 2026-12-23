<script setup lang="ts">
// 节点准入开关只代表后续任务的调度资格；既有采集必须由服务端先安全关闭并迁移。
import { computed, onBeforeUnmount, ref } from "vue";
import { CirclePause, Play } from "lucide-vue-next";
import { ElMessage } from "element-plus";
import { ApiError } from "../../shared/api";
import { confirmAction } from "../../shared/confirm";
import { settingsApi, type NodeConfig } from "./api";

const props = defineProps<{ node: NodeConfig }>();
const emit = defineEmits<{ updated: [node: NodeConfig]; refresh: [] }>();
const submitting = ref(false);
const error = ref("");
const nodeId = props.node.id;
let mounted = true;

const actionLabel = computed(() => props.node.accepting ? "停用" : "启用");
const buttonHint = computed(() => {
  if (submitting.value) return `正在${actionLabel.value}节点准入`;
  if (props.node.accepting) return "停止这个节点接收新采集任务；已有采集将由服务端安全迁移";
  return "恢复这个节点接收后续采集任务；不会复活已停止的任务";
});
const stateText = computed(() => {
  if (props.node.accepting) return "正在准入新任务";
  // 新服务端给出 drainingTasks 时它才是精确迁移等待数；旧服务端回退 activeTasks，
  // 仍不把停用的 PATCH 成功响应误读为迁移已经完成。
  const waiting = props.node.drainingTasks ?? props.node.activeTasks ?? 0;
  if (waiting) return `已停用新任务；${waiting} 个已有采集正在安全迁移或等待可用节点`;
  return "已停用新任务";
});

async function changeAdmission() {
  if (submitting.value || !props.node.registered) return;
  const target = !props.node.accepting;
  const { id, version, accepting } = props.node;
  error.value = "";
  submitting.value = true;
  try {
    const message = target
      ? `确认启用节点“${id}”的新任务准入吗？后续调度可再次选择该节点；已停止的任务不会因此恢复。`
      : `确认停用节点“${id}”的新任务准入吗？停用后立即禁止新任务。已有采集会先安全关闭并迁移；没有可用节点时会保持等待，不会强制中断或误报已迁移。`;
    const confirmed = await confirmAction(message, `确认${target ? "启用" : "停用"}节点准入`);
    // 弹窗期间表格可能刷新，不能把旧确认写入同 ID 的新版本配置。
    if (!confirmed || !mounted || props.node.id !== nodeId || props.node.version !== version || props.node.accepting !== accepting) return;
    const updated = await settingsApi.updateNode(id, { version, accepting: target });
    if (!mounted || props.node.id !== nodeId) return;
    emit("updated", updated);
    ElMessage.success(target ? "节点已启用新任务准入" : "节点已停止新任务准入；已有采集将安全迁移或等待");
  } catch (reason) {
    if (!mounted) return;
    if (reason instanceof ApiError && reason.status === 409) {
      error.value = "节点配置已被其他管理员修改，请刷新后确认当前状态再重试";
    } else error.value = reason instanceof Error ? reason.message : `${actionLabel.value}节点准入失败`;
    ElMessage.error(error.value);
  } finally {
    if (mounted) submitting.value = false;
  }
}

onBeforeUnmount(() => { mounted = false; });
</script>

<template>
  <div class="node-admission-control">
    <el-tooltip :content="buttonHint" placement="left">
      <el-button text :type="node.accepting ? 'warning' : 'success'" :icon="node.accepting ? CirclePause : Play" :loading="submitting" :disabled="submitting || !node.registered" :aria-label="`${actionLabel}节点 ${node.id} 的新任务准入`" @click="changeAdmission">{{ actionLabel }}</el-button>
    </el-tooltip>
    <p class="node-admission-status" :class="{ paused: !node.accepting }" role="status">{{ stateText }}</p>
    <p v-if="error" class="node-admission-error" role="alert">{{ error }}<el-button text size="small" aria-label="刷新节点准入状态" @click="emit('refresh')">刷新</el-button></p>
  </div>
</template>

<style scoped>
.node-admission-control { display: grid; gap: 4px; min-width: 0; }.node-admission-status, .node-admission-error { margin: 0; font-size: 12px; line-height: 1.45; overflow-wrap: anywhere; }.node-admission-status { color: #067647; }.node-admission-status.paused { color: #9a6700; }.node-admission-error { color: #b42318; }
</style>
