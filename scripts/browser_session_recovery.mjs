// 会话恢复浏览器验收：身份接口悬挂十秒后必须解除恢复态并保留凭据，用户可直接重试成功。
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { dashboardFixture } from "./dashboard_fixture.mjs";

const { chromium } = (await import(process.env.PLAYWRIGHT_MODULE || "playwright")).default || await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const baseUrl = process.env.BASE_URL || "http://127.0.0.1:5173";
const output = "output/playwright";
const user = { id: "recovery", username: "recovery", displayName: "恢复验收", isAdmin: true, enabled: true, mustChangePassword: false, scopes: ["*"] };
const browser = await chromium.launch({ headless: true, channel: "chrome" });
try {
  await mkdir(output, { recursive: true });
  for (const width of [1440, 390]) {
    let authCalls = 0, releaseTasks;
    const tasksBlocked = new Promise(resolve => { releaseTasks = resolve; });
    const context = await browser.newContext({ viewport: { width, height: 900 } });
    await context.route("**/api/v1/**", async route => {
    if (new URL(route.request().url()).pathname === "/api/v1/announcements/latest") return route.fulfill({ contentType: "application/json", body: JSON.stringify({ item: null }) });
      const request = route.request(), path = new URL(request.url()).pathname;
      const json = body => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
      if (path === "/api/v1/auth/me") {
        authCalls += 1;
        if (authCalls === 1) return new Promise(() => {});
        return json({ user });
      }
      if (path === "/api/v1/tasks") { await tasksBlocked; return json({ items: [], total: 0, page: 1, pageSize: 20 }); }
      if (["/api/v1/command-templates", "/api/v1/nodes"].includes(path)) return json({ items: [], total: 0, page: 1, pageSize: 20 });
      if (path === "/api/v1/dashboard") {
        const url = new URL(request.url());
        return json(dashboardFixture(url.searchParams.get("date") || undefined, Number(url.searchParams.get("days") || 7)));
      }
      if (path === "/api/v1/resources") return json({ items: [], total: 0, page: 1, pageSize: 20 });
      if (request.method() === "GET" && path === "/api/v1/users/registration-requests") return route.fulfill({ contentType: "application/json", body: JSON.stringify({ items: [], total: 0, page: 1, pageSize: 1 }) });
      throw new Error(`未模拟：${request.method()} ${path}`);
    });
    const page = await context.newPage();
    await page.goto(`${baseUrl}/`, { waitUntil: "domcontentloaded" });
    const login = page.getByRole("button", { name: "登录", exact: true });
    await login.waitFor();
    assert.equal(await login.isDisabled(), true, `${width}px auth/me悬挂时登录不得可提交`);
    await page.getByText("正在恢复登录会话…", { exact: true }).waitFor();
    await page.getByText("会话恢复失败：恢复登录会话超时，请重试", { exact: true }).waitFor({ timeout: 12_000 });
    assert.equal(await login.isDisabled(), false, `${width}px 恢复超时后允许明确登录`);
    await page.getByRole("button", { name: "重试恢复会话", exact: true }).click();
    await page.locator(".shell.is-authenticated").waitFor();
    releaseTasks();
    await page.screenshot({ path: `${output}/session-recovery-${width}-retry.png`, fullPage: true });
    await context.close();
  }
  console.log(JSON.stringify({ passed: true, screenshots: ["session-recovery-1440-loading.png", "session-recovery-390-loading.png", "session-recovery-1440-retry.png", "session-recovery-390-retry.png"] }));
} finally { await browser.close(); }
