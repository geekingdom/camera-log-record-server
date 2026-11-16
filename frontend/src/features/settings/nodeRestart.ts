// 节点 Worker 重启请求具有持久状态；浏览器只轮询结果，绝不把 HTTP 受理当作重启完成。
import { computed, ref } from "vue";
import { idempotencyKey } from "../../shared/api";

export type WorkerRestartStatus = "PENDING" | "ACCEPTED" | "PREPARING" | "STOPPING" | "STARTING" | "COMPLETED" | "RETRYING" | "FAILED";

export interface WorkerRestartRequest {
  requestId: string;
  nodeId: string;
  status: WorkerRestartStatus;
  error: string | null;
  updatedAt: string | null;
}

export interface NodeRestartSource {
  start: (nodeId: string, key: string, signal?: AbortSignal) => Promise<WorkerRestartRequest>;
  get: (nodeId: string, requestId: string, signal?: AbortSignal) => Promise<WorkerRestartRequest>;
}

const POLL_INTERVAL_MS = 1_000;
const MAX_POLLS = 120;
const SUBMISSION_TIMEOUT_MS = 10_000;
const terminal = (status: WorkerRestartStatus | null) => status === "COMPLETED" || status === "FAILED";

/**
 * 单节点仅保留一个请求状态。停止时使在途请求失效并中止网络读取，避免卸载后的迟到响应
 * 改写界面；查询错误保留 requestId，页面刷新后可由节点列表的 workerRestart 继续恢复。
 */
