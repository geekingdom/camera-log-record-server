// 会话竞态测试：退出后的旧请求绝不能恢复身份、修改口令或重新刷新领域数据。
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ElMessage, ElMessageBox } from "element-plus";

vi.mock("element-plus", () => ({
  ElMessage: { error: vi.fn(), warning: vi.fn() },
  ElMessageBox: { confirm: vi.fn() },
}));
vi.mock("../../shared/confirm", () => ({ confirmAction: vi.fn() }));
vi.mock("../../shared/api", () => ({
  authApi: {
    login: vi.fn(),
    me: vi.fn(),
    logout: vi.fn(),
    password: vi.fn(),
  },
  clearToken: vi.fn(),
}));

import { confirmAction } from "../../shared/confirm";
import { authApi, clearToken, type SessionUser } from "../../shared/api";
import { usePlatformSession } from "./usePlatformSession";

const account: SessionUser = {
  id: "account",
  username: "account",
  displayName: "测试账号",
  isAdmin: false,
  scopes: ["tasks:read"],
  enabled: true,
  mustChangePassword: false,
};

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

function createSession(loadInitial = vi.fn(async () => undefined)) {
  const clearWorkspace = vi.fn();
  const refreshWorkspace = vi.fn(async () => undefined);
  return {
    session: usePlatformSession({
      loadInitial,
      clearWorkspace,
      refreshWorkspace,
    }),
    loadInitial,
    clearWorkspace,
    refreshWorkspace,
  };
}

