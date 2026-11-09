// Coredump 浏览器验收使用本地 API 路由模拟，不访问真实设备、NFS 或运行中 Worker。
import { mkdir } from "node:fs/promises";
// 与其他浏览器验收脚本一致，允许通过 PLAYWRIGHT_MODULE 注入本机的 Playwright 安装。
const playwrightModule = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = playwrightModule.default || playwrightModule;

const baseUrl = process.env.BROWSER_BASE_URL || "http://127.0.0.1:5173";
const screenshots = process.env.BROWSER_SCREENSHOTS || "output/playwright";
const resources = [
  { id: "camera-a", name: "验收网络设备 A", kind: "HIKVISION_NETWORK", ip: "192.0.2.10", version: 1 },
  { id: "camera-b", name: "验收网络设备 B", kind: "HIKVISION_NETWORK", ip: "192.0.2.11", version: 1 },
];
const files = {
  "camera-a": [
    { id: "core-frozen", resourceId: "camera-a", nodeId: "node-a", name: "core-frozen.bin", size: 8192,
      receivedAt: "2026-09-10T01:00:00+00:00", status: "FROZEN", version: 1 },
    { id: "core-receiving", resourceId: "camera-a", nodeId: "node-a", name: "core-receiving.bin", size: 4096,
      receivedAt: "2026-09-10T00:00:00+00:00", sourceModifiedAt: "2026-09-10T00:00:06+00:00",
      status: "RECEIVING", sourceState: "CHANGING", version: 1 },
  ],
  "camera-b": [{ id: "core-b", resourceId: "camera-b", nodeId: "node-b", name: "core-b.bin", size: 1024,
    receivedAt: "2026-09-10T02:00:00+00:00", status: "FROZEN", version: 1 }],
};
let exportNumber = 0;
const calls = { list: [], cancel: [], content: [], export: [] };
const cancelledExports = new Set();
let exportThreeStarted, releaseExportThree;
const exportThreePending = new Promise(resolve => { exportThreeStarted = resolve; });
const exportThreeRelease = new Promise(resolve => { releaseExportThree = resolve; });
const browser = await chromium.launch({ headless: true, channel: "chrome" });
const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, acceptDownloads: true });
await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: baseUrl.replace(/\/$/, "") });
const page = await context.newPage();
page.setDefaultTimeout(8000);
const downloads = [];
page.on("download", download => downloads.push(download.url()));

function json(route, value, status = 200, headers = {}) {
  return route.fulfill({ status, contentType: "application/json", headers, body: JSON.stringify(value) });
}
async function waitForStableStatusTags(drawer, expected) {
  const tags = drawer.locator(".coredump-table .el-tag");
  await Promise.all(expected.map(text => drawer.getByText(text, { exact: true }).waitFor()));
  // 连续两帧读取同一批标签，避免 Element Plus 表格完成布局前截到临时空白单元格。
  const snapshot = async () => tags.evaluateAll(elements => elements.map(element => {
    const style = getComputedStyle(element), box = element.getBoundingClientRect();
    return { text: element.textContent?.trim(), visible: Boolean(box.width && box.height) && style.visibility !== "hidden" && style.display !== "none", opacity: style.opacity, box: { x: box.x, y: box.y, width: box.width, height: box.height } };
  }));
  const valid = values => values.length === expected.length
    && expected.every(text => values.some(tag => tag.text === text && tag.visible && Number(tag.opacity) >= 0.99));
  let first = [], second = [];
  for (let attempt = 0; attempt < 40; attempt += 1) {
    first = await snapshot();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    second = await snapshot();
    if (valid(first) && valid(second)) return second;
    await page.waitForTimeout(50);
  }
  throw new Error(`coredump 状态标签未稳定渲染：${JSON.stringify({ first, second })}`);
}
await page.route("**/api/v1/**", async route => {
    if (new URL(route.request().url()).pathname === "/api/v1/announcements/latest") return route.fulfill({ contentType: "application/json", body: JSON.stringify({ item: null }) });
  const request = route.request(), url = new URL(request.url()), { pathname, searchParams } = url;
  if (pathname === "/api/v1/auth/me") return json(route, { user: { id: "reviewer", username: "reviewer", displayName: "验收用户", isAdmin: false,
    enabled: true, mustChangePassword: false, scopes: ["tasks:read", "resources:write", "resources:create", "logs:read", "logs:download"] } });
  if (pathname === "/api/v1/resources") return json(route, { items: resources, total: resources.length, page: 1, pageSize: 20 });
  if (pathname.startsWith("/api/v1/resources/") && pathname.endsWith("/coredumps")) {
    const resourceId = decodeURIComponent(pathname.split("/")[4]);
    calls.list.push({ resourceId, name: searchParams.get("name"), receivedFrom: searchParams.get("receivedFrom") });
    return json(route, { items: files[resourceId] ?? [], total: (files[resourceId] ?? []).length, page: Number(searchParams.get("page")), pageSize: Number(searchParams.get("pageSize")) });
  }
  if (pathname === "/api/v1/coredump-exports" && request.method() === "POST") {
    exportNumber += 1;
    calls.export.push(request.postDataJSON());
    return json(route, { id: `export-${exportNumber}`, status: "QUEUED", kind: "COREDUMP_EXPORT" }, 202);
  }
  if (pathname.includes("/content")) {
    calls.content.push(pathname);
    return route.fulfill({ status: 200, headers: { "content-type": "application/octet-stream", "content-disposition": "attachment; filename=core.bin" }, body: "fixture" });
  }
  if (pathname.startsWith("/api/v1/coredump-exports/") && request.method() === "DELETE") {
    const id = pathname.split("/")[4];
    calls.cancel.push(id); cancelledExports.add(id); return route.fulfill({ status: 204 });
  }
  if (pathname.startsWith("/api/v1/coredump-exports/")) {
    const id = pathname.split("/")[4];
    if (cancelledExports.has(id)) return json(route, { id, status: "CANCELLED" });
    if (id === "export-1") return json(route, { id, status: "RUNNING" });
    if (id === "export-3") {
      exportThreeStarted(); await exportThreeRelease;
      return json(route, { id, status: "SUCCEEDED", filename: "late.zip", bytes: 1 });
    }
    if (id === "export-4") return json(route, { id, status: "FAILED", error: "ConnectError", unavailableSources: [{ nodeId: "node-b", fileId: "core-frozen", reason: "NODE_UNAVAILABLE", message: "Coredump 节点当前不可用。" }] });
    if (id === "export-6") return json(route, { id, status: "FAILED", error: "ConnectError", unavailableSources: [{ nodeId: "node-b", fileId: "core-b", reason: "NODE_UNAVAILABLE", message: "Coredump 节点当前不可用。" }] });
    return json(route, { id, status: "SUCCEEDED", filename: "coredumps.zip", bytes: 8192 });
  }
  return json(route, {});
});

