// 资源与任务宽表滚动条验收：只用分页模拟数据，验证页面纵向滚动时横向滚动条仍可操作。
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";

const imported = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = imported.default || imported;
const baseUrl = (process.env.BASE_URL || process.env.BROWSER_BASE_URL || "http://127.0.0.1:5173").replace(/\/$/, "");
const browser = await chromium.launch({ headless: true, channel: "chrome" });
const stamp = "2026-11-02T08:00:00.000Z";
const resources = Array.from({ length: 40 }, (_, index) => ({
  id: `scroll-resource-${index + 1}`,
  name: `滚动资源 ${String(index + 1).padStart(2, "0")} · 超长身份字段`,
  kind: index % 2 ? "SERIAL_SERVER" : "HIKVISION_NETWORK",
  ip: `192.0.2.${index + 10}`,
  model: "DS-2CD-超长型号用于横向滚动验收",
  subSerialNumber: `SCROLL-SERIAL-${String(index + 1).padStart(3, "0")}`,
  softwareVersion: "V5.7.18-build-scroll-fixture",
  healthStatus: "ONLINE", enableCoredumpMonitor: true, coredumpMonitorState: "HEALTHY",
  enableResourceMonitor: true, resourceMonitorState: "HEALTHY", taskCount: 1, activeTaskCount: 0,
  createdBy: "scroll-user", createdByName: "滚动验收用户", createdAt: stamp,
  description: "这是用于验证横向表格滚动条和固定操作列的长备注内容。", version: 1,
}));
const tasks = resources.map((resource, index) => ({
  id: `scroll-task-${index + 1}`,
  name: `滚动采集任务 ${String(index + 1).padStart(2, "0")} · 超长任务名称`,
  resourceId: resource.id, protocol: index % 2 ? "TELNET_SERIAL" : "SSH",
  ip: resource.ip, port: index % 2 ? 10001 : 22, status: "STOPPED", desiredState: "STOPPED",
  createdBy: "scroll-user", createdByName: "滚动验收用户", createdAt: stamp,
  resourceDeletedAt: null, description: "这是用于验证任务宽表横向滚动条和固定操作列的长备注内容。", version: 1,
  initialCommands: [], scheduledCommands: [],
}));

function pageOf(items, url) {
  const page = Number(url.searchParams.get("page") || 1);
  const pageSize = Number(url.searchParams.get("pageSize") || 20);
  return { items: items.slice((page - 1) * pageSize, page * pageSize), total: items.length, page, pageSize };
}

async function json(route, body) {
  await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
}

async function scrollSnapshot(page, table, label) {
  const wrap = table.locator(".el-scrollbar__wrap").first();
  const bar = table.locator(".el-scrollbar__bar.is-horizontal").first();
  const thumb = bar.locator(".el-scrollbar__thumb");
  await bar.waitFor({ state: "visible" });
  await thumb.waitFor({ state: "visible" });
  const result = await Promise.all([bar.boundingBox(), thumb.boundingBox(), wrap.evaluate(element => ({
    left: element.scrollLeft, width: element.scrollWidth, client: element.clientWidth,
  })), page.evaluate(() => ({ scrollY: window.scrollY, height: window.innerHeight, body: document.documentElement.scrollHeight }))]);
  const [barBox, thumbBox, scroll, viewport] = result;
  assert.ok(barBox && thumbBox, `${label} 横向滚动条及滑块必须可见`);
  assert.ok(scroll.width > scroll.client + 1, `${label} 必须产生横向可滚动内容`);
  assert.ok(viewport.body > viewport.height + 1, `${label} 页面必须保留纵向滚动`);
  const bounds = await wrap.boundingBox();
  const edge = Math.min(viewport.height, bounds.y + bounds.height);
  assert.ok(Math.abs(barBox.y + barBox.height - edge) <= 4,
    `${label} 横向滚动条必须停靠在可视区底部：${JSON.stringify({ barBox, viewport })}`);
  return { barBox, thumbBox, scroll, viewport };
}

async function dragToRight(page, table, label) {
  const wrap = table.locator(".el-scrollbar__wrap").first();
  const thumb = table.locator(".el-scrollbar__bar.is-horizontal .el-scrollbar__thumb").first();
  await wrap.evaluate(element => { element.scrollLeft = 0; });
  await page.waitForFunction(element => element.scrollLeft === 0, await wrap.elementHandle());
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const fixed = table.locator(".el-table__row .el-table-fixed-column--right").first();
  const initial = await fixed.count() ? await fixed.boundingBox() : null;
  const before = await wrap.evaluate(element => element.scrollLeft);
  const box = await thumb.boundingBox();
  assert.ok(box, `${label} 的滚动滑块必须可拖动`);
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  const track = await table.locator(".el-scrollbar__bar.is-horizontal").first().boundingBox();
  await page.mouse.move(track.x + track.width - box.width / 2, box.y + box.height / 2, { steps: 12 });
  await page.mouse.up();
  const after = await wrap.evaluate(element => ({ left: element.scrollLeft, maximum: element.scrollWidth - element.clientWidth }));
  if (initial) {
    const final = await fixed.boundingBox();
    assert.ok(Math.abs(initial.x - final.x) <= 2, `${label} 拖动前后操作列必须固定`);
  }
  assert.ok(after.left > before + 1 && after.left >= after.maximum * 0.9,
    `${label} 鼠标拖动必须能到达右侧：${JSON.stringify({ before, after })}`);
}

