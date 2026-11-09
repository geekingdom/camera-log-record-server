<script setup lang="ts">
// 节点历史日历只请求当前可见月份附近的数据，迟到响应不能覆盖新的节点或月份。
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { api } from "../../shared/api";

const props = defineProps<{ nodeId: string; anchor: Date }>();
const range = defineModel<[string, string] | null>({ required: true });
const defaultDates = computed(() => [props.anchor, props.anchor]);
const days = ref(new Set<string>());
const loading = ref(false);
const error = ref(false);
let generation = 0;

async function load(dates: Date[]) {
  const current = ++generation;
  days.value = new Set(); loading.value = true; error.value = false;
  const months = new Set<string>();
  for (const date of dates) {
    if (!Number.isFinite(date.getTime())) continue;
    for (const offset of [-1, 0, 1]) months.add(new Date(Date.UTC(date.getFullYear(), date.getMonth() + offset, 1)).toISOString().slice(0, 7));
  }
  try {
    const responses = await Promise.all([...months].map(month => api.nodeHistoryDates(props.nodeId, month)));
    if (current === generation) days.value = new Set(responses.flatMap(response => response.days));
  } catch {
    if (current === generation) error.value = true;
  } finally {
    if (current === generation) loading.value = false;
  }
}

function panelChange(value: Date | Date[]) { void load(Array.isArray(value) ? value : [value]); }
function visibleChange(visible: boolean) {
  if (visible) void load([props.anchor]);
  else { generation++; loading.value = false; }
}

watch(() => props.nodeId, () => { generation++; days.value = new Set(); error.value = false; });
onBeforeUnmount(() => { generation++; });
</script>

<template>
  <div class="history-calendar-control">
    <el-date-picker v-model="range" type="datetimerange" value-format="YYYY-MM-DD HH:mm:ss" format="YYYY-MM-DD HH:mm:ss"
      range-separator="至" start-placeholder="开始时间" end-placeholder="结束时间" :default-value="defaultDates"
      :teleported="false" popper-class="history-calendar-popper" aria-label="节点趋势自定义时间范围（北京时间）"
      @panel-change="panelChange" @visible-change="visibleChange">
      <template #default="cell">
        <div class="el-date-table-cell history-calendar-cell" :class="{ 'has-history': days.has(cell.dayjs.format('YYYY-MM-DD')) }"
          :title="`${cell.dayjs.format('YYYY-MM-DD')}${days.has(cell.dayjs.format('YYYY-MM-DD')) ? ' 有节点历史' : ''}`">
          <span class="el-date-table-cell__text">{{ cell.text }}</span>
          <i v-if="days.has(cell.dayjs.format('YYYY-MM-DD'))" class="history-calendar-dot" aria-label="有节点历史" />
        </div>
      </template>
    </el-date-picker>
    <span class="history-calendar-legend" role="status"><template v-if="loading">正在查询历史日期...</template><template v-else-if="error">日期标记加载失败，重新打开日历可重试</template><template v-else><i class="history-legend-dot" />圆点表示该节点当日有历史数据（上海日期）</template></span>
  </div>
</template>

<style scoped>
.history-calendar-control { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; min-width: 0; max-width: 100%; }
.history-calendar-legend { display: inline-flex; align-items: center; gap: 6px; color: var(--el-text-color-secondary); font-size: 12px; }
.history-calendar-cell { position: relative; }.history-calendar-cell.has-history { font-weight: 600; }
.history-calendar-dot, .history-legend-dot { width: 5px; height: 5px; border-radius: 50%; background: var(--el-color-success); }
.history-calendar-dot { position: absolute; left: calc(50% + 9px); top: 4px; box-shadow: 0 0 0 1px var(--el-bg-color-overlay); }
</style>
<style>
@media (max-width: 767px) {
  .history-calendar-popper { position: fixed !important; inset: 8vh auto auto 14px !important; transform: none !important; max-height: 84vh; overflow-y: auto; }
  .history-calendar-popper .el-date-range-picker { width: min(646px, calc(100vw - 28px)); }
  .history-calendar-popper .el-date-range-picker__content { display: block; width: 100%; }
  .history-calendar-popper .el-picker-panel__body { min-width: 0; max-height: calc(84vh - 180px); overflow-y: auto; }
  .history-calendar-popper .el-date-range-picker__time-header { display: flex; flex-wrap: wrap; }
}
</style>