await mkdir(screenshots, { recursive: true });
await page.goto(`${baseUrl.replace(/\/$/, "")}/#resources`, { waitUntil: "networkidle" });
await page.getByRole("tab", { name: "设备资源", exact: true }).click();
await page.getByLabel("查看 coredump 文件").first().click();
const drawer = page.getByRole("dialog", { name: /验收网络设备 A.*Coredump 文件/ });
await drawer.waitFor();
await drawer.getByText("首次发现时间（北京时间）", { exact: true }).waitFor();
await drawer.getByText("文件修改时间（北京时间）", { exact: true }).waitFor();
await drawer.getByText("文件更新中", { exact: true }).waitFor();
await drawer.getByPlaceholder("按文件名筛选").fill("frozen");
await drawer.getByRole("button", { name: "筛选", exact: true }).click();
if (!calls.list.some(call => call.resourceId === "camera-a" && call.name === "frozen")) throw new Error("coredump 文件名筛选未发出正确请求");
const desktopStatuses = await waitForStableStatusTags(drawer, ["副本可下载", "文件更新中"]);
console.log(`桌面状态标签：${JSON.stringify(desktopStatuses)}`);
await page.screenshot({ path: `${screenshots}/coredump-desktop.png`, fullPage: true });
const frozenRow = drawer.getByRole("row").filter({ hasText: "core-frozen.bin" });
await frozenRow.locator(".el-checkbox").first().click();
// 模拟设备写入停止：无需用户手动刷新，下一轮列表更新应显示稳定且保持多选。
files["camera-a"][1].sourceState = "STABLE";
await drawer.getByText("文件已稳定", { exact: true }).waitFor({ timeout: 9000 });
if (!(await frozenRow.locator('input[type="checkbox"]').isChecked())) throw new Error("自动刷新清除了文件选择");
// 稳定但未冻结的单文件直接下载和复制公开链接，不得创建导出作业。
const stableRow = drawer.getByRole("row").filter({ hasText: "core-receiving.bin" });
const exportsBeforeStableDownload = exportNumber;
const directDownload = page.waitForEvent("download");
await stableRow.getByRole("button", { name: "下载 coredump 文件", exact: true }).click();
const directDownloaded = await directDownload;
if (!directDownloaded.url().includes("/api/v1/coredumps/core-receiving/content")) {
  throw new Error(`稳定文件未使用直连内容 URL：${directDownloaded.url()}`);
}
if (exportNumber !== exportsBeforeStableDownload) throw new Error("稳定文件直连下载错误创建了导出作业");
await stableRow.getByRole("button", { name: "复制 coredump 下载链接 core-receiving", exact: false }).click();
const copiedDirectUrl = await page.evaluate(() => navigator.clipboard.readText());
if (!copiedDirectUrl.endsWith("/api/v1/coredumps/core-receiving/content")) {
  throw new Error(`稳定文件复制链接不是公开内容地址：${copiedDirectUrl}`);
}
if (exportNumber !== exportsBeforeStableDownload) throw new Error("稳定文件复制链接错误创建了导出作业");
await page.screenshot({ path: `${screenshots}/coredump-desktop-stable-direct.png`, fullPage: true });
await drawer.getByRole("button", { name: "导出所选", exact: true }).click();
await page.getByRole("dialog", { name: "确认导出 coredump", exact: true }).getByRole("button", { name: "确认", exact: true }).click();
await drawer.getByRole("button", { name: "取消导出", exact: true }).click();
await page.getByRole("dialog", { name: "确认取消导出", exact: true }).getByRole("button", { name: "确认", exact: true }).click();
if (!calls.cancel.includes("export-1")) throw new Error("未请求取消 coredump 导出");
await page.waitForTimeout(1100);
if (await page.getByText("导出状态：已取消", { exact: true }).count()) throw new Error("取消导出被错误地显示为失败提示");
const nativeDownload = page.waitForEvent("download");
await drawer.getByRole("button", { name: "导出所选", exact: true }).click();
await page.getByRole("dialog", { name: "确认导出 coredump", exact: true }).getByRole("button", { name: "确认", exact: true }).click();
const downloaded = await nativeDownload;
if (!downloaded.url().includes("/api/v1/coredump-exports/export-2/content")) throw new Error("成功导出未导航到公开内容地址");
await page.getByRole("dialog", { name: "确认导出 coredump", exact: true }).waitFor({ state: "hidden" });
await drawer.getByText("导出完成", { exact: false }).waitFor();
await page.waitForTimeout(1000);
await page.setViewportSize({ width: 390, height: 844 });
await page.screenshot({ path: `${screenshots}/coredump-mobile.png`, fullPage: true });
const tableScroller = drawer.locator(".coredump-table .el-scrollbar__wrap").first();
await tableScroller.evaluate(element => { element.scrollLeft = element.scrollWidth; });
await page.waitForTimeout(100);
const mobileStatuses = await waitForStableStatusTags(drawer, ["副本可下载", "文件已稳定"]);
if (!mobileStatuses.every(tag => tag.box.x >= 0 && tag.box.x + tag.box.width <= 390)) {
  throw new Error(`移动端横向滚动后状态标签未进入视口：${JSON.stringify(mobileStatuses)}`);
}
console.log(`移动端状态标签：${JSON.stringify(mobileStatuses)}`);
await page.screenshot({ path: `${screenshots}/coredump-mobile-status.png`, fullPage: true });
// 轮询中的旧导出在关闭并切换资源后返回，不能触发下载。
const downloadsBeforeSwitch = downloads.length;
await drawer.getByRole("button", { name: "导出所选", exact: true }).click();
await page.getByRole("dialog", { name: "确认导出 coredump", exact: true }).getByRole("button", { name: "确认", exact: true }).click();
await exportThreePending;
await drawer.getByRole("button", { name: "关闭", exact: true }).click();
await page.getByLabel("查看 coredump 文件").nth(1).click();
await page.getByRole("dialog", { name: /验收网络设备 B.*Coredump 文件/ }).waitFor();
releaseExportThree();
await page.waitForTimeout(500);
if (downloads.length !== downloadsBeforeSwitch) throw new Error(`切换资源后旧导出仍触发原生下载：${downloads.join(", ")}`);
if (!calls.list.some(call => call.resourceId === "camera-b")) throw new Error("切换资源未读取新 coredump 目录");
// 执行期节点不可达时，先显示来源明细；只有再次明确确认才用 allowPartial 重建一次。
const secondDrawer = page.getByRole("dialog", { name: /验收网络设备 B.*Coredump 文件/ });
await secondDrawer.getByRole("row").filter({ hasText: "core-b.bin" }).locator(".el-checkbox").first().click();
const partialDownload = page.waitForEvent("download", { timeout: 15_000 });
await secondDrawer.getByRole("button", { name: "导出所选", exact: true }).click();
await page.getByRole("dialog", { name: "确认导出 coredump", exact: true }).getByRole("button", { name: "确认", exact: true }).click();
const partialConfirm = page.getByRole("dialog", { name: "执行期发现不可用 Coredump", exact: true });
await partialConfirm.waitFor();
await partialConfirm.getByRole("button", { name: "确认", exact: true }).click();
const partialDownloaded = await partialDownload;
if (!partialDownloaded.url().includes("/api/v1/coredump-exports/export-5/content") || calls.export.at(-2)?.allowPartial || !calls.export.at(-1)?.allowPartial) {
  throw new Error(`执行期部分导出未经过一次显式确认：${JSON.stringify(calls.export)}`);
}
// 用户在执行期失败明细中选择取消，不能创建 allowPartial 重试。
await secondDrawer.getByRole("button", { name: "导出所选", exact: true }).click();
await page.getByRole("dialog", { name: "确认导出 coredump", exact: true }).getByRole("button", { name: "确认", exact: true }).click();
const cancelPartial = page.getByRole("dialog", { name: "执行期发现不可用 Coredump", exact: true });
await cancelPartial.waitFor();
await cancelPartial.getByRole("button", { name: "取消", exact: true }).click();
await page.waitForTimeout(150);
if (calls.export.length !== 6 || calls.export.at(-1)?.allowPartial) throw new Error(`取消执行期部分导出仍发生重试：${JSON.stringify(calls.export)}`);
await browser.close();
console.log(`coredump UI 验收通过，截图：${screenshots}/coredump-desktop.png 与 ${screenshots}/coredump-mobile.png`);
