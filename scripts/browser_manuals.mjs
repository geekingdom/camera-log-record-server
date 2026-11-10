// 使用手册真实浏览器验收：Vite 渲染实际页面，页面级 API 夹具隔离目录、管理和上传操作。
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { dashboardFixture } from "./dashboard_fixture.mjs";

const loaded = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = loaded.default || loaded;
const baseUrl = (process.env.BASE_URL || process.env.BROWSER_BASE_URL || "http://127.0.0.1:5173").replace(/\/$/, "");
const screenshots = process.env.BROWSER_SCREENSHOTS || "output/playwright";
const now = "2026-11-10T09:00:00.000+08:00";
const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADElEQVR42mNk+M/wHwAF/gL+9W+T7wAAAABJRU5ErkJggg==", "base64");
const pngData = png.toString("base64");
const admin = { id: "manual-browser-admin", username: "manual-browser-admin", displayName: "手册验收管理员", isAdmin: true, scopes: ["*"], enabled: true, mustChangePassword: false, version: 1 };
const publicManual = (index, extra = {}) => ({
  id: `manual-${index}`, title: index === 1 ? "Markdown 操作指南" : index === 2 ? "HTML 独立手册" : `分页使用手册 ${index}`,
  format: index === 2 ? "html" : "markdown", filename: index === 2 ? "isolated.html" : `guide-${index}.md`, published: true,
  createdAt: now, updatedAt: now, version: 1, source: "markdown", size: 128, contentUrl: `/api/v1/manuals/manual-${index}/content`, ...extra,
});
const manuals = Array.from({ length: 22 }, (_, index) => publicManual(index + 1, index === 0 ? { source: "upload", size: 70_000 } : {}));
let created;
let mutationCount = 0;
let uploadCount = 0;
let delayUpload = false;
let releaseUpload;
const createKeys = [];
const createPayloads = [];
let expectedCreateFailure = false;

function response(route, body, status = 200) {
  return route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
}
function pageOf(items, url) {
  const page = Number(url.searchParams.get("page") || "1");
  const pageSize = Number(url.searchParams.get("pageSize") || "20");
  return { items: items.slice((page - 1) * pageSize, page * pageSize), total: items.length, page, pageSize };
}
function manualMarkdown() {
  return "# Markdown 操作指南\n\n第一段换行后仍应显示。\n第二行必须保留。\n\n```mermaid\ngraph TD\n  A[开始] --> B[完成]\n```\n\n![验收配图](images/check.png)\n\n" + Array.from({ length: 24_000 }, (_, index) => `第 ${Math.floor(index / 1700) + 1} 个分页块的普通文本行。\n`).join("") + "\n第二页正文。";
}
function detail(manual) {
  const markdown = manualMarkdown();
  return { ...manual, body: manual.source === "upload" || manual.format === "html" ? null : markdown, assets: [{ path: "images/check.png", mime: "image/png", size: png.length, url: `/api/v1/manuals/${manual.id}/assets/images/check.png` }] };
}
function findManual(id) { return (created?.id === id ? created : manuals.find(item => item.id === id)); }