beforeEach(() => {
  vi.stubGlobal("window", new EventTarget());
  vi.stubGlobal("document", Object.assign(new EventTarget(), { visibilityState: "visible" }));
  vi.mocked(authApi.logout).mockResolvedValue(undefined);
  vi.mocked(confirmAction).mockResolvedValue(true);
  vi.mocked(ElMessageBox.confirm).mockResolvedValue({} as never);
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("usePlatformSession", () => {
  it("拒绝少于八位的新密码且不请求服务端", async () => {
    const session = usePlatformSession({
      loadInitial: async () => {}, clearWorkspace: () => {}, refreshWorkspace: async () => {},
    });

    await expect(session.changePassword("current", "seven77")).resolves.toBe(false);
    expect(authApi.password).not.toHaveBeenCalled();
  });

  it("允许八位新密码进入服务端改密流程", async () => {
    const session = usePlatformSession({
      loadInitial: async () => {}, clearWorkspace: () => {}, refreshWorkspace: async () => {},
    });
    vi.mocked(authApi.password).mockResolvedValue({ user: account });
    vi.mocked(confirmAction).mockResolvedValue(true);

    await expect(session.changePassword("current", "eight888")).resolves.toBe(true);
    expect(authApi.password).toHaveBeenCalledWith("current", "eight888");
  });

  it("登录申请仍在审批时展示服务端的明确提示而不建立本地会话", async () => {
    const { session, clearWorkspace } = createSession();
    vi.mocked(authApi.login).mockRejectedValue(new Error("账户注册申请待审批，请等待或联系管理员处理！"));

    await expect(session.login("pending.account", "correct-password")).resolves.toBe(false);

    expect(ElMessage.error).toHaveBeenCalledWith("账户注册申请待审批，请等待或联系管理员处理！");
    expect(session.authenticated.value).toBe(false);
    expect(clearWorkspace).toHaveBeenCalledOnce();
  });

  it("确认退出后忽略恢复流程中迟到的初始加载", async () => {
    const initial = deferred<void>();
    const { session, loadInitial, clearWorkspace } = createSession(
      vi.fn(() => initial.promise),
    );
    vi.mocked(authApi.me).mockResolvedValue({ user: account });

    session.start();
    await vi.waitFor(() => expect(loadInitial).toHaveBeenCalledOnce());
    await session.logout();
    initial.resolve();
    await vi.waitFor(() => expect(session.user.value).toBeUndefined());

    expect(session.authenticated.value).toBe(false);
    expect(session.passwordOpen.value).toBe(false);
    expect(clearWorkspace).toHaveBeenCalledOnce();
    session.stop();
  });

  it("恢复后的领域加载失败保留已确认身份并提供重试", async () => {
    const { session, clearWorkspace } = createSession(
      vi.fn(async () => {
        throw new Error("初始加载失败");
      }),
    );
    vi.mocked(authApi.me).mockResolvedValue({ user: account });

    session.start();
    await vi.waitFor(() => expect(session.restoreError.value).toBe("初始加载失败"));

    expect(session.user.value).toEqual(account);
    expect(session.authenticated.value).toBe(true);
    expect(session.restoring.value).toBe(false);
    expect(clearWorkspace).not.toHaveBeenCalled();
    expect(clearToken).not.toHaveBeenCalled();
    session.stop();
  });

  it("会话恢复的网络失败保留可重试状态而不伪造退出", async () => {
    const { session, clearWorkspace } = createSession();
    vi.mocked(authApi.me)
      .mockRejectedValueOnce(new Error("网络暂时不可用"))
      .mockResolvedValueOnce({ user: account });

    session.start();
    await vi.waitFor(() => expect(session.restoreError.value).toBe("网络暂时不可用"));

    expect(session.authenticated.value).toBe(false);
    expect(session.restoring.value).toBe(false);
    expect(clearWorkspace).not.toHaveBeenCalled();
    expect(clearToken).not.toHaveBeenCalled();

    await session.retryRestore();
    expect(session.authenticated.value).toBe(true);
    expect(session.restoreError.value).toBeUndefined();
    session.stop();
  });

  it("认证失效事件会结束恢复状态且不弹出确认或递归注销", async () => {
    const pending = deferred<{ user: SessionUser }>();
    const { session, clearWorkspace } = createSession();
    vi.mocked(authApi.me).mockReturnValue(pending.promise);

    session.start();
    expect(session.restoring.value).toBe(true);
    window.dispatchEvent(new Event("auth-required"));

    await vi.waitFor(() => expect(clearWorkspace).toHaveBeenCalledOnce());
    expect(session.authenticated.value).toBe(false);
    expect(session.restoring.value).toBe(false);
    expect(ElMessageBox.confirm).not.toHaveBeenCalled();
    expect(authApi.logout).not.toHaveBeenCalled();
    pending.resolve({ user: account });
    session.stop();
  });

  it("退出后忽略迟到的改密响应和刷新回调", async () => {
    const passwordRequest = deferred<{ user: SessionUser }>();
    const { session, refreshWorkspace } = createSession();
    vi.mocked(authApi.login).mockResolvedValue({ user: account });
    vi.mocked(authApi.password).mockReturnValue(passwordRequest.promise);
    await session.login(account.username, "valid-password");

    const changing = session.changePassword("valid-password", "new-password-123");
    await vi.waitFor(() => expect(authApi.password).toHaveBeenCalledOnce());
    await session.logout();
    passwordRequest.resolve({ user: { ...account, displayName: "新名称" } });

    await expect(changing).resolves.toBe(false);
    expect(session.user.value).toBeUndefined();
    expect(session.passwordOpen.value).toBe(false);
    expect(session.passwordSaving.value).toBe(false);
    expect(refreshWorkspace).not.toHaveBeenCalled();
  });

  it.each(["cancel", "close"])("取消或关闭确认退出框不会清除会话或请求注销: %s", async (reason) => {
    const { session, clearWorkspace } = createSession();
    vi.mocked(authApi.login).mockResolvedValue({ user: account });
    vi.mocked(ElMessageBox.confirm).mockRejectedValue(reason);
    await session.login(account.username, "valid-password");

    await session.logout();

    expect(ElMessageBox.confirm).toHaveBeenCalledWith("确认退出当前登录会话？", "确认退出", {
      confirmButtonText: "确认退出", cancelButtonText: "取消", type: "warning",
    });
    expect(session.authenticated.value).toBe(true);
    expect(session.user.value).toEqual(account);
    expect(clearWorkspace).not.toHaveBeenCalled();
    expect(clearToken).not.toHaveBeenCalled();
    expect(authApi.logout).not.toHaveBeenCalled();
  });

  it("确认退出仅失效确认时的会话并请求一次服务端注销", async () => {
    const { session, clearWorkspace } = createSession();
    vi.mocked(authApi.login).mockResolvedValue({ user: account });
    await session.login(account.username, "valid-password");

    await session.logout();

    expect(session.authenticated.value).toBe(false);
    expect(clearWorkspace).toHaveBeenCalledOnce();
    expect(clearToken).toHaveBeenCalled();
    expect(authApi.logout).toHaveBeenCalledOnce();
  });

  it("双击退出只显示一个确认框并只注销一次", async () => {
    const confirmation = deferred<never>();
    const { session } = createSession();
    vi.mocked(authApi.login).mockResolvedValue({ user: account });
    vi.mocked(ElMessageBox.confirm).mockReturnValue(confirmation.promise);
    await session.login(account.username, "valid-password");

    const first = session.logout();
    const second = session.logout();
    expect(ElMessageBox.confirm).toHaveBeenCalledOnce();
    confirmation.resolve({} as never);
    await Promise.all([first, second]);

    expect(authApi.logout).toHaveBeenCalledOnce();
  });

  it("确认期间会话代次变化时不会注销后续登录会话", async () => {
    const confirmation = deferred<never>();
    const { session, clearWorkspace } = createSession();
    vi.mocked(authApi.login)
      .mockResolvedValueOnce({ user: account })
      .mockResolvedValueOnce({ user: { ...account, id: "new-account", username: "new-account" } });
    vi.mocked(ElMessageBox.confirm).mockReturnValue(confirmation.promise);
    await session.login(account.username, "valid-password");

    const leaving = session.logout();
    await session.login("new-account", "valid-password");
    confirmation.resolve({} as never);
    await leaving;

    expect(session.user.value?.id).toBe("new-account");
    expect(session.authenticated.value).toBe(true);
    expect(clearWorkspace).not.toHaveBeenCalled();
    expect(authApi.logout).not.toHaveBeenCalled();
  });

  it("页面重新可见时刷新当前身份，以收回跨截止日失效的管理员权限", async () => {
    const { session } = createSession();
    vi.mocked(authApi.me)
      .mockResolvedValueOnce({ user: { ...account, role: "ADMIN", effectiveRole: "ADMIN", isAdmin: true } })
      .mockResolvedValueOnce({ user: { ...account, role: "ADMIN", effectiveRole: "USER", isAdmin: false, permissionsExpired: true } });

    session.start();
    await vi.waitFor(() => expect(session.user.value?.effectiveRole).toBe("ADMIN"));
    document.dispatchEvent(new Event("visibilitychange"));
    await vi.waitFor(() => expect(session.user.value).toMatchObject({
      effectiveRole: "USER", isAdmin: false, permissionsExpired: true,
    }));
    session.stop();
  });
});
