// 账号管理布局验收：全部账号和申请数据由本地路由替身提供，不读取或修改真实用户数据。
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { dashboardFixture } from "./dashboard_fixture.mjs";

const imported = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = imported.default || imported;
const baseUrl = process.env.BASE_URL || "http://127.0.0.1:5173";
const output = process.env.BROWSER_SCREENSHOTS || "output/playwright";
const admin = {
  id: "admin", username: "admin", displayName: "模拟管理员", isAdmin: true,
  role: "SUPER_ADMIN", effectiveRole: "SUPER_ADMIN", scopes: ["*"],
  enabled: true, mustChangePassword: false, version: 1,
};
let users = [
  admin,
  { id: "user-a", username: "zhangsan", displayName: "张三", isAdmin: false, role: "USER", effectiveRole: "USER", scopes: ["tasks:read"], enabled: true, createdAt: "2026-11-09 09:00:00", version: 1 },
  { id: "user-b", username: "lisi", displayName: "李四", isAdmin: false, role: "USER", effectiveRole: "USER", scopes: ["tasks:read"], enabled: false, createdAt: "2026-11-09 10:00:00", version: 1 },
];
let registrations = [
  { id: "request-a", username: "wangwu", displayName: "王五", status: "PENDING", createdAt: "2026-11-09T08:00:00+08:00", updatedAt: "2026-11-09T08:00:00+08:00", reviewedAt: null, reviewedBy: null, reason: null, permissionsExpiresOn: null, scopes: [], version: 1 },
  { id: "request-b", username: "zhaoliu", displayName: "赵六", status: "PENDING", createdAt: "2026-11-09T09:00:00+08:00", updatedAt: "2026-11-09T09:00:00+08:00", reviewedAt: null, reviewedBy: null, reason: null, permissionsExpiresOn: null, scopes: [], version: 1 },
  { id: "request-c", username: "qianqi", displayName: "钱七", status: "APPROVED", createdAt: "2026-11-08T09:00:00+08:00", updatedAt: "2026-11-08T10:00:00+08:00", reviewedAt: "2026-11-08T10:00:00+08:00", reviewedBy: "admin", reason: "已核验", permissionsExpiresOn: null, scopes: [], version: 2 },
];
const userQueries = [];
const registrationQueries = [];
const batchCalls = [];

function pageOf(items, url) {
  return { items, total: items.length, page: Number(url.searchParams.get("page") || 1), pageSize: Number(url.searchParams.get("pageSize") || 20) };
}
async function json(route, body, status = 200) {
  await route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
}
function filteredUsers(url) {
  const search = url.searchParams.get("search") || "";
  const role = url.searchParams.get("role") || "";
  const enabled = url.searchParams.get("enabled");
  return users.filter(user =>
    (!search || `${user.username} ${user.displayName}`.includes(search)) &&
    (!role || user.role === role) &&
    (enabled === null || String(user.enabled) === enabled),
  );
}
function filteredRegistrations(url) {
  const status = url.searchParams.get("status") || "";
  const search = url.searchParams.get("search") || "";
  const username = url.searchParams.get("username") || "";
  const displayName = url.searchParams.get("displayName") || "";
  return registrations.filter(item =>
    (!status || item.status === status) &&
    (!search || `${item.username} ${item.displayName}`.includes(search)) &&
    (!username || item.username.includes(username)) &&
    (!displayName || item.displayName.includes(displayName)),
  );
}