const browser = await chromium.launch({ headless: true, channel: "chrome" });
const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
await context.route("**/api/v1/**", async route => {
  const request = route.request(); const url = new URL(request.url()); const path = url.pathname; const method = request.method();
  if (path === "/api/v1/announcements/latest") return response(route, { item: null });
  if (path === "/api/v1/auth/me") {
    return request.headers().authorization?.endsWith("manual-browser-token") ? response(route, { user: admin }) : response(route, { detail: "未登录" }, 401);
  }
  if (path === "/api/v1/auth/login" && method === "POST") return response(route, { user: admin });
  if (path === "/api/v1/dashboard") return response(route, dashboardFixture("2026-11-10", 7, true, true));
  if (["/api/v1/tasks", "/api/v1/resources", "/api/v1/command-templates", "/api/v1/nodes", "/api/v1/users/registration-requests"].includes(path)) return response(route, pageOf([], url));
  if (path === "/api/v1/manuals" && method === "GET") {
    const search = (url.searchParams.get("search") || "").toLowerCase();
    const values = manuals.filter(item => item.title.toLowerCase().includes(search));
    return response(route, pageOf(values, url));
  }
  if (path === "/api/v1/admin/manuals" && method === "GET") {
    const search = (url.searchParams.get("search") || "").toLowerCase();
    const values = [...(created ? [created] : []), ...manuals].filter(item => item.title.toLowerCase().includes(search));
    return response(route, pageOf(values, url));
  }
  if (path === "/api/v1/admin/manuals/uploads" && method === "POST") {
    uploadCount += 1;
    assert.equal(request.headers()["content-type"], "application/octet-stream", "原始文档上传必须保持二进制 content-type");
    if (delayUpload) await new Promise(resolve => { releaseUpload = resolve; });
    try {
      return await response(route, { id: "manual-upload-1", filename: url.searchParams.get("filename"), format: "markdown", size: request.postDataBuffer()?.length || 1 }, 201);
    } catch (error) {
      // 关闭编辑器的 AbortController 会终止尚未响应的页面请求；夹具不把已取消路由误报为产品异常。
      if (!delayUpload) return;
      throw error;
    }
  }
  const adminMatch = path.match(/^\/api\/v1\/admin\/manuals\/([^/]+)$/);
  if (adminMatch && method === "GET") {
    const found = findManual(decodeURIComponent(adminMatch[1]));
    return found ? response(route, detail(found)) : response(route, { detail: "不存在" }, 404);
  }
  if (path === "/api/v1/admin/manuals" && method === "POST") {
    const payload = request.postDataJSON();
    const key = request.headers()["idempotency-key"];
    assert.ok(key, "创建手册必须携带幂等键");
    createKeys.push(key); createPayloads.push(payload);
    assert.equal(payload.published, false, "首次保存必须保留草稿状态");
    assert.equal(payload.assets.length, 1, "插入配图必须随手册保存");
    if (createKeys.length === 1) return response(route, { detail: "临时网络失败，请重试" }, 503);
    assert.equal(createKeys.length, 2, "同一草稿失败后只允许一次重试请求");
    assert.equal(key, createKeys[0], "同一草稿重试必须复用首个 Idempotency-Key");
    assert.deepEqual(payload, createPayloads[0], "重试请求不得改变原始草稿内容");
    mutationCount += 1;
    created = { ...publicManual(99, { id: "manual-created", title: payload.title, filename: payload.filename, published: payload.published, version: 1, source: "markdown", size: payload.body.length }), format: payload.format };
    return response(route, detail(created), 201);
  }
  if (adminMatch && method === "PUT") {
    const payload = request.postDataJSON(); mutationCount += 1;
    assert.equal(adminMatch[1], "manual-created"); assert.equal(payload.published, true, "编辑必须能发布草稿");
    created = { ...created, title: payload.title, published: payload.published, version: 2, body: payload.body };
    return response(route, detail(created));
  }
  if (adminMatch && method === "DELETE") { mutationCount += 1; assert.equal(url.searchParams.get("version"), "2"); created = undefined; return route.fulfill({ status: 204 }); }
  const publicMatch = path.match(/^\/api\/v1\/manuals\/([^/]+)(?:\/(content|assets\/images\/check\.png))?$/);
  if (publicMatch && method === "GET") {
    const manual = findManual(decodeURIComponent(publicMatch[1]));
    if (!manual) return response(route, { detail: "不存在" }, 404);
    if (!publicMatch[2]) return response(route, detail(manual));
    if (publicMatch[2] === "content") {
      if (manual.format === "html") return route.fulfill({ status: 200, contentType: "text/html; charset=utf-8", body: "<!doctype html><title>HTML 独立手册</title><main><h1>HTML 独立手册</h1><p>纯 HTML 页面正文</p></main>" });
      return route.fulfill({ status: 200, contentType: "text/plain", body: manualMarkdown() });
    }
    return route.fulfill({ status: 200, contentType: "image/png", body: png });
  }
  throw new Error(`未模拟的手册浏览器 API：${method} ${path}`);
});

function installErrorCapture(page, errors) {
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => {
    if (message.type() !== "error") return;
    if (expectedCreateFailure && message.text().includes("503")) return;
    errors.push(message.text());
  });
}
async function assertNoOverflow(page, width, name) {
  const bounds = await page.evaluate(() => ({ width: document.documentElement.clientWidth, scrollWidth: document.documentElement.scrollWidth }));
  assert.ok(bounds.scrollWidth <= bounds.width + 1, `${name} ${width}px 不得横向溢出：${JSON.stringify(bounds)}`);
}
async function waitForMessages(page) {
  await page.waitForFunction(() => [...document.querySelectorAll(".el-message")].every(node => {
    const style = getComputedStyle(node);
    return style.display === "none" || style.visibility === "hidden" || Number(style.opacity) < 0.01;
  }));
}