async function verifyTable(page, table, label, desktop) {
  const wrap = table.locator(".el-scrollbar__wrap").first();
  for (const position of ["顶部", "中段", "末尾"]) {
    await table.evaluate((element, where) => {
      const maximum = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
      // 窄屏时筛选栏可能占满首屏，先滚到第一行所在的表头。
      const top = element.getBoundingClientRect().top + window.scrollY;
      window.scrollTo(0, where === "顶部" ? (top > window.innerHeight / 2 ? top - 80 : 0) : where === "中段" ? Math.floor(maximum / 2) : maximum);
    }, position);
    await page.waitForTimeout(120);
    await scrollSnapshot(page, table, `${label}${position}`);
    await dragToRight(page, table, label);
    await page.waitForFunction(element => {
      const header = element.querySelector(".el-table__header-wrapper");
      const body = element.querySelector(".el-scrollbar__wrap");
      return Math.abs(header.scrollLeft - body.scrollLeft) < 2;
    }, await table.elementHandle());
    if (position === "顶部") {
      await page.screenshot({ path: `output/playwright/table-scroll-${label}.png`, animations: "disabled" });
    }
  }
  if (desktop) {
    const actionHeader = table.getByRole("columnheader", { name: "操作", exact: true });
    const actionButton = table.getByRole("button", { name: /编辑(?:资源|任务)/ }).first();
    const [headerBox, actionBox, tableBox, scroll] = await Promise.all([
      actionHeader.boundingBox(), actionButton.boundingBox(), table.boundingBox(),
      wrap.evaluate(element => element.scrollLeft),
    ]);
    assert.ok(headerBox && actionBox && tableBox && scroll > 1, `${label} 右移后必须保留操作表头和操作按钮`);
    assert.ok(headerBox.x + headerBox.width >= tableBox.x + tableBox.width - 3,
      `${label} 固定操作列表头必须贴齐表格右侧：${JSON.stringify({ headerBox, tableBox })}`);
    assert.ok(actionBox.x >= headerBox.x - 3 && actionBox.x <= headerBox.x + headerBox.width,
      `${label} 固定操作列必须与表头同步：${JSON.stringify({ headerBox, actionBox })}`);
  }
}

try {
  await mkdir("output/playwright", { recursive: true });
  for (const width of [1440, 390]) {
    const context = await browser.newContext({ viewport: { width, height: 844 } });
    await context.addInitScript(() => sessionStorage.setItem("camera-log-record-token", "table-scroll-fixture"));
    await context.route("**/api/v1/**", async route => {
      const request = route.request();
      const url = new URL(request.url());
      const path = url.pathname;
      if (path === "/api/v1/announcements/latest") return json(route, { item: null });
      if (path === "/api/v1/admission/availability") return json(route, { available: true, reason: "" });
      if (path === "/api/v1/auth/me") return json(route, { user: { id: "scroll-user", username: "scroll-user", displayName: "滚动验收用户", isAdmin: false, mustChangePassword: false, scopes: ["tasks:read", "tasks:write", "tasks:control", "resources:write", "resources:create", "logs:read"] } });
      if (path === "/api/v1/resources") return json(route, pageOf(resources, url));
      if (path === "/api/v1/tasks") return json(route, pageOf(tasks, url));
      if (["/api/v1/command-templates/default", "/api/v1/command-templates", "/api/v1/common-commands", "/api/v1/users/creators", "/api/v1/nodes"].includes(path)) return json(route, path.endsWith("/default") ? { template: null, version: 0 } : { items: [], total: 0, page: 1, pageSize: 20 });
      return json(route, { items: [], total: 0, page: 1, pageSize: 20 });
    });
    const page = await context.newPage();
    page.setDefaultTimeout(12_000);
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
    await page.goto(`${baseUrl}/#resources`, { waitUntil: "networkidle" });
    const resourceTable = page.locator(".resource-table.data-table");
    await resourceTable.locator(".el-table__row").first().waitFor();
    await verifyTable(page, resourceTable, `resources-${width}`, width >= 700);
    await page.getByRole("tab", { name: "采集任务", exact: true }).click();
    const taskTable = page.locator(".data-table").filter({ has: page.locator(".task-name") });
    await taskTable.locator(".el-table__row").first().waitFor();
    await verifyTable(page, taskTable, `tasks-${width}`, width >= 700);
    assert.deepEqual(errors, [], `浏览器控制台异常：${errors.join("；")}`);
    await context.close();
  }
  console.log(JSON.stringify({ passed: true, viewports: [1440, 390], pageSize: 20, total: 40 }));
} finally {
  await browser.close();
}
