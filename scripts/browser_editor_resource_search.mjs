// 本地浏览器验收：验证资源备注、任务备注和分页资源搜索，所有资源均为本脚本创建并清理。
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdir } from "node:fs/promises";

const playwrightModule = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = playwrightModule.default || playwrightModule;
const baseUrl = (process.env.BASE_URL || process.env.BROWSER_BASE_URL || "http://127.0.0.1:5173").replace(/\/$/, "");
const token = process.env.BOOTSTRAP_TOKEN;
const adminUsername = process.env.ADMIN_USERNAME;
const adminPassword = process.env.ADMIN_PASSWORD;
const output = process.env.BROWSER_SCREENSHOTS || "output/playwright";
if (!token || !adminUsername || !adminPassword)
  throw new Error("浏览器验收需要受控环境中的 BOOTSTRAP_TOKEN、ADMIN_USERNAME 和 ADMIN_PASSWORD");

const suffix = randomUUID().slice(0, 8);
const resourceName = `资源搜索验收-${suffix}`;
const selectedName = `已选详情回填-${suffix}`;
const searchName = `迟到搜索目标-${suffix}`;
const createdResources = [];
let createdTask;
const mutations = [];

function headers(key) {
  return {
    Authorization: `Bearer ${token}`,
    "X-Requested-With": "XMLHttpRequest",
    ...(key ? { "Idempotency-Key": key } : {}),
  };
}

async function api(request, path, options = {}) {
  const response = await request.fetch(`${baseUrl}/api/v1${path}`, { headers: headers(options.key), ...options });
  if (!response.ok()) throw new Error(`${options.method || "GET"} ${path}: HTTP ${response.status()} ${await response.text()}`);
  return response.status() === 204 ? undefined : response.json();
}

async function createSerial(request, name, index) {
  const resource = await api(request, "/resources", {
    method: "POST", key: `editor-search-resource-${suffix}-${index}`,
    data: { name, description: `创建备注 ${index}`, kind: "SERIAL_SERVER", ip: `192.0.2.${20 + index}` },
  });
  createdResources.push(resource);
  return resource;
}

async function expectInput(page, label, value) {
  await page.getByLabel(label, { exact: true }).waitFor();
  const input = await page.getByLabel(label, { exact: true }).elementHandle();
  await page.waitForFunction(([element, expected]) => element.value === expected, [input, value]);
  assert.equal(await page.getByLabel(label, { exact: true }).inputValue(), value, `${label} 未回填`);
}

async function login(page) {
  // 登录临时或隔离环境的内置管理员；首次登录按产品要求完成密码轮换。
  await page.getByLabel("用户名", { exact: true }).fill(adminUsername);
  await page.getByLabel("密码", { exact: true }).fill(adminPassword);
  await page.getByRole("button", { name: "登录", exact: true }).click();
  const passwordDialog = page.getByRole("dialog", { name: "修改密码", exact: true });
  if (await passwordDialog.waitFor({ state: "visible", timeout: 1500 }).then(() => true).catch(() => false)) {
    const nextPassword = `Browser-${suffix}-Pass-2026`;
    await passwordDialog.getByLabel("当前密码", { exact: true }).fill(adminPassword);
    await passwordDialog.getByLabel("新密码", { exact: true }).fill(nextPassword);
    await passwordDialog.getByLabel("确认新密码", { exact: true }).fill(nextPassword);
    await passwordDialog.getByRole("button", { name: "保存新密码", exact: true }).click();
    await page.getByRole("dialog", { name: "确认修改密码", exact: true })
      .getByRole("button", { name: "确认", exact: true }).click();
  }
  await page.getByRole("tab", { name: "采集任务", exact: true }).waitFor();
  await page.getByRole("tab", { name: "采集任务", exact: true }).click();
}

