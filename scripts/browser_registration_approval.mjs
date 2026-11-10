// 注册与审批浏览器验收：全部 API 由路由替身处理，覆盖申请、审批权限和改密确认框。
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";

const baseUrl =
  process.env.BASE_URL ||
  process.env.BROWSER_BASE_URL ||
  "http://127.0.0.1:5173";
const output = process.env.BROWSER_SCREENSHOTS || "output/playwright";
const playwrightModule = await import(
  process.env.PLAYWRIGHT_MODULE || "playwright"
);
const { chromium } = playwrightModule.default || playwrightModule;
const browser = await chromium.launch({ headless: true, channel: "chrome" });
const context = await browser.newContext({
  viewport: { width: 1440, height: 1000 },
});
let current = null,
  applications = [],
  passwordCalls = 0;
const reviewCalls = [];
let releaseDelayedReview;
const admin = {
  id: "admin",
  username: "admin",
  displayName: "系统管理员",
  isAdmin: true,
  role: "SUPER_ADMIN",
  effectiveRole: "SUPER_ADMIN",
  scopes: ["*"],
  enabled: true,
  mustChangePassword: false,
  version: 1,
};
const force = {
  id: "force",
  username: "force",
  displayName: "强制改密",
  isAdmin: false,
  role: "USER",
  effectiveRole: "USER",
  scopes: ["tasks:read"],
  enabled: true,
  mustChangePassword: true,
};
const json = (route, body, status = 200, headers = {}) =>
  route.fulfill({
    status,
    contentType: "application/json",
    headers,
    body: JSON.stringify(body),
  });