const browser = await chromium.launch({ headless: true, channel: "chrome" });
const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
await context.route("**/api/v1/**", async route => {
  const request = route.request();
  const url = new URL(request.url());
  const { pathname } = url;
  const method = request.method();
  if (pathname === "/api/v1/announcements/latest") return json(route, { item: null });
  if (pathname === "/api/v1/auth/me") return json(route, { user: admin });
  if (pathname === "/api/v1/users/permissions") return json(route, { scopes: [{ value: "tasks:read", label: "查看任务", fixed: true }, { value: "tasks:write", label: "编辑任务", fixed: false }] });
  if (pathname === "/api/v1/users" && method === "GET") {
    userQueries.push(Object.fromEntries(url.searchParams));
    return json(route, pageOf(filteredUsers(url), url));
  }
  if (pathname === "/api/v1/users/batch" && method === "POST") {
    const body = request.postDataJSON();
    batchCalls.push(body);
    users = users.map(user => body.items.some(item => item.id === user.id) && body.action === "UPDATE_STATUS" ? { ...user, enabled: body.enabled, version: user.version + 1 } : user);
    return json(route, { items: body.items.map(item => ({ id: item.id, status: "SUCCEEDED" })) });
  }
  if (pathname === "/api/v1/users/registration-requests" && method === "GET") {
    registrationQueries.push(Object.fromEntries(url.searchParams));
    return json(route, pageOf(filteredRegistrations(url), url));
  }
  if (/^\/api\/v1\/users\/registration-requests\/[^/]+\/review$/.test(pathname) && method === "POST") {
    const id = decodeURIComponent(pathname.split("/").at(-2));
    registrations = registrations.map(item => item.id === id ? { ...item, status: request.postDataJSON().decision === "APPROVE" ? "APPROVED" : "REJECTED", version: item.version + 1 } : item);
    return json(route, registrations.find(item => item.id === id));
  }
  if (["/api/v1/resources", "/api/v1/tasks", "/api/v1/command-templates", "/api/v1/nodes", "/api/v1/service-tokens"].includes(pathname)) return json(route, pageOf([], url));
  if (pathname === "/api/v1/dashboard") return json(route, dashboardFixture());
  if (pathname === "/api/v1/admin/ip-policy") return json(route, { version: 1, enabled: false, rules: [] });
  throw new Error(`未模拟接口：${method} ${pathname}`);
});

function values(query) {
  return Object.fromEntries(Object.entries(query).filter(([key]) => !["page", "pageSize"].includes(key)));
}
async function assertLayout(page, width) {
  const geometry = await page.evaluate(() => {
    const controls = [...document.querySelectorAll(".access-filter-grid .el-input, .access-filter-grid .el-select, .access-filter-grid .el-date-editor, .access-filter-grid .el-button, .batch-actions .el-button")]
      .map(element => {
        const rect = element.getBoundingClientRect();
        return { label: element.getAttribute("aria-label") || element.textContent?.trim() || element.className, left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom, clipped: element.scrollWidth > element.clientWidth + 1 };
      }).filter(item => item.right > item.left && item.bottom > item.top);
    return { controls, scrollWidth: document.documentElement.scrollWidth, viewport: window.innerWidth };
  });
  assert.ok(geometry.scrollWidth <= geometry.viewport + 1, `${width}px 页面不得横向溢出`);
  for (const control of geometry.controls) assert.equal(control.clipped, false, `${width}px 控件内容被裁剪：${control.label}`);
  for (let index = 0; index < geometry.controls.length; index += 1) {
    for (let other = index + 1; other < geometry.controls.length; other += 1) {
      const first = geometry.controls[index], second = geometry.controls[other];
      const overlap = first.left < second.right && second.left < first.right && first.top < second.bottom && second.top < first.bottom;
      assert.equal(overlap, false, `${width}px 控件重叠：${first.label} / ${second.label}`);
    }
  }
}
async function assertNavigation(page) {
  const navigation = await page.locator(".side-nav button").evaluateAll(buttons => buttons.map(button => ({
    label: button.getAttribute("aria-label"),
    selected: button.getAttribute("aria-selected") === "true",
    chevrons: button.querySelectorAll('svg[width="14"][height="14"]').length,
    bareText: [...button.childNodes]
      .filter(node => node.nodeType === Node.TEXT_NODE && node.textContent?.trim())
      .map(node => node.textContent?.trim()),
  })));
  for (const item of navigation) {
    assert.deepEqual(item.bareText, [], `${item.label} 不得包含裸文本节点`);
    assert.equal(item.chevrons, item.selected ? 1 : 0, `${item.label} 的选中箭头数量不正确`);
  }
}

