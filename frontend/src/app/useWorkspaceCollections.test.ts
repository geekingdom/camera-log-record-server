/** 工作区列表快照必须服从当前筛选与会话，迟到请求不能覆盖新视图。 */
import { nextTick, ref } from "vue";
import { describe, expect, it } from "vitest";

import type { Page, Resource, Task, Template } from "../shared/types";
import { useWorkspaceCollections } from "./useWorkspaceCollections";

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}
function task(id: string): Task {
  return { id, name: id, protocol: "SSH", resourceId: "resource", resourceSharedUserIds: [], initialCommands: [], scheduledCommands: [] };
}
function template(id: string): Template {
  return { id, name: id, initialCommands: [], scheduledCommands: [], sharedWith: [], sharedWithAll: false };
}
const page = <T>(items: T[]): Page<T> => ({ items, total: items.length, page: 1, pageSize: 20 });

describe("useWorkspaceCollections", () => {
  it.each([false, true])("资源定向查询清除旧筛选并按资源删除状态加载历史=%s", async (deleted) => {
    const requests: unknown[] = [];
    const subject = useWorkspaceCollections({
      user: ref({ id: "owner", isAdmin: true }), sessionGeneration: ref(1), can: () => true,
      api: { tasks: async (page, size, filters) => { requests.push({ page, size, filters }); return { items: [], total: 0, page: 1, pageSize: 20 }; },
        templates: async () => page([]), nodes: async () => page([]) }, onError: () => {},
    });
    subject.taskSearch.value = "旧搜索";
    subject.taskStatus.value = "FAILED";
    subject.taskCreatedBy.value = "other";
    subject.taskShowAll.value = true;
    subject.taskOnlyMine.value = true;
    subject.taskIncludeDeleted.value = !deleted;
    subject.page.value = 5;
    subject.taskSortBy.value = "name";
    subject.taskSortOrder.value = "asc";
    subject.resetTaskFilters({ id: "target", deletedAt: deleted ? "2026-12-01" : undefined } as Resource);
    await subject.loadTasks();
    expect(requests).toEqual([{ page: 1, size: 20, filters: {
      search: undefined, status: undefined, createdBy: undefined, mine: undefined,
      resourceId: "target", includeDeleted: deleted ? "true" : undefined, sortBy: undefined, sortOrder: undefined,
    } }]);
  });

  it("登出清除查询上下文，下一账号不会继承筛选和分页", async () => {
    const subject = useWorkspaceCollections({
      user: ref({ id: "owner", isAdmin: true }), sessionGeneration: ref(1), can: () => true,
      api: { tasks: async () => page([]), templates: async () => page([]), nodes: async () => page([]) }, onError: () => {},
    });
    subject.taskSearch.value = "旧账号搜索";
    subject.taskStatus.value = "FAILED";
    subject.taskCreatedBy.value = "other";
    subject.taskOnlyMine.value = true;
    subject.selectedResource.value = { id: "old" } as Resource;
    subject.page.value = 4;
    subject.clear();
    expect(subject.taskSearch.value).toBe("");
    expect(subject.taskStatus.value).toBe("");
    expect(subject.taskCreatedBy.value).toBe("");
    expect(subject.taskOnlyMine.value).toBe(false);
    expect(subject.selectedResource.value).toBeUndefined();
    expect(subject.page.value).toBe(1);
  });

  it.each([true, false])("恢复身份后首次模板请求直接使用正确范围，管理员=%s", async (isAdmin) => {
    const user = ref<{ id: string; isAdmin: boolean }>();
    const requests: Array<Record<string, string | undefined>> = [];
    const subject = useWorkspaceCollections({
      user, sessionGeneration: ref(1), can: () => Boolean(user.value),
      api: {
        tasks: async () => page([]), nodes: async () => page([]),
        templates: async (_page, _size, filters) => {
          requests.push(filters ?? {});
          return page([template("first-response")]);
        },
      }, onError: () => {},
    });
    // 与会话 establish 一致：赋值身份后立即读取初始列表，不等待 Vue 下一帧。
    user.value = { id: "restored-user", isAdmin };
    await subject.loadTemplates();
    await nextTick();
    expect(requests).toEqual([{ createdBy: isAdmin ? undefined : "restored-user", includeDeleted: undefined }]);
    expect(subject.templates.value.map(item => item.id)).toEqual(["first-response"]);
    expect(subject.totals.value.templates).toBe(1);
  });

  it("删除筛选进入请求且切换时拒绝旧响应", async () => {
    const pending = deferred<Page<Task>>();
    const filters: Array<Record<string, string | undefined>> = [];
    const subject = useWorkspaceCollections({
      user: ref({ id: "owner", isAdmin: true }), sessionGeneration: ref(1), can: () => true,
      api: { tasks: (_page, _size, query) => { filters.push(query ?? {}); return pending.promise; },
        templates: async () => page([]), nodes: async () => page([]) }, onError: () => {},
    });
    const oldRequest = subject.loadTasks();
    subject.taskIncludeDeleted.value = true;
    pending.resolve(page([task("old")]));
    await oldRequest;
    expect(subject.tasks.value).toEqual([]);
    await subject.loadTasks();
    expect(filters[0].includeDeleted).toBeUndefined();
    expect(filters[1].includeDeleted).toBe("true");
    subject.clear();
    expect(subject.taskIncludeDeleted.value).toBe(false);
  });
  it("重新进入同一默认查询也拒绝上次进入前的迟到响应", async () => {
    const pending = deferred<Page<Task>>();
    const subject = useWorkspaceCollections({
      user: ref({ id: "owner", isAdmin: true }), sessionGeneration: ref(1), can: () => true,
      api: { tasks: () => pending.promise, templates: async () => page([]), nodes: async () => page([]) }, onError: () => {},
    });
    subject.resetTaskFilters();
    const oldRequest = subject.loadTasks();
    subject.resetTaskFilters();
    pending.resolve(page([task("stale")]));
    await oldRequest;
    expect(subject.tasks.value).toEqual([]);
    expect(subject.totals.value.tasks).toBe(0);
  });

  it("忽略旧筛选的任务迟到响应", async () => {
    const user = ref({ id: "user-a", isAdmin: false });
    const sessionGeneration = ref(1);
    const first = deferred<Page<Task>>();
    const second = deferred<Page<Task>>();
    let calls = 0;
    const subject = useWorkspaceCollections({
      user, sessionGeneration, can: () => true,
      api: {
        tasks: () => (++calls === 1 ? first.promise : second.promise),
        templates: async () => page([]), nodes: async () => page([]),
      },
      onError: () => {},
    });

    void subject.loadTasks();
    subject.taskSearch.value = "new";
    void subject.loadTasks();
    second.resolve(page([task("new")])) ;
    await nextTick();
    await Promise.resolve();
    first.resolve(page([task("old")]));
    await Promise.resolve();

    expect(subject.tasks.value.map(item => item.id)).toEqual(["new"]);
    expect(subject.totals.value.tasks).toBe(1);
  });

  it("筛选已变化但新请求尚未发起时不展示旧响应", async () => {
    const user = ref({ id: "user-a", isAdmin: false });
    const sessionGeneration = ref(1);
    const pending = deferred<Page<Task>>();
    const subject = useWorkspaceCollections({
      user, sessionGeneration, can: () => true,
      api: {
        tasks: () => pending.promise,
        templates: async () => page([]), nodes: async () => page([]),
      },
      onError: () => {},
    });

    void subject.loadTasks();
    subject.selectedResource.value = { id: "next-resource" } as Resource;
    pending.resolve(page([task("old-resource")]));
    await nextTick();
    await Promise.resolve();

    expect(subject.tasks.value).toEqual([]);
    expect(subject.totals.value.tasks).toBe(0);
  });

  it("排序状态进入任务请求并使迟到响应失效", async () => {
    const user = ref({ id: "user-a", isAdmin: false });
    const sessionGeneration = ref(1);
    const requests: Array<Record<string, string | undefined>> = [];
    const subject = useWorkspaceCollections({
      user, sessionGeneration, can: () => true,
      api: {
        tasks: async (_page, _size, filters) => {
          requests.push(filters ?? {});
          return page([]);
        },
        templates: async () => page([]), nodes: async () => page([]),
      },
      onError: () => {},
    });

    subject.taskSortBy.value = "name";
    subject.taskSortOrder.value = "asc";
    await subject.loadTasks();

    expect(requests).toEqual([expect.objectContaining({ sortBy: "name", sortOrder: "asc" })]);
  });

  it("任务仅查看自己发送 mine 参数而不伪造创建者条件", async () => {
    const requests: Array<Record<string, string | undefined>> = [];
    const subject = useWorkspaceCollections({
      user: ref({ id: "user-a", isAdmin: false }), sessionGeneration: ref(1), can: () => true,
      api: { tasks: async (_page, _size, filters) => { requests.push(filters ?? {}); return page([]); },
        templates: async () => page([]), nodes: async () => page([]) }, onError: () => {},
    });

    subject.taskOnlyMine.value = true;
    await subject.loadTasks();

    expect(requests[0]).toMatchObject({ mine: "true" });
    expect(requests[0]?.createdBy).toBeUndefined();
  });

  it("忽略跨会话的模板迟到响应", async () => {
    const user = ref({ id: "user-a", isAdmin: false });
    const sessionGeneration = ref(1);
    const pending = deferred<Page<Template>>();
    const subject = useWorkspaceCollections({
      user, sessionGeneration, can: () => true,
      api: {
        tasks: async () => page([]), templates: () => pending.promise, nodes: async () => page([]),
      },
      onError: () => {},
    });

    void subject.loadTemplates();
    sessionGeneration.value = 2;
    user.value = { id: "user-b", isAdmin: false };
    pending.resolve(page([template("old-session")]));
    await Promise.resolve();

    expect(subject.templates.value).toEqual([]);
  });
});
