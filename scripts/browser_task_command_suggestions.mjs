// 任务资源锁定与命令补全验收：使用隔离 API 夹具，验证资源入口和三类命令输入的真实浏览器行为。
import assert from "node:assert/strict";

const imported = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = imported.default || imported;
const baseUrl = process.env.BASE_URL || "http://127.0.0.1:5173";
const administrator = {
  id: "command-suggestion-admin", username: "command-suggestion-admin", displayName: "命令补全验收管理员",
  isAdmin: true, scopes: ["*"], enabled: true, mustChangePassword: false, version: 1,
};
const networkResource = {
  id: "network-resource", name: "固定网络资源", kind: "HIKVISION_NETWORK", ip: "192.0.2.10",
  healthStatus: "ONLINE", version: 1,
};
const serialResource = {
  id: "serial-resource", name: "可切换串口资源", kind: "SERIAL_SERVER", ip: "192.0.2.20", version: 1,
};
const suggestions = [
  { id: "show", command: "show status", description: "读取运行状态", enabled: true },
  { id: "restart", command: "restart service", description: "重启服务", enabled: true },
];
const browser = await chromium.launch({ headless: true, channel: "chrome" });
const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
const queries = [];

async function json(route, body) {
  await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
}
await context.route("**/api/v1/**", async route => {
  if (new URL(route.request().url()).pathname === "/api/v1/admission/availability")
    return route.fulfill({ json: { available: true, reason: "" } });
  if (route.request().method() === "GET" && new URL(route.request().url()).pathname === "/api/v1/command-templates/default")
    return route.fulfill({ contentType: "application/json", body: JSON.stringify({ template: null, version: 0 }) });
    if (new URL(route.request().url()).pathname === "/api/v1/announcements/latest") return route.fulfill({ contentType: "application/json", body: JSON.stringify({ item: null }) });
  const request = route.request();
  const url = new URL(request.url());
  const { pathname } = url;
  // 资源快捷入口经受审计的 POST 读取凭据，不允许任何其它写入。
  if (request.method() === "POST" && pathname === `/api/v1/resources/${networkResource.id}/credential`)
    return json(route, { username: "fixture", password: "" });
  if (request.method() !== "GET") throw new Error(`不应写入夹具数据：${request.method()} ${pathname}`);
  if (pathname === "/api/v1/auth/me") return json(route, { user: administrator });
  if (pathname === "/api/v1/announcements/latest") return json(route, { item: null });
  if (pathname === "/api/v1/tasks") return json(route, { items: [], total: 0, page: 1, pageSize: 20 });
  if (pathname === "/api/v1/resources") return json(route, { items: [networkResource, serialResource], total: 2, page: 1, pageSize: 20 });
  if (pathname === "/api/v1/command-templates") return json(route, { items: [], total: 0, page: 1, pageSize: 20 });
  if (pathname === "/api/v1/nodes" || pathname === "/api/v1/admin/nodes") return json(route, { items: [], total: 0, page: 1, pageSize: 100 });
  if (pathname === "/api/v1/platform-settings") return json(route, { retentionDays: 7, version: 1, updatedAt: "2026-11-09T00:00:00Z" });
  if (pathname === "/api/v1/api-reference") return json(route, { version: "fixture", guides: [], schemas: {}, errorExample: {}, operations: [] });
  if (pathname === "/api/v1/common-commands") {
    const query = url.searchParams.get("query") || "";
    queries.push(query);
    if (query === "slow") await new Promise(resolve => setTimeout(resolve, 180));
    return json(route, { items: suggestions.filter(item => item.command.includes(query)), total: 1, page: 1, pageSize: 20 });
  }
  if (pathname === "/api/v1/users/registration-requests")
    return json(route, { items: [], total: 0, page: 1, pageSize: 1 });
  throw new Error(`未模拟的读取请求：${pathname}`);
});

const page = await context.newPage();
page.setDefaultTimeout(10000);
const errors = [];
page.on("pageerror", error => errors.push(error.message));
page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });

async function resourceSelector(drawer) {
  return drawer.locator(".el-form-item").filter({ hasText: "设备资源" }).locator(".el-select").first();
}
function visibleSuggestion(command) {
  return page.locator(".common-command-option:visible").filter({ hasText: command });
}

try {
  await page.goto(`${baseUrl.replace(/\/$/, "")}/#resources`, { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "设备资源", exact: true }).waitFor();

  await page.getByRole("button", { name: "新建采集任务", exact: true }).first().click();
  const resourceDrawer = page.getByRole("dialog", { name: "新建采集任务" });
  await resourceDrawer.waitFor();
  assert.equal(await (await resourceSelector(resourceDrawer)).locator("input").isDisabled(), true,
    "资源页面发起的新建任务必须固定当前资源");
  await resourceDrawer.getByRole("button", { name: "关闭", exact: true }).click();

  await page.getByRole("tab", { name: "采集任务", exact: true }).click();
  await page.getByRole("button", { name: "新建任务", exact: true }).click();
  const taskDrawer = page.getByRole("dialog", { name: "新建采集任务" });
  await taskDrawer.waitFor();
  assert.equal(await (await resourceSelector(taskDrawer)).locator("input").isDisabled(), false,
    "任务模块新建任务不得受资源页上下文锁定");

  const draft = taskDrawer.getByRole("textbox", { name: "新增初始化命令", exact: true });
  await draft.fill("show");
  await visibleSuggestion("show status").waitFor();
  await draft.press("Enter");
  await expectValue(draft, "show");
  assert.equal(await taskDrawer.getByRole("textbox", { name: "初始化命令 1", exact: true }).count(), 0,
    "候选菜单打开时 Enter 不得新增草稿");
  await visibleSuggestion("show status").click();
  await expectValue(draft, "show status");
  await draft.press("Enter");
  await taskDrawer.getByRole("textbox", { name: "初始化命令 1", exact: true }).waitFor();

  const existing = taskDrawer.getByRole("textbox", { name: "初始化命令 1", exact: true });
  await existing.fill("restart");
  await visibleSuggestion("restart service").waitFor();
  await visibleSuggestion("restart service").click();
  await expectValue(existing, "restart service");

  await taskDrawer.getByRole("button", { name: "添加定时命令", exact: true }).click();
  const scheduled = taskDrawer.getByRole("textbox", { name: "定时命令 1", exact: true });
  await scheduled.fill("show");
  await visibleSuggestion("show status").waitFor();
  await visibleSuggestion("show status").click();
  await expectValue(scheduled, "show status");

  await existing.fill("slow");
  await page.waitForTimeout(400);
  await existing.fill("restart");
  await visibleSuggestion("restart service").waitFor();
  await page.waitForTimeout(220);
  assert.equal(await visibleSuggestion("show status").count(), 0,
    "迟到查询响应不得覆盖较新的补全候选");
  assert.ok(queries.includes("show") && queries.includes("restart") && queries.includes("slow"), `三类输入都应调用命令补全接口，实际查询：${JSON.stringify(queries)}`);
  assert.deepEqual(errors, []);
  console.log(JSON.stringify({ passed: true, queryCount: queries.length, resourceLocked: true, taskResourceSelectable: true }));
} finally {
  await context.close();
  await browser.close();
}

async function expectValue(locator, expected) {
  await locator.evaluate((element, value) => {
    if (!(element instanceof HTMLInputElement) || element.value !== value) throw new Error(`期望输入值 ${value}，实际为 ${element.value}`);
  }, expected);
}
