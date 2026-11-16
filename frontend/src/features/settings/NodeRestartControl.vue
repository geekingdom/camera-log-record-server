<script setup lang="ts">
// 重启入口只呈现持久请求的观察状态；请求受理并不代表新的 Worker 已健康。
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { RefreshCw, RotateCw } from "lucide-vue-next";
import { confirmAction } from "../../shared/confirm";
import type { NodeConfig } from "./api";
import { settingsApi } from "./api";
import { createNodeRestartController, type WorkerRestartStatus } from "./nodeRestart";

const props = defineProps<{ node: NodeConfig }>();
const confirming = ref(false);
const nodeId = props.node.id;
let mounted = true;
const restart = createNodeRestartController(nodeId, {
  start: (id, key, signal) => settingsApi.startWorkerRestart(id, key, signal),
  get: (id, requestId, signal) => settingsApi.workerRestart(id, requestId, signal),
}, props.node.workerRestart);

const disabledReason = computed(() => {
  if (!props.node.online) return "节点离线，无法将受控重启请求发送到当前 Worker";
  if (confirming.value) return "正在等待重启确认";
  if (restart.submitting.value) return "正在提交重启请求";
  if (restart.active.value) return "该节点已有进行中的重启请求";
  return "受控重启 Worker；会中断该节点当前采集和下载，直到新进程健康才显示完成";
});
const statusText = computed(() => {
  const labels: Record<WorkerRestartStatus, string> = {
    PENDING: "等待节点受理", ACCEPTED: "节点已受理", PREPARING: "准备中", STOPPING: "正在停止旧进程",
    STARTING: "正在启动新进程", RETRYING: "正在重试", COMPLETED: "新进程已健康", FAILED: "重启失败",
  };
  return restart.status.value ? labels[restart.status.value] : "";
});
const statusType = computed(() => restart.status.value === "COMPLETED" ? "success" : restart.status.value === "FAILED" ? "danger" : "warning");

async function requestRestart() {
  if (confirming.value || !props.node.online || restart.submitting.value || restart.active.value) return;
  confirming.value = true;
  try {
    const confirmed = await confirmAction(
      `确认受控重启节点“${props.node.id}”的 Worker 吗？该操作会中断此节点当前采集和下载；仅当新进程健康后才会显示完成。`,
      "确认重启节点 Worker",
    );
    // 确认框期间表格可刷新；目标节点改变或组件卸载后不能把旧确认提交给新节点。
    if (mounted && props.node.id === nodeId) await restart.request(confirmed);
  } finally {
    confirming.value = false;
  }
}

// 列表刷新只会带回未终态请求；新请求或页面恢复时重新开始观察，避免重复定时器。
watch(() => props.node.workerRestart, value => {
  if (value && (value.requestId !== restart.requestId.value || restart.error.value)) restart.resume(value);
});
onBeforeUnmount(() => { mounted = false; restart.stop(); });
</script>

<template>
  <div class="node-restart-control">
    <el-tooltip :content="disabledReason" placement="left">
      <el-button text type="warning" :icon="RotateCw" :loading="confirming || restart.submitting.value" :disabled="!node.online || confirming || restart.submitting.value || restart.active.value" :aria-label="`重启节点 ${node.id} 的 Worker`" @click="requestRestart">重启</el-button>
    </el-tooltip>
    <p v-if="restart.status.value" class="node-restart-status" :class="statusType"><span>{{ statusText }}</span><time v-if="restart.updatedAt.value">{{ new Date(restart.updatedAt.value).toLocaleString("zh-CN", { hour12: false }) }}</time></p>
    <p v-if="restart.error.value" class="node-restart-error" role="alert">{{ restart.error.value }}<template v-if="restart.requestId.value">（请求 {{ restart.requestId.value }}）</template><el-tooltip v-if="restart.active.value" content="使用保留的请求编号重新读取持久状态"><el-button text :icon="RefreshCw" aria-label="重新查询节点重启状态" @click="restart.retry" /></el-tooltip></p>
  </div>
</template>

<style scoped>
.node-restart-control { display: grid; gap: 4px; min-width: 0; }.node-restart-status, .node-restart-error { margin: 0; font-size: 12px; line-height: 1.45; overflow-wrap: anywhere; }.node-restart-status { color: #9a6700; }.node-restart-status.success { color: #067647; }.node-restart-status.danger, .node-restart-error { color: #b42318; }.node-restart-status time { display: block; color: #829095; font-size: 11px; }
</style>
