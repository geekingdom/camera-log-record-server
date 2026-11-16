// 节点 Worker 受控重启浏览器验收：路由替身覆盖确认、轮询、失败恢复和卸载边界，不访问真实节点。
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";

const imported = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = imported.default || imported;
const baseUrl = process.env.BASE_URL || "http://127.0.0.1:5173";
const output = "output/playwright/node-restart";
const now = "2026-11-16T08:00:00.000Z";
const policy = { mode: "AUTO", bufferMiB: 64, writeConcurrency: 2, batchKiB: 256, flushIntervalMs: 100, readMiBPerSecond: 50 };
const restart = (nodeId, status, error = null) => ({ requestId: `restart-${nodeId}`, nodeId, status, error, updatedAt: now });

function node(id, { online = true, accepting = true, workerRestart = null } = {}) {
  return {
    id, url: `https://${id}.example.test:18081`, capacity: 8, accepting, version: 1,
    registered: true, online, reportedAt: online ? now : null, activeTasks: 0,
    inputRateLimitMiB: 50, writeLatencyLimitMs: 200, isGeneralNode: true,
    resourceNetworks: [], performance: policy, workerRestart,
  };
}

function apiState() {
  return {
    nodes: [
      node("online-ready"),
      node("admission-paused", { accepting: false }),
      node("offline-node", { online: false }),
      node("query-retry", { workerRestart: restart("query-retry", "ACCEPTED") }),
    ],
    posts: [],
    gets: [],
    retryFailed: false,
    onlinePolls: 0,
    unmountedPosts: 0,
    unmountedGets: 0,
  };
}

async function fulfillJson(route, body, status = 200) {
  await route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
}

async function createFixture(browser, width, state) {
  const context = await browser.newContext({ viewport: { width, height: 900 } });
  await context.addInitScript(() => {
    sessionStorage.setItem("camera-log-record-token", "node-restart-browser-fixture");
    localStorage.setItem("camera-log-sidebar-collapsed", "false");
  });
  await context.route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (path === "/api/v1/announcements/latest") return fulfillJson(route, { item: null });
    if (path === "/api/v1/auth/me") return fulfillJson(route, {
      user: { id: "admin", username: "admin", displayName: "重启验收管理员", isAdmin: true, enabled: true, mustChangePassword: false, scopes: ["*"] },
    });
    if (path === "/api/v1/platform-settings") return fulfillJson(route, {
      retentionDays: 7, clusterCapacity: 100, liveLogBufferMiB: 10, serviceLogRetentionDays: 7,
      logSegmentMiB: 10, resourceExpiry: { enabled: false, days: 30 }, version: 1,
    });
    if (path === "/api/v1/admin/nodes" && method === "GET") return fulfillJson(route, { items: state.nodes });
    if (path === "/api/v1/admin/nodes/unmounted-confirm/worker-restarts" && method === "POST") {
      state.unmountedPosts += 1;
      return fulfillJson(route, restart("unmounted-confirm", "ACCEPTED"), 202);
    }
    if (path === "/api/v1/admin/nodes/online-ready/worker-restarts" && method === "POST") {
      state.posts.push({ path, headers: request.headers() });
      return fulfillJson(route, restart("online-ready", "ACCEPTED"), 202);
    }
    if (path === "/api/v1/admin/nodes/admission-paused/worker-restarts" && method === "POST") {
      state.posts.push({ path, headers: request.headers() });
      return fulfillJson(route, restart("admission-paused", "FAILED", "模拟 Worker 启动后健康检查超时"), 202);
    }
    if (path === "/api/v1/admin/nodes/online-ready/worker-restarts/restart-online-ready" && method === "GET") {
      state.gets.push(path);
      state.onlinePolls += 1;
      return fulfillJson(route, restart("online-ready", state.onlinePolls < 2 ? "ACCEPTED" : "COMPLETED"));
    }
    if (path === "/api/v1/admin/nodes/query-retry/worker-restarts/restart-query-retry" && method === "GET") {
      state.gets.push(path);
      if (!state.retryFailed) {
        state.retryFailed = true;
        return fulfillJson(route, { detail: "模拟状态服务暂不可用" }, 503);
      }
      return fulfillJson(route, restart("query-retry", "ACCEPTED"));
    }
    if (path === "/api/v1/admin/nodes/unmounted-poll/worker-restarts/restart-unmounted-poll" && method === "GET") {
      state.unmountedGets += 1;
      return fulfillJson(route, restart("unmounted-poll", "ACCEPTED"));
    }
    if (method === "GET") return fulfillJson(route, { items: [], total: 0, page: 1, pageSize: 100 });
    throw new Error(`未模拟的写请求：${method} ${path}`);
  });
  const page = await context.newPage();
  page.setDefaultTimeout(10_000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
  await page.goto(`${baseUrl.replace(/\/$/, "")}/#settings`, { waitUntil: "networkidle" });
  await page.locator("h1").filter({ hasText: "后台配置" }).waitFor();
  await page.getByText("节点准入", { exact: true }).click();
  await page.getByRole("heading", { name: "节点登记与准入", exact: true }).waitFor();
  return { context, page, errors };
}

