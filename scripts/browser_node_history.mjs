// 节点近七天历史弹窗验收：完全 mock 平台 API，覆盖桌面/移动、空历史和关闭后的迟到响应。
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";

const imported = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = imported.default || imported;
const baseUrl = process.env.BASE_URL || process.env.BROWSER_BASE_URL || "http://127.0.0.1:5173";
const screenshots = process.env.BROWSER_SCREENSHOTS || "output/playwright";
const stamp = new Date().toISOString();
const pageOf = items => ({ items, total: items.length, page: 1, pageSize: 100 });
const nodes = [{ id: "node-trend", name: "趋势节点", url: "http://node.test", heartbeat: stamp, assessedAt: stamp,
  accepting: true, capacity: 20, activeTasks: 3, diskPercent: 42, writeLatencyMs: 12,
  telemetry: { sampledAt: stamp, scope: "HOST", cpuPercent: 20, memoryPercent: 31, resourceLimits: { effectiveCpu: 2, memoryLimitBytes: 1000, memoryAvailableBytes: 800, source: "TEST" } },
  health: { status: "HEALTHY", reasons: [] }, storage: [{ filesystemId: "a", roles: ["log", "archiveScratch"], status: "OK", percent: 42 }], storageAdmission: { collectingBlocked: false, downloadBlocked: false } },
  { id: "node-empty", name: "空历史节点", url: "http://empty.test", heartbeat: stamp, assessedAt: stamp,
    accepting: true, capacity: 4, activeTasks: 0, diskPercent: 10, health: { status: "HEALTHY", reasons: [] } }];
const history = { nodeId: "node-trend", start: "2026-10-27T00:00:00Z", end: "2026-11-03T00:00:00Z", intervalMinutes: 5,
  points: [
    { bucket: "2026-10-27T00:00:00Z", online: true, health: "HEALTHY", accepting: true, activeTasks: 2, capacity: 20, writeLatencyMs: 11, cpuPercent: 21, memoryPercent: 32, diskPercent: 41, storage: [] },
    { bucket: "2026-10-29T00:00:00Z", online: false, health: "OFFLINE", accepting: false, activeTasks: null, capacity: 20, writeLatencyMs: null, cpuPercent: null, memoryPercent: null, diskPercent: null, storage: [] },
    { bucket: "2026-11-03T00:00:00Z", online: true, health: "WARNING", accepting: false, activeTasks: 3, capacity: 20, writeLatencyMs: 88, cpuPercent: 75, memoryPercent: 83, diskPercent: 90, storage: [] },
  ] };
const browser = await chromium.launch({ headless: true, channel: "chrome" });
try {
  await mkdir(screenshots, { recursive: true });
  for (const width of [1440, 390, 320]) {
    const context = await browser.newContext({ viewport: { width, height: 844 } });
    await context.addInitScript(() => sessionStorage.setItem("camera-log-record-token", "node-history-browser"));
    let delayedHistory = false;
    await context.route("**/api/v1/**", async route => {
      const request = route.request(); const path = new URL(request.url()).pathname;
      const json = body => route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
      if (path === "/api/v1/auth/me") return json({ user: { id: "admin", username: "admin", displayName: "管理员", isAdmin: true, enabled: true, mustChangePassword: false, scopes: ["*"] } });
      if (path === "/api/v1/nodes") return json(pageOf(nodes));
      if (path === "/api/v1/nodes/node-trend/history") {
        if (delayedHistory) { await new Promise(resolve => setTimeout(resolve, 250)); return json(history); }
        return json(history);
      }
      if (path === "/api/v1/nodes/node-empty/history") return json({ ...history, nodeId: "node-empty", points: [] });
      if (["/api/v1/resources", "/api/v1/tasks", "/api/v1/command-templates", "/api/v1/users/creators"].includes(path)) return json(pageOf([]));
      throw new Error(`未模拟请求 ${request.method()} ${path}`);
    });
    const page = await context.newPage(); const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.goto(`${baseUrl.replace(/\/$/, "")}/#resources`, { waitUntil: "networkidle" });
    await page.getByRole("tab", { name: "服务节点", exact: true }).click();
    const card = page.locator(".node-card").filter({ hasText: "趋势节点" });
    await card.getByRole("button", { name: "查看详细状态" }).click();
    await page.getByRole("dialog").getByText("近 7 天运维趋势", { exact: false }).waitFor();
    await page.locator(".history-chart-canvas canvas").waitFor();
    await page.getByText("空缺表示未采到可信历史", { exact: false }).waitFor();
    const oldChart = await page.locator(".history-chart-canvas").getAttribute("_echarts_instance_");
    for (const [label, group] of [["任务容量", "capacity"], ["在线与健康", "status"], ["CPU / 内存 / 磁盘", "resources"], ["写入延迟", "latency"]]) {
      await page.locator(".history-groups .el-radio-button").filter({ hasText: label }).click();
      assert.equal(await page.getByRole("radio", { name: label, exact: true }).isChecked(), true);
      await page.getByRole("img", { name: `节点趋势图：${group}` }).waitFor();
      await page.locator(".history-chart-canvas canvas").waitFor();
      await page.waitForTimeout(100);
      const bounds = await page.getByRole("dialog").evaluate(element => ({ width: element.clientWidth, scroll: element.scrollWidth }));
      assert.ok(bounds.scroll <= bounds.width + 1, `${width}px 弹窗内部横向溢出`);
      await page.screenshot({ path: `${screenshots}/node-history-${width}-${group}.png`, animations: "disabled" });
    }
    await page.getByRole("button", { name: "关闭" }).click();
    await card.getByRole("button", { name: "查看详细状态" }).click();
    await page.locator(".history-chart-canvas canvas").waitFor();
    assert.notEqual(await page.locator(".history-chart-canvas").getAttribute("_echarts_instance_"), oldChart, "重开应绑定新的图表DOM");
    await page.getByRole("button", { name: "关闭" }).click();
    delayedHistory = true;
    await card.getByRole("button", { name: "查看详细状态" }).click();
    await page.getByRole("button", { name: "关闭" }).click();
    await page.waitForTimeout(350);
    assert.equal(await page.getByRole("dialog").count(), 0, "关闭后的迟到响应重新打开了弹窗");
    const empty = page.locator(".node-card").filter({ hasText: "空历史节点" });
    await empty.getByRole("button", { name: "查看详细状态" }).click();
    await page.getByText("所选近七天没有可信节点历史", { exact: true }).waitFor();
    assert.equal(await page.locator(".history-chart-canvas").count(), 0, "空历史不应伪造图线");
    await page.getByRole("button", { name: "关闭" }).click();
    const layout = await page.evaluate(() => ({ scrollWidth: document.documentElement.scrollWidth, width: window.innerWidth }));
    assert.ok(layout.scrollWidth <= layout.width + 1, `${width}px 发生横向溢出 ${JSON.stringify(layout)}`);
    await page.screenshot({ path: `${screenshots}/node-history-${width}.png`, fullPage: true, animations: "disabled" });
    assert.deepEqual(errors, []); await context.close();
  }
  console.log("节点历史浏览器验收通过：1440/390/320、趋势、空历史、状态变化与关闭迟到响应");
} finally { await browser.close(); }
