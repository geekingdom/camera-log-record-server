// 浏览器验收脚本：只验证显式指定的合成任务，不接触真实设备采集任务。
// Bootstrap 令牌仅用于创建和回收临时账号；页面及业务 API 全程使用 HttpOnly cookie 会话。
import { mkdir } from "node:fs/promises";
import { randomBytes } from "node:crypto";

process.loadEnvFile(".env");
const baseUrl = process.env.BROWSER_BASE_URL || "http://127.0.0.1:5173";
const bootstrapToken = process.env.BOOTSTRAP_TOKEN;
let smokeTaskId = process.env.BROWSER_SMOKE_TASK_ID;
const createSyntheticTask = process.env.BROWSER_SMOKE_CREATE_SYNTHETIC_TASK === "true";
const syntheticHost = process.env.BROWSER_SMOKE_SYNTHETIC_HOST;
const syntheticPort = Number(process.env.BROWSER_SMOKE_SYNTHETIC_PORT);
const smokeMarker = /(?:协议压测|容器验收|浏览器验收|browser[-_ ]?smoke|synthetic|合成)/i;
const operatorScopes = [
  "tasks:read", "tasks:write", "resources:create", "resources:write",
  "tasks:create", "tasks:control", "logs:read", "logs:download",
  "commands:send", "templates:read", "templates:write",
];
if (!bootstrapToken)
  throw new Error("浏览器验收需要 BOOTSTRAP_TOKEN 来创建临时账号");
if (!smokeTaskId && !createSyntheticTask)
  throw new Error("浏览器验收需要显式设置 BROWSER_SMOKE_TASK_ID 为合成任务 ID");
if (createSyntheticTask && (!syntheticHost || !Number.isInteger(syntheticPort) || syntheticPort < 1 || syntheticPort > 65535))
  throw new Error("隔离浏览器验收必须设置有效的 BROWSER_SMOKE_SYNTHETIC_HOST 和 BROWSER_SMOKE_SYNTHETIC_PORT");
const playwrightModule = await import(
  process.env.PLAYWRIGHT_MODULE || "playwright"
);
// 兼容 ESM 包名导入与通过 PLAYWRIGHT_MODULE 指向 CommonJS entry 的本地运行方式。
const { chromium } = playwrightModule.default || playwrightModule;
const browser = await chromium.launch({ headless: true, channel: "chrome" });
const context = await browser.newContext({
  viewport: { width: 1440, height: 1000 },
  acceptDownloads: true,
});

const page = await context.newPage();
// 让验收脚本在某个 UI 契约失配时快速失败，而不是用 Playwright 默认值长时间挂起。
page.setDefaultTimeout(8000);
const errors = [];
const screenshots = process.env.BROWSER_SCREENSHOTS || "output/playwright";
const name = `浏览器验收-${Date.now()}`;
let createdTemplateId;
let createdResource;
let createdTask;
let temporaryUser;
let loginComplete = false;
let initialSessionChecks = 0;
page.on("pageerror", (error) => errors.push(error.message));
page.on("console", (message) => {
  if (message.type() !== "error") return;
  // 全新浏览器首次探测会话返回一次 401 是登录入口的正常契约；登录后或其它接口仍严格报错。
  if (!loginComplete && initialSessionChecks === 0 &&
      message.location().url === `${baseUrl}/api/v1/auth/me` &&
      message.text().includes("status of 401")) {
    initialSessionChecks++;
    return;
  }
  errors.push(`${message.text()} [${message.location().url}]`);
});

function password() {
  return randomBytes(24).toString("base64url");
}

function assertResponse(response, action) {
  if (!response.ok()) throw new Error(`${action} 失败：HTTP ${response.status()}`);
}

async function createTemporaryUser() {
  const suffix = randomBytes(8).toString("hex");
  const initialPassword = password();
  const response = await context.request.post(`${baseUrl}/api/v1/users`, {
    headers: {
      Authorization: `Bearer ${bootstrapToken}`,
      "X-Requested-With": "XMLHttpRequest",
    },
    data: {
      username: `browser-smoke-${suffix}`,
      displayName: "浏览器验收临时账号",
      password: initialPassword,
      scopes: operatorScopes,
    },
  });
  assertResponse(response, "创建浏览器验收临时账号");
  const user = await response.json();
  return { id: user.id, version: user.version, username: user.username, initialPassword };
}