const browser = await chromium.launch({ headless: true, channel: "chrome" });
try {
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
  await mkdir(output, { recursive: true });
  const seed = await createSerial(context.request, selectedName, 1);
  for (let index = 2; index <= 25; index += 1)
    await createSerial(context.request, index === 25 ? searchName : `${resourceName}-${String(index).padStart(2, "0")}`, index);
  createdTask = await api(context.request, "/tasks", {
    method: "POST", key: `editor-search-task-${suffix}`,
    data: { name: `备注任务-${suffix}`, description: "创建任务备注", resourceId: seed.id,
      protocol: "TELNET_SERIAL", ip: seed.ip, port: 2301, initialCommands: [], scheduledCommands: [], autoStart: false },
  });

  const page = await context.newPage();
  page.setDefaultTimeout(12000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/api/") && !["GET", "POST", "PATCH", "DELETE"].includes(request.method())) mutations.push(`${request.method()} ${path}`);
    if (path.includes(`/tasks/${createdTask?.id}/`) && request.method() !== "GET") mutations.push(`${request.method()} ${path}`);
  });

  // 给首个关键词请求制造迟到响应；新关键词请求必须保留最终搜索结果。
  await page.route("**/api/v1/resources?*", async route => {
    const url = new URL(route.request().url());
    if (url.searchParams.get("search") !== "迟到") return route.continue();
    await new Promise(resolve => setTimeout(resolve, 800));
    await route.fulfill({ json: { items: [], total: 0, page: 1, pageSize: 20 } });
  });

  await page.goto(`${baseUrl}/#tasks`, { waitUntil: "networkidle" });
  await login(page);
  await page.getByRole("button", { name: "新建任务", exact: true }).click();
  await page.getByLabel("任务名称", { exact: true }).fill(`浏览器任务-${suffix}`);
  await page.locator(".el-form-item").filter({ hasText: "连接协议" }).locator(".el-select").click();
  await page.getByRole("option", { name: "Telnet 串口", exact: true }).click();

  const associated = page.locator(".el-form-item").filter({ hasText: "关联设备资源" }).locator(".el-select");
  await associated.click();
  await page.getByText(resourceName, { exact: false }).first().waitFor();
  assert.equal(await page.getByText(selectedName, { exact: false }).count() > 0, false, "第 1 页不应包含第 25 个资源");
  await page.locator(".el-select-dropdown:visible .el-pagination .btn-next").click();
  await page.getByText(selectedName, { exact: false }).click();

  await associated.click();
  const searchInput = associated.locator("input");
  await searchInput.fill("迟到");
  await page.waitForTimeout(320);
  await searchInput.fill(searchName);
  await page.waitForResponse(response => new URL(response.url()).pathname === "/api/v1/resources" && new URL(response.url()).searchParams.get("search") === searchName);
  await page.getByText(searchName, { exact: false }).last().waitFor();
  assert.equal(await page.getByText("无数据", { exact: true }).isVisible().catch(() => false), false, "迟到的空响应覆盖了新关键词结果");
  await page.screenshot({ path: `${output}/editor-resource-search-1440.png`, fullPage: false, animations: "disabled" });

  // 打开既有任务时，关联资源不在第一页，必须按 ID 单独回填，且备注编辑不触发生命周期请求。
  await page.getByRole("button", { name: "关闭", exact: true }).click();
  await page.getByRole("button", { name: "刷新列表", exact: true }).click();
  const row = page.getByRole("row").filter({ hasText: createdTask.name }).first();
  await row.getByRole("button", { name: "编辑任务" }).click();
  await expectInput(page, "任务名称", createdTask.name);
  await page.getByLabel("备注", { exact: true }).fill("浏览器编辑任务备注");
  await page.getByRole("button", { name: "保存任务", exact: true }).click();
  await page.getByRole("dialog", { name: "确认编辑任务", exact: true }).getByRole("button", { name: "确认", exact: true }).click();
  await page.getByText("任务已保存", { exact: true }).waitFor();
  const taskAfter = await api(context.request, `/tasks/${createdTask.id}`);
  assert.equal(taskAfter.description, "浏览器编辑任务备注");
  assert.deepEqual(mutations, [], "备注保存不得调用任务启停或其它生命周期接口");

  await page.goto(`${baseUrl}/#resources`, { waitUntil: "networkidle" });
  const resourceRow = page.getByRole("row").filter({ hasText: searchName }).first();
  await resourceRow.getByRole("button", { name: "编辑资源" }).click();
  await expectInput(page, "资源名称", searchName);
  await page.getByLabel("备注", { exact: true }).fill("浏览器编辑资源备注");
  await page.getByRole("button", { name: "保存资源", exact: true }).click();
  await page.getByRole("dialog", { name: "确认编辑资源", exact: true }).getByRole("button", { name: "确认", exact: true }).click();
  await page.getByText("资源已保存", { exact: true }).waitFor();
  const resourceAfter = await api(context.request, `/resources/${createdResources.at(-1).id}`);
  assert.equal(resourceAfter.description, "浏览器编辑资源备注");

  for (const width of [390, 320]) {
    await page.setViewportSize({ width, height: 900 });
    await page.getByRole("button", { name: "新建资源", exact: true }).click();
    const drawer = page.locator(".el-drawer:visible");
    await page.getByLabel("备注", { exact: true }).waitFor();
    await page.waitForTimeout(350);
    const box = await drawer.boundingBox();
    assert.ok(box && box.x >= 0 && box.width <= width, `${width}px 抽屉越出视口`);
    await page.waitForFunction(() => !document.querySelector(".el-message"));
    await page.screenshot({ path: `${output}/editor-resource-search-${width}.png`, fullPage: false, animations: "disabled" });
    await page.getByRole("button", { name: "关闭", exact: true }).click();
  }
  assert.deepEqual(errors, []);
  console.log(JSON.stringify({ passed: true, pagination: true, staleResponse: true, selectedDetail: true, descriptions: true, viewports: [1440, 390, 320] }));
} finally {
  // 删除范围严格限制为本脚本返回的标识，不扫描或接触其它资源、任务。
  const cleanup = await browser.newContext();
  if (createdTask) {
    try {
      const latest = await api(cleanup.request, `/tasks/${createdTask.id}`);
      await api(cleanup.request, `/tasks/${createdTask.id}?version=${latest.version}`, { method: "DELETE" });
    } catch { /* 验收失败时由随机数据库整体回收。 */ }
  }
  for (const resource of createdResources.reverse()) {
    try { await api(cleanup.request, `/resources/${resource.id}?version=${resource.version}`, { method: "DELETE" }); } catch { /* 任务关联资源由任务删除流程收尾。 */ }
  }
  await cleanup.close();
  await browser.close();
}
