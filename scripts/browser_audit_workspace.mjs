// 隔离浏览器验收：真实 Cookie 会话、三类事件接口和审计排障界面，不使用页面或接口替身。
import { mkdir } from "node:fs/promises";
import { randomBytes } from "node:crypto";

process.loadEnvFile(".env");

const baseUrl = process.env.BROWSER_BASE_URL?.replace(/\/$/, "");
const username = process.env.BROWSER_ADMIN_USERNAME;
const initialPassword = process.env.BROWSER_ADMIN_PASSWORD;
const screenshots = process.env.BROWSER_SCREENSHOTS || "output/playwright";

if (process.env.BROWSER_ISOLATED_AUTH !== "true")
  throw new Error("审计浏览器验收仅允许 BROWSER_ISOLATED_AUTH=true 的隔离环境");
if (!baseUrl || !username || !initialPassword)
  throw new Error("审计浏览器验收需要隔离 URL、管理员用户名和初始密码");

const origin = new URL(baseUrl).origin;
const playwrightModule = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = playwrightModule.default || playwrightModule;
const browser = await chromium.launch({ headless: true, channel: "chrome" });
const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
const page = await context.newPage();
page.setDefaultTimeout(12_000);

const errors = [];
page.on("pageerror", error => errors.push(`页面异常：${error.message}`));
page.on("console", message => {
  // 首次会话探测的 401 与本验收主动触发的 409 会被 Chrome 输出为资源错误，页面逻辑已显式断言其状态。
  if (message.type() === "error" && !message.text().startsWith("Failed to load resource:"))
    errors.push(`控制台异常：${message.text()}`);
});

function randomPassword() {
  return randomBytes(24).toString("base64url");
}

function isApiResponse(response, path) {
  const url = new URL(response.url());
  return url.origin === origin && url.pathname === path;
}

async function expectCookieResponse(response, path) {
  if (response.status() !== 200) throw new Error(`${path} 返回 HTTP ${response.status()}`);
  const headers = await response.request().allHeaders();
  if ("authorization" in headers) throw new Error(`${path} 不应发送 Authorization 请求头`);
}

async function waitForApi(path, action) {
  const received = page.waitForResponse(response => isApiResponse(response, path));
  await action();
  const response = await received;
  await expectCookieResponse(response, path);
  return response;
}

async function login() {
  await page.goto(`${baseUrl.replace(/\/$/, "")}/#resources`, { waitUntil: "networkidle" });
  await page.getByLabel("用户名", { exact: true }).fill(username);
  await page.getByLabel("密码", { exact: true }).fill(initialPassword);
  await page.getByRole("button", { name: "登录", exact: true }).click();

  const passwordDialog = page.getByRole("dialog", { name: "修改密码", exact: true });
  const passwordChangeRequired = await passwordDialog.waitFor({ state: "visible", timeout: 3_000 })
    .then(() => true).catch(() => false);
  if (passwordChangeRequired) {
    await passwordDialog.getByLabel("当前密码", { exact: true }).fill(initialPassword);
    const nextPassword = randomPassword();
    await passwordDialog.getByLabel("新密码", { exact: true }).fill(nextPassword);
    await passwordDialog.getByLabel("确认新密码", { exact: true }).fill(nextPassword);
    await passwordDialog.getByRole("button", { name: "保存新密码", exact: true }).click();
    await page.getByRole("dialog", { name: "确认修改密码", exact: true })
      .getByRole("button", { name: "确认", exact: true }).click();
    await passwordDialog.waitFor({ state: "hidden" });
  }
  // 新会话按平台规则进入资源看板；明确导航后再检查资源页，避免依赖登录前的Hash。
  await page.getByRole("tab", { name: "设备资源", exact: true }).click();
  await page.getByRole("heading", { name: "设备资源", exact: true }).waitFor();
  const session = await page.evaluate(async () => ({
    status: (await fetch("/api/v1/auth/me", { credentials: "same-origin" })).status,
    token: sessionStorage.getItem("camera-log-record-token"),
  }));
  if (session.status !== 200 || session.token) throw new Error("管理员登录未建立纯 Cookie 会话");
}

