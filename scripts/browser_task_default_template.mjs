// 平台默认模板浏览器验收：管理员切换、任务快照、异常隔离均使用本地 API 夹具。
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";

const imported = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = imported.default || imported;
const baseUrl =
  process.env.BROWSER_BASE_URL ||
  process.env.BASE_URL ||
  "http://127.0.0.1:5173";
const shots = process.env.BROWSER_SCREENSHOTS || "output/playwright";
const command = (value) => ({
  command: value,
  newline: "\n",
  delaySeconds: 0,
  prompt: null,
  timeoutSeconds: 30,
});
const templateA = {
  id: "template-a",
  name: "默认模板 A",
  version: 3,
  createdBy: "admin",
  description: "",
  initialCommands: [command("a-initial")],
  scheduledCommands: [
    { command: "a-scheduled", totalExecutions: 2, intervalSeconds: 30 },
  ],
  sharedWith: [],
  sharedWithAll: false,
};
const templateB = {
  id: "template-b",
  name: "默认模板 B",
  version: 5,
  createdBy: "admin",
  description: "",
  initialCommands: [command("b-initial-1"), command("b-initial-2")],
  scheduledCommands: [
    { command: "b-scheduled", totalExecutions: 4, intervalSeconds: 45 },
  ],
  sharedWith: [],
  sharedWithAll: false,
};
const replacement = {
  id: "replacement",
  name: "手工替换模板",
  version: 2,
  createdBy: "admin",
  description: "",
  initialCommands: [command("replacement-initial")],
  scheduledCommands: [
    {
      command: "replacement-scheduled",
      totalExecutions: 8,
      intervalSeconds: 15,
    },
  ],
  sharedWith: [],
  sharedWithAll: false,
};
const resource = {
  id: "resource",
  name: "默认模板设备",
  kind: "HIKVISION_NETWORK",
  ip: "192.0.2.91",
  healthStatus: "ONLINE",
  version: 1,
};
const legacy = {
  id: "legacy",
  name: "历史任务",
  protocol: "SSH",
  sshTarget: "HOST",
  ip: resource.ip,
  port: 22,
  username: "legacy",
  resourceId: resource.id,
  resourceSharedUserIds: [],
  serialServerResourceId: null,
  initialCommands: [command("legacy-initial")],
  scheduledCommands: [
    { command: "legacy-scheduled", totalExecutions: 3, intervalSeconds: 20 },
  ],
  version: 7,
  status: "STOPPED",
  desiredState: "STOPPED",
};
const pageOf = (items) => ({
  items,
  total: items.length,
  page: 1,
  pageSize: 20,
});
const deferred = () => {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
};
const browser = await chromium.launch({ headless: true, channel: "chrome" });

