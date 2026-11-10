// 资源身份筛选浏览器验收：全部 API 路由由本地 mock 响应，校验页面与查询参数同步。
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { isDeepStrictEqual } from "node:util";

const imported = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = imported.default || imported;
const screenshots = process.env.BROWSER_SCREENSHOTS || "output/playwright";
const baseUrl = process.env.BASE_URL || "http://127.0.0.1:5173";
const browser = await chromium.launch({ headless: true, channel: "chrome" });
const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const requests = [];
// 默认刻意慢于旧100ms等待，持续覆盖请求发出与列表真正更新之间的竞态。
const responseDelayMs = Number(process.env.RESOURCE_RESPONSE_DELAY_MS || 600);
const resources = Array.from({ length: 25 }, (_, index) => ({
  id: `resource-${index + 1}`,
  name: index === 20 ? "边缘入口" : `设备资源 ${index + 1}`,
  kind: index % 2 ? "SERIAL_SERVER" : "HIKVISION_NETWORK",
  ip: `192.0.2.${index + 1}`,
  model: index === 20 ? "DS-2CD2047G2" : index % 2 ? "串口网关" : "DS-2CD1023G0",
  subSerialNumber: index === 20 ? "SN-EDGE-2047" : `SN-${String(index + 1).padStart(3, "0")}`,
  createdBy: index === 20 ? "creator-b" : "creator-a",
  createdByName: index === 20 ? "乙创建者" : "甲创建者",
  // 仅边缘入口带有文件，用于验证目录聚合标识和筛选，而不是向每行另发文件查询。
  hasCoredumps: index === 20,
  deletedAt: index === 22 ? "2026-09-14T00:00:00Z" : null,
  version: 1,
}));

async function json(route, body, status = 200) {
  await route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
}

function filtered(url) {
  const search = url.searchParams.get("search") || "";
  const model = url.searchParams.get("model") || "";
  const serial = url.searchParams.get("subSerialNumber") || "";
  const kind = url.searchParams.get("kind") || "";
  const createdBy = url.searchParams.get("createdBy") || "";
  const hasCoredumps = url.searchParams.get("hasCoredumps");
  const includeDeleted = url.searchParams.get("includeDeleted") === "true";
  return resources.filter(resource =>
    (!search || `${resource.name} ${resource.ip}`.includes(search)) &&
    (!model || resource.model.includes(model)) &&
    (!serial || resource.subSerialNumber.includes(serial)) &&
    (!kind || resource.kind === kind) &&
    (!createdBy || resource.createdBy === createdBy) &&
    (hasCoredumps === null || Boolean(resource.hasCoredumps) === (hasCoredumps === "true")) &&
    (includeDeleted || !resource.deletedAt),
  );
}

await context.route("**/api/v1/**", async route => {
    if (new URL(route.request().url()).pathname === "/api/v1/announcements/latest") return route.fulfill({ contentType: "application/json", body: JSON.stringify({ item: null }) });
  const request = route.request();
  const url = new URL(request.url());
  const { pathname } = url;
  if (request.method() === "GET" && pathname === "/api/v1/auth/me") return json(route, { user: {
    id: "administrator", username: "administrator", displayName: "模拟管理员", isAdmin: true,
    enabled: true, mustChangePassword: false,
    scopes: ["tasks:read", "resources:read", "resources:write", "resources:create", "tasks:control"],
  } });
  if (request.method() === "GET" && pathname === "/api/v1/resources") {
    requests.push(Object.fromEntries(url.searchParams));
    const page = Number(url.searchParams.get("page") || "1");
    const pageSize = Number(url.searchParams.get("pageSize") || "20");
    const items = filtered(url);
    if (responseDelayMs > 0) await new Promise(resolve => setTimeout(resolve, responseDelayMs));
    return json(route, { items: items.slice((page - 1) * pageSize, page * pageSize), total: items.length, page, pageSize });
  }
  if (request.method() === "GET" && pathname === "/api/v1/resources/resource-21/coredumps") return json(route, {
    items: [{ id: "coredump-21", resourceId: "resource-21", nodeId: "mock-node", name: "core.21", size: 1024,
      receivedAt: "2026-09-17T00:00:00Z", status: "FROZEN" }], total: 1, page: 1, pageSize: 50,
  });
  if (request.method() === "GET" && pathname === "/api/v1/users/creators") return json(route, {
    items: [
      { id: "creator-a", username: "creator-a", displayName: "甲创建者" },
      { id: "creator-b", username: "creator-b", displayName: "乙创建者" },
    ], total: 2, page: 1, pageSize: 20,
  });
  if (request.method() === "GET" && ["/api/v1/tasks", "/api/v1/command-templates", "/api/v1/nodes"].includes(pathname))
    return json(route, { items: [], total: 0, page: 1, pageSize: 20 });
  if (request.method() === "GET" && pathname === "/api/v1/platform-settings") return json(route, { retentionDays: 7, version: 1 });
  if (request.method() === "GET" && pathname === "/api/v1/users/registration-requests") return route.fulfill({ contentType: "application/json", body: JSON.stringify({ items: [], total: 0, page: 1, pageSize: 1 }) });
  throw new Error(`未模拟接口：${request.method()} ${pathname}`);
});