export function createNodeRestartController(nodeId: string, source: NodeRestartSource, initial?: WorkerRestartRequest | null) {
  const requestId = ref(initial?.requestId ?? null);
  const status = ref<WorkerRestartStatus | null>(initial?.status ?? null);
  const error = ref<string | null>(initial?.error ?? null);
  const updatedAt = ref<string | null>(initial?.updatedAt ?? null);
  const submitting = ref(false);
  const polling = ref(false);
  const completed = computed(() => status.value === "COMPLETED");
  const active = computed(() => Boolean(requestId.value) && !terminal(status.value));
  let timer: ReturnType<typeof setTimeout> | undefined;
  let controller: AbortController | undefined;
  let submissionController: AbortController | undefined;
  let generation = 0;
  let pollCount = 0;
  let pollingGeneration: number | undefined;
  let submissionKey: string | undefined;
  let submitPromise: Promise<void> | undefined;

  function clearTimer() {
    if (timer) clearTimeout(timer);
    timer = undefined;
  }
  function apply(value: WorkerRestartRequest) {
    requestId.value = value.requestId;
    status.value = value.status;
    error.value = value.error;
    updatedAt.value = value.updatedAt;
  }
  async function awaitWithTimeout<T>(operation: Promise<T>, abort: AbortController, timeoutMessage: string) {
    let rejectTimeout!: (reason: Error) => void;
    let rejectCancelled!: (reason: Error) => void;
    const timeout = new Promise<never>((_resolve, reject) => { rejectTimeout = reject; });
    const cancelled = new Promise<never>((_resolve, reject) => { rejectCancelled = reject; });
    const onAbort = () => rejectCancelled(new Error("请求已取消"));
    abort.signal.addEventListener("abort", onAbort, { once: true });
    const timeoutTimer = setTimeout(() => {
      rejectTimeout(new Error(timeoutMessage));
      abort.abort();
    }, SUBMISSION_TIMEOUT_MS);
    try {
      return await Promise.race([operation, timeout, cancelled]);
    } finally {
      clearTimeout(timeoutTimer);
      abort.signal.removeEventListener("abort", onAbort);
    }
  }
  function cancelSubmission(clearKey: boolean) {
    submissionController?.abort();
    submissionController = undefined;
    submitting.value = false;
    submitPromise = undefined;
    if (clearKey) submissionKey = undefined;
  }
  async function startWithTimeout(key: string) {
    const abort = new AbortController();
    submissionController = abort;
    try {
      return await awaitWithTimeout(
        source.start(nodeId, key, abort.signal), abort, "提交节点重启请求超时，请使用原幂等键重试。",
      );
    } finally {
      if (submissionController === abort) submissionController = undefined;
    }
  }
  function schedule(current: number) {
    clearTimer();
    if (current !== generation || !active.value || pollCount >= MAX_POLLS) {
      if (pollCount >= MAX_POLLS && active.value) error.value = "重启状态查询超时，请刷新页面后按请求状态继续查询。";
      return;
    }
    timer = setTimeout(() => void poll(current), POLL_INTERVAL_MS);
  }
  async function poll(current = generation) {
    if (current !== generation || !requestId.value || !active.value || pollingGeneration === current) return;
    clearTimer();
    const currentRequest = requestId.value;
    const abort = new AbortController();
    controller = abort;
    polling.value = true;
    pollingGeneration = current;
    pollCount += 1;
    try {
      const value = await awaitWithTimeout(
        source.get(nodeId, currentRequest, abort.signal), abort, "查询重启状态超时，请使用保留的请求编号重试。",
      );
      if (current !== generation || abort.signal.aborted || value.requestId !== currentRequest || value.nodeId !== nodeId) return;
      apply(value);
    } catch (cause) {
      // 停止和刷新都会先推进代次；当前代次上的 abort 只能是本地超时，需保留请求号并提示重试。
      if (current !== generation) return;
      // 状态未知时不能推断失败或成功，留下请求号供管理员刷新后追查。
      error.value = cause instanceof Error ? cause.message : "查询重启状态失败";
      return;
    } finally {
      if (controller === abort) controller = undefined;
      if (pollingGeneration === current) {
        pollingGeneration = undefined;
        polling.value = false;
      }
    }
    schedule(current);
  }
  function resume(value: WorkerRestartRequest | null | undefined) {
    generation += 1;
    controller?.abort();
    controller = undefined;
    // 列表已返回本节点活动请求即证明服务端持久化成功，旧提交键不再可用于下一次独立重启；
    // 网络异常和超时不经过此分支，继续保留其键供原请求重试。
    cancelSubmission(Boolean(value && value.nodeId === nodeId));
    clearTimer();
    pollCount = 0;
    pollingGeneration = undefined;
    polling.value = false;
    if (!value) return;
    if (value.nodeId !== nodeId) return;
    apply(value);
    if (active.value) void poll(generation);
  }
  async function request(confirmed: boolean) {
    if (!confirmed || submitting.value || active.value) return submitPromise;
    const current = ++generation;
    controller?.abort();
    controller = undefined;
    clearTimer();
    pollingGeneration = undefined;
    polling.value = false;
    submitting.value = true;
    error.value = null;
    status.value = null;
    requestId.value = null;
    submitPromise = (async () => {
      try {
        submissionKey ??= idempotencyKey();
        const value = await startWithTimeout(submissionKey);
        if (current !== generation || value.nodeId !== nodeId) return;
        apply(value);
        // 服务端已持久化 requestId 后重试走状态查询；下一次独立重启应生成新幂等键。
        submissionKey = undefined;
        if (active.value) void poll(current);
      } catch (cause) {
        if (current !== generation) return;
        error.value = cause instanceof Error ? cause.message : "提交节点重启失败";
      } finally {
        if (current === generation) {
          submitting.value = false;
          submitPromise = undefined;
        }
      }
    })();
    return submitPromise;
  }
  function retry() {
    if (!active.value) return;
    error.value = null;
    pollCount = 0;
    void poll(generation);
  }
  function stop() {
    generation += 1;
    clearTimer();
    controller?.abort();
    controller = undefined;
    cancelSubmission(true);
    pollingGeneration = undefined;
    polling.value = false;
  }

  if (initial && !terminal(initial.status)) void poll(generation);
  return { requestId, status, error, updatedAt, submitting, polling, active, completed, request, resume, retry, stop };
}