async function selectFirstRecord(title) {
  const row = page.locator(".audit-workspace .el-table__row").first();
  await row.waitFor();
  await row.click();
  await page.getByRole("dialog", { name: title, exact: true }).waitFor();
  await page.getByText("原始脱敏 JSON", { exact: true }).click();
  await page.locator(".audit-event-drawer pre").waitFor();
}

async function createConflictRequest() {
  const result = await page.evaluate(async () => {
    const username = `audit-browser-${crypto.randomUUID().slice(0, 8)}`;
    const body = { username, displayName: "隔离验收账号", password: "AuditBrowser!234", isAdmin: false,
      scopes: ["tasks:read"], enabled: true };
    const headers = { "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest" };
    const first = await fetch("/api/v1/users", { method: "POST", credentials: "same-origin", headers, body: JSON.stringify(body) });
    const second = await fetch("/api/v1/users", { method: "POST", credentials: "same-origin", headers, body: JSON.stringify(body) });
    return { first: first.status, second: second.status };
  });
  if (result.first !== 201 || result.second !== 409)
    throw new Error(`隔离冲突请求返回 ${result.first}/${result.second}，期望 201/409`);
}

async function assertNoHorizontalOverflow(viewport) {
  const size = await page.evaluate(() => ({ width: document.documentElement.scrollWidth, viewport: window.innerWidth }));
  if (size.width > size.viewport) throw new Error(`${viewport} 页面出现横向溢出：${size.width}px > ${size.viewport}px`);
}

async function clearTooltipFocus() {
  await page.evaluate(() => {
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
  });
  await page.waitForTimeout(250);
}

async function prepareScreenshot() {
  await clearTooltipFocus();
  // 截图仅检查静态布局，隐藏由折叠按钮持续占据焦点的说明浮层，避免遮挡首屏内容。
  await page.addStyleTag({ content: ".el-popper { display: none !important; }" });
}