const page = await context.newPage();
page.setDefaultTimeout(12_000);
const errors = [];
page.on("pageerror", error => errors.push(error.message));
page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });

async function latestRequest(expected) {
  const deadline = Date.now() + 12_000;
  while (!isDeepStrictEqual(requests.at(-1), expected) && Date.now() < deadline)
    await new Promise(resolve => setTimeout(resolve, 20));
  assert.deepEqual(requests.at(-1), expected);
  const url = new URL(`/api/v1/resources?${new URLSearchParams(expected)}`, baseUrl);
  const currentPage = Number(expected.page || 1), size = Number(expected.pageSize || 20);
  const expectedIps = filtered(url).slice((currentPage - 1) * size, currentPage * size).map(item => item.ip);
  // 请求参数正确不等于页面已经刷新；同时确认目标行与加载遮罩完成。
  await page.waitForFunction(ips => {
    const table = document.querySelector(".resource-table");
    if (!table || [...table.querySelectorAll(".el-loading-mask")].some(mask => mask.getBoundingClientRect().height > 0)) return false;
    const actual = [...table.querySelectorAll(".resource-ip")].map(cell => cell.textContent.trim());
    return JSON.stringify(actual) === JSON.stringify(ips);
  }, expectedIps);
}

async function clickFilter(expected) {
  await page.getByRole("button", { name: "筛选", exact: true }).click();
  await latestRequest(expected);
}

async function assertToolbarGeometry(width, collapsed = false) {
  const collapseButton = page.getByRole("button", { name: collapsed ? "折叠导航栏" : "展开导航栏", exact: true });
  if (await collapseButton.count()) await collapseButton.click();
  await page.waitForTimeout(120);
  const controls = await page.locator(".resource-toolbar [aria-label], .resource-toolbar .el-checkbox, .resource-toolbar .el-button").evaluateAll(elements =>
    elements.map(element => {
      const rect = element.getBoundingClientRect();
      return {
        label: element.getAttribute("aria-label") || element.textContent?.trim() || element.className,
        left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom,
        clipped: element.scrollWidth > element.clientWidth + 1 || element.scrollHeight > element.clientHeight + 1,
      };
    }).filter(rect => rect.right > rect.left && rect.bottom > rect.top),
  );
  for (const control of controls)
    assert.equal(control.clipped, false, `${width}px${collapsed ? " 折叠侧栏" : ""}控件内部文字被裁剪：${control.label}`);
  for (let index = 0; index < controls.length; index += 1) {
    for (let other = index + 1; other < controls.length; other += 1) {
      const first = controls[index], second = controls[other];
      const overlaps = first.left < second.right && second.left < first.right && first.top < second.bottom && second.top < first.bottom;
      assert.equal(overlaps, false, `${width}px${collapsed ? " 折叠侧栏" : ""}工具栏控件重叠：${first.label} / ${second.label}`);
    }
  }
  const geometry = await page.evaluate(() => ({ scrollWidth: document.documentElement.scrollWidth, clientWidth: window.innerWidth }));
  assert.ok(geometry.scrollWidth <= geometry.clientWidth + 1, `${width}px 不得横向溢出：${JSON.stringify(geometry)}`);
}

