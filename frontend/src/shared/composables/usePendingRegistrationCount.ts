// 管理员待审批注册数由应用壳层统一维护，避免账号页与导航分别轮询同一接口。
import { ref, watch, type Ref } from "vue";
import type { SessionUser } from "../api";
import { registrationApi } from "../registrationApi";

const POLL_INTERVAL_MS = 30_000;
const REQUEST_TIMEOUT_MS = 10_000;

interface PendingRegistrationCountOptions {
  authenticated: Ref<boolean>;
  user: Ref<SessionUser | undefined>;
  sessionGeneration: Ref<number>;
}

/**
 * 只在管理员会话中读取一条待审批记录以获得总量；会话代次与请求代次共同隔离
 * 降权、退出及迟到响应，保证旧管理员数据不会显示给后续会话。
 */
export function usePendingRegistrationCount(options: PendingRegistrationCountOptions) {
  const pendingRegistrations = ref(0);
  let timer: ReturnType<typeof setInterval> | undefined;
  let requestGeneration = 0;
  let active = false;
  let refreshQueued = false;
  let requestSequence = 0;
  let activeRequest = 0;
  let requestAbort: AbortController | undefined;
  let requestTimeout: ReturnType<typeof setTimeout> | undefined;

  const canReview = () => options.authenticated.value && options.user.value?.isAdmin === true;
  function abortRequest() {
    if (requestTimeout) clearTimeout(requestTimeout);
    requestTimeout = undefined;
    requestAbort?.abort();
    requestAbort = undefined;
    activeRequest = 0;
  }
  function invalidate() {
    requestGeneration += 1;
    refreshQueued = false;
    abortRequest();
    pendingRegistrations.value = 0;
  }
  async function refresh() {
    if (!active || !canReview()) return;
    // 慢网络下将轮询和审批后的即时刷新合并为一次尾随读取，不重叠也不遗漏最新总数。
    if (activeRequest) {
      refreshQueued = true;
      return;
    }
    const current = ++requestGeneration;
    const request = ++requestSequence;
    const controller = new AbortController();
    activeRequest = request;
    requestAbort = controller;
    requestTimeout = setTimeout(() => {
      if (activeRequest !== request) return;
      // 超时立即释放当前会话的单飞锁；旧 finally 由 request 标识隔离，不能干扰后续请求。
      controller.abort();
      requestAbort = undefined;
      requestTimeout = undefined;
      activeRequest = 0;
      if (refreshQueued) {
        refreshQueued = false;
        if (active && canReview()) void refresh();
      }
    }, REQUEST_TIMEOUT_MS);
    try {
      const page = await registrationApi.list(1, 1, { status: "PENDING" }, controller.signal);
      if (activeRequest === request && active && canReview() && current === requestGeneration)
        pendingRegistrations.value = page.total;
    } catch {
      // 暂态失败不保留可能已经过期的数字，也不在后台轮询时打断用户操作。
      if (activeRequest === request && active && current === requestGeneration) pendingRegistrations.value = 0;
    } finally {
      if (activeRequest !== request) return;
      if (requestTimeout) clearTimeout(requestTimeout);
      requestTimeout = undefined;
      requestAbort = undefined;
      activeRequest = 0;
      if (refreshQueued) {
        refreshQueued = false;
        if (active && canReview()) void refresh();
      }
    }
  }
  function start() {
    if (active) return;
    active = true;
    void refresh();
    timer = setInterval(() => void refresh(), POLL_INTERVAL_MS);
  }
  function stop() {
    active = false;
    if (timer) clearInterval(timer);
    timer = undefined;
    invalidate();
  }

  watch(
    [
      () => options.authenticated.value,
      () => options.user.value?.id,
      () => options.user.value?.isAdmin,
      options.sessionGeneration,
    ],
    () => {
      invalidate();
      if (active && canReview()) void refresh();
    },
  );

  return { pendingRegistrations, refresh, start, stop };
}