async function loginTemporaryUser(user) {
  await page.goto(`${baseUrl.replace(/\/$/, "")}/#resources`, { waitUntil: "networkidle" });
  await page.getByLabel("用户名", { exact: true }).fill(user.username);
  await page.getByLabel("密码", { exact: true }).fill(user.initialPassword);
  await page.getByRole("button", { name: "登录", exact: true }).click();
  const passwordDialog = page.getByRole("dialog", { name: "修改密码", exact: true });
  await passwordDialog.waitFor();
  await passwordDialog.getByLabel("当前密码", { exact: true }).fill(user.initialPassword);
  const nextPassword = password();
  await passwordDialog.getByLabel("新密码", { exact: true }).fill(nextPassword);
  await passwordDialog.getByLabel("确认新密码", { exact: true }).fill(nextPassword);
  await passwordDialog.getByRole("button", { name: "保存新密码", exact: true }).click();
  await page.getByRole("dialog", { name: "确认修改密码", exact: true })
    .getByRole("button", { name: "确认", exact: true }).click();
  await page.getByRole("tab", { name: "设备资源", exact: true }).click();
  await page.getByRole("heading", { name: "设备资源", exact: true }).waitFor();
  // 密码轮换会递增账号版本；finally 必须使用新版本才能软删除临时账号。
  user.version += 1;
}

/** 只替换页面的准入预检响应，不停用真实节点，也不向设备提交配置。 */
async function verifyUnavailableEntry(button, dialog) {
  const pattern = "**/api/v1/admission/availability";
  const reason = button + "验收：当前没有可接入的采集节点";
  const block = route => route.fulfill({ json: { available: false, reason } });
  await page.route(pattern, block);
  try {
    await page.getByRole("button", { name: button, exact: true }).click();
    await page.getByText(reason, { exact: true }).first().waitFor();
    if (await page.getByRole("dialog", { name: dialog }).isVisible())
      throw new Error("无准入节点仍打开了" + dialog);
  } finally {
    await page.unroute(pattern, block);
  }
}

async function explicitSyntheticTask() {
  const taskResponse = await context.request.get(
    `${baseUrl}/api/v1/tasks/${encodeURIComponent(smokeTaskId)}`,
  );
  assertResponse(taskResponse, "读取显式合成任务");
  const task = await taskResponse.json();
  const resourceResponse = await context.request.get(
    `${baseUrl}/api/v1/resources/${encodeURIComponent(task.resourceId)}`,
  );
  assertResponse(resourceResponse, "读取显式合成任务资源");
  const resource = await resourceResponse.json();
  if (task.status !== "COLLECTING" || !smokeMarker.test(`${task.name} ${resource.name}`))
    throw new Error("BROWSER_SMOKE_TASK_ID 必须指向名称含合成验收标识的采集中任务");
  const hoursResponse = await context.request.get(
    `${baseUrl}/api/v1/tasks/${encodeURIComponent(task.id)}/log-hours?page=1&pageSize=1`,
  );
  assertResponse(hoursResponse, "读取显式合成任务归档");
  if (!(await hoursResponse.json()).items?.length)
    throw new Error("显式合成任务没有可用于下载验收的小时归档");
  return task.id;
}

async function createOwnedSyntheticTask() {
  // 使用当前 Cookie 会话创建资源和任务，确保新所有者规则下页面可以编辑。
  const suffix = randomBytes(8).toString("hex");
  const resourceResponse = await context.request.post(`${baseUrl}/api/v1/resources`, {
    headers: { "X-Requested-With": "XMLHttpRequest", "Idempotency-Key": `browser-smoke-resource-${suffix}` },
    data: { name: `浏览器验收合成资源-${suffix}`, kind: "SERIAL_SERVER", ip: syntheticHost },
  });
  assertResponse(resourceResponse, "创建浏览器验收合成资源");
  createdResource = await resourceResponse.json();
  const taskResponse = await context.request.post(`${baseUrl}/api/v1/tasks`, {
    headers: { "X-Requested-With": "XMLHttpRequest", "Idempotency-Key": `browser-smoke-task-${suffix}` },
    data: {
      name: `浏览器验收合成任务-${suffix}`, description: "仅隔离浏览器验收使用",
      resourceId: createdResource.id, protocol: "TELNET_SERIAL", ip: syntheticHost, port: syntheticPort,
      initialCommands: [], scheduledCommands: [], autoStart: true,
    },
  });
  assertResponse(taskResponse, "创建浏览器验收合成任务");
  createdTask = await taskResponse.json();
  smokeTaskId = createdTask.id;
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    const response = await context.request.get(`${baseUrl}/api/v1/tasks/${encodeURIComponent(smokeTaskId)}`);
    assertResponse(response, "等待浏览器验收任务采集");
    if ((await response.json()).status === "COLLECTING") return;
    await page.waitForTimeout(250);
  }
  throw new Error("浏览器验收合成任务未进入采集状态");
}