try {
  await mkdir(screenshots, { recursive: true });
  await page.goto(`${baseUrl.replace(/\/$/, "")}/#resources`, { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "设备资源", exact: true }).waitFor();
  await latestRequest({ page: "1", pageSize: "20" });

  await page.getByLabel("搜索资源", { exact: true }).fill("边缘");
  await page.getByLabel("搜索资源", { exact: true }).press("Enter");
  await latestRequest({ page: "1", pageSize: "20", search: "边缘" });
  await page.getByRole("row").filter({ hasText: "边缘入口" }).waitFor();

  await page.getByLabel("设备型号", { exact: true }).fill("DS-2CD2047");
  await page.getByLabel("设备型号", { exact: true }).press("Enter");
  await latestRequest({ page: "1", pageSize: "20", search: "边缘", model: "DS-2CD2047" });
  await page.getByLabel("设备序列号", { exact: true }).fill("SN-EDGE");
  await clickFilter({ page: "1", pageSize: "20", search: "边缘", model: "DS-2CD2047", subSerialNumber: "SN-EDGE" });

  const modelInput = page.getByLabel("设备型号", { exact: true });
  const modelControl = modelInput.locator("xpath=ancestor::div[contains(@class, 'el-input')][1]");
  await modelControl.hover();
  await modelControl.locator(".el-input__clear").click();
  await latestRequest({ page: "1", pageSize: "20", search: "边缘", subSerialNumber: "SN-EDGE" });
  assert.equal(await modelInput.inputValue(), "", "清除型号必须保留其余筛选条件");

  const kindSelect = page.locator(".resource-toolbar .el-select").first();
  await kindSelect.click();
  await page.getByRole("option", { name: "海康网络设备", exact: true }).click();
  await latestRequest({ page: "1", pageSize: "20", search: "边缘", subSerialNumber: "SN-EDGE", kind: "HIKVISION_NETWORK" });
  await page.getByText("包含已删除资源", { exact: true }).click();
  await latestRequest({ page: "1", pageSize: "20", search: "边缘", subSerialNumber: "SN-EDGE", kind: "HIKVISION_NETWORK", includeDeleted: "true" });

  const creatorSelect = page.locator(".resource-toolbar .creator-filter .el-select");
  await creatorSelect.click();
  await page.getByRole("option", { name: /乙创建者 · creator-b/ }).click();
  await latestRequest({ page: "1", pageSize: "20", search: "边缘", subSerialNumber: "SN-EDGE", kind: "HIKVISION_NETWORK", includeDeleted: "true", createdBy: "creator-b" });
  await page.getByText("边缘入口", { exact: true }).waitFor();

  await page.getByLabel("搜索资源", { exact: true }).fill("");
  await page.getByLabel("设备序列号", { exact: true }).fill("");
  await page.getByLabel("设备型号", { exact: true }).fill("");
  await kindSelect.hover();
  await kindSelect.locator(".el-select__clear").click();
  await page.getByText("包含已删除资源", { exact: true }).click();
  await creatorSelect.hover();
  await creatorSelect.locator(".el-select__clear").click();
  await clickFilter({ page: "1", pageSize: "20" });

  // Element Plus 同时为输入框和打开后的 listbox 标记 aria-label，限定 combobox 避免严格定位歧义。
  const coredumpSelect = page.getByRole("combobox", { name: "按 coredump 文件筛选", exact: true });
  // 输入框被选中标签覆盖；点击组件容器与既有资源类型筛选的交互路径一致。
  const coredumpControl = coredumpSelect.locator("xpath=ancestor::div[contains(concat(' ', normalize-space(@class), ' '), ' el-select ')][1]");
  await coredumpControl.click();
  await page.getByRole("option", { name: "存在文件", exact: true }).click();
  await latestRequest({ page: "1", pageSize: "20", hasCoredumps: "true" });
  const coredumpRow = page.getByRole("row").filter({ hasText: "边缘入口" });
  await coredumpRow.waitFor();
  const coredumpButton = coredumpRow.getByRole("button", { name: "查看 coredump 文件，当前存在文件", exact: true });
  const coredumpDot = coredumpRow.locator(".coredump-presence-dot");
  assert.equal(await coredumpDot.count(), 1, "存在 coredump 的资源必须显示红点");
  const [dotBox, actionCellBox] = await Promise.all([
    coredumpDot.boundingBox(),
    coredumpButton.locator("xpath=ancestor::td[1]").boundingBox(),
  ]);
  assert.ok(dotBox && actionCellBox, "红点及操作单元格必须可见");
  assert.equal(dotBox.width, 8, "红点宽度必须固定为 8px");
  assert.equal(dotBox.height, 8, "红点高度必须固定为 8px");
  assert.ok(dotBox.x >= actionCellBox.x && dotBox.y >= actionCellBox.y && dotBox.x + dotBox.width <= actionCellBox.x + actionCellBox.width && dotBox.y + dotBox.height <= actionCellBox.y + actionCellBox.height, "红点必须完整位于操作单元格内");
  await coredumpButton.click();
  const coredumpDrawer = page.getByRole("dialog", { name: /边缘入口.*Coredump 文件/ });
  await coredumpDrawer.waitFor();
  await coredumpDrawer.getByRole("button", { name: "关闭", exact: true }).click();
  await coredumpDrawer.waitFor({ state: "detached" });
  assert.equal(await coredumpRow.locator(".coredump-presence-dot").count(), 1, "打开 coredump 列表不能清除存在提示");

  await coredumpControl.click();
  await page.getByRole("option", { name: "无文件", exact: true }).click();
  await latestRequest({ page: "1", pageSize: "20", hasCoredumps: "false" });
  assert.equal(await page.locator(".resource-table .coredump-presence-dot").count(), 0, "不存在筛选结果不得显示 coredump 红点");
  await coredumpControl.hover();
  await coredumpControl.locator(".el-select__clear").click();
  await latestRequest({ page: "1", pageSize: "20" });

  await page.locator(".el-pagination .btn-next:not([disabled])").click();
  await latestRequest({ page: "2", pageSize: "20" });
  for (const name of ["边缘入口", "设备资源 22"]) {
    const row = page.locator(".resource-table .el-table__row").filter({
      has: page.locator(".resource-identity strong", { hasText: name }),
    });
    await row.locator(".el-checkbox__input").click();
    await row.locator(".el-checkbox__input.is-checked").waitFor();
    assert.equal(await row.getByRole("checkbox").isChecked(), true, `${name}应保持选中`);
  }
  assert.equal(await page.locator(".resource-table .el-checkbox__input.is-checked").count(), 2, "第二页应保留多选状态");
  const batchDelete = page.getByRole("button", { name: /删除已选/ });
  assert.equal(await batchDelete.isDisabled(), false, "第二页选中资源后批量删除按钮必须可用");
  assert.equal(await page.locator(".bulk-delete-result").count(), 0, "未提交删除时不得展示过期批量结果");
  await page.getByLabel("设备型号", { exact: true }).fill("DS-2CD2047");
  await page.getByLabel("设备型号", { exact: true }).press("Enter");
  await latestRequest({ page: "1", pageSize: "20", model: "DS-2CD2047" });
  assert.equal(await page.locator(".resource-table .el-checkbox__input.is-checked").count(), 0, "筛选回第一页必须清空多选");
  assert.equal(await batchDelete.isDisabled(), true, "筛选清空多选后批量删除按钮必须禁用");
  assert.equal(await page.locator(".bulk-delete-result").count(), 0, "筛选后不得残留批量删除结果");

  for (const width of [1920, 1440, 1024, 390, 320]) {
    await page.setViewportSize({ width, height: 844 });
    await assertToolbarGeometry(width);
    await page.screenshot({ path: `${screenshots}/resource-identity-filters-${width}.png`, fullPage: true, animations: "disabled" });
  }
  for (const width of [1920, 1440, 1024]) {
    await page.setViewportSize({ width, height: 844 });
    await assertToolbarGeometry(width, true);
    await page.screenshot({ path: `${screenshots}/resource-identity-filters-${width}-sidebar-collapsed.png`, fullPage: true, animations: "disabled" });
  }
  assert.deepEqual(errors, []);
  console.log(JSON.stringify({ passed: true, requests: requests.length, screenshots: `${screenshots}/resource-identity-filters-{1920,1440,1024,390,320}.png` }));
} finally {
  await context.close();
  await browser.close();
}