await context.route("**/api/v1/**", async (route) => {
    if (new URL(route.request().url()).pathname === "/api/v1/announcements/latest") return route.fulfill({ contentType: "application/json", body: JSON.stringify({ item: null }) });
  const request = route.request(),
    url = new URL(request.url()),
    path = url.pathname,
    method = request.method(),
    body = request.postDataJSON?.() ?? {};
  if (method !== "GET")
    assert.equal(request.headers()["x-requested-with"], "XMLHttpRequest");
  if (path === "/api/v1/auth/login")
    return json(route, {
      user: (current = body.username === "force" ? force : admin),
    });
  if (path === "/api/v1/auth/me")
    return current
      ? json(route, { user: current })
      : json(route, { detail: "未登录" }, 401, { "X-Auth-Required": "true" });
  if (path === "/api/v1/auth/logout") {
    current = null;
    return route.fulfill({ status: 204 });
  }
  if (path === "/api/v1/auth/password") {
    passwordCalls++;
    current = { ...current, mustChangePassword: false };
    return json(route, { user: current });
  }
  if (path === "/api/v1/auth/registrations" && method === "POST") {
    if (applications.some((item) => item.username === body.username))
      return json(route, { detail: "用户名已有待审批申请" }, 409);
    const item = {
      id: `request-${applications.length + 1}`,
      status: "PENDING",
      displayName: body.displayName,
      username: body.username,
      createdAt: "2026-11-03T09:00:00+08:00",
      updatedAt: "2026-11-03T09:00:00+08:00",
      version: 1,
      reviewedAt: null,
      reviewedBy: null,
      reason: null,
      permissionsExpiresOn: null,
      scopes: [],
    };
    applications.push(item);
    return json(
      route,
      { id: item.id, status: "PENDING", createdAt: item.createdAt },
      201,
    );
  }
  if (path === "/api/v1/users/permissions")
    return json(route, {
      scopes: [
        { value: "tasks:read", label: "查看任务", fixed: true },
        { value: "tasks:write", label: "编辑任务", fixed: false },
      ],
    });
  if (path === "/api/v1/admin/ip-policy")
    return json(route, {
      version: 1,
      enabled: false,
      clientIp: "127.0.0.1",
      rules: [],
    });
  if (path === "/api/v1/users/registration-requests" && method === "GET")
    return json(route, {
      items: applications,
      total: applications.length,
      page: 1,
      pageSize: 20,
    });
  if (path.includes("/registration-requests/") && path.endsWith("/review")) {
    const id = path.split("/")[5];
    reviewCalls.push(id);
    if (id === "request-conflict")
      return json(route, { detail: "申请已被审批" }, 409);
    if (id === "request-delayed")
      await new Promise((resolve) => {
        releaseDelayedReview = resolve;
      });
    const item = applications.find((value) => value.id === id);
    Object.assign(item, {
      status: body.decision === "APPROVE" ? "APPROVED" : "REJECTED",
      scopes: body.scopes ?? [],
      permissionsExpiresOn: body.permissionsExpiresOn ?? null,
      version: 2,
    });
    return json(route, item);
  }
  if (
    [
      "/api/v1/dashboard",
      "/api/v1/tasks",
      "/api/v1/resources",
      "/api/v1/nodes",
      "/api/v1/command-templates",
      "/api/v1/users",
      "/api/v1/service-tokens",
    ].includes(path)
  )
    return json(route, { items: [], total: 0, page: 1, pageSize: 20 });
  throw new Error(`未模拟 API: ${method} ${path}`);
});
const page = await context.newPage();
page.setDefaultTimeout(10_000);
const errors = [];
page.on("pageerror", (error) => errors.push(error.message));
async function login(name) {
  await page.getByPlaceholder("用户名", { exact: true }).fill(name);
  await page.getByPlaceholder("密码", { exact: true }).fill("password-123");
  await page.getByRole("button", { name: "登录", exact: true }).click();
}
async function waitForStableWorkspace() {
  await page.waitForFunction(() => {
    const visible = (selector) => [...document.querySelectorAll(selector)].some((node) => {
      const style = getComputedStyle(node);
      return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity) > 0.01;
    });
    return !visible(".el-dialog, .v-modal, .el-message");
  }, null, { timeout: 8_000 });
  await page.waitForTimeout(250);
}
try {
  await mkdir(output, { recursive: true });
  await page.goto(`${baseUrl}/#dashboard`, { waitUntil: "networkidle" });
  await page.getByRole("button", { name: "注册申请", exact: true }).click();
  const registration = page.getByRole("dialog", {
    name: "注册申请",
    exact: true,
  });
  await registration.waitFor();
  await page.waitForTimeout(250);
  await page.screenshot({ path: `${output}/registration-form-desktop.png` });
  await registration.getByLabel("显示名称", { exact: true }).fill("张三");
  await registration.getByLabel("用户名", { exact: true }).fill("zhangsan");
  await registration.getByLabel("密码", { exact: true }).fill("password-123");
  await registration
    .getByLabel("确认密码", { exact: true })
    .fill("password-123");
  await registration
    .getByRole("button", { name: "提交申请", exact: true })
    .click();
  await page.getByText("申请已提交，等待管理员审批", { exact: true }).waitFor();
  assert.equal(current, null, "申请成功不能自动登录");
  await page.getByRole("button", { name: "注册申请", exact: true }).click();
  await registration.getByLabel("显示名称", { exact: true }).fill("张三");
  await registration.getByLabel("用户名", { exact: true }).fill("zhangsan");
  await registration.getByLabel("密码", { exact: true }).fill("password-123");
  await registration
    .getByLabel("确认密码", { exact: true })
    .fill("password-123");
  await registration
    .getByRole("button", { name: "提交申请", exact: true })
    .click();
  await page.getByText("用户名已有待审批申请", { exact: true }).waitFor();
  await registration.getByRole("button", { name: "取消", exact: true }).click();
  await registration.waitFor({ state: "hidden" });
  await login("admin");
  await page.getByRole("tab", { name: "账号管理", exact: true }).click();
  await page.getByRole("tab").filter({ hasText: "注册申请" }).click();
  await page.getByText("zhangsan", { exact: true }).waitFor();
  await page.getByRole("button", { name: "批准", exact: true }).click();
  await page.getByRole("button", { name: "确认批准", exact: true }).click();
  await page
    .getByRole("row")
    .filter({ hasText: "zhangsan" })
    .getByText("已批准", { exact: true })
    .waitFor();
  assert.deepEqual(applications[0].scopes, [], "默认批准只保留固定权限");
  applications.push({
    ...applications[0],
    id: "request-2",
    username: "lisi",
    displayName: "李四",
    status: "PENDING",
    version: 1,
  });
  await page.getByRole("button", { name: "刷新注册申请", exact: true }).click();
  await page.getByText("lisi", { exact: true }).waitFor();
  await page
    .getByRole("row")
    .filter({ hasText: "lisi" })
    .getByRole("button", { name: "批准", exact: true })
    .click();
  const approval = page.getByRole("dialog", {
    name: "批准注册申请",
    exact: true,
  });
  await approval.locator(".el-select").click();
  await page.getByText("编辑任务", { exact: true }).last().click();
  await approval.getByRole("button", { name: "确认批准", exact: true }).click();
  await page
    .getByRole("row")
    .filter({ hasText: "lisi" })
    .getByText("已批准", { exact: true })
    .waitFor();
  assert.deepEqual(applications[1].scopes, ["tasks:write"]);
  // Element Plus 全局消息在此测试配置中不会自动关闭；重新装载稳定管理员视图，
  // 使截图不包含过期的操作反馈或正在退出的遮罩。
  await page.reload({ waitUntil: "networkidle" });
  await page.getByRole("tab", { name: "账号管理", exact: true }).click();
  await page.getByRole("tab").filter({ hasText: "注册申请" }).click();
  await page.getByText("zhangsan", { exact: true }).waitFor();
  await waitForStableWorkspace();
  await page.evaluate(() => window.scrollTo({ top: 0, behavior: "instant" }));
  await page.screenshot({
    path: `${output}/registration-approval-desktop.png`,
    fullPage: false,
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.evaluate(() => window.scrollTo({ top: 0, behavior: "instant" }));
  await page.screenshot({
    path: `${output}/registration-approval-mobile.png`,
    fullPage: false,
  });
  await page.setViewportSize({ width: 320, height: 720 });
  await page.evaluate(() => window.scrollTo({ top: 0, behavior: "instant" }));
  await page.screenshot({
    path: `${output}/registration-approval-narrow.png`,
    fullPage: false,
  });
  await page.setViewportSize({ width: 1440, height: 1000 });
  applications.push(
    {
      ...applications[0],
      id: "request-conflict",
      username: "conflict",
      status: "PENDING",
      version: 1,
    },
    {
      ...applications[0],
      id: "request-success",
      username: "success",
      status: "PENDING",
      version: 1,
    },
  );
  await page.getByRole("button", { name: "刷新注册申请", exact: true }).click();
  for (const username of ["conflict", "success"])
    await page
      .getByRole("row")
      .filter({ hasText: username })
      .locator(".el-checkbox")
      .click();
  await page.getByRole("button", { name: "批量批准", exact: true }).click();
  await page.getByRole("button", { name: "确认批准", exact: true }).click();
  await page.getByText("最近一批审批结果", { exact: true }).waitFor();
  await page.waitForFunction(
    () =>
      document
        .querySelector(".batch-results")
        ?.textContent?.includes("conflict") &&
      document
        .querySelector(".batch-results")
        ?.textContent?.includes("状态已变化，需刷新核对") &&
      document
        .querySelector(".batch-results")
        ?.textContent?.includes("success") &&
      document.querySelector(".batch-results")?.textContent?.includes("已完成"),
  );
  applications.push(
    {
      ...applications[0],
      id: "request-delayed",
      username: "delayed",
      status: "PENDING",
      version: 1,
    },
    {
      ...applications[0],
      id: "request-never",
      username: "never",
      status: "PENDING",
      version: 1,
    },
  );
  await page.getByRole("button", { name: "刷新注册申请", exact: true }).click();
  for (const username of ["delayed", "never"])
    await page
      .getByRole("row")
      .filter({ hasText: username })
      .locator(".el-checkbox")
      .click();
  await page.getByRole("button", { name: "批量批准", exact: true }).click();
  await page.getByRole("button", { name: "确认批准", exact: true }).click();
  await page
    .waitForFunction(() => Boolean(globalThis.__reviewDelayedStarted), null, {
      timeout: 2000,
    })
    .catch(() => {});
  await page.getByRole("tab", { name: "设备资源", exact: true }).click();
  releaseDelayedReview?.();
  await page.waitForTimeout(250);
  assert.equal(
    reviewCalls.includes("request-never"),
    false,
    "离开账户页后不得继续提交冻结队列中的下一项",
  );
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.getByRole("button", { name: "退出", exact: true }).click();
  await page.getByRole("dialog", { name: "确认退出", exact: true })
    .getByRole("button", { name: "确认退出", exact: true }).click();
  await login("force");
  const password = page.getByRole("dialog", { name: "修改密码", exact: true });
  await password.getByLabel("当前密码", { exact: true }).fill("password-123");
  await password
    .getByLabel("新密码", { exact: true })
    .fill("password-next-123");
  await password
    .getByLabel("确认新密码", { exact: true })
    .fill("different-password");
  assert.equal(
    await password
      .getByRole("button", { name: "保存新密码", exact: true })
      .isDisabled(),
    true,
  );
  assert.equal(passwordCalls, 0);
  await password
    .getByLabel("确认新密码", { exact: true })
    .fill("password-next-123");
  await password
    .getByRole("button", { name: "保存新密码", exact: true })
    .click();
  await page
    .getByRole("dialog", { name: "确认修改密码", exact: true })
    .getByRole("button", { name: "确认", exact: true })
    .click();
  await password.waitFor({ state: "hidden" });
  assert.equal(current.mustChangePassword, false);
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