async function verifyWorkspace() {
  await waitForApi("/api/v1/audit-events", async () => {
    await page.getByRole("tab", { name: "审计与事件", exact: true }).click();
  });
  await page.getByRole("heading", { name: "审计记录", exact: true }).waitFor();
  await page.getByRole("combobox", { name: "每页条数", exact: true }).waitFor();
  await page.getByText("第 1 页", { exact: false }).waitFor();
  await page.getByRole("button", { name: "近 24 小时", exact: true }).click();
  await waitForApi("/api/v1/audit-events", async () => {
    await page.getByRole("button", { name: "查询", exact: true }).click();
  });
  const auditQuery = await page.evaluate(() => performance.getEntriesByType("resource").map(entry => entry.name).filter(name => name.includes("/api/v1/audit-events")).at(-1));
  if (!auditQuery || !new URL(auditQuery).searchParams.has("cursor")) throw new Error("审计首屏未使用 cursor 分页请求");
  await verifyCursorPaging();
  await selectFirstRecord("审计记录详情");
  await page.keyboard.press("Escape");
  await page.getByRole("dialog", { name: "审计记录详情", exact: true }).waitFor({ state: "hidden" });
  await page.getByLabel("按对象筛选", { exact: true }).fill("审计对象验收");
  const auditObject = await waitForApi("/api/v1/audit-events", () => page.getByRole("button", { name: "查询", exact: true }).click());
  if (new URL(auditObject.url()).searchParams.get("object") !== "审计对象验收")
    throw new Error("审计记录未提交对象筛选");
  await page.getByLabel("按对象筛选", { exact: true }).fill("");
  await page.getByLabel("按事件摘要筛选", { exact: true }).fill("用户登录");
  const auditSummary = await waitForApi("/api/v1/audit-events", () => page.getByRole("button", { name: "查询", exact: true }).click());
  if (new URL(auditSummary.url()).searchParams.get("summary") !== "用户登录")
    throw new Error("审计记录未提交中文事件摘要");
  await page.locator(".audit-table").getByText("用户登录", { exact: true }).first().waitFor();

  await waitForApi("/api/v1/runtime-events", async () => {
    await page.getByRole("tab", { name: "运行事件", exact: true }).click();
  });
  await page.getByRole("heading", { name: "运行事件", exact: true }).waitFor();
  await page.getByText("采集连接中断", { exact: true }).waitFor();
  await page.getByText("隔离连接演示任务", { exact: true }).waitFor();
  await page.getByText("采集节点：isolated-browser", { exact: true }).first().waitFor();
  await page.getByLabel("按事件摘要筛选", { exact: true }).fill("采集连接中断");
  await page.getByLabel("按对象筛选", { exact: true }).fill("隔离连接演示");
  const filtered = await waitForApi("/api/v1/runtime-events", () => page.getByRole("button", { name: "查询", exact: true }).click());
  const parameters = new URL(filtered.url()).searchParams;
  if (parameters.get("summary") !== "采集连接中断" || parameters.get("object") !== "隔离连接演示")
    throw new Error("运行事件未提交中文摘要和对象筛选");
  await page.getByText("隔离连接演示任务", { exact: true }).waitFor();
  await selectFirstRecord("运行事件详情");
  await page.locator(".audit-event-drawer").getByText("节点 ID：isolated-browser", { exact: true }).waitFor();
  await prepareScreenshot();
  await page.screenshot({ path: `${screenshots}/audit-workspace-runtime-detail.png`, fullPage: true });
  await page.keyboard.press("Escape");
  await page.getByRole("dialog", { name: "运行事件详情", exact: true }).waitFor({ state: "hidden" });
  await prepareScreenshot();
  await page.screenshot({ path: `${screenshots}/audit-workspace-runtime-table.png`, fullPage: true });

  await page.getByLabel("按事件摘要筛选", { exact: true }).fill("Coredump");
  await page.getByLabel("按对象筛选", { exact: true }).fill("192.0.2.35");
  await waitForApi("/api/v1/runtime-events", () => page.getByRole("button", { name: "查询", exact: true }).click());
  await page.locator(".audit-workspace .el-table__row").first().waitFor();
  if (await page.locator(".audit-workspace .el-table__row").count() !== 1)
    throw new Error("Coredump发现记录重复或对象筛选未生效");
  await selectFirstRecord("运行事件详情");
  await page.locator(".audit-event-drawer dd").getByText("browser-core.gz", { exact: true }).first().waitFor();
  await page.screenshot({ path: `${screenshots}/audit-workspace-coredump-detail.png`, fullPage: true });
  await page.keyboard.press("Escape");
  await page.getByRole("dialog", { name: "运行事件详情", exact: true }).waitFor({ state: "hidden" });
  await page.setViewportSize({ width: 390, height: 844 });
  await assertNoHorizontalOverflow("运行事件移动端");
  await page.screenshot({ path: `${screenshots}/audit-workspace-runtime-mobile.png`, fullPage: true });
  await page.setViewportSize({ width: 1440, height: 1000 });

  await createConflictRequest();
  await waitForApi("/api/v1/request-events", async () => {
    await page.getByRole("tab", { name: "请求记录", exact: true }).click();
  });
  await page.getByRole("heading", { name: "请求记录", exact: true }).waitFor();
  await page.evaluate(() => fetch("/api/v1/nodes", { credentials: "same-origin" }));
  // 本轮请求晚于页面初始时间范围，显式刷新查询截止时间。
  await page.getByRole("button", { name: "近 24 小时", exact: true }).click();
  await page.getByLabel("按请求方法筛选", { exact: true }).fill("GET");
  await page.getByLabel("按路由筛选", { exact: true }).fill("/api/v1/nodes");
  await waitForApi("/api/v1/request-events", async () => {
    await page.getByRole("button", { name: "查询", exact: true }).click();
  });
  await page.locator(".object-cell").getByText("服务节点", { exact: true }).first().waitFor();
  await page.getByText("集合查询（无单个对象）", { exact: true }).first().waitFor();
  await selectFirstRecord("请求记录详情");
  await page.keyboard.press("Escape");
  await page.getByRole("dialog", { name: "请求记录详情", exact: true }).waitFor({ state: "hidden" });
}

