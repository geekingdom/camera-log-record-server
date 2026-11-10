// 工作区轮询选择回归：所有接口由本地路由模拟，不访问真实设备或业务服务。
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";

const imported = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = imported.default || imported;
const baseUrl = process.env.BASE_URL || "http://127.0.0.1:5173";
const screenshots = process.env.BROWSER_SCREENSHOTS || "output/playwright";
const user = {
  id: "admin", username: "admin", displayName: "选择验收管理员", isAdmin: true,
  enabled: true, mustChangePassword: false, scopes: ["*"],
};
const pageOf = items => ({ items, total: items.length, page: 1, pageSize: 20 });
const resource = (id, name, version) => ({
  id, name, version, kind: "HIKVISION_NETWORK", ip: `192.0.2.${version + 10}`,
  createdBy: "admin", createdByName: "选择验收管理员", createdAt: "2026-11-03T00:00:00Z",
  taskCount: 0, activeTaskCount: 0,
});
const task = (id, name, version) => ({
  id, name, version, protocol: "SSH", ip: `192.0.2.${version + 30}`, port: 22,
  status: "STOPPED", desiredState: "STOPPED", createdBy: "admin",
  createdByName: "选择验收管理员", resourceId: "resource-a", resourceSharedUserIds: [],
  initialCommands: [], scheduledCommands: [], createdAt: "2026-11-03T00:00:00Z",
});
const browser = await chromium.launch({ headless: true, channel: "chrome" });
let resourceStage = 0;
let taskStage = 0;
const taskQueries = [];
const resourceDeletes = [];
const taskDeletes = [];
let resourceDeleteMode = "";
let taskDeleteMode = "";

function resourceItems() {
  if (resourceStage === 2) return [
    resource("resource-c", "批量资源甲", 1), resource("resource-d", "批量资源乙", 1),
  ];
  if (resourceStage === 3) return [resource("resource-d", "批量资源乙", 1)];
  if (resourceStage === 4) return [];
  const suffix = resourceStage === 0 ? "初始" : "版本二";
  const items = [resource("resource-a", `资源甲-${suffix}`, resourceStage + 1)];
  if (resourceStage === 0) items.push(resource("resource-b", `资源乙-${suffix}`, resourceStage + 1));
  return items;
}
function taskItems() {
  if (taskStage === 2) return [task("task-c", "批量任务甲", 1), task("task-d", "批量任务乙", 1)];
  if (taskStage === 3) return [task("task-d", "批量任务乙", 1)];
  if (taskStage === 4) return [];
  const suffix = taskStage === 0 ? "初始" : "版本二";
  const items = [task("task-a", `任务甲-${suffix}`, taskStage + 1)];
  if (taskStage === 0) items.push(task("task-b", `任务乙-${suffix}`, taskStage + 1));
  return items;
}
async function respond(route, body) {
  await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
}
function row(page, text) {
  return page.locator(".el-table__body tr").filter({ hasText: text });
}
async function selectByClick(page, text) {
  await row(page, text).locator(".el-checkbox").click();
}
async function deselectByKeyboard(page, text) {
  const input = row(page, text).locator(".el-checkbox input");
  await input.focus();
  await page.keyboard.press("Space");
}