try {
  await mkdir(screenshots, { recursive: true });
  const errors = [];
  const catalog = await context.newPage(); installErrorCapture(catalog, errors); catalog.setDefaultTimeout(10_000);
  await catalog.goto(`${baseUrl}/manuals`, { waitUntil: "networkidle" });
  await catalog.getByRole("main", { name: "使用手册目录" }).waitFor();
  await catalog.getByText("Markdown 操作指南", { exact: true }).waitFor();
  const markdownLink = catalog.locator(".catalog-item").filter({ hasText: "Markdown 操作指南" });
  const htmlLink = catalog.locator(".catalog-item").filter({ hasText: "HTML 独立手册" });
  assert.equal(await markdownLink.getAttribute("target"), "_blank");
  assert.equal(await markdownLink.getAttribute("href"), "/manuals?id=manual-1");
  assert.equal(await htmlLink.getAttribute("href"), "/api/v1/manuals/manual-2/content", "HTML 目录项必须直达原始内容而非 Vue 阅读页");
  await catalog.getByLabel("搜索使用手册", { exact: true }).fill("分页使用手册 21");
  await catalog.getByRole("button", { name: "搜索", exact: true }).click();
  await catalog.getByText("分页使用手册 21", { exact: true }).waitFor();
  assert.equal(await catalog.locator(".catalog-item").count(), 1, "搜索应通过公开目录 API 收窄结果");
  await catalog.getByLabel("搜索使用手册", { exact: true }).fill("");
  await catalog.getByLabel("搜索使用手册", { exact: true }).press("Enter");
  await catalog.getByText("Markdown 操作指南", { exact: true }).waitFor();
  await catalog.locator(".el-pagination .btn-next:not([disabled])").click();
  await catalog.getByText("分页使用手册 21", { exact: true }).waitFor();
  for (const width of [1440, 390, 320]) { await catalog.setViewportSize({ width, height: 844 }); await assertNoOverflow(catalog, width, "公开目录"); await catalog.screenshot({ path: `${screenshots}/manual-catalog-${width}.png`, fullPage: true, animations: "disabled" }); }

  const document = await context.newPage(); installErrorCapture(document, errors); document.setDefaultTimeout(10_000);
  await document.goto(`${baseUrl}/manuals?id=manual-1`, { waitUntil: "networkidle" });
  await document.locator(".manual-document-header").getByRole("heading", { name: "Markdown 操作指南", exact: true }).waitFor();
  await document.locator(".announcement-content p").filter({ hasText: "第一段换行后仍应显示。" }).waitFor();
  await document.locator(".announcement-content p").filter({ hasText: "第二行必须保留。" }).waitFor();
  await document.locator(".announcement-content").getByText("开始", { exact: true }).waitFor();
  await document.locator(".announcement-content").getByText("完成", { exact: true }).waitFor();
  const image = document.locator("img[src*='images/check.png']"); await image.waitFor();
  assert.equal(await image.getAttribute("src"), "/api/v1/manuals/manual-1/assets/images/check.png");
  await document.getByRole("button", { name: "下一页", exact: true }).click();
  await document.locator(".manual-pages").getByText("第 2 页", { exact: false }).waitFor();
  for (let index = 0; index < 9; index += 1) await document.getByRole("button", { name: "下一页", exact: true }).click();
  await document.locator(".manual-pages").getByText("第 11 页", { exact: false }).waitFor();
  for (let index = 0; index < 9; index += 1) await document.getByRole("button", { name: "上一页", exact: true }).click();
  await document.locator(".manual-pages").getByText("第 2 页", { exact: false }).waitFor();
  await document.getByRole("button", { name: "下一页", exact: true }).click();
  await document.locator(".manual-pages").getByText("第 3 页", { exact: false }).waitFor();
  for (const width of [1440, 390, 320]) { await document.setViewportSize({ width, height: 844 }); await assertNoOverflow(document, width, "Markdown 正文"); await document.screenshot({ path: `${screenshots}/manual-markdown-${width}.png`, fullPage: true, animations: "disabled" }); }
  const html = await context.newPage(); installErrorCapture(html, errors); html.setDefaultTimeout(10_000);
  await html.goto(`${baseUrl}/api/v1/manuals/manual-2/content`, { waitUntil: "load" });
  await html.getByRole("heading", { name: "HTML 独立手册", exact: true }).waitFor();
  assert.equal(new URL(html.url()).pathname, "/api/v1/manuals/manual-2/content", "HTML 必须保持独立原始页面 URL");
  await html.screenshot({ path: `${screenshots}/manual-html-1440.png`, fullPage: true, animations: "disabled" });

  const login = await context.newPage(); login.setDefaultTimeout(10_000);
  await login.goto(`${baseUrl}/`, { waitUntil: "networkidle" });
  const loginLink = login.locator(".login-manual-link"); await loginLink.waitFor();
  assert.equal(await loginLink.getAttribute("target"), "_blank", "登录页入口必须新标签打开");

  await context.addInitScript(() => sessionStorage.setItem("camera-log-record-token", "manual-browser-token"));
  const manager = await context.newPage(); installErrorCapture(manager, errors); manager.setDefaultTimeout(10_000);
  await manager.goto(`${baseUrl}/manuals?manage=1`, { waitUntil: "networkidle" });
  await manager.getByRole("heading", { name: "管理使用手册", exact: true }).waitFor();
  await manager.getByRole("button", { name: "新建手册", exact: true }).click();
  const editor = manager.getByRole("dialog", { name: "新建使用手册草稿", exact: true });
  await editor.getByLabel("手册标题", { exact: true }).fill("浏览器创建手册");
  await editor.getByLabel("手册Markdown正文", { exact: true }).fill("# 浏览器创建手册\n\n正文配图：");
  const imageInput = editor.locator("input[type=file]").nth(2);
  await imageInput.setInputFiles({ name: "check.png", mimeType: "image/png", buffer: png });
  expectedCreateFailure = true;
  await editor.getByRole("button", { name: "保存草稿", exact: true }).click();
  await manager.getByText("临时网络失败，请重试", { exact: true }).waitFor();
  expectedCreateFailure = false;
  await editor.getByRole("button", { name: "保存草稿", exact: true }).click();
  await editor.waitFor({ state: "hidden" });
  assert.deepEqual(createKeys.length, 2, "草稿首次创建失败后必须通过一次重试完成");
  await manager.locator(".manual-table").getByText("浏览器创建手册", { exact: true }).waitFor();
  await manager.getByRole("button", { name: "编辑 浏览器创建手册", exact: true }).click();
  const editDialog = manager.getByRole("dialog", { name: "编辑使用手册", exact: true }); await editDialog.waitFor();
  await editDialog.locator(".el-form-item").filter({ hasText: "发布状态" }).locator(".el-switch").click();
  await editDialog.getByRole("button", { name: "保存并发布", exact: true }).click();
  await editDialog.waitFor({ state: "hidden" });
  await waitForMessages(manager);
  await manager.getByRole("button", { name: "删除 浏览器创建手册", exact: true }).click();
  const confirmation = manager.getByRole("dialog", { name: "删除使用手册", exact: true }); await confirmation.getByRole("button", { name: "确认", exact: true }).click();
  await manager.getByText("使用手册已删除", { exact: true }).waitFor();
  await waitForMessages(manager);
  await manager.waitForTimeout(3200);
  assert.equal(mutationCount, 3, "管理端必须实际执行创建、发布编辑与删除三次写操作");
  // 上传迟到时关闭并重开编辑器；旧回调不得把已选源文档写入新的草稿。
  await manager.getByRole("button", { name: "新建手册", exact: true }).click();
  const delayed = manager.getByRole("dialog", { name: "新建使用手册草稿", exact: true });
  delayUpload = true;
  const uploadStarted = manager.waitForRequest(request => new URL(request.url()).pathname === "/api/v1/admin/manuals/uploads");
  const uploadCanceled = manager.waitForEvent("requestfailed", request => new URL(request.url()).pathname === "/api/v1/admin/manuals/uploads");
  await delayed.locator("input[type=file]").first().setInputFiles({ name: "late-source.md", mimeType: "text/markdown", buffer: Buffer.from("# 延迟导入") });
  await uploadStarted;
  await delayed.getByRole("button", { name: "取消", exact: true }).click();
  await uploadCanceled;
  await manager.getByRole("button", { name: "新建手册", exact: true }).click();
  const reopened = manager.getByRole("dialog", { name: "新建使用手册草稿", exact: true });
  releaseUpload(); delayUpload = false;
  await manager.waitForTimeout(150);
  assert.equal(await reopened.getByText("manual.md", { exact: true }).count(), 1, "迟到上传不得污染重开草稿的文件名");
  await reopened.getByRole("button", { name: "取消", exact: true }).click();
  await reopened.waitFor({ state: "hidden" });
  assert.equal(uploadCount, 1, "仅延迟原始文档上传应命中一次上传接口；在线 Markdown 配图不应走该接口");
  for (const width of [1440, 390, 320]) { await manager.setViewportSize({ width, height: 844 }); await assertNoOverflow(manager, width, "手册管理"); await manager.screenshot({ path: `${screenshots}/manual-manager-${width}.png`, fullPage: true, animations: "disabled" }); }

  const platform = await context.newPage(); installErrorCapture(platform, errors); platform.setDefaultTimeout(10_000);
  await platform.goto(`${baseUrl}/`, { waitUntil: "networkidle" });
  await platform.getByRole("tab", { name: "资源看板", exact: true }).waitFor();
  const sideLink = platform.locator(".sidebar-footer a[aria-label='使用手册']"); await sideLink.waitFor();
  assert.equal(await sideLink.getAttribute("target"), "_blank", "登录后侧栏入口必须新标签打开");
  assert.deepEqual(errors, [], `浏览器控制台或页面异常：${errors.join(" | ")}`);
  console.log(JSON.stringify({ passed: true, mutations: mutationCount, screenshots: `${screenshots}/manual-{catalog,markdown,manager}-{1440,390,320}.png`, consoleErrors: 0 }));
} finally {
  await browser.close();
}