async function confirm(page) {
  const dialog = page.getByRole("dialog", { name: "确认重启节点 Worker", exact: true });
  await dialog.waitFor();
  await dialog.getByRole("button", { name: "确认", exact: true }).click();
  await dialog.waitFor({ state: "hidden" });
}

function restartButton(page, nodeId) {
  return page.getByRole("row").filter({ hasText: nodeId }).getByRole("button", { name: `重启节点 ${nodeId} 的 Worker`, exact: true });
}

async function assertNoViewportOverflow(page, width) {
  const geometry = await page.evaluate(() => ({ width: innerWidth, scrollWidth: document.documentElement.scrollWidth }));
  assert.ok(geometry.scrollWidth <= geometry.width + 1, `${width}px 页面存在横向溢出：${JSON.stringify(geometry)}`);
}

function assertNoUnexpectedPageErrors(errors, label) {
  // 查询重试用 503 模拟服务不可达；浏览器会把该预期网络响应记到 console.error。
  const unexpected = errors.filter(error => !error.includes("status of 503 (Service Unavailable)"));
  assert.deepEqual(unexpected, [], `${label}页面错误：${unexpected.join(" | ")}`);
}

const browser = await chromium.launch({ headless: true, channel: "chrome" });
const report = { viewports: [], posts: 0, statusQueries: 0, screenshots: [] };
try {
  await mkdir(output, { recursive: true });
  const state = apiState();
  const desktop = await createFixture(browser, 1440, state);
  try {
    const { page } = desktop;
    assert.equal(await restartButton(page, "online-ready").isDisabled(), false, "在线节点应显示可点击的重启按钮");
    assert.equal(await restartButton(page, "admission-paused").isDisabled(), false, "暂停新任务准入不应禁用 Worker 重启");
    assert.equal(await restartButton(page, "offline-node").isDisabled(), true, "离线节点必须禁用 Worker 重启");

    await restartButton(page, "online-ready").click();
    const cancelDialog = page.getByRole("dialog", { name: "确认重启节点 Worker", exact: true });
    await cancelDialog.getByRole("button", { name: "取消", exact: true }).click();
    await cancelDialog.waitFor({ state: "hidden" });
    assert.equal(state.posts.length, 0, "取消二次确认不得提交 POST");

    await restartButton(page, "online-ready").click();
    await confirm(page);
    const onlineRow = page.getByRole("row").filter({ hasText: "online-ready" });
    await onlineRow.getByText("节点已受理", { exact: true }).waitFor();
    assert.equal(state.posts.length, 1, "确认后只能提交一次重启 POST");
    assert.ok(state.posts[0].headers["idempotency-key"], "提交必须附带幂等键");
    assert.equal(await onlineRow.getByText("新进程已健康", { exact: true }).count(), 0, "ACCEPTED 不得被展示为重启成功");
    await onlineRow.getByText("新进程已健康", { exact: true }).waitFor({ timeout: 4_000 });

    await restartButton(page, "admission-paused").click();
    await confirm(page);
    const pausedRow = page.getByRole("row").filter({ hasText: "admission-paused" });
    await pausedRow.getByText("重启失败", { exact: true }).waitFor();
    await pausedRow.getByText("模拟 Worker 启动后健康检查超时", { exact: false }).waitFor();
    assert.equal(state.posts.length, 2, "暂停准入节点确认后应恰好追加一次 POST");

    const retryRow = page.getByRole("row").filter({ hasText: "query-retry" });
    await retryRow.getByText("模拟状态服务暂不可用", { exact: false }).waitFor();
    const retry = retryRow.getByRole("button", { name: "重新查询节点重启状态", exact: true });
    await retry.click();
    await page.waitForFunction(() => document.querySelectorAll('[aria-label="重新查询节点重启状态"]').length === 0);
    assert.ok(state.gets.filter(path => path.includes("query-retry")).length >= 2, "查询失败后重新查询必须沿用请求 ID");
    await assertNoViewportOverflow(page, 1440);
    const shot = `${output}/node-restart-1440x900.png`;
    await page.screenshot({ path: shot, fullPage: true, animations: "disabled" });
    report.viewports.push(1440);
    report.screenshots.push(shot);
  } finally {
    assertNoUnexpectedPageErrors(desktop.errors, "桌面");
    await desktop.context.close();
  }

  for (const width of [390, 320]) {
    const state = apiState();
    const fixture = await createFixture(browser, width, state);
    try {
      assert.equal(await restartButton(fixture.page, "online-ready").isVisible(), true, `${width}px 必须展示在线节点重启按钮`);
      assert.equal(await restartButton(fixture.page, "offline-node").isDisabled(), true, `${width}px 离线节点仍必须禁用`);
      assert.equal(await restartButton(fixture.page, "admission-paused").isDisabled(), false, `${width}px 暂停准入仍必须可重启`);
      await assertNoViewportOverflow(fixture.page, width);
      const shot = `${output}/node-restart-${width}x900.png`;
      await fixture.page.screenshot({ path: shot, fullPage: true, animations: "disabled" });
      report.viewports.push(width);
      report.screenshots.push(shot);
    } finally {
      assertNoUnexpectedPageErrors(fixture.errors, `${width}px `);
      await fixture.context.close();
    }
  }

  // 二次确认仍显示时切换离开设置页会撤销确认；已开始的轮询也必须随组件销毁停止。
  const unloadState = apiState();
  unloadState.nodes = [
    node("unmounted-confirm"),
    node("unmounted-poll", { workerRestart: restart("unmounted-poll", "ACCEPTED") }),
  ];
  const fixture = await createFixture(browser, 1440, unloadState);
  try {
    await fixture.page.waitForTimeout(150);
    assert.equal(unloadState.unmountedGets, 1, "进入设置页时进行中请求应开始一次状态查询");
    await restartButton(fixture.page, "unmounted-confirm").click();
    const dialog = fixture.page.getByRole("dialog", { name: "确认重启节点 Worker", exact: true });
    await dialog.waitFor();
    await fixture.page.evaluate(() => { window.location.hash = "#dashboard"; });
    await fixture.page.locator('section[aria-label="资源看板"]').waitFor();
    await dialog.waitFor({ state: "hidden" });
    await fixture.page.waitForTimeout(1_200);
    assert.equal(unloadState.unmountedPosts, 0, "设置页卸载后的旧确认不得继续提交 POST");
    assert.equal(unloadState.unmountedGets, 1, "设置页卸载后不得保留重启状态轮询");
  } finally {
    assertNoUnexpectedPageErrors(fixture.errors, "卸载场景");
    await fixture.context.close();
  }
  report.posts = 2;
  report.statusQueries = state.gets.length;
  console.log(JSON.stringify({ passed: true, ...report, mockedApiOnly: true }));
} finally {
  await browser.close();
}