try {
  await mkdir(screenshots, { recursive: true });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  await context.addInitScript(() => sessionStorage.setItem("camera-log-record-token", "selection-refresh-token"));
  await context.route("**/api/v1/**", async route => {
    if (new URL(route.request().url()).pathname === "/api/v1/announcements/latest") return route.fulfill({ contentType: "application/json", body: JSON.stringify({ item: null }) });
    const request = route.request();
    const url = new URL(request.url());
    if (request.method() === "DELETE" && url.pathname.startsWith("/api/v1/resources/")) {
      resourceDeletes.push(url.pathname);
      if (resourceDeleteMode === "sequential" && url.pathname.endsWith("resource-c")) {
        resourceStage = 3;
        await new Promise(resolve => setTimeout(resolve, 5_200));
      } else if (resourceDeleteMode === "sequential" && url.pathname.endsWith("resource-d")) resourceStage = 4;
      return route.fulfill({ status: 202, contentType: "application/json", body: "{}" });
    }
    if (request.method() === "DELETE" && url.pathname.startsWith("/api/v1/tasks/")) {
      taskDeletes.push(url.pathname);
      if (taskDeleteMode === "sequential" && url.pathname.endsWith("task-c")) {
        taskStage = 3;
        await new Promise(resolve => setTimeout(resolve, 5_200));
      } else if (taskDeleteMode === "sequential" && url.pathname.endsWith("task-d")) taskStage = 4;
      return route.fulfill({ status: 202, contentType: "application/json", body: "{}" });
    }
    if (request.method() !== "GET") return respond(route, {});
    if (url.pathname === "/api/v1/auth/me") return respond(route, { user });
    if (url.pathname === "/api/v1/resources") return respond(route, pageOf(resourceItems()));
    if (url.pathname === "/api/v1/tasks") {
      taskQueries.push(Object.fromEntries(url.searchParams));
      return respond(route, pageOf(taskItems()));
    }
    if (url.pathname === "/api/v1/users/creators")
      return respond(route, pageOf([{ id: "admin", username: "admin", displayName: "选择验收管理员" }]));
    if (url.pathname === "/api/v1/users/registration-requests")
      return respond(route, { items: [], total: 0, page: 1, pageSize: 1 });
    return respond(route, pageOf([]));
  });
  const page = await context.newPage();
  page.setDefaultTimeout(12_000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => {
    if (message.type() === "error" && !message.text().startsWith("Failed to load resource:")) errors.push(message.text());
  });

  await page.goto(`${baseUrl}/#resources`, { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "设备资源", exact: true }).waitFor();
  await selectByClick(page, "资源甲-初始");
  await deselectByKeyboard(page, "资源甲-初始");
  assert.equal(await page.getByRole("button", { name: /删除已选/ }).isDisabled(), true, "资源键盘取消最后一项必须清空批量选择");
  await selectByClick(page, "资源甲-初始");
  await selectByClick(page, "资源乙-初始");
  await page.getByRole("button", { name: /删除已选 \(2\)/ }).click();
  const resourceDialog = page.getByRole("dialog", { name: "确认批量删除设备资源" });
  await resourceDialog.waitFor();
  resourceStage = 1;
  await page.getByText("资源甲-版本二", { exact: true }).waitFor({ timeout: 7_000 });
  assert.equal(await row(page, "资源甲-版本二").locator(".el-checkbox input").isChecked(), true, "资源轮询后必须保留 ID 相同的最新行选择");
  assert.match(await page.getByRole("button", { name: /删除已选/ }).textContent(), /\(1\)/, "资源消失后必须从批量范围移除");
  await resourceDialog.getByRole("button", { name: "确认", exact: true }).click();
  await page.waitForTimeout(100);
  assert.deepEqual(resourceDeletes, [], "确认框期间版本更新后不得提交旧资源版本");
  resourceStage = 2;
  await page.getByLabel("搜索资源", { exact: true }).fill("上下文变化");
  await page.getByRole("button", { name: "筛选", exact: true }).click();
  await page.getByText("批量资源甲", { exact: true }).waitFor();
  assert.equal(await page.getByRole("button", { name: /删除已选/ }).isDisabled(), true, "资源筛选切换必须清空选择");
  await selectByClick(page, "批量资源甲");
  await selectByClick(page, "批量资源乙");
  resourceDeleteMode = "sequential";
  await page.getByRole("button", { name: /删除已选 \(2\)/ }).click();
  await page.getByRole("dialog", { name: "确认批量删除设备资源" }).getByRole("button", { name: "确认", exact: true }).click();
  await page.locator(".resource-batch-delete .bulk-delete-result").getByText("已提交删除 2 个资源", { exact: false }).waitFor({ timeout: 9_000 });
  assert.deepEqual(resourceDeletes.slice(-2), ["/api/v1/resources/resource-c", "/api/v1/resources/resource-d"], "首个资源经轮询消失后仍应继续删除第二项");
  await page.screenshot({ path: `${screenshots}/workspace-selection-refresh-resource-1440.png`, fullPage: true, animations: "disabled" });

  await page.getByRole("tab", { name: "采集任务", exact: true }).click();
  await page.getByText("任务甲-初始", { exact: true }).waitFor();
  await selectByClick(page, "任务甲-初始");
  await deselectByKeyboard(page, "任务甲-初始");
  assert.equal(await page.getByRole("button", { name: /批量启动/ }).isDisabled(), true, "任务键盘取消最后一项必须清空批量选择");
  await selectByClick(page, "任务甲-初始");
  await selectByClick(page, "任务乙-初始");
  taskStage = 1;
  await page.getByText("任务甲-版本二", { exact: true }).waitFor({ timeout: 7_000 });
  assert.equal(await row(page, "任务甲-版本二").locator(".el-checkbox input").isChecked(), true, "任务轮询后必须选择最新行快照");
  assert.match(await page.getByRole("button", { name: /批量启动/ }).textContent(), /\(1\/1\)/, "任务消失后必须从批量范围移除");
  taskStage = 2;
  await page.getByLabel("搜索任务名称或 IP", { exact: true }).fill("上下文变化");
  await page.getByRole("button", { name: "筛选", exact: true }).click();
  await page.getByText("批量任务甲", { exact: true }).waitFor();
  assert.equal(await page.getByRole("button", { name: /批量启动/ }).isDisabled(), true, "任务筛选切换必须清空选择");
  await selectByClick(page, "批量任务甲");
  await selectByClick(page, "批量任务乙");
  taskDeleteMode = "sequential";
  await page.getByRole("button", { name: /删除已选 \(2\)/ }).click();
  await page.getByRole("dialog", { name: "确认批量删除采集任务" }).getByRole("button", { name: "确认", exact: true }).click();
  await page.locator(".bulk-delete-result").getByText("已删除 2 项", { exact: false }).waitFor({ timeout: 9_000 });
  assert.deepEqual(taskDeletes, ["/api/v1/tasks/task-c", "/api/v1/tasks/task-d"], "首个任务经轮询消失后仍应继续删除第二项");
  await page.getByText("仅查看自己", { exact: true }).click();
  await page.waitForTimeout(100);
  const mineQuery = taskQueries.at(-1);
  assert.equal(mineQuery.mine, "true", "任务仅查看自己必须传递 mine=true");
  assert.equal(mineQuery.createdBy, undefined, "任务仅查看自己不得退化为调用方 createdBy 筛选");
  await page.screenshot({ path: `${screenshots}/workspace-selection-refresh-task-1440.png`, fullPage: true, animations: "disabled" });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.waitForTimeout(120);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth), false, "移动端列表不得出现页面横向溢出");
  await page.screenshot({ path: `${screenshots}/workspace-selection-refresh-task-390.png`, fullPage: true, animations: "disabled" });
  assert.deepEqual(errors, [], `浏览器控制台异常：${errors.join("；")}`);
  await context.close();
  console.log(JSON.stringify({ passed: true, taskQueries: taskQueries.length, screenshots: `${screenshots}/workspace-selection-refresh-{resource-1440,task-1440,task-390}.png` }));
} finally {
  await browser.close();
}