try {
  await mkdir(shots, { recursive: true });
  const state = {
    template: null,
    version: 0,
    defaults: [],
    updates: [],
    creates: [],
    failNext: false,
    putFailures: [],
  };
  const context = await browser.newContext({
    viewport: { width: 1440, height: 1000 },
  });
  await context.route("**/api/v1/**", async (route) => {
    if (new URL(route.request().url()).pathname === "/api/v1/admission/availability")
      return route.fulfill({ json: { available: true, reason: "" } });
    const request = route.request(),
      url = new URL(request.url()),
      path = url.pathname;
    const json = (body, status = 200) =>
      route.fulfill({
        status,
        contentType: "application/json",
        body: JSON.stringify(body),
      });
    if (path === "/api/v1/announcements/latest") return json({ item: null });
    if (path === "/api/v1/auth/me")
      return json({
        user: {
          id: "admin",
          username: "admin",
          displayName: "管理员",
          isAdmin: true,
          enabled: true,
          mustChangePassword: false,
          scopes: ["*"],
          version: 1,
        },
      });
    if (
      path === "/api/v1/command-templates/default" &&
      request.method() === "GET"
    ) {
      if (state.failNext) {
        state.failNext = false;
        return json({ detail: "默认模板读取失败" }, 503);
      }
      const item = deferred();
      state.defaults.push(item);
      return item.promise.then(json);
    }
    if (
      path === "/api/v1/command-templates/default" &&
      request.method() === "PUT"
    ) {
      const body = request.postDataJSON();
      state.updates.push(body);
      assert.equal(body.version, state.version, "PUT 必须提交当前默认指针版本");
      const failure = state.putFailures.shift();
      if (failure) return json({ detail: `模拟 ${failure}` }, failure);
      const selected =
        [templateA, templateB].find((item) => item.id === body.templateId) ??
        null;
      if (selected) {
        assert.equal(body.templateVersion, selected.version, "必须提交当前模板版本");
        selected.sharedWithAll = true;
        selected.version += 1;
      }
      state.template = selected && structuredClone(selected);
      state.version += 1;
      return json({ template: state.template, version: state.version });
    }
    if (path === "/api/v1/command-templates" && request.method() === "GET")
      return json(pageOf([templateA, templateB, replacement]));
    if (path === "/api/v1/resources" && request.method() === "GET")
      return json(pageOf([resource]));
    if (
      path === "/api/v1/resources/resource/credential" &&
      request.method() === "POST"
    )
      return json({ username: "fixture", password: "fixture" });
    if (path === "/api/v1/tasks" && request.method() === "GET")
      return json(pageOf([legacy]));
    if (path === "/api/v1/tasks" && request.method() === "POST") {
      const body = request.postDataJSON();
      state.creates.push(body);
      return json({
        ...legacy,
        ...body,
        id: `new-${state.creates.length}`,
        version: 1,
      });
    }
    if (path === "/api/v1/tasks/legacy" && request.method() === "GET")
      return json(legacy);
    if (
      path === "/api/v1/common-commands" ||
      path === "/api/v1/nodes" ||
      path === "/api/v1/admin/nodes"
    )
      return json(pageOf([]));
    if (path === "/api/v1/platform-settings")
      return json({ retentionDays: 7, version: 1 });
    if (path === "/api/v1/api-reference")
      return json({
        version: "fixture",
        guides: [],
        schemas: {},
        errorExample: {},
        operations: [],
      });
    if (path === "/api/v1/users/registration-requests") return json(pageOf([]));
    throw new Error(`未模拟的请求：${request.method()} ${path}`);
  });
  const page = await context.newPage();
  page.setDefaultTimeout(10_000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (item) => {
    if (item.type() === "error") errors.push(item.text());
  });
  const current = () => ({ template: state.template, version: state.version });
  const resolveDefault = async () => {
    for (
      let attempts = 0;
      attempts < 20 && !state.defaults.length;
      attempts += 1
    )
      await page.waitForTimeout(25);
    const pending = state.defaults.shift();
    assert.ok(pending, "默认模板读取请求必须已发出");
    pending.resolve(current());
  };
  const confirm = async () =>
    page
      .locator(".el-message-box")
      .getByRole("button", { name: "确认", exact: true })
      .click();
  const drawer = page.getByRole("dialog", { name: "新建采集任务" });
  const chooseResource = async () => {
    await drawer
      .locator(".el-form-item")
      .filter({ hasText: "设备资源" })
      .locator(".el-select")
      .first()
      .click();
    await page.getByRole("option", { name: new RegExp(resource.name) }).click();
  };
  const assertCommands = async (expected, label) => {
    if (expected.initialCommands.length)
      await drawer
        .getByRole("textbox", { name: "初始化命令 1", exact: true })
        .waitFor();
    assert.equal(
      await drawer.locator(".initial-row").count(),
      expected.initialCommands.length,
      `${label}初始命令数量`,
    );
    for (const [index, item] of expected.initialCommands.entries())
      assert.equal(
        await drawer
          .getByRole("textbox", {
            name: `初始化命令 ${index + 1}`,
            exact: true,
          })
          .inputValue(),
        item.command,
        `${label}初始命令顺序`,
      );
    assert.equal(
      await drawer.locator(".schedule-edit-row").count(),
      expected.scheduledCommands.length,
      `${label}定时命令数量`,
    );
  };
  const openTask = async () => {
    await page.getByRole("button", { name: "新建任务", exact: true }).click();
    await drawer.getByText("正在加载平台默认模板…", { exact: true }).waitFor();
    await resolveDefault();
    await chooseResource();
  };

  await page.goto(`${baseUrl.replace(/\/$/, "")}/#templates`, {
    waitUntil: "domcontentloaded",
  });
  await page.getByRole("heading", { name: "命令模板", exact: true }).waitFor();
  await resolveDefault();
  await page.getByText("当前未设置平台默认模板", { exact: true }).waitFor();
  await page
    .getByRole("button", { name: "设为平台默认模板", exact: true })
    .first()
    .click();
  if (await page.locator(".el-message-box:visible").count()) await confirm();
  assert.deepEqual(
    state.updates[0],
    {
      templateId: templateA.id,
      version: 0,
      templateVersion: 3,
    },
    "管理员首次设置 A 的 PUT 合同",
  );
  await page
    .getByRole("button", { name: "设为平台默认模板", exact: true })
    .first()
    .click();
  await confirm();
  assert.deepEqual(
    state.updates[1],
    {
      templateId: templateB.id,
      version: 1,
      templateVersion: 5,
    },
    "A 到 B 必须原子替换",
  );
  assert.equal(
    state.template.sharedWithAll,
    true,
    "默认模板必须公开给所有用户",
  );
  await page.getByRole("button", { name: "取消默认", exact: true }).click();
  await confirm();
  assert.deepEqual(
    state.updates[2],
    { templateId: null, version: 2, templateVersion: null },
    "取消默认的 PUT 合同",
  );
  for (const status of [409, 500]) {
    state.putFailures.push(status);
    await page
      .getByRole("row", { name: new RegExp(templateB.name) })
      .getByRole("button", { name: "设为平台默认模板", exact: true })
      .click();
    await confirm();
    await resolveDefault();
    await page
      .getByRole("row", { name: new RegExp(templateB.name) })
      .getByRole("button", { name: "设为平台默认模板", exact: true })
      .waitFor();
  }
  await page
    .getByRole("row", { name: new RegExp(templateB.name) })
    .getByRole("button", { name: "设为平台默认模板", exact: true })
    .click();
  await confirm();
  await page.waitForFunction(() => [...document.querySelectorAll(".el-message")].every(message =>
    getComputedStyle(message).display === "none" || getComputedStyle(message).visibility === "hidden"));
  await page.screenshot({ path: `${shots}/platform-default-template-1440.png`, fullPage: true, animations: "disabled" });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: `${shots}/platform-default-template-390.png`, fullPage: true, animations: "disabled" });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.getByRole("tab", { name: "采集任务", exact: true }).click();
  await openTask();
  await assertCommands(state.template, "任务入口默认模板：");
  await drawer
    .getByRole("textbox", { name: "初始化命令 2", exact: true })
    .scrollIntoViewIfNeeded();
  await drawer.screenshot({
    path: `${shots}/task-default-template-1440.png`,
    animations: "disabled",
  });
  await drawer.getByRole("button", { name: "关闭", exact: true }).click();
  await page.getByRole("tab", { name: "设备资源", exact: true }).click();
  await page
    .getByRole("button", { name: "新建采集任务", exact: true })
    .first()
    .click();
  await drawer.getByText("正在加载平台默认模板…", { exact: true }).waitFor();
  await resolveDefault();
  await assertCommands(state.template, "资源入口默认模板：");
  await page.setViewportSize({ width: 390, height: 844 });
  await drawer
    .getByRole("textbox", { name: "初始化命令 2", exact: true })
    .scrollIntoViewIfNeeded();
  await drawer.screenshot({
    path: `${shots}/task-default-template-390.png`,
    animations: "disabled",
  });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await drawer.getByRole("button", { name: "关闭", exact: true }).click();
  await page.getByRole("tab", { name: "采集任务", exact: true }).click();
  await openTask();
  await drawer.getByRole("textbox", { name: "初始化命令 1", exact: true }).fill("b-user-edited");
  await drawer.getByLabel("任务名称", { exact: true }).fill("B 手工修改任务");
  await drawer.getByRole("button", { name: "保存任务", exact: true }).click();
  await drawer.waitFor({ state: "hidden" });
  assert.equal(state.creates.at(-1).initialCommands[0].command, "b-user-edited", "手工修改默认 B 后 POST 必须提交修改值");
  await openTask();
  for (let count = 0; count < 2; count += 1) { await drawer.getByLabel("删除初始化命令", { exact: true }).first().click(); await confirm(); }
  await drawer.getByLabel("删除定时命令", { exact: true }).click(); await confirm();
  await drawer.getByLabel("任务名称", { exact: true }).fill("B 清空任务"); await drawer.getByRole("button", { name: "保存任务", exact: true }).click(); await drawer.waitFor({ state: "hidden" });
  assert.deepEqual(state.creates.at(-1).initialCommands, [], "清空默认 B 初始化命令后 POST 必须为空"); assert.deepEqual(state.creates.at(-1).scheduledCommands, [], "清空默认 B 定时命令后 POST 必须为空");
  await openTask();
  await drawer.locator(".section-heading .el-select").click();
  await page
    .getByRole("option", { name: replacement.name, exact: true })
    .click();
  await page.getByText("将使用模板替换当前命令配置。", { exact: true }).waitFor();
  await page.locator(".el-message-box:visible").getByRole("button", { name: "确定", exact: true }).click();
  await assertCommands(replacement, "手工模板覆盖：");
  await drawer.getByLabel("任务名称", { exact: true }).fill("覆盖任务");
  await drawer.getByRole("button", { name: "保存任务", exact: true }).click();
  await drawer.waitFor({ state: "hidden" });
  assert.deepEqual(
    state.creates.at(-1).initialCommands,
    replacement.initialCommands,
    "模板替换必须覆盖默认 B 快照并精确写入 POST",
  );
  await page.getByRole("button", { name: "编辑任务", exact: true }).click();
  const legacyDrawer = page.getByRole("dialog", { name: /任务 · 历史任务/ });
  await legacyDrawer.waitFor();
  assert.equal(
    await legacyDrawer
      .getByRole("textbox", { name: "初始化命令 1", exact: true })
      .inputValue(),
    "legacy-initial",
    "旧任务不得加载新默认模板",
  );
  await legacyDrawer.getByRole("button", { name: "关闭", exact: true }).click();
  // 关闭后旧 GET 才返回时，不能污染重开抽屉中的手工草稿。
  await page.getByRole("button", { name: "新建任务", exact: true }).click();
  await drawer.getByText("正在加载平台默认模板…", { exact: true }).waitFor();
  await drawer.getByRole("button", { name: "关闭", exact: true }).click();
  await drawer.waitFor({ state: "hidden" });
  await page.getByRole("button", { name: "新建任务", exact: true }).click();
  await drawer.getByText("正在加载平台默认模板…", { exact: true }).waitFor();
  const stale = state.defaults.shift();
  const currentDraft = state.defaults.shift();
  currentDraft.resolve({ template: null, version: state.version });
  const userDraft = drawer.getByRole("textbox", {
    name: "新增初始化命令",
    exact: true,
  });
  await userDraft.fill("reopened-user-draft");
  await userDraft.press("Enter");
  stale.resolve({ template: templateB, version: state.version });
  await drawer
    .getByRole("textbox", { name: "初始化命令 1", exact: true })
    .waitFor();
  assert.equal(
    await drawer
      .getByRole("textbox", { name: "初始化命令 1", exact: true })
      .inputValue(),
    "reopened-user-draft",
    "迟到默认模板不得覆盖重开后的用户草稿",
  );
  await drawer.getByRole("button", { name: "关闭", exact: true }).click();
  state.failNext = true;
  await page.getByRole("button", { name: "新建任务", exact: true }).click();
  await drawer
    .getByText("读取平台默认模板失败，请重试。", { exact: true })
    .waitFor();
  await drawer
    .getByRole("button", { name: "重试加载默认模板", exact: true })
    .click();
  await resolveDefault();
  await assertCommands(
    { initialCommands: [], scheduledCommands: [] },
    "失败重试：",
  );
  assert.deepEqual(
    errors.filter(
      (error) =>
        !error.includes("status of 503") &&
        !error.includes("status of 409") &&
        !error.includes("status of 500"),
    ),
    [],
    `页面不应产生异常：${JSON.stringify(errors)}`,
  );
  await context.close();
  console.log("平台默认模板切换、新建快照、覆盖、旧任务与失败重试：通过");
} finally {
  await browser.close();
}
