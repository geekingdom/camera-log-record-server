// 工作区导航回归：用隔离Vite和模拟接口验证默认看板页、哈希恢复、权限回退与资源分页刷新。
import assert from "node:assert/strict";
import { dashboardFixture } from "./dashboard_fixture.mjs";
import { mkdir, mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { createServer } from "../frontend/node_modules/vite/dist/node/index.js";

const imported = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = imported.default || imported;
const screenshots = process.env.BROWSER_SCREENSHOTS || "output/playwright";
const resources = [
  { id: "resource-target", name: "目标资源", kind: "SERIAL_SERVER", ip: "192.0.2.201", version: 1 },
  { id: "resource-deleted", name: "已删除资源", kind: "SERIAL_SERVER", ip: "192.0.2.202", version: 1, deletedAt: "2026-12-01T00:00:00Z" },
].concat(Array.from({ length: 41 }, (_, index) => ({
  id: `resource-${index + 1}`, name: `分页资源 ${index + 1}`, kind: "SERIAL_SERVER",
  ip: `192.0.2.${index + 1}`, version: 1,
})));
const targetTask = {
  id: "task-target", name: "目标资源任务", protocol: "SSH", ip: "192.0.2.201", port: 22,
  status: "STOPPED", desiredState: "STOPPED", resourceId: "resource-target", version: 1,
  createdBy: "navigation-admin", createdByName: "导航管理员", resourceSharedUserIds: [], initialCommands: [], scheduledCommands: [],
};
const deletedTargetTask = {
  ...targetTask, id: "task-deleted", name: "已删除资源历史任务", resourceId: "resource-deleted",
  deletedAt: "2026-12-01T00:00:00Z", resourceDeleted: true,
};
const administrator = {
  id: "navigation-admin", username: "navigation-admin", displayName: "导航管理员",
  isAdmin: true, scopes: ["*"], enabled: true, mustChangePassword: false, version: 1,
};
const operator = {
  id: "navigation-operator", username: "navigation-operator", displayName: "导航操作员",
  isAdmin: false, scopes: ["tasks:read"], enabled: true, mustChangePassword: false, version: 1,
};
let cacheDir;
let server;
let browser;
const errors = [];
const resourcePages = [];
const taskRequests = [];
let holdTaskRequest = false;
let releaseTaskRequest;

async function json(route, body) {
  await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
}

function pageOf(items, page = 1, pageSize = 20) {
  return { items, total: items.length, page, pageSize };
}

try {
  await mkdir(screenshots, { recursive: true });
  if (!process.env.BASE_URL) {
    cacheDir = await mkdtemp(join(tmpdir(), "camera-vite-navigation-"));
    server = await createServer({
      root: resolve("frontend"), cacheDir, logLevel: "warn",
      server: { host: "127.0.0.1", port: 15191, strictPort: false, open: false },
    });
    await server.listen();
  }
  browser = await chromium.launch({ headless: true, channel: "chrome" });
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
  await context.addInitScript(() => {
    if (!sessionStorage.getItem("camera-log-record-token"))
      sessionStorage.setItem("camera-log-record-token", "navigation-admin");
  });
  await context.route("**/api/v1/**", async route => {
    if (new URL(route.request().url()).pathname === "/api/v1/admission/availability")
      return route.fulfill({ json: { available: true, reason: "" } });
    if (new URL(route.request().url()).pathname === "/api/v1/announcements/latest") return route.fulfill({ contentType: "application/json", body: JSON.stringify({ item: null }) });
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const account = request.headers().authorization?.endsWith("navigation-operator") ? operator : administrator;
    // 认证写请求仅由本地模拟响应，不接触实际用户或设备。
    if (request.method() === "POST" && path === "/api/v1/auth/logout") return json(route, {});
    if (request.method() === "POST" && path === "/api/v1/auth/login") return json(route, { user: administrator });
    if (request.method() !== "GET") throw new Error(`不应发出写请求：${request.method()} ${path}`);
    if (path === "/api/v1/auth/me") return json(route, { user: account });
    if (path === "/api/v1/dashboard") return json(route, dashboardFixture(undefined, 7, account.isAdmin, account.isAdmin));
    if (path === "/api/v1/resources") {
      const page = Number(url.searchParams.get("page") || "1");
      const pageSize = Number(url.searchParams.get("pageSize") || "20");
      resourcePages.push({ account: account.id, page });
      return json(route, { ...pageOf(resources.slice((page - 1) * pageSize, page * pageSize), page, pageSize), total: resources.length });
    }
    if (path === "/api/v1/tasks") {
      taskRequests.push(Object.fromEntries(url.searchParams));
      if (holdTaskRequest) {
        holdTaskRequest = false;
        await new Promise(resolve => { releaseTaskRequest = resolve; });
      }
      const resourceId = url.searchParams.get("resourceId");
      const hasStaleFilters = ["search", "status", "createdBy", "mine"].some(key => url.searchParams.has(key));
      const historical = resourceId === "resource-deleted" && url.searchParams.get("includeDeleted") === "true";
      const items = hasStaleFilters ? [] : resourceId === "resource-target" ? [targetTask]
        : historical ? [deletedTargetTask] : [];
      return json(route, pageOf(items));
    }
    if (path === "/api/v1/users/creators") return json(route, pageOf([{ id: administrator.id, username: administrator.username, displayName: administrator.displayName }]));
    if (path === "/api/v1/command-templates/default") return json(route, { template: null, version: 1 });
    if (["/api/v1/command-templates", "/api/v1/nodes", "/api/v1/admin/nodes"].includes(path)) return json(route, pageOf([]));
    if (path === "/api/v1/platform-settings") return json(route, { retentionDays: 7, version: 1 });
    if (path === "/api/v1/users/registration-requests") return json(route, pageOf([], 1, 1));
    throw new Error(`未模拟的读取接口：${path}`);
  });
  const page = await context.newPage();
  page.setDefaultTimeout(10_000);
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
  const baseUrl = process.env.BASE_URL || `http://127.0.0.1:${server.httpServer.address().port}`;

  await page.goto(baseUrl, { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "资源看板", exact: true }).waitFor();
  assert.equal(new URL(page.url()).hash, "#dashboard", "首次登录必须进入资源看板");
  await page.screenshot({ path: `${screenshots}/navigation-desktop.png`, fullPage: true, animations: "disabled" });

  const taskRequestsBeforeNavigation = taskRequests.length;
  await page.getByRole("tab", { name: "采集任务", exact: true }).click();
  await page.getByRole("heading", { name: "采集任务", exact: true }).waitFor();
  await page.waitForLoadState("networkidle");
  assert.equal(taskRequests.length - taskRequestsBeforeNavigation, 1, "跨页进入任务列表只应请求一次");
  assert.equal(new URL(page.url()).hash, "#tasks");
  const taskRequestsBeforeReset = taskRequests.length;
  await page.getByRole("tab", { name: "采集任务", exact: true }).click();
  await page.waitForLoadState("networkidle");
  assert.equal(taskRequests.length - taskRequestsBeforeReset, 1, "同页重置筛选只应请求一次");
  await page.reload({ waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "采集任务", exact: true }).waitFor();

  // 人为阻塞一次静默轮询跨过下一个5秒周期，确认不会并发读取；切页仍须补最终刷新。
  holdTaskRequest = true;
  await page.waitForRequest(request => new URL(request.url()).pathname === "/api/v1/tasks", { timeout: 8000 });
  await page.waitForTimeout(100);
  assert.equal(typeof releaseTaskRequest, "function", "已确认轮询请求由模拟接口阻塞");
  const slowRequestCount = taskRequests.length;
  await page.waitForTimeout(5500);
  assert.equal(taskRequests.length, slowRequestCount, "慢静默轮询期间不能再次并发请求任务列表");
  await page.getByRole("tab", { name: "设备资源", exact: true }).click();
  await page.getByRole("tab", { name: "采集任务", exact: true }).click();
  await page.waitForTimeout(100);
  assert.equal(taskRequests.length, slowRequestCount, "切页刷新须等待当前静默请求完成");
  const resumedRequest = page.waitForRequest(request => new URL(request.url()).pathname === "/api/v1/tasks");
  releaseTaskRequest();
  releaseTaskRequest = undefined;
  await (await resumedRequest).response();
  await page.waitForLoadState("networkidle");
  assert.equal(taskRequests.length, slowRequestCount + 1, "慢请求结束只补一次最终任务页刷新");

  await page.getByRole("tab", { name: "设备资源", exact: true }).click();
  await page.getByText("分页资源 1", { exact: true }).waitFor();
  await page.locator(".el-pagination .btn-next:not([disabled])").click();
  await page.getByText("分页资源 21", { exact: true }).waitFor();
  const refreshRequest = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === "/api/v1/resources" && url.searchParams.get("page") === "2";
  });
  await page.getByRole("button", { name: "刷新列表", exact: true }).click();
  await refreshRequest;
  assert.equal(resourcePages.at(-1)?.page, 2, "资源页刷新必须继续请求当前第2页");

  // 先制造用户实际会输入的旧筛选；资源行入口必须只携带目标资源和删除历史范围。
  await page.getByRole("tab", { name: "采集任务", exact: true }).click();
  await page.getByRole("heading", { name: "采集任务", exact: true }).waitFor();
  await page.getByLabel("搜索任务名称或 IP", { exact: true }).fill("旧条件");
  await page.locator(".task-filters .el-select").click();
  await page.getByRole("option", { name: "已停止", exact: true }).click();
  await page.getByText("仅查看自己", { exact: true }).click();
  await page.getByRole("button", { name: "筛选", exact: true }).click();
  await page.getByRole("tab", { name: "设备资源", exact: true }).click();
  await page.getByText("目标资源", { exact: true }).waitFor();
  const resourceRow = page.locator(".resource-table .el-table__body tr").filter({ hasText: "目标资源" });
  const targetRequest = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === "/api/v1/tasks" && url.searchParams.get("resourceId") === "resource-target";
  });
  await resourceRow.getByRole("button", { name: "查看任务", exact: true }).click();
  await targetRequest;
  await page.getByText("目标资源任务", { exact: true }).waitFor();
  const resourceQuery = taskRequests.findLast(query => query.resourceId === "resource-target");
  assert.deepEqual(resourceQuery, { page: "1", pageSize: "20", resourceId: "resource-target" },
    "资源精准入口必须清空搜索、状态、创建人和仅自己，仅保留目标资源");

  // 在资源任务页新建后取消，编辑器预选资源不得覆盖列表的 resourceId。
  await page.getByRole("button", { name: "新建任务", exact: true }).click();
  await page.getByRole("dialog", { name: "新建采集任务", exact: true }).waitFor();
  await page.getByRole("dialog", { name: "新建采集任务", exact: true }).getByRole("button", { name: "关闭", exact: true }).click();
  const retainedTargetRequest = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === "/api/v1/tasks" && url.searchParams.get("resourceId") === "resource-target";
  });
  await page.getByRole("button", { name: "筛选", exact: true }).click();
  await retainedTargetRequest;
  assert.deepEqual(taskRequests.findLast(query => query.resourceId === "resource-target"),
    { page: "1", pageSize: "20", resourceId: "resource-target" }, "取消新建任务后列表仍只查询原资源");

  // 已删除资源的历史入口须在相同清理规则下显式保留 includeDeleted=true。
  await page.getByRole("tab", { name: "设备资源", exact: true }).click();
  await page.getByText("已删除资源", { exact: true }).waitFor();
  const deletedResourceRow = page.locator(".resource-table .el-table__body tr").filter({ hasText: "已删除资源" });
  const deletedTargetRequest = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === "/api/v1/tasks" && url.searchParams.get("resourceId") === "resource-deleted";
  });
  await deletedResourceRow.getByRole("button", { name: "查看历史日志", exact: true }).click();
  await deletedTargetRequest;
  await page.getByText("已删除资源历史任务", { exact: true }).waitFor();
  const deletedResourceQuery = taskRequests.findLast(query => query.resourceId === "resource-deleted");
  assert.deepEqual(deletedResourceQuery, { page: "1", pageSize: "20", resourceId: "resource-deleted", includeDeleted: "true" },
    "已删除资源历史入口必须包含已删除任务，且不泄漏旧筛选");

  // 任意离开再回到任务页也属于重新进入：不保留旧筛选与资源目标。
  await page.getByRole("button", { name: "查看全部任务", exact: true }).click();
  await page.getByLabel("搜索任务名称或 IP", { exact: true }).fill("跨页旧条件");
  await page.getByRole("button", { name: "筛选", exact: true }).click();
  await page.getByRole("tab", { name: "设备资源", exact: true }).click();
  const returnRequest = page.waitForRequest(request => new URL(request.url()).pathname === "/api/v1/tasks");
  await page.getByRole("tab", { name: "采集任务", exact: true }).click();
  await returnRequest;
  const returnQuery = taskRequests.at(-1);
  assert.deepEqual(returnQuery, { page: "1", pageSize: "20" }, "从其他页重新进入任务页必须清空全部旧筛选和页码");
  await page.getByRole("tab", { name: "资源看板", exact: true }).click();
  await page.getByRole("button", { name: /活跃采集/ }).waitFor();
  const dashboardTaskRequest = page.waitForRequest(request => new URL(request.url()).pathname === "/api/v1/tasks");
  await page.getByRole("button", { name: /活跃采集/ }).click();
  await dashboardTaskRequest;
  assert.deepEqual(taskRequests.at(-1), { page: "1", pageSize: "20" }, "看板活跃采集入口必须使用默认筛选");

  await page.getByRole("tab", { name: "设备资源", exact: true }).click();
  await page.getByText("目标资源", { exact: true }).waitFor();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.waitForTimeout(100);
  const layout = await page.evaluate(() => ({ scrollWidth: document.documentElement.scrollWidth, clientWidth: document.documentElement.clientWidth }));
  assert.ok(layout.scrollWidth <= layout.clientWidth + 1, `手机资源页不得横向溢出：${JSON.stringify(layout)}`);
  assert.equal(await page.locator(".resource-table .el-table-fixed-column--right").count(), 0,
    "窄屏资源表格操作列不能固定遮住设备身份");
  const resourceScroll = page.locator(".resource-table .el-scrollbar__wrap");
  const scrollRange = await resourceScroll.evaluate(element => element.scrollWidth - element.clientWidth);
  assert.ok(scrollRange > 0, "窄屏资源表格须可横向滚动查看其余字段");
  await page.screenshot({ path: `${screenshots}/navigation-mobile.png`, fullPage: true, animations: "disabled" });

  // 手机端重复资源精确入口，确认真实点击后的任务视图、请求与桌面一致。
  const mobileTargetRequest = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === "/api/v1/tasks" && url.searchParams.get("resourceId") === "resource-target";
  });
  await resourceRow.getByRole("button", { name: "查看任务", exact: true }).click();
  await mobileTargetRequest;
  await page.getByText("目标资源任务", { exact: true }).waitFor();
  assert.deepEqual(taskRequests.findLast(query => query.resourceId === "resource-target"),
    { page: "1", pageSize: "20", resourceId: "resource-target" }, "手机资源入口也必须只保留目标资源筛选");
  await page.screenshot({ path: `${screenshots}/navigation-resource-tasks-mobile.png`, fullPage: true, animations: "disabled" });

  await page.getByRole("button", { name: "退出", exact: true }).click();
  await page.getByRole("dialog", { name: "确认退出", exact: true })
    .getByRole("button", { name: "确认退出", exact: true }).click();
  await page.getByRole("button", { name: "登录", exact: true }).waitFor();
  assert.equal(new URL(page.url()).hash, "#dashboard", "退出不能被未登录权限回退改成API文档页");
  await page.getByRole("textbox", { name: "用户名", exact: true }).fill("navigation-admin");
  await page.getByRole("textbox", { name: "密码", exact: true }).fill("mock-password-only");
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await page.getByRole("heading", { name: "资源看板", exact: true }).waitFor();
  assert.equal(new URL(page.url()).hash, "#dashboard", "重新登录必须进入资源看板");

  await page.evaluate(() => sessionStorage.setItem("camera-log-record-token", "navigation-operator"));
  await page.goto(`${baseUrl}/?session=operator#settings`, { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "资源看板", exact: true }).waitFor();
  assert.equal(new URL(page.url()).hash, "#dashboard", "无权限页必须优先回退资源看板");
  assert.deepEqual(errors, []);
  console.log(JSON.stringify({ passed: true, taskNavigationRequests: 1, sameTabResetRequests: 1,
    reloginWorkspace: "dashboard", resourceRefreshPage: 2, screenshots, consoleErrors: 0 }));
} finally {
  releaseTaskRequest?.();
  if (browser) await browser.close();
  if (server) await server.close();
  if (cacheDir) await rm(cacheDir, { recursive: true, force: true });
}
