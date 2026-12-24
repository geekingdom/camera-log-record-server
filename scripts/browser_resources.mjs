// 设备资源浏览器验收：在页面层 mock API，覆盖认证失效、资源保存与任务的资源绑定。
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";

const imported = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = imported.default || imported;
const baseUrl = process.env.BASE_URL || process.env.BROWSER_BASE_URL || "http://127.0.0.1:5173";
const browser = await chromium.launch({ headless: true, channel: "chrome" });
const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
await context.addInitScript(() => sessionStorage.setItem("camera-log-record-token", "synthetic-ui-token"));
const longResourceDescription = "资源备注过长验收文本：用于确认表格单元格截断后仍可通过悬浮提示阅读全部内容，不能挤压操作列或使页面横向溢出。";
const longTaskDescription = "采集任务备注过长验收文本：用于确认资源删除时间后的备注列提供完整悬浮提示，长文本不能覆盖固定操作列。";
const resources = [
  { id: "serial-fixture", name: "串口服务器 A", kind: "SERIAL_SERVER", ip: "192.0.2.40", version: 1, description: longResourceDescription },
  { id: "empty-remark-resource", name: "无备注资源", kind: "SERIAL_SERVER", ip: "192.0.2.41", version: 1, description: null },
  { id: "monitor-state-resource", name: "监控状态设备", kind: "HIKVISION_NETWORK", ip: "192.0.2.42", version: 1, healthStatus: "ONLINE", enableCoredumpMonitor: true, coredumpMonitorState: "HEALTHY", enableResourceMonitor: true, resourceMonitorState: "PARTIAL" },
  { id: "monitor-failed-resource", name: "挂载异常监控设备", kind: "HIKVISION_NETWORK", ip: "192.0.2.44", version: 1, healthStatus: "ONLINE", enableCoredumpMonitor: true, coredumpMonitorState: "FAILED", coredumpMonitorReason: "设备配置后未确认 NFS 挂载", enableResourceMonitor: true, resourceMonitorState: "HEALTHY" },
  // 旧服务响应没有状态字段时必须按已保存开关显示“待确认”，而非误报正常。
  { id: "monitor-fallback-resource", name: "旧响应监控设备", kind: "HIKVISION_NETWORK", ip: "192.0.2.43", version: 1, healthStatus: "ONLINE", enableCoredumpMonitor: true, enableResourceMonitor: false },
];
const taskRows = [
  { id: "long-remark-task", name: "长备注采集任务", protocol: "TELNET_SERIAL", ip: "192.0.2.40", port: 10001, resourceId: "serial-fixture", status: "STOPPED", desiredState: "STOPPED", version: 1, resourceSharedUserIds: [], description: longTaskDescription, resourceDeletedAt: "2026-11-01T00:00:00.000Z" },
  { id: "empty-remark-task", name: "无备注采集任务", protocol: "TELNET_SERIAL", ip: "192.0.2.41", port: 10002, resourceId: "empty-remark-resource", status: "STOPPED", desiredState: "STOPPED", version: 1, resourceSharedUserIds: [], description: null, resourceDeletedAt: null },
];
const mutations = [];
let authenticationCall = 0;
let releaseAuthentication;
let authenticationStarted;
const authenticationStartedPromise = new Promise(resolve => { authenticationStarted = resolve; });
let releaseSave;
let saveStarted;
const saveStartedPromise = new Promise(resolve => { saveStarted = resolve; });
async function json(route, body, status = 200) {
  await route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
}
await context.route("**/api/v1/**", async route => {
  if (new URL(route.request().url()).pathname === "/api/v1/admission/availability")
    return route.fulfill({ json: { available: true, reason: "" } });
  if (route.request().method() === "GET" && new URL(route.request().url()).pathname === "/api/v1/command-templates/default")
    return route.fulfill({ contentType: "application/json", body: JSON.stringify({ template: null, version: 0 }) });
    if (new URL(route.request().url()).pathname === "/api/v1/announcements/latest") return route.fulfill({ contentType: "application/json", body: JSON.stringify({ item: null }) });
  const request = route.request(); const url = new URL(request.url()); const path = url.pathname; const method = request.method();
  const payload = request.postDataJSON?.() ?? {};
  if (method === "GET" && path === "/api/v1/auth/me") return json(route, { user: {
    id: "resource-fixture-owner", username: "resource-fixture-owner", displayName: "资源验收用户", isAdmin: false,
    enabled: true, mustChangePassword: false,
    scopes: ["tasks:read", "tasks:create", "tasks:write", "tasks:control", "resources:create", "resources:write", "logs:read"],
  } });
  if (method === "GET" && path === "/api/v1/resources") return json(route, { items: resources, total: resources.length, page: 1, pageSize: 20 });
  if (method === "GET" && path === "/api/v1/tasks") return json(route, { items: taskRows, total: taskRows.length, page: 1, pageSize: 20 });
  if (method === "GET" && path === "/api/v1/users/share-targets") return json(route, { items: [], total: 0, page: 1, pageSize: 100 });
  if (method === "POST" && /^\/api\/v1\/resources\/network-fixture(?:-[ac])?\/credential$/.test(path)) return json(route, { username: "http-user", password: "http-password" });
  if (method === "GET" && path === "/api/v1/command-templates") return json(route, { items: [], total: 0, page: 1, pageSize: 20 });
  if (method === "GET" && path === "/api/v1/nodes") return json(route, { items: [], total: 0, page: 1, pageSize: 20 });
  if (method === "POST" && path === "/api/v1/resources/authenticate") {
    authenticationCall += 1;
    if (authenticationCall === 1) {
      authenticationStarted();
      await new Promise(resolve => { releaseAuthentication = resolve; });
    }
    return json(route, { model: "DS-2CD", subSerialNumber: "SN-fixture", softwareVersion: "V5.7" });
  }
  if (method === "POST" && path === "/api/v1/resources") {
    mutations.push({ method, path, payload });
    if (mutations.filter(item => item.path === path).length === 1) {
      saveStarted();
      await new Promise(resolve => { releaseSave = resolve; });
    }
    // 每次创建均应获得独立资源 ID；否则测试替身会把后创建的 C 错当成 B 的关联资源。
    const createdId = payload.ip === "192.0.2.21" ? "network-fixture" : payload.ip === "192.0.2.22" ? "network-fixture-c" : "network-fixture-a";
    const created = { id: createdId, ...payload, model: "DS-2CD", subSerialNumber: "SN-fixture", softwareVersion: "V5.7", version: 1 };
    delete created.password; resources.unshift(created); return json(route, created, 201);
  }
  if (method === "POST" && path === "/api/v1/tasks") {
    mutations.push({ method, path, payload }); return json(route, { id: "task-fixture", ...payload, status: "STOPPED", desiredState: "STOPPED", version: 1 }, 201);
  }
  throw new Error(`未模拟的 API 请求：${method} ${path}`);
});
const page = await context.newPage(); page.setDefaultTimeout(10000);
const errors = []; page.on("pageerror", error => errors.push(error.message)); page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
async function confirmSaveIfNeeded() {
  const dialog = page.locator(".el-message-box");
  if (!await dialog.isVisible().catch(() => false)) return;
  await dialog.locator(".el-button--primary").click();
}
async function tableHeaderLabels(table) {
  return (await table.locator(".el-table__header-wrapper tr").last().locator("th").allTextContents()).map(value => value.trim());
}
function assertAdjacentColumns(labels, first, second, tableName) {
  const firstIndex = labels.indexOf(first);
  const secondIndex = labels.indexOf(second);
  assert.ok(firstIndex >= 0, `${tableName}缺少“${first}”列`);
  assert.ok(secondIndex >= 0, `${tableName}缺少“${second}”列`);
  assert.equal(secondIndex, firstIndex + 1, `${tableName}中“${second}”必须紧邻“${first}”右侧：${labels.join(" | ")}`);
  return secondIndex;
}
async function assertOverflowTooltip(table, cell, expected, description) {
  await table.locator(".el-scrollbar__wrap").first().evaluate(element => { element.scrollLeft = element.scrollWidth; });
  const trigger = cell.locator(".cell");
  assert.equal(await trigger.evaluate(element => element.scrollWidth > element.clientWidth), true, `${description}必须在表格单元格内截断`);
  const box = await cell.boundingBox();
  assert.ok(box, `${description}备注单元格必须在视口内`);
  const point = { x: box.x + 8, y: box.y + box.height / 2 };
  assert.equal(await trigger.evaluate((element, position) => {
    const hit = document.elementFromPoint(position.x, position.y);
    return Boolean(hit && (hit === element || element.contains(hit) || hit.contains(element)));
  }, point), true, `${description}悬浮点不得被固定操作列覆盖`);
  const triggerBox = await trigger.boundingBox();
  assert.ok(triggerBox, `${description}备注文本容器必须在视口内`);
  await trigger.hover({ position: { x: 4, y: triggerBox.height / 2 } });
  await page.waitForTimeout(150);
  await page.getByRole("tooltip").filter({ hasText: expected }).waitFor();
}
async function assertTaskRemarkFollowsPassword() {
  const editor = page.getByRole("dialog", { name: "新建采集任务", exact: true });
  const passwordItem = editor.locator(".el-form-item").filter({ hasText: /^密码/ });
  const remarkItem = editor.locator(".el-form-item").filter({ hasText: /^备注/ });
  const passwordOrder = await passwordItem.evaluate(element => Array.from(element.parentElement?.children ?? []).indexOf(element));
  const remarkOrder = await remarkItem.evaluate(element => Array.from(element.parentElement?.children ?? []).indexOf(element));
  const passwordBox = await passwordItem.boundingBox();
  const remarkBox = await remarkItem.boundingBox();
  assert.ok(passwordOrder >= 0 && remarkOrder > passwordOrder, "任务备注表单项必须在密码表单项之后");
  assert.ok(passwordBox && remarkBox && remarkBox.y >= passwordBox.y + passwordBox.height, "任务备注输入框必须位于密码输入框下方");
}
try {
  await mkdir("output/playwright", { recursive: true });
  await page.goto(`${baseUrl.replace(/\/$/, "")}/#resources`, { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "设备资源", exact: true }).waitFor();
  const resourceTable = page.locator(".resource-table");
  const resourceRemarkColumn = assertAdjacentColumns(await tableHeaderLabels(resourceTable), "删除时间（北京时间）", "备注", "设备资源列表");
  const resourceHeaders = await tableHeaderLabels(resourceTable);
  const coredumpStatusColumn = resourceHeaders.indexOf("Coredump 挂载状态");
  const resourceMonitorStatusColumn = resourceHeaders.indexOf("CPU 与内存监控状态");
  assert.ok(coredumpStatusColumn >= 0 && resourceMonitorStatusColumn >= 0, "资源表必须展示两类监控状态列");
  const monitorStateRow = resourceTable.getByRole("row").filter({ hasText: "监控状态设备" });
  await monitorStateRow.waitFor();
  assert.equal((await monitorStateRow.locator("td").nth(coredumpStatusColumn).innerText()).trim(), "正常");
  assert.equal((await monitorStateRow.locator("td").nth(resourceMonitorStatusColumn).innerText()).trim(), "部分异常");
  const failedMonitorRow = resourceTable.getByRole("row").filter({ hasText: "挂载异常监控设备" });
  const failedMonitorCell = failedMonitorRow.locator("td").nth(coredumpStatusColumn);
  assert.equal((await failedMonitorCell.innerText()).trim(), "异常");
  await failedMonitorCell.evaluate(cell => cell.scrollIntoView({ block: "center", inline: "center" }));
  await failedMonitorCell.getByText("异常", { exact: true }).hover();
  await page.getByRole("tooltip").filter({ hasText: "设备配置后未确认 NFS 挂载" }).waitFor();
  await page.screenshot({ path: "output/playwright/coredump-monitor-reason.png", animations: "disabled" });
  assert.equal(await failedMonitorCell.evaluate(element => getComputedStyle(element).textAlign), "center", "Coredump 监控内容必须居中");
  assert.equal(await monitorStateRow.locator("td").nth(resourceMonitorStatusColumn).evaluate(element => getComputedStyle(element).textAlign), "center", "CPU 与内存监控内容必须居中");
  const monitorFallbackRow = resourceTable.getByRole("row").filter({ hasText: "旧响应监控设备" });
  assert.equal((await monitorFallbackRow.locator("td").nth(coredumpStatusColumn).innerText()).trim(), "待确认");
  assert.equal((await monitorFallbackRow.locator("td").nth(resourceMonitorStatusColumn).innerText()).trim(), "未启用");
  const resourceLongRow = resourceTable.getByRole("row").filter({ hasText: "串口服务器 A" });
  const resourceEmptyRow = resourceTable.getByRole("row").filter({ hasText: "无备注资源" });
  await resourceLongRow.getByText(longResourceDescription, { exact: true }).waitFor();
  assert.equal((await resourceEmptyRow.locator("td").nth(resourceRemarkColumn).innerText()).trim(), "-", "资源空备注必须显示 -");
  await assertOverflowTooltip(resourceTable, resourceLongRow.locator("td").nth(resourceRemarkColumn), longResourceDescription, "资源长备注");

  await page.getByRole("tab", { name: "采集任务", exact: true }).click();
  const taskTable = page.locator(".data-table").filter({ hasText: "资源删除时间" }).first();
  await taskTable.getByRole("row").filter({ hasText: "长备注采集任务" }).waitFor();
  const taskRemarkColumn = assertAdjacentColumns(await tableHeaderLabels(taskTable), "资源删除时间", "备注", "采集任务列表");
  assertAdjacentColumns(await tableHeaderLabels(taskTable), "备注", "操作", "采集任务列表");
  const taskLongRow = taskTable.getByRole("row").filter({ hasText: "长备注采集任务" });
  const taskEmptyRow = taskTable.getByRole("row").filter({ hasText: "无备注采集任务" });
  assert.equal((await taskEmptyRow.locator("td").nth(taskRemarkColumn).innerText()).trim(), "-", "任务空备注必须显示 -");
  await assertOverflowTooltip(taskTable, taskLongRow.locator("td").nth(taskRemarkColumn), longTaskDescription, "任务长备注");
  await page.getByRole("tab", { name: "设备资源", exact: true }).click();
  await page.getByRole("button", { name: "新建资源", exact: true }).click();
  await page.getByLabel("资源名称", { exact: true }).fill("网络设备 A");
  await page.getByLabel("IP 地址", { exact: true }).fill("192.0.2.20");
  await page.getByLabel("用户名", { exact: true }).fill("http-user");
  await page.getByLabel("密码", { exact: true }).fill("http-password");
  await page.waitForTimeout(5200);
  assert.equal(await page.getByLabel("资源名称", { exact: true }).inputValue(), "网络设备 A", "轮询不得销毁资源编辑草稿");
  await page.getByRole("button", { name: "点击认证", exact: true }).click();
  await authenticationStartedPromise;
  await page.getByLabel("IP 地址", { exact: true }).fill("192.0.2.21");
  releaseAuthentication();
  await page.waitForTimeout(200);
  assert.equal(await page.getByRole("button", { name: "保存资源", exact: true }).isDisabled(), true);
  assert.equal(mutations.length, 0, "认证失效后不得保存资源");
  await page.getByRole("button", { name: "点击认证", exact: true }).click();
  await page.getByText("DS-2CD", { exact: true }).waitFor();
  await page.getByRole("button", { name: "保存资源", exact: true }).click();
  await confirmSaveIfNeeded();
  await saveStartedPromise;
  await page.getByRole("button", { name: "关闭", exact: true }).click();
  await page.getByRole("dialog", { name: "新建设备资源", exact: true }).waitFor({ state: "hidden" });
  await page.getByRole("button", { name: "新建资源", exact: true }).click();
  await page.getByLabel("资源名称", { exact: true }).fill("关闭后重开资源");
  releaseSave();
  await page.waitForTimeout(200);
  assert.equal(await page.getByLabel("资源名称", { exact: true }).inputValue(), "关闭后重开资源", "过期保存响应不得关闭新抽屉");
  await page.getByRole("button", { name: "关闭", exact: true }).click();
  await page.getByRole("dialog", { name: "新建设备资源", exact: true }).waitFor({ state: "hidden" });
  await page.getByRole("button", { name: "新建资源", exact: true }).click();
  const networkResourceEditor = page.getByRole("dialog", { name: "新建设备资源", exact: true });
  await networkResourceEditor.waitFor();
  const monitorHelp = networkResourceEditor.getByRole("button", { name: "资源监控依赖说明", exact: true });
  await monitorHelp.hover();
  await page.getByRole("tooltip").filter({ hasText: "没有采集任务时不会单独监控" }).waitFor();
  // Escape 会关闭 Element Plus 抽屉；移开指针即可收起 tooltip，同时保持资源编辑器打开。
  await networkResourceEditor.getByText("资源连接", { exact: true }).hover();
  await page.getByLabel("资源名称", { exact: true }).fill("网络设备 B");
  await page.getByLabel("IP 地址", { exact: true }).fill("192.0.2.21");
  await page.getByLabel("用户名", { exact: true }).fill("http-user");
  await page.getByLabel("密码", { exact: true }).fill("http-password");
  // 前一轮受控保存的迟到响应刚被释放，等待当前抽屉完成自身的响应式稳定，不能点到即将卸载的旧按钮。
  await page.waitForTimeout(300);
  assert.equal(await networkResourceEditor.count(), 1, `迟到保存不得关闭新资源抽屉；当前确认框数 ${await page.locator(".el-message-box").count()}`);
  await networkResourceEditor.getByRole("button", { name: "点击认证", exact: true }).click({ force: true });
  const networkResourceRequest = page.waitForRequest(request => request.method() === "POST" && new URL(request.url()).pathname === "/api/v1/resources");
  await page.getByRole("button", { name: "保存资源", exact: true }).click();
  await confirmSaveIfNeeded();
  await networkResourceRequest;
  await networkResourceEditor.waitFor({ state: "hidden" });
  assert.equal(mutations[1].payload.password, "http-password");
  const networkResourceRow = page.getByRole("row", { name: /网络设备 B/ });
  await networkResourceRow.waitFor();
  // 新资源认证成功后，有任务创建权限才询问是否建任务；取消必须只保留资源，不能打开任务草稿。
  const createTaskPrompt = page.locator(".el-message-box");
  await createTaskPrompt.filter({ hasText: "现在为该资源新建采集任务吗？" }).waitFor();
  await createTaskPrompt.getByRole("button", { name: "取消", exact: true }).click();
  await page.getByRole("dialog", { name: "新建采集任务", exact: true }).waitFor({ state: "hidden" });
  // 同一新资源流程的确认分支必须立即进入锁定资源的任务编辑器。
  await page.getByRole("button", { name: "新建资源", exact: true }).click();
  await page.getByLabel("资源名称", { exact: true }).fill("网络设备 C");
  await page.getByLabel("IP 地址", { exact: true }).fill("192.0.2.22");
  await page.getByLabel("用户名", { exact: true }).fill("http-user");
  await page.getByLabel("密码", { exact: true }).fill("http-password");
  const confirmedResourceEditor = page.getByRole("dialog", { name: "新建设备资源", exact: true });
  await page.waitForTimeout(100);
  await confirmedResourceEditor.getByRole("button", { name: "点击认证", exact: true }).click({ force: true });
  const confirmedResourceRequest = page.waitForRequest(request => request.method() === "POST" && new URL(request.url()).pathname === "/api/v1/resources");
  await page.getByRole("button", { name: "保存资源", exact: true }).click();
  await confirmedResourceRequest;
  await page.locator(".el-message-box").filter({ hasText: "现在为该资源新建采集任务吗？" }).getByRole("button", { name: "确认", exact: true }).click();
  const confirmedResourceTaskEditor = page.getByRole("dialog", { name: "新建采集任务", exact: true });
  await confirmedResourceTaskEditor.waitFor();
  const confirmedResourceSelect = confirmedResourceTaskEditor.locator(".el-form-item").filter({ hasText: "设备资源" }).locator(".el-select").first();
  assert.equal(await confirmedResourceSelect.locator("input").isDisabled(), true, "确认后任务必须锁定新资源");
  await confirmedResourceTaskEditor.getByRole("button", { name: "关闭", exact: true }).click();
  await confirmedResourceTaskEditor.waitFor({ state: "hidden" });
  // 资源列表入口是另一条创建路径，必须锁定刚选定资源；关闭则正常回到资源列表。
  await networkResourceRow.getByRole("button", { name: "新建采集任务", exact: true }).click();
  const lockedResourceTaskEditor = page.getByRole("dialog", { name: "新建采集任务", exact: true });
  await lockedResourceTaskEditor.waitFor();
  const lockedResourceSelect = lockedResourceTaskEditor.locator(".el-form-item").filter({ hasText: "设备资源" }).locator(".el-select").first();
  assert.equal(await lockedResourceSelect.locator("input").isDisabled(), true, "资源入口的新任务必须锁定资源");
  await lockedResourceTaskEditor.getByRole("button", { name: "关闭", exact: true }).click();
  await lockedResourceTaskEditor.waitFor({ state: "hidden" });
  await networkResourceRow.getByRole("button", { name: "查看任务", exact: true }).click();
  await page.getByRole("heading", { name: "网络设备 B · 采集任务", exact: true }).waitFor();
  await page.getByRole("button", { name: "新建任务", exact: true }).click();
  await page.getByLabel("任务名称", { exact: true }).fill("资源绑定 SSH 任务");
  // 任务模块新建不再继承资源页筛选，需显式选择且允许切换。
  await page.locator(".el-form-item").filter({ hasText: "设备资源" }).locator(".el-select").first().click();
  await page.getByRole("option", { name: "网络设备 B · 192.0.2.21", exact: true }).click();
  await page.waitForTimeout(100);
  assert.equal(await page.getByLabel("设备 IP", { exact: true }).inputValue(), "192.0.2.21", "切换资源后任务 IP 必须随当前资源刷新");
  await page.getByLabel("用户名", { exact: true }).fill("ssh-user");
  await page.getByLabel("密码", { exact: true }).fill("ssh-password");
  await assertTaskRemarkFollowsPassword();
  await page.getByLabel("备注", { exact: true }).scrollIntoViewIfNeeded();
  await page.screenshot({ path: "output/playwright/remarks-task-editor-1440.png", fullPage: true, animations: "disabled" });
  const networkTaskRequest = page.waitForRequest(request => request.method() === "POST" && new URL(request.url()).pathname === "/api/v1/tasks");
  await page.getByRole("button", { name: "保存任务", exact: true }).click();
  await confirmSaveIfNeeded();
  await networkTaskRequest;
  await page.getByRole("dialog", { name: "新建采集任务", exact: true }).waitFor({ state: "hidden" });
  assert.equal(mutations[3].payload.resourceId, "network-fixture");
  assert.equal(mutations[3].payload.ip, "192.0.2.21");
  await page.getByRole("button", { name: "新建任务", exact: true }).click();
  await page.locator(".el-form-item").filter({ hasText: "连接协议" }).locator(".el-select").click();
  await page.getByRole("option", { name: "Telnet 串口", exact: true }).click();
  await page.getByText("已有串口服务器", { exact: true }).click();
  await page.locator(".el-form-item").filter({ hasText: "串口服务器资源" }).locator(".el-select").click();
  await page.getByRole("option", { name: /串口服务器 A/ }).click();
  assert.equal(await page.getByLabel("串口服务器 IP", { exact: true }).evaluate(input => input.hasAttribute("disabled")), true);
  await page.getByText("自定义地址", { exact: true }).click();
  assert.equal(await page.getByLabel("串口服务器 IP", { exact: true }).evaluate(input => input.hasAttribute("disabled")), false);
  await page.getByRole("button", { name: "关闭", exact: true }).click();
  await page.getByRole("tab", { name: "设备资源", exact: true }).click();
  const serialRow = page.getByRole("row").filter({ hasText: "串口服务器 A" });
  await serialRow.getByRole("button", { name: "新建采集任务", exact: true }).click();
  await page.getByLabel("任务名称", { exact: true }).fill("串口资源任务");
  assert.equal(await page.getByLabel("串口服务器 IP", { exact: true }).inputValue(), "192.0.2.40");
  assert.equal(await page.getByLabel("串口服务器 IP", { exact: true }).evaluate(input => input.hasAttribute("disabled")), true);
  assert.equal(await page.getByLabel("用户名", { exact: true }).count(), 1, "Telnet 串口应允许填写采集登录用户名");
  await page.getByLabel("用户名", { exact: true }).fill("serial-user");
  await page.getByLabel("密码", { exact: true }).fill("serial-password");
  await page.getByLabel("端口", { exact: true }).fill("10002");
  const serialTaskRequest = page.waitForRequest(request => request.method() === "POST" && new URL(request.url()).pathname === "/api/v1/tasks");
  await page.getByRole("button", { name: "保存任务", exact: true }).click();
  await confirmSaveIfNeeded();
  await serialTaskRequest;
  await page.getByRole("dialog", { name: "新建采集任务", exact: true }).waitFor({ state: "hidden" });
  assert.equal(mutations[4].payload.resourceId, "serial-fixture");
  assert.equal(mutations[4].payload.serialServerResourceId, null);
  assert.equal(mutations[4].payload.ip, "192.0.2.40");
  assert.equal(mutations[4].payload.port, 10002);
  assert.equal(mutations[4].payload.username, "serial-user");
  assert.equal(mutations[4].payload.password, "serial-password");
  await page.getByRole("tab", { name: "设备资源", exact: true }).click();
  await page.waitForTimeout(3200);
  for (const width of [1440, 390, 320]) {
    await page.setViewportSize({ width, height: 844 });
    await page.locator(".resource-table .el-scrollbar__wrap").evaluate(element => { element.scrollLeft = Math.max(0, element.scrollWidth - element.clientWidth - 364); });
    await page.screenshot({ path: `output/playwright/remarks-resources-${width}.png`, fullPage: true, animations: "disabled" });
    await page.getByRole("tab", { name: "采集任务", exact: true }).click();
    await page.locator(".data-table").filter({ hasText: "资源删除时间" }).first().locator(".el-scrollbar__wrap").evaluate(element => { element.scrollLeft = Math.max(0, element.scrollWidth - element.clientWidth - 250); });
    await page.screenshot({ path: `output/playwright/remarks-tasks-${width}.png`, fullPage: true, animations: "disabled" });
    if (width !== 1440) {
      await page.getByRole("tab", { name: "设备资源", exact: true }).click();
      await page.getByRole("row", { name: /串口服务器 A/ }).getByRole("button", { name: "查看任务" }).click();
      await page.getByRole("button", { name: "新建任务", exact: true }).click();
      await assertTaskRemarkFollowsPassword();
      await page.getByLabel("备注", { exact: true }).scrollIntoViewIfNeeded();
      await page.screenshot({ path: `output/playwright/remarks-task-editor-${width}.png`, fullPage: true, animations: "disabled" });
      await page.getByRole("button", { name: "关闭", exact: true }).click();
      await page.getByRole("tab", { name: "设备资源", exact: true }).click();
    } else {
      await page.getByRole("tab", { name: "设备资源", exact: true }).click();
    }
    await page.getByRole("button", { name: "新建资源", exact: true }).click();
    await page.locator(".el-drawer.open").waitFor();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
    assert.equal(overflow, false, `${width}px 资源抽屉不得造成页面横向溢出`);
    await page.screenshot({ path: `output/playwright/resources-${width}.png`, fullPage: true });
    await page.getByRole("button", { name: "关闭", exact: true }).click();
  }
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
  assert.equal(overflow, false); assert.deepEqual(errors, []);
  console.log(JSON.stringify({ passed: true, resourceMutations: 3, taskMutations: 2, screenshots: "output/playwright/resources-{1440,390,320}.png", consoleErrors: 0 }));
} finally { await browser.close(); }
