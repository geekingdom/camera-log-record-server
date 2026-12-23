// 节点准入停用浏览器验收：mock 管理接口核对确认、迁移等待提示、冲突反馈及窄屏布局。
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";

const imported = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = imported.default || imported;
const baseUrl = process.env.BASE_URL || "http://127.0.0.1:5173";
const output = "output/playwright/node-admission";
const now = "2026-12-09T08:00:00.000Z";
const policy = { mode: "AUTO", bufferMiB: 64, writeConcurrency: 2, batchKiB: 256, flushIntervalMs: 100, readMiBPerSecond: 50 };

function node(id, accepting = true, activeTasks = 0, version = 1) {
  return { id, url: `https://${id}.example.test`, capacity: 8, accepting, version, registered: true, online: true, reportedAt: now, activeTasks, drainingTasks: id === "draining-node" ? 2 : 0, inputRateLimitMiB: 0, writeLatencyLimitMs: 200, isGeneralNode: true, resourceNetworks: [], performance: policy };
}
async function json(route, body, status = 200) { await route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) }); }

async function fixture(browser, width) {
  const state = { nodes: [node("draining-node", true, 2), node("paused-node", false)], patches: [], conflict: true };
  const context = await browser.newContext({ viewport: { width, height: 900 } });
  await context.addInitScript(() => sessionStorage.setItem("camera-log-record-token", "node-admission-fixture"));
  await context.route("**/api/v1/**", async route => {
    const request = route.request(); const path = new URL(request.url()).pathname;
    if (path === "/api/v1/announcements/latest") return json(route, { item: null });
    if (path === "/api/v1/auth/me") return json(route, { user: { id: "admin", username: "admin", displayName: "准入验收管理员", isAdmin: true, enabled: true, mustChangePassword: false, scopes: ["*"] } });
    if (path === "/api/v1/platform-settings") return json(route, { retentionDays: 7, clusterCapacity: 100, liveLogBufferMiB: 10, serviceLogRetentionDays: 7, logSegmentMiB: 10, resourceExpiry: { enabled: false, days: 30 }, version: 1, updatedAt: now });
    if (path === "/api/v1/admin/nodes" && request.method() === "GET") return json(route, { items: state.nodes });
    if (path === "/api/v1/admin/nodes/draining-node" && request.method() === "PATCH") {
      const body = request.postDataJSON(); state.patches.push(body);
      if (body.accepting === true && state.conflict) { state.conflict = false; return json(route, { detail: "节点配置已被其他管理员修改" }, 409); }
      state.nodes[0] = { ...state.nodes[0], ...body, version: state.nodes[0].version + 1 };
      return json(route, state.nodes[0]);
    }
    if (path === "/api/v1/admin/nodes/paused-node" && request.method() === "PATCH") {
      const body = request.postDataJSON(); state.patches.push(body); state.nodes[1] = { ...state.nodes[1], ...body, version: state.nodes[1].version + 1 }; return json(route, state.nodes[1]);
    }
    if (request.method() === "GET") return json(route, { items: [], total: 0, page: 1, pageSize: 100 });
    throw new Error(`未模拟请求：${request.method()} ${path}`);
  });
  const page = await context.newPage(); page.setDefaultTimeout(10_000);
  const errors = []; page.on("pageerror", error => errors.push(error.message)); page.on("console", message => { if (message.type() === "error" && !message.text().includes("409")) errors.push(message.text()); });
  await page.goto(`${baseUrl}/#settings`, { waitUntil: "networkidle" });
  await page.getByText("节点准入", { exact: true }).click();
  await page.getByRole("heading", { name: "节点登记与准入", exact: true }).waitFor();
  return { context, page, state, errors };
}
function row(page, id) { return page.getByRole("row").filter({ hasText: id }); }
async function confirm(page, title) { const dialog = page.getByRole("dialog", { name: title, exact: true }); await dialog.waitFor(); await dialog.getByRole("button", { name: "确认", exact: true }).click(); await dialog.waitFor({ state: "hidden" }); }
async function noOverflow(page, width) { const geometry = await page.evaluate(() => ({ width: innerWidth, scrollWidth: document.documentElement.scrollWidth })); assert.ok(geometry.scrollWidth <= geometry.width + 1, `${width}px 存在横向溢出`); }

const browser = await chromium.launch({ headless: true, channel: "chrome" });
try {
  await mkdir(output, { recursive: true });
  const desktop = await fixture(browser, 1440);
  try {
    const active = row(desktop.page, "draining-node");
    await active.getByRole("button", { name: "停用节点 draining-node 的新任务准入", exact: true }).click();
    const cancel = desktop.page.getByRole("dialog", { name: "确认停用节点准入", exact: true }); await cancel.getByRole("button", { name: "取消", exact: true }).click();
    assert.equal(desktop.state.patches.length, 0, "取消确认不得停用节点");
    await active.getByRole("button", { name: "停用节点 draining-node 的新任务准入", exact: true }).click(); await confirm(desktop.page, "确认停用节点准入");
    assert.deepEqual(desktop.state.patches[0], { version: 1, accepting: false }, "停用仅提交版本与准入字段");
    await active.getByText("已停用新任务；2 个已有采集正在安全迁移或等待可用节点", { exact: true }).waitFor();
    assert.equal(await active.getByText("已停用新任务；2 个已有采集正在安全迁移或等待可用节点", { exact: true }).count(), 1, "停用不得声称已迁移完成");
    const paused = row(desktop.page, "paused-node"); await paused.getByRole("button", { name: "启用节点 paused-node 的新任务准入", exact: true }).click(); await confirm(desktop.page, "确认启用节点准入");
    assert.deepEqual(desktop.state.patches[1], { version: 1, accepting: true }, "启用仅提交版本与准入字段");
    await paused.getByText("正在准入新任务", { exact: true }).waitFor();
    await active.getByRole("button", { name: "启用节点 draining-node 的新任务准入", exact: true }).click(); await confirm(desktop.page, "确认启用节点准入");
    await desktop.page.getByText("节点配置已被其他管理员修改，请刷新后确认当前状态再重试", { exact: true }).waitFor();
    await active.getByRole("button", { name: "刷新节点准入状态", exact: true }).click();
    await noOverflow(desktop.page, 1440); await desktop.page.screenshot({ path: `${output}/node-admission-1440x900.png`, fullPage: true });
    assert.deepEqual(desktop.errors, [], `桌面脚本错误：${desktop.errors.join(" | ")}`);
  } finally { await desktop.context.close(); }
  for (const width of [390, 320]) { const mobile = await fixture(browser, width); try { await row(mobile.page, "draining-node").getByRole("button", { name: "停用节点 draining-node 的新任务准入", exact: true }).waitFor(); await noOverflow(mobile.page, width); await mobile.page.screenshot({ path: `${output}/node-admission-${width}x900.png`, fullPage: true }); assert.deepEqual(mobile.errors, [], `${width}px 脚本错误`); } finally { await mobile.context.close(); } }
  console.log(JSON.stringify({ passed: true, mockedApiOnly: true, screenshots: output }));
} finally { await browser.close(); }