// 截图前直接检查抽屉和当前工作区标题的几何边界，防止 overflow:hidden 掩盖内容被推到屏外。
async function assertMobileDrawer(heading) {
  await page.waitForTimeout(250);
  const drawer = await page.locator(".el-drawer.open").boundingBox();
  const title = await page
    .getByRole("heading", { name: heading, exact: true })
    .boundingBox();
  const viewport = page.viewportSize();
  if (
    !drawer ||
    !title ||
    !viewport ||
    drawer.x < 0 ||
    drawer.width > viewport.width ||
    title.x < 0 ||
    title.x + title.width > viewport.width
  ) {
    throw new Error(
      `mobile drawer clipped: drawer=${JSON.stringify(drawer)}, heading=${JSON.stringify(title)}, viewport=${JSON.stringify(viewport)}`,
    );
  }
}

try {
  await mkdir(screenshots, { recursive: true });
  temporaryUser = await createTemporaryUser();
  await loginTemporaryUser(temporaryUser);
  loginComplete = true;
  if (createSyntheticTask) await createOwnedSyntheticTask();
  await page.screenshot({ path: `${screenshots}/resources-desktop.png`, fullPage: true });
  await verifyUnavailableEntry("新建资源", "新建设备资源");
  // 临时操作员不具备管理员权限；管理员菜单由独立的 browser_user_auth.mjs 验收。
  for (const tab of ["服务节点", "服务账号", "审计与事件", "后台配置"])
    if (await page.getByRole("tab", { name: tab, exact: true }).count())
      throw new Error(`临时操作员不应看到管理员菜单：${tab}`);
  await page.getByRole("tab", { name: "采集任务", exact: true }).click();
  // 历史资源的任务仍可查询日志，但不允许编辑；第一页不保证存在可编辑任务。
  await page.locator(".task-filters").waitFor();
  await page.screenshot({
    path: `${screenshots}/tasks-desktop.png`,
    fullPage: true,
  });

  await verifyUnavailableEntry("新建任务", "新建采集任务");
  await page.getByRole("tab", { name: "命令模板", exact: true }).click();
  await page.getByRole("button", { name: "新建模板", exact: true }).click();
  await page.getByLabel("模板名称", { exact: true }).fill(name);
  await page.getByLabel("新增初始化命令", { exact: true }).fill("prtHardInfo");
  await page.getByLabel("新增初始化命令", { exact: true }).press("Enter");
  await page.getByLabel("初始化命令 1", { exact: true }).waitFor();
  const templateCreated = page.waitForResponse(response => new URL(response.url()).pathname === "/api/v1/command-templates" && response.request().method() === "POST");
  await page.getByRole("button", { name: "保存模板", exact: true }).click();
  await page.getByRole("dialog", { name: "确认保存模板", exact: true }).getByRole("button", { name: "确认", exact: true }).click();
  createdTemplateId = (await (await templateCreated).json()).id;
  await page
    .getByRole("row")
    .filter({ has: page.getByRole("cell", { name, exact: true }) })
    .waitFor();

  await page.getByRole("tab", { name: "采集任务", exact: true }).click();
  await page.getByRole("button", { name: "新建任务", exact: true }).click();
  await page.getByLabel("任务名称", { exact: true }).fill(name);
  await page
    .locator(".el-form-item")
    .filter({ hasText: "连接协议" })
    .locator(".el-select")
    .click();
  await page.getByRole("option", { name: "Telnet 串口", exact: true }).click();
  await page.getByLabel("串口服务器 IP", { exact: true }).fill("127.0.0.1");
  await page.getByLabel("端口", { exact: true }).fill("65530");
  await page.locator(".section-heading .el-select").click();
  await page.getByRole("option", { name, exact: true }).click();
  await page.getByLabel("初始化命令 1", { exact: true }).waitFor();
  await page.screenshot({
    path: `${screenshots}/task-form-desktop.png`,
    fullPage: true,
  });
  // 仅验证模板快照已进入任务草稿；关闭抽屉避免烟测长期留下无法删除的任务数据。
  await page.getByRole("button", { name: "关闭", exact: true }).click();
  await page.getByRole("button", { name: "刷新列表", exact: true }).click();

  // 仅使用调用者明确指定、名称带合成验收标识的任务，绝不扫描或误用真实采集任务。
  const taskId = await explicitSyntheticTask();
  const existing = page
    .locator(".el-table__body tbody tr")
    .filter({ hasText: taskId })
    .first();
  await existing.waitFor({ timeout: 20000 });
  await existing.getByRole("button", { name: "编辑任务" }).click();
  await page.getByRole("tab", { name: "实时打印", exact: true }).click();
  // 真实日志验收必须等到渲染行和时间前缀，不能只等待 WebSocket 连接或固定延时。
  await page
    .locator(".log-line")
    .filter({ hasText: /\d{4}[-/]\d{1,2}[-/]\d{1,2}/ })
    .first()
    .waitFor({ timeout: 15000 });
  // 以下按钮仅操作浏览器本地日志视图，不调用任务暂停/继续生命周期接口。
  await page.getByRole("button", { name: "暂停视图" }).click();
  await page.getByRole("button", { name: "继续视图" }).waitFor();
  await page.getByRole("button", { name: "清空本地视图" }).click();
  await page.locator(".log-line").waitFor({ state: "detached" });
  await page.getByRole("button", { name: "继续视图" }).click();
  await page
    .locator(".log-line")
    .filter({ hasText: /\d{4}[-/]\d{1,2}[-/]\d{1,2}/ })
    .first()
    .waitFor({ timeout: 15000 });
  await page.getByRole("button", { name: "跟随最新日志" }).click();
  await page.screenshot({
    path: `${screenshots}/live-desktop.png`,
    fullPage: true,
  });
  // 高频合成源可以要求真实 API 补读验收；普通低速任务不强制制造本地省略。
  if (process.env.BROWSER_EXPECT_LIVE_RANGES === "true") {
    await page.getByRole("button", { name: "查看省略范围", exact: true }).click();
    const ranges = page.getByRole("dialog", { name: "实时日志缺口", exact: true });
    await ranges.getByRole("button", { name: /^读取缺口范围 / }).first().click();
    await page.waitForFunction(() => /\[\d{4}-\d{2}-\d{2} /.test(
      document.querySelector(".range-reader-content")?.textContent ?? ""));
    if (await ranges.locator(".el-alert--error").count()) throw new Error("真实缺口范围补读失败");
    await ranges.screenshot({ path: `${screenshots}/live-range-real-api.png` });
    await ranges.getByRole("button", { name: "关闭", exact: true }).click();
  }
  await page.getByRole("tab", { name: "小时归档", exact: true }).click();
  const archive = page.locator(".el-drawer .el-table").first();
  await archive.locator(".el-table__row").first().waitFor();
  await archive
    .locator(".el-table__header-wrapper .el-checkbox")
    .first()
    .check();
  // 下载必须走浏览器事件确认，不以“点击成功”替代后端作业完成与文件响应校验。
  const downloadPromise = page.waitForEvent("download", { timeout: 70000 });
  await page.getByRole("button", { name: "下载选中小时", exact: true }).click();
  const download = await downloadPromise;
  await download.saveAs(`${screenshots}/${download.suggestedFilename()}`);
  // 缺陷附件在全新无Cookie上下文中仍应能下载，且Range不能被平台登录校验拦截。
  const anonymous = await browser.newContext();
  try {
    const response = await anonymous.request.get(download.url(), { headers: { Range: "bytes=0-15" } });
    if (response.status() !== 206 || (await response.body()).length !== 16)
      throw new Error(`匿名附件Range下载失败：HTTP ${response.status()}`);
    console.log(JSON.stringify({ publicAttachmentRange: true, bytes: 16 }));
  } finally { await anonymous.close(); }

  await page.setViewportSize({ width: 390, height: 844 });
  await assertMobileDrawer("小时归档");
  await page.screenshot({
    path: `${screenshots}/archives-mobile.png`,
    fullPage: true,
  });
  await page.getByRole("tab", { name: "任务配置", exact: true }).click();
  await assertMobileDrawer("基本连接");
  await page.screenshot({
    path: `${screenshots}/task-form-mobile.png`,
    fullPage: true,
  });

  // 独立工作台必须能从任务名称进入，不依赖编辑抽屉中的隐藏页签。
  await page.getByRole("button", { name: "关闭", exact: true }).click();
  await page.setViewportSize({ width: 1440, height: 1000 });
  await existing.locator(".task-name").click();
  await page.locator(".log-line").first().waitFor({ timeout: 15000 });
  await page.screenshot({ path: `${screenshots}/logs-workspace-desktop.png`, fullPage: true });
  await page.getByRole("tab", { name: "小时归档与检索", exact: true }).click();
  await page.locator(".archive-table .el-table__expand-icon").first().click();
  await page.getByRole("button", { name: "查看内容", exact: true }).first().click();
  const content = page.getByRole("dialog", { name: "日志片段内容" });
  await page.waitForFunction(() => {
    const text = document.querySelector(".file-viewer-content")?.textContent?.trim();
    return Boolean(text && text !== "此范围没有内容");
  });
  await content.getByRole("button", { name: "关闭", exact: true }).click();
  await page.getByPlaceholder("关键词", { exact: true }).fill(`acceptance-no-match-${Date.now()}`);
  const completedSearch = page.waitForResponse(async response => {
    if (!/\/log-searches\/[^/]+$/.test(new URL(response.url()).pathname) || response.request().method() !== "GET") return false;
    return (await response.json()).status === "SUCCEEDED";
  }, { timeout: 60000 });
  await page.getByRole("button", { name: "检索", exact: true }).click();
  await completedSearch;
  await page.screenshot({ path: `${screenshots}/archives-workspace-desktop.png`, fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: `${screenshots}/archives-workspace-mobile.png`, fullPage: true });

  // 仅删除本脚本创建的合成任务；验证真实Worker收连接且既有公开下载不受影响。
  if (createdTask) {
    const current = await (await context.request.get(`${baseUrl}/api/v1/tasks/${createdTask.id}`)).json();
    const removal = await context.request.delete(`${baseUrl}/api/v1/tasks/${createdTask.id}?version=${current.version}`, {
      headers: { "X-Requested-With": "XMLHttpRequest" },
    });
    assertResponse(removal, "软删除浏览器验收合成任务");
    const deadline = Date.now() + 20000;
    let settled = false;
    while (Date.now() < deadline) {
      const latest = await (await context.request.get(`${baseUrl}/api/v1/tasks/${createdTask.id}`)).json();
      if (latest.deletedAt && !latest.nodeId && latest.status === "STOPPED") { settled = true; break; }
      await new Promise(resolve => setTimeout(resolve, 200));
    }
    if (!settled) throw new Error("删除合成任务后Worker未完成连接收尾");
    const hidden = await (await context.request.get(`${baseUrl}/api/v1/tasks?resourceId=${createdResource.id}`)).json();
    if (hidden.items.some(item => item.id === createdTask.id)) throw new Error("软删任务仍出现在默认列表");
    const history = await (await context.request.get(`${baseUrl}/api/v1/tasks?resourceId=${createdResource.id}&includeDeleted=true`)).json();
    if (!history.items.some(item => item.id === createdTask.id)) throw new Error("软删任务无法通过历史筛选查看");
    const anonymousAfterDelete = await browser.newContext();
    try {
      const response = await anonymousAfterDelete.request.get(download.url(), { headers: { Range: "bytes=0-15" } });
      if (response.status() !== 206 || (await response.body()).length !== 16)
        throw new Error("删除任务后既有匿名下载链接不可用");
    } finally { await anonymousAfterDelete.close(); }
    console.log(JSON.stringify({ taskSoftDeleted: true, workerClosed: true, previousDownloadAvailable: true }));
  }

  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth > window.innerWidth,
  );
  if (overflow || errors.length)
    throw new Error(
      `browser acceptance failed: overflow=${overflow}, consoleErrors=${errors.length}, details=${JSON.stringify(errors)}`,
    );
  console.log(JSON.stringify({ passed: true, screenshots, unexpectedConsoleErrors: 0, initialSessionChecks }));
} finally {
  try {
    if (createdTask) {
      const response = await context.request.post(`${baseUrl}/api/v1/tasks/${createdTask.id}/stop`, {
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      if (!response.ok() && response.status() !== 409) assertResponse(response, "停止浏览器验收合成任务");
    }
    if (createdResource) {
      const response = await context.request.delete(
        `${baseUrl}/api/v1/resources/${createdResource.id}?version=${createdResource.version}`,
        { headers: { "X-Requested-With": "XMLHttpRequest" } },
      );
      if (!response.ok() && response.status() !== 409) assertResponse(response, "删除浏览器验收合成资源");
    }
    if (createdTemplateId) {
      const response = await context.request.delete(
        `${baseUrl}/api/v1/command-templates/${createdTemplateId}?version=1`,
        { headers: { "X-Requested-With": "XMLHttpRequest" } },
      );
      assertResponse(response, "删除浏览器验收模板");
    }
    if (temporaryUser) {
      const response = await context.request.delete(
        `${baseUrl}/api/v1/users/${encodeURIComponent(temporaryUser.id)}?version=${temporaryUser.version}`,
        {
          headers: {
            Authorization: `Bearer ${bootstrapToken}`,
            "X-Requested-With": "XMLHttpRequest",
          },
        },
      );
      assertResponse(response, "删除浏览器验收临时账号");
    }
  } finally { await browser.close(); }
}
