// 节点历史弹窗验收：mock 响应正文验证浏览器交互；服务端窗口校验由后端 API 回归单独覆盖。
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";

const imported = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = imported.default || imported;
const baseUrl = process.env.BASE_URL || process.env.BROWSER_BASE_URL || "http://127.0.0.1:5173";
const screenshots = process.env.BROWSER_SCREENSHOTS || "output/playwright";
const viewportWidths = (process.env.BROWSER_NODE_HISTORY_WIDTHS || "1440,390,320").split(",").map(Number);
// 浏览器时间与夹具历史共用可注入时钟，避免真实月份变化后日历打开到无标记的月份。
const testClock = Date.parse(process.env.BROWSER_NODE_HISTORY_NOW || "2026-12-02T12:00:00.000Z");
assert.ok(Number.isFinite(testClock), "BROWSER_NODE_HISTORY_NOW 必须是有效 ISO 时间");
function shanghaiWallTime(timestamp) {
  const parts = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" })
    .formatToParts(new Date(timestamp)).reduce((result, part) => ({ ...result, [part.type]: part.value }), {});
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}:${parts.second}`;
}
const stamp = new Date(testClock).toISOString();
const historyDay = shanghaiWallTime(testClock).slice(0, 10);
const customStart = shanghaiWallTime(testClock - 2 * 60 * 60_000);
const customEnd = shanghaiWallTime(testClock - 90 * 60_000);
const pageOf = items => ({ items, total: items.length, page: 1, pageSize: 100 });
const nodes = [{ id: "node-trend", name: "趋势节点", url: "http://node.test", heartbeat: stamp, assessedAt: stamp,
  accepting: true, capacity: 20, activeTasks: 3, diskPercent: 42, writeLatencyMs: 12,
  telemetry: { sampledAt: stamp, scope: "HOST", cpuPercent: 20, memoryPercent: 31, resourceLimits: { effectiveCpu: 2, memoryLimitBytes: 1000, memoryAvailableBytes: 800, source: "TEST" } },
  health: { status: "HEALTHY", reasons: [] }, storage: [{ filesystemId: "a", roles: ["log", "archiveScratch"], status: "OK", percent: 42 }], storageAdmission: { collectingBlocked: false, downloadBlocked: false } },
  { id: "node-empty", name: "空历史节点", url: "http://empty.test", heartbeat: stamp, assessedAt: stamp,
    accepting: true, capacity: 4, activeTasks: 0, diskPercent: 10, health: { status: "HEALTHY", reasons: [] } }];
const historyStart = testClock - 7 * 24 * 60 * 60_000;
const history = { nodeId: "node-trend", start: new Date(historyStart).toISOString(), end: stamp, intervalMinutes: 1,
  // 密集七天分钟样本验证 10080 点图表；缺口仍由生产接口返回的真实稀疏桶表达。
  points: Array.from({ length: 7 * 24 * 60 }, (_, index) => ({ bucket: new Date(historyStart + index * 60_000).toISOString(), online: true, health: index % 31 ? "HEALTHY" : "WARNING", accepting: index % 17 !== 0, activeTasks: index % 8, capacity: 20, writeLatencyMs: 11 + index % 9, cpuPercent: 21 + index % 50, memoryPercent: 32 + index % 40, diskPercent: 41 + index % 30, storage: [] })),
};
const browser = await chromium.launch({ headless: true, channel: "chrome" });
try {
  await mkdir(screenshots, { recursive: true });
  for (const width of viewportWidths) {
    // 日历与接口合同均使用上海日期，夹具不得受 CI 执行器本地时区影响。
    const context = await browser.newContext({ viewport: { width, height: 844 }, timezoneId: "Asia/Shanghai" });
    await context.addInitScript(() => sessionStorage.setItem("camera-log-record-token", "node-history-browser"));
    let delayedHistory = false;
    const historyQueries = [];
    const historyDateQueries = [];
    await context.route("**/api/v1/**", async route => {
      if (new URL(route.request().url()).pathname === "/api/v1/announcements/latest") return route.fulfill({ contentType: "application/json", body: JSON.stringify({ item: null }) });
      const request = route.request(); const path = new URL(request.url()).pathname;
      const json = body => route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
      if (path === "/api/v1/auth/me") return json({ user: { id: "admin", username: "admin", displayName: "管理员", isAdmin: true, enabled: true, mustChangePassword: false, scopes: ["*"] } });
      if (path.endsWith("/history-dates")) {
        historyDateQueries.push(new URL(request.url()).searchParams.get("month"));
        return json({ days: [historyDay] });
      }
      if (path === "/api/v1/nodes") return json(pageOf(nodes));
      if (path === "/api/v1/nodes/node-trend/history") {
        historyQueries.push(Object.fromEntries(new URL(request.url()).searchParams));
        if (delayedHistory) { await new Promise(resolve => setTimeout(resolve, 250)); return json(history); }
        return json(history);
      }
      if (path === "/api/v1/nodes/node-empty/history") return json({ ...history, nodeId: "node-empty", points: [] });
      if (["/api/v1/resources", "/api/v1/tasks", "/api/v1/command-templates", "/api/v1/users/creators"].includes(path)) return json(pageOf([]));
      if (path === "/api/v1/users/registration-requests") return json({ items: [], total: 0, page: 1, pageSize: 1 });
      throw new Error(`未模拟请求 ${request.method()} ${path}`);
    });
    const page = await context.newPage(); const errors = [];
    // 冻结页面的 Date.now，令 DatePicker 的默认月份和模拟数据的上海日期保持一致。
    await page.clock.setSystemTime(testClock);
    page.on("pageerror", error => errors.push(error.message));
    await page.goto(`${baseUrl.replace(/\/$/, "")}/#resources`, { waitUntil: "networkidle" });
    await page.getByRole("tab", { name: "服务节点", exact: true }).click();
    const card = page.locator(".node-card").filter({ hasText: "趋势节点" });
    await card.getByRole("button", { name: "查看详细状态" }).click();
    await page.getByRole("dialog").getByText("趋势节点 运维趋势", { exact: true }).waitFor();
    assert.deepEqual(historyQueries[0], { presetMinutes: "60" }, "默认近一小时必须由服务端时钟锚定");
    const [sevenDayRequest] = await Promise.all([
      page.waitForRequest(request => new URL(request.url()).pathname === "/api/v1/nodes/node-trend/history"),
      page.locator(".history-range-tools .el-radio-button").filter({ hasText: "近 7 天" }).click(),
    ]);
    const sevenDayQuery = Object.fromEntries(new URL(sevenDayRequest.url()).searchParams);
    assert.deepEqual(sevenDayQuery, { presetMinutes: String(7 * 24 * 60) }, "近 7 天不得依赖浏览器绝对时钟");
    await page.locator(".history-chart-canvas canvas").first().waitFor();
    await page.getByText("空缺表示未采到可信历史", { exact: false }).waitFor();
    const canvas = page.locator(".history-chart-canvas canvas");
    assert.ok(await canvas.boundingBox(), "趋势画布必须可交互");
    // inside 缩放从完整七天窗口向内收缩，dataZoom 事件必须写回绝对时间窗口。
    const box = await canvas.boundingBox();
    assert.ok(box, "趋势画布必须有可用边界");
    await page.locator(".history-chart-canvas").hover({ position: { x: box.width / 2, y: box.height / 2 } });
    await page.mouse.wheel(0, 600);
    await page.waitForFunction(() => {
      const canvas = document.querySelector(".history-chart-canvas");
      return Boolean(canvas && canvas.getAttribute("data-zoom-start") !== null);
    }, undefined, { timeout: 5_000 });
    const zoom = await page.locator(".history-chart-canvas").evaluate(element => ({ start: element.getAttribute("data-zoom-start"), end: element.getAttribute("data-zoom-end") }));
    assert.ok(Number(zoom.start) < Number(zoom.end), "缩放后必须保存有效绝对时间区间");
    const oldChart = await page.locator(".history-chart-canvas").getAttribute("_echarts_instance_");
    for (const [label, group] of [["任务容量", "capacity"], ["在线与健康", "status"], ["CPU / 内存 / 磁盘", "resources"], ["写入延迟", "latency"]]) {
      await page.locator(".history-groups .el-radio-button").filter({ hasText: label }).click();
      assert.equal(await page.getByRole("radio", { name: label, exact: true }).isChecked(), true);
      await page.getByRole("img", { name: `节点趋势图：${group}` }).waitFor();
      await page.locator(".history-chart-canvas canvas").first().waitFor();
      assert.deepEqual(await page.locator(".history-chart-canvas").evaluate(element => ({ start: element.getAttribute("data-zoom-start"), end: element.getAttribute("data-zoom-end") })), zoom, `${group} 必须保持同一缩放时间窗口`);
      await page.waitForTimeout(100);
      const bounds = await page.getByRole("dialog").evaluate(element => ({ width: element.clientWidth, scroll: element.scrollWidth }));
      assert.ok(bounds.scroll <= bounds.width + 1, `${width}px 弹窗内部横向溢出`);
      await page.screenshot({ path: `${screenshots}/node-history-${width}-${group}.png`, animations: "disabled" });
    }
    for (const [label, minutes] of [["近 1 天", 24 * 60], ["近 3 天", 3 * 24 * 60]]) {
      const [request] = await Promise.all([
        page.waitForRequest(request => new URL(request.url()).pathname === "/api/v1/nodes/node-trend/history"),
        page.locator(".history-range-tools .el-radio-button").filter({ hasText: label }).click(),
      ]);
      const query = Object.fromEntries(new URL(request.url()).searchParams);
      assert.deepEqual(query, { presetMinutes: String(minutes) }, `${label} 必须由服务端时钟锚定`);
    }
    const selectedCanvasId = await page.locator(".history-chart-canvas").getAttribute("_echarts_instance_");
    await page.locator(".history-range-tools .el-radio-button").filter({ hasText: "自定义" }).click();
    const timeRange = page.getByLabel("节点趋势自定义时间范围（北京时间）", { exact: true });
    await timeRange.first().waitFor();
    await timeRange.first().click();
    await page.getByLabel("有节点历史").first().waitFor();
    assert.equal(await page.getByLabel("有节点历史").count() > 0, true, "日历必须标记有历史数据的日期");
    assert.ok(historyDateQueries.includes(historyDay.slice(0, 7)), "打开日历必须请求当前可见月份的日期标记");
    await timeRange.first().fill(customStart);
    await timeRange.nth(1).fill(customEnd);
    await timeRange.nth(1).press("Tab");
    await page.waitForFunction(previousInstanceId => {
      const canvas = document.querySelector(".history-chart-canvas");
      const instanceId = canvas?.getAttribute("_echarts_instance_");
      return Boolean(canvas?.querySelector("canvas") && instanceId && instanceId !== previousInstanceId);
    }, selectedCanvasId, { timeout: 5_000 });
    assert.deepEqual(historyQueries.at(-1), { start: customStart.replace(" ", "T"), end: customEnd.replace(" ", "T") }, "北京时间时间框必须发成对 start/end");
    assert.notEqual(await page.locator(".history-chart-canvas").getAttribute("_echarts_instance_"), selectedCanvasId, "改时间后必须创建新图表实例");
    const [resetRequest] = await Promise.all([
      page.waitForRequest(request => new URL(request.url()).pathname === "/api/v1/nodes/node-trend/history"),
      page.locator(".history-range-tools .el-radio-button").filter({ hasText: "近 1 小时" }).click(),
    ]);
    await page.locator(".history-chart-canvas canvas").first().waitFor();
    const resetQuery = Object.fromEntries(new URL(resetRequest.url()).searchParams);
    assert.deepEqual(resetQuery, { presetMinutes: "60" }, "快捷范围必须回到服务端锚定的近一小时");
    await page.getByRole("button", { name: "关闭" }).click();
    await card.getByRole("button", { name: "查看详细状态" }).click();
    await page.locator(".history-chart-canvas canvas").first().waitFor();
    assert.notEqual(await page.locator(".history-chart-canvas").getAttribute("_echarts_instance_"), oldChart, "重开应绑定新的图表DOM");
    await page.getByRole("button", { name: "关闭" }).click();
    delayedHistory = true;
    await card.getByRole("button", { name: "查看详细状态" }).click();
    await page.getByRole("button", { name: "关闭" }).click();
    await page.waitForTimeout(350);
    assert.equal(await page.getByRole("dialog").count(), 0, "关闭后的迟到响应重新打开了弹窗");
    const empty = page.locator(".node-card").filter({ hasText: "空历史节点" });
    await empty.getByRole("button", { name: "查看详细状态" }).click();
    await page.getByText("所选时间范围没有可信节点历史", { exact: true }).waitFor();
    assert.equal(await page.locator(".history-chart-canvas").count(), 0, "空历史不应伪造图线");
    await page.getByRole("button", { name: "关闭" }).click();
    const layout = await page.evaluate(() => ({ scrollWidth: document.documentElement.scrollWidth, width: window.innerWidth }));
    assert.ok(layout.scrollWidth <= layout.width + 1, `${width}px 发生横向溢出 ${JSON.stringify(layout)}`);
    await page.screenshot({ path: `${screenshots}/node-history-${width}.png`, fullPage: true, animations: "disabled" });
    assert.deepEqual(errors, []); await context.close();
  }
  console.log("节点历史浏览器验收通过：1440/390/320、趋势、空历史、状态变化与关闭迟到响应");
} finally { await browser.close(); }
