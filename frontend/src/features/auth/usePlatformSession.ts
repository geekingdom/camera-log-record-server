// 平台会话状态集中处理登录、恢复、改密和失效事件；领域数据刷新仍由装配层显式注入。
import { ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { confirmAction } from "../../shared/confirm";
import {
  authApi,
  clearToken,
  type SessionUser,
} from "../../shared/api";

interface SessionOptions {
  /** 登录或恢复成功后由根协调层加载该账号可见的领域数据。 */
  loadInitial(user: SessionUser, generation: number): Promise<void>;
  /** 本地会话失效时先撤销页面编辑态和异步请求，再向服务端注销。 */
  clearWorkspace(): void;
  /** 用户主动改密完成后刷新当前工作区。 */
  refreshWorkspace(): Promise<void>;
}

/** 会话代次使旧登录、恢复和领域加载回调无法覆盖后来的登录状态。 */
export function usePlatformSession(options: SessionOptions) {
  const authenticated = ref(false);
  const busy = ref(false);
  const user = ref<SessionUser>();
  const passwordOpen = ref(false);
  const passwordSaving = ref(false);
  const restoring = ref(false);
  const restoreError = ref<string>();
  const generation = ref(0);
  let identityRefreshTimer: ReturnType<typeof setTimeout> | undefined;
  let identityRefreshing = false;
  let monitoringIdentity = false;
  let logoutConfirmation: Promise<void> | undefined;

  const reportError = (value: unknown) =>
    ElMessage.error(value instanceof Error ? value.message : "请求失败");

  /** 清除本地身份和领域视图；调用方负责先确认自己仍是当前会话代次。 */
  function clearLocalSession() {
    authenticated.value = false;
    user.value = undefined;
    passwordOpen.value = false;
    restoring.value = false;
    restoreError.value = undefined;
    options.clearWorkspace();
  }

  /** 会话恢复中的资料加载错误保留给界面重试，不能把已确认身份误报为退出。 */
  function recoveryMessage(value: unknown) {
    return value instanceof Error ? value.message : "初始资料加载失败，请重试";
  }

  /** 按上海自然日计算下一个零点，权限截止日只精确到天，不能依赖浏览器所在时区。 */
  function millisecondsUntilShanghaiMidnight(now = new Date()) {
    const parts = new Intl.DateTimeFormat("en-US", {
      timeZone: "Asia/Shanghai", year: "numeric", month: "numeric", day: "numeric",
    }).formatToParts(now);
    const value = (type: string) => Number(parts.find((part) => part.type === type)?.value);
    const nextMidnight = Date.UTC(value("year"), value("month") - 1, value("day") + 1) - 8 * 60 * 60 * 1000;
    return Math.max(1_000, nextMidnight - now.getTime());
  }

  /** 只刷新身份快照；导航会响应 isAdmin 与 scope 的变化，具体资源操作仍由服务端再次鉴权。 */
  async function refreshIdentity() {
    if (!authenticated.value || identityRefreshing) return;
    const current = generation.value;
    identityRefreshing = true;
    try {
      const refreshed = await authApi.me();
      if (current !== generation.value) return;
      user.value = refreshed.user;
      passwordOpen.value = refreshed.user.mustChangePassword;
    } catch {
      // request() 在认证失效时已派发 auth-required；这里避免将网络瞬态误当作本地退出。
    } finally {
      identityRefreshing = false;
    }
  }

  function scheduleIdentityRefresh() {
    if (identityRefreshTimer) clearTimeout(identityRefreshTimer);
    if (!monitoringIdentity || !authenticated.value) return;
    identityRefreshTimer = setTimeout(() => {
      void refreshIdentity().finally(scheduleIdentityRefresh);
    }, millisecondsUntilShanghaiMidnight());
  }

  function refreshIdentityWhenVisible() {
    if (document.visibilityState === "visible") void refreshIdentity();
  }

  async function establish(sessionUser: SessionUser, current: number) {
    if (current !== generation.value) return false;
    user.value = sessionUser;
    passwordOpen.value = sessionUser.mustChangePassword;
    if (current !== generation.value) return false;
    authenticated.value = true;
    restoreError.value = undefined;
    if (!sessionUser.mustChangePassword) {
      try {
        await options.loadInitial(sessionUser, current);
      } catch (value) {
        if (current !== generation.value) return false;
        restoreError.value = recoveryMessage(value);
      }
    }
    if (current !== generation.value) return false;
    scheduleIdentityRefresh();
    return true;
  }

  /** 登录成功才返回 true，供输入组件在成功后清除密码框。 */
  async function login(username: string, password: string) {
    if (!username.trim() || !password) {
      ElMessage.warning("请输入用户名和密码");
      return false;
    }
    busy.value = true;
    const current = ++generation.value;
    restoreError.value = undefined;
    try {
      const loggedIn = await authApi.login(username.trim(), password);
      return await establish(loggedIn.user, current);
    } catch (value) {
      if (current === generation.value) {
        clearLocalSession();
        reportError(value);
      }
      return false;
    } finally {
      if (current === generation.value) busy.value = false;
    }
  }

  async function restore() {
    const current = ++generation.value;
    restoring.value = true;
    restoreError.value = undefined;
    try {
      const restored = await authApi.me();
      await establish(restored.user, current);
    } catch (value) {
      if (current === generation.value) {
        // 明确的认证失效会由 request() 触发 auth-required 并结束当前会话；
        // 其它网络或初始化问题必须保留为可重试状态，不能擅自清除会话。
        restoreError.value = recoveryMessage(value);
      }
    } finally {
      if (current === generation.value) restoring.value = false;
    }
  }

  /** 用户可在暂态失败后重新读取当前会话，不必重新输入凭据。 */
  async function retryRestore() {
    if (restoring.value) return;
    await restore();
  }

  /** 认证失效只清除本地状态，不能再请求注销接口以免 401 事件递归。 */
  function invalidateSession() {
    const current = ++generation.value;
    busy.value = false;
    passwordSaving.value = false;
    clearToken();
    clearLocalSession();
    return current;
  }

  /** 人工退出先确认并单飞；确认期间代次变化表示已有新会话，不能再清除它。 */
  async function logout() {
    if (logoutConfirmation) return logoutConfirmation;
    const confirmedGeneration = generation.value;
    const confirmation = (async () => {
      try {
        await ElMessageBox.confirm("确认退出当前登录会话？", "确认退出", {
          confirmButtonText: "确认退出",
          cancelButtonText: "取消",
          type: "warning",
        });
      } catch (value) {
        if (value !== "cancel" && value !== "close") reportError(value);
        return;
      }
      if (confirmedGeneration !== generation.value) return;
      const current = invalidateSession();
      try {
        await authApi.logout();
      } catch {
        /* 会话已失效时仍完成本地退出。 */
      }
      if (current === generation.value) clearToken();
    })();
    logoutConfirmation = confirmation;
    try {
      await confirmation;
    } finally {
      if (logoutConfirmation === confirmation) logoutConfirmation = undefined;
    }
  }

  /** 强制改密与手动改密共用相同校验和确认语义。 */
  async function changePassword(currentPassword: string, nextPassword: string) {
    if (passwordSaving.value) return false;
    const current = generation.value;
    if (nextPassword.length < 8 || nextPassword.length > 128) {
      ElMessage.warning("新密码长度须为 8 至 128 位");
      return false;
    }
    if (
      !(await confirmAction(
        "确认修改当前账号密码并使其他登录会话失效？",
        "确认修改密码",
      ))
    )
      return false;
    if (current !== generation.value) return false;
    passwordSaving.value = true;
    try {
      const changedUser = (
        await authApi.password(currentPassword, nextPassword)
      ).user;
      if (current !== generation.value) return false;
      user.value = changedUser;
      passwordOpen.value = false;
      await options.refreshWorkspace();
      return current === generation.value;
    } catch (value) {
      if (current === generation.value) reportError(value);
      return false;
    } finally {
      if (current === generation.value) passwordSaving.value = false;
    }
  }

  function start() {
    monitoringIdentity = true;
    window.addEventListener("auth-required", invalidateSession);
    void restore();
    document.addEventListener("visibilitychange", refreshIdentityWhenVisible);
  }
  function stop() {
    monitoringIdentity = false;
    if (identityRefreshTimer) clearTimeout(identityRefreshTimer);
    identityRefreshTimer = undefined;
    window.removeEventListener("auth-required", invalidateSession);
    document.removeEventListener("visibilitychange", refreshIdentityWhenVisible);
  }

  return {
    authenticated,
    busy,
    user,
    passwordOpen,
    passwordSaving,
    restoring,
    restoreError,
    generation,
    login,
    retryRestore,
    logout,
    changePassword,
    start,
    stop,
  };
}
