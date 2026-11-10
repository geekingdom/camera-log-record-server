import { nextTick, ref } from "vue";
import { afterEach, describe, expect, it, vi } from "vitest";
import { registrationApi, type RegistrationRequestPage } from "../registrationApi";
import { usePendingRegistrationCount } from "./usePendingRegistrationCount";

const admin = { id: "admin", username: "admin", displayName: "管理员", isAdmin: true, scopes: ["*"], enabled: true, mustChangePassword: false };
const user = { ...admin, id: "user", username: "user", isAdmin: false, scopes: ["tasks:read"] };
const flush = () => new Promise<void>(resolve => queueMicrotask(resolve));

describe("待审批注册全局计数", () => {
  const subjects: ReturnType<typeof usePendingRegistrationCount>[] = [];
  afterEach(() => {
    subjects.splice(0).forEach(subject => subject.stop());
    vi.restoreAllMocks();
  });

  it("只在管理员会话中读取一条记录，并在降权时清除数字", async () => {
    const list = vi.spyOn(registrationApi, "list").mockResolvedValue({ items: [], total: 3, page: 1, pageSize: 1 });
    const authenticated = ref(true), currentUser = ref<typeof admin | typeof user>(admin), generation = ref(1);
    const subject = usePendingRegistrationCount({ authenticated, user: currentUser, sessionGeneration: generation });
    subjects.push(subject);

    subject.start();
    await flush();
    expect(list).toHaveBeenCalledWith(1, 1, { status: "PENDING" }, expect.any(AbortSignal));
    expect(subject.pendingRegistrations.value).toBe(3);

    currentUser.value = user;
    await nextTick();
    expect(subject.pendingRegistrations.value).toBe(0);
    expect(list).toHaveBeenCalledTimes(1);
  });

  it("不会让退出或切换后的迟到响应写回旧管理员总数", async () => {
    let resolve!: (value: RegistrationRequestPage) => void;
    vi.spyOn(registrationApi, "list").mockReturnValue(new Promise<RegistrationRequestPage>(done => { resolve = done; }));
    const authenticated = ref(true), currentUser = ref<typeof admin | typeof user>(admin), generation = ref(1);
    const subject = usePendingRegistrationCount({ authenticated, user: currentUser, sessionGeneration: generation });
    subjects.push(subject);

    subject.start();
    currentUser.value = user;
    generation.value += 1;
    await nextTick();
    resolve({ items: [], total: 9, page: 1, pageSize: 1 });
    await flush();

    expect(subject.pendingRegistrations.value).toBe(0);
  });

  it("同一管理员的身份快照刷新不重复查询，慢请求后的刷新合并为一次尾随读取", async () => {
    let resolveFirst!: (value: RegistrationRequestPage) => void;
    const list = vi.spyOn(registrationApi, "list")
      .mockReturnValueOnce(new Promise<RegistrationRequestPage>(done => { resolveFirst = done; }))
      .mockResolvedValueOnce({ items: [], total: 4, page: 1, pageSize: 1 });
    const authenticated = ref(true), currentUser = ref<typeof admin | typeof user>(admin), generation = ref(1);
    const subject = usePendingRegistrationCount({ authenticated, user: currentUser, sessionGeneration: generation });
    subjects.push(subject);

    subject.start();
    currentUser.value = { ...admin };
    await nextTick();
    expect(list).toHaveBeenCalledTimes(1);
    void subject.refresh();
    void subject.refresh();
    resolveFirst({ items: [], total: 2, page: 1, pageSize: 1 });
    await flush();
    await flush();

    expect(list).toHaveBeenCalledTimes(2);
    expect(subject.pendingRegistrations.value).toBe(4);
  });

  it("中止旧管理员悬挂读取后，新管理员立即可读取自己的总数", async () => {
    let oldSignal: AbortSignal | undefined;
    const list = vi.spyOn(registrationApi, "list")
      .mockImplementationOnce((_page, _size, _filters, signal) => {
        oldSignal = signal;
        return new Promise<RegistrationRequestPage>(() => {});
      })
      .mockResolvedValueOnce({ items: [], total: 5, page: 1, pageSize: 1 });
    const authenticated = ref(true), currentUser = ref<typeof admin | typeof user>(admin), generation = ref(1);
    const subject = usePendingRegistrationCount({ authenticated, user: currentUser, sessionGeneration: generation });
    subjects.push(subject);

    subject.start();
    currentUser.value = { ...admin, id: "next-admin" };
    generation.value += 1;
    await nextTick();
    await flush();

    expect(oldSignal?.aborted).toBe(true);
    expect(list).toHaveBeenCalledTimes(2);
    expect(subject.pendingRegistrations.value).toBe(5);
  });

  it("十秒超时释放单飞锁，后续三十秒轮询可恢复读取，停止时清理计时器", async () => {
    vi.useFakeTimers();
    const list = vi.spyOn(registrationApi, "list")
      .mockReturnValueOnce(new Promise<RegistrationRequestPage>(() => {}))
      .mockResolvedValueOnce({ items: [], total: 6, page: 1, pageSize: 1 });
    const authenticated = ref(true), currentUser = ref<typeof admin | typeof user>(admin), generation = ref(1);
    const subject = usePendingRegistrationCount({ authenticated, user: currentUser, sessionGeneration: generation });
    subjects.push(subject);

    subject.start();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(list).toHaveBeenCalledTimes(2);
    expect(subject.pendingRegistrations.value).toBe(6);
    subject.stop();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(list).toHaveBeenCalledTimes(2);
    vi.useRealTimers();
  });
});