try {
  await mkdir(output, { recursive: true });
  const page = await context.newPage();
  page.setDefaultTimeout(12_000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
  await page.goto(`${baseUrl.replace(/\/$/, "")}/#resources`, { waitUntil: "networkidle" });
  await page.waitForFunction(() => document.querySelector(".navigation-pending-badge")?.textContent?.trim() === "2");
  await assertNavigation(page);
  await page.getByRole("tab", { name: "账号管理", exact: true }).click();
  await assertNavigation(page);
  await page.getByRole("tab", { name: "用户账号", exact: true }).click();
  await page.getByText("张三", { exact: true }).waitFor();
  await page.getByLabel("按用户名或显示名称筛选", { exact: true }).fill("张三");
  await page.getByRole("button", { name: "查询", exact: true }).click();
  await page.getByText("张三", { exact: true }).waitFor();
  assert.deepEqual(values(userQueries.at(-1)), { search: "张三" }, "用户查询参数未与筛选项同步");
  const userRow = page.getByRole("row").filter({ hasText: "张三" });
  await userRow.locator(".el-checkbox__input").click();
  await page.getByRole("button", { name: "批量修改状态", exact: true }).click();
  const batchDialog = page.getByRole("dialog", { name: "批量修改状态", exact: true });
  await batchDialog.getByRole("button", { name: "确认执行", exact: true }).click();
  await page.getByText("批量操作已完成", { exact: true }).waitFor();
  assert.equal(batchCalls.length, 1, "用户批量状态操作未提交");
  assert.equal(batchCalls[0].action, "UPDATE_STATUS");
  await batchDialog.getByRole("button", { name: "关闭", exact: true }).click();
  await batchDialog.waitFor({ state: "hidden" });

  await page.getByRole("tab", { name: /注册申请/ }).click();
  await page.getByText("王五", { exact: true }).waitFor();
  assert.equal(await page.locator(".pending-badge").textContent(), "2", "初始待审批 badge 数量不正确");
  for (const width of [1440, 390, 320]) {
    await page.setViewportSize({ width, height: 844 });
    await page.waitForTimeout(150);
    await assertLayout(page, width);
    await assertNavigation(page);
    await page.screenshot({ path: `${output}/accounts-layout-${width}.png`, fullPage: true, animations: "disabled" });
  }
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.locator(".registration-manager .access-filter-grid .el-select").first().click();
  await page.getByRole("option", { name: "待审批", exact: true }).click();
  await page.getByLabel("按用户名筛选注册申请", { exact: true }).fill("wang");
  await page.getByRole("button", { name: "查询", exact: true }).click();
  await page.getByText("王五", { exact: true }).waitFor();
  assert.deepEqual(values(registrationQueries.at(-1)), { status: "PENDING", username: "wang" }, "注册申请查询参数未与筛选项同步");
  const registrationRow = page.getByRole("row").filter({ hasText: "王五" });
  await registrationRow.locator(".el-checkbox__input").click();
  await page.getByRole("button", { name: "批量批准", exact: true }).click();
  const review = page.getByRole("dialog", { name: "批准注册申请", exact: true });
  await review.getByRole("button", { name: "确认批准", exact: true }).click();
  await registrationRow.waitFor({ state: "hidden" });
  await page.waitForFunction(() => document.querySelector(".pending-badge")?.textContent?.trim() === "1");
  await page.waitForFunction(() => document.querySelector(".navigation-pending-badge")?.textContent?.trim() === "1");

  await page.getByLabel("按用户名筛选注册申请", { exact: true }).fill("");
  await page.getByRole("button", { name: "查询", exact: true }).click();
  const finalPendingRow = page.getByRole("row").filter({ hasText: "赵六" });
  await finalPendingRow.locator(".el-checkbox__input").click();
  await page.getByRole("button", { name: "批量拒绝", exact: true }).click();
  const reject = page.getByRole("dialog", { name: "拒绝注册申请", exact: true });
  await reject.getByRole("button", { name: "确认拒绝", exact: true }).click();
  await finalPendingRow.waitFor({ state: "hidden" });
  await page.waitForFunction(() => !document.querySelector(".pending-badge"));
  await page.waitForFunction(() => !document.querySelector(".navigation-pending-badge"));
  await page.getByRole("tab", { name: "资源看板", exact: true }).click();
  await page.getByRole("heading", { name: "资源看板", exact: true }).waitFor();
  await page.getByText("128", { exact: true }).waitFor();
  assert.equal(await page.locator(".dashboard-alert").count(), 0, "完整看板夹具不应显示错误告警");
  await assertNavigation(page);
  assert.deepEqual(errors, []);
  console.log(JSON.stringify({ passed: true, screenshots: `${output}/accounts-layout-{1440,390,320}.png` }));
} finally {
  await context.close();
  await browser.close();
}