async function verifyCursorPaging() {
  const records = page.locator(".audit-workspace .el-table__row");
  await page.waitForFunction(() => document.querySelectorAll(".audit-workspace .el-table__row").length === 50);
  const firstPage = await records.allTextContents();
  if (firstPage.length !== 50) throw new Error("隔离分页夹具不足一页");
  await page.getByLabel("按事件摘要筛选", { exact: true }).fill("未提交的筛选");
  const pattern = "**/api/v1/audit-events?**";
  await page.route(pattern, async route => {
    await route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ error: { message: "模拟翻页暂时失败" } }) });
  }, { times: 1 });
  await page.getByRole("button", { name: "下一页", exact: true }).click();
  await page.getByText("模拟翻页暂时失败", { exact: false }).waitFor();
  if (JSON.stringify(await records.allTextContents()) !== JSON.stringify(firstPage)) throw new Error("翻页失败清除了当前成功页");
  const response = await waitForApi("/api/v1/audit-events", () => page.getByRole("button", { name: "下一页", exact: true }).click());
  if (new URL(response.url()).searchParams.has("summary")) throw new Error("续页错误使用未提交的筛选");
  await page.getByText("第 2 页", { exact: false }).waitFor();
  const secondPage = await records.allTextContents();
  if (!secondPage.length || secondPage.some(row => firstPage.includes(row))) throw new Error("续页出现重复行或丢失尾页");
  await waitForApi("/api/v1/audit-events", () => page.getByRole("button", { name: "上一页", exact: true }).click());
  await page.getByText("第 1 页", { exact: false }).waitFor();
  if (JSON.stringify(await records.allTextContents()) !== JSON.stringify(firstPage)) throw new Error("上一页未恢复原始首屏");
  const counted = await waitForApi("/api/v1/audit-events", () => page.getByRole("button", { name: "统计总数", exact: true }).click());
  if (new URL(counted.url()).searchParams.get("includeTotal") !== "true" || (await counted.json()).total < 55)
    throw new Error("按需总数未请求完整匹配数量");
  await page.getByLabel("按事件摘要筛选", { exact: true }).fill("");
  let releaseCount;
  let markStarted;
  const heldCount = new Promise(resolve => { releaseCount = resolve; });
  const countStarted = new Promise(resolve => { markStarted = resolve; });
  await page.route(pattern, async route => {
    markStarted();
    await heldCount;
    await route.fulfill({ contentType: "application/json", body: JSON.stringify({ items: [], total: 99999, hasMore: false, nextCursor: null, pageSize: 50 }) });
  }, { times: 1 });
  const lateResponse = page.waitForResponse(response => isApiResponse(response, "/api/v1/audit-events") && new URL(response.url()).searchParams.get("includeTotal") === "true");
  await page.getByRole("button", { name: "统计总数", exact: true }).click();
  await countStarted;
  try {
    await waitForApi("/api/v1/audit-events", () => page.getByRole("button", { name: "查询", exact: true }).click());
    await page.waitForFunction(() => [...document.querySelectorAll(".audit-pagination button")].some(button => button.textContent.includes("统计总数") && !button.classList.contains("is-loading")), null, { timeout: 3000 });
  } finally {
    releaseCount();
    await (await lateResponse).finished();
  }
  await page.waitForTimeout(100);
  if ((await page.locator(".audit-pagination").innerText()).includes("99999")) throw new Error("迟到统计覆盖新筛选");
}

try {
  await mkdir(screenshots, { recursive: true });
  await login();
  await verifyWorkspace();

  await page.setViewportSize({ width: 1440, height: 1000 });
  await assertNoHorizontalOverflow("桌面");
  await page.mouse.move(700, 700);
  await prepareScreenshot();
  await page.screenshot({ path: `${screenshots}/audit-workspace-desktop.png`, fullPage: true });
  await page.getByRole("button", { name: "折叠导航栏", exact: true }).click();
  await assertNoHorizontalOverflow("折叠导航栏");
  await page.mouse.move(700, 700);
  await prepareScreenshot();
  await page.screenshot({ path: `${screenshots}/audit-workspace-sidebar-collapsed.png`, fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await assertNoHorizontalOverflow("移动端");
  await page.mouse.move(300, 700);
  await prepareScreenshot();
  await page.screenshot({ path: `${screenshots}/audit-workspace-mobile.png`, fullPage: true });
  if (errors.length) throw new Error(errors.join("\n"));
} finally {
  await browser.close();
}
