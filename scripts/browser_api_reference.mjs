// 内置 API 文档浏览器验收：catalog 来自真实后端，仅在浏览器层模拟读取，不执行示例接口。
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdir } from "node:fs/promises";

const imported = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = imported.default || imported;
const python = process.env.PYTHON_BIN || ".venv/bin/python";
const catalog = JSON.parse(execFileSync(
  python,
  ["-c", "import json; from camera_logs.main import create_app; from camera_logs.reference.catalog import catalog; print(json.dumps(catalog(create_app())))"],
  { encoding: "utf8", maxBuffer: 16 * 1024 * 1024 },
));
assert.ok(catalog.operations.length > 0, "接口目录必须包含操作");
assert.ok(catalog.operations.every(operation => typeof operation.pythonExample === "string" && operation.pythonExample.trim()),
  "每个 HTTP 和 WebSocket 操作都必须提供非空 Python 调用示例");
const screenshots = process.env.BROWSER_SCREENSHOTS || "output/playwright";
const browser = await chromium.launch({ headless: true, channel: "chrome" });

await mkdir(screenshots, { recursive: true });
try {
  for (const [width, height] of [[1440, 900], [390, 844], [320, 760]]) {
    let referenceRequests = 0;
    let adminMode = false;
    let activeServiceToken = false;
    const context = await browser.newContext({ viewport: { width, height } });
    await context.addInitScript(() => {
      Object.defineProperty(navigator, "clipboard", {
        configurable: true,
        value: { writeText: async text => { window.__apiReferenceCopiedText = text; } },
      });
    });
    await context.route("**/api/v1/**", async route => {
    if (new URL(route.request().url()).pathname === "/api/v1/announcements/latest") return route.fulfill({ contentType: "application/json", body: JSON.stringify({ item: null }) });
      const path = new URL(route.request().url()).pathname;
      if (path === "/api/v1/auth/me") {
        await route.fulfill({ contentType: "application/json", body: JSON.stringify({
          user: adminMode
            ? { id: "admin", username: "admin", displayName: "文档管理员", scopes: ["*"], resourceIds: null, isAdmin: true, mustChangePassword: false, hasActiveServiceToken: activeServiceToken }
            : { id: "fixture", username: "fixture", displayName: "文档验收", scopes: ["tasks:read"], resourceIds: null, isAdmin: false, mustChangePassword: false, hasActiveServiceToken: activeServiceToken },
        }) });
        return;
      }
      if (path === "/api/v1/api-reference") {
        referenceRequests += 1;
        if (referenceRequests === 1) {
          await route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ error: { message: "目录暂不可用" } }) });
          return;
        }
        await route.fulfill({ contentType: "application/json", body: JSON.stringify(catalog) });
        return;
      }
      if (path === "/api/v1/users/registration-requests")
        return route.fulfill({ contentType: "application/json", body: JSON.stringify({ items: [], total: 0, page: 1, pageSize: 1 }) });
      await route.fulfill({ contentType: "application/json", body: JSON.stringify({ items: [], total: 0, page: 1, pageSize: 20 }) });
    });
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.goto(`${process.env.BASE_URL || "http://127.0.0.1:5173"}/#resources`);
    await page.getByRole("tab", { name: "采集任务", exact: true }).waitFor();
    assert.equal(await page.getByRole("tab", { name: "API 文档", exact: true }).count(), 0, "未开通服务账号的普通用户不显示入口");
    await page.goto(`${process.env.BASE_URL || "http://127.0.0.1:5173"}/#api-reference`);
    await page.reload();
    await page.getByRole("tab", { name: "采集任务", exact: true }).waitFor();
    assert.equal(await page.getByRole("tab", { name: "API 文档", exact: true }).count(), 0);
    assert.equal(referenceRequests, 0, "普通用户不能通过直达哈希绕过入口资格");
    activeServiceToken = true;
    await page.reload();
    await page.getByRole("tab", { name: "API 文档", exact: true }).waitFor();
    assert.equal(await page.getByRole("tab", { name: "后台配置", exact: true }).count(), 0, "普通用户不应看到后台配置入口");
    assert.equal(await page.getByRole("tab", { name: "API 文档", exact: true }).count(), 1, "普通用户必须能访问 API 文档");
    adminMode = true;
    activeServiceToken = false;
    await page.reload();
    // reload 只等待文档加载；会话恢复异步完成后才会渲染管理员导航。
    await page.getByRole("tab", { name: "后台配置", exact: true }).waitFor();
    const administratorTabs = await page.getByRole("tablist", { name: "工作空间导航" }).getByRole("tab").allTextContents();
    const settingsIndex = administratorTabs.indexOf("后台配置");
    assert.notEqual(settingsIndex, -1, "管理员导航必须包含后台配置");
    assert.equal(administratorTabs[settingsIndex + 1], "API 文档", "管理员导航中 API 文档必须紧随后台配置");
    await page.screenshot({ path: `${screenshots}/api-reference-navigation-admin-${width}.png`, fullPage: true, animations: "disabled" });
    await page.getByRole("tab", { name: "API 文档", exact: true }).click();
    await page.getByRole("alert").waitFor();
    await page.getByRole("button", { name: "重试", exact: true }).click();
    await page.locator(".api-reference-grid").waitFor();
    assert.equal(referenceRequests, 2, "加载失败后必须仅重试接口目录读取");

    // 分类横向滚动条必须占用独立槽位，不能覆盖“全部接口”等分类文字。
    const groupMetrics = await page.locator(".api-groups").evaluate(element => {
      const groups = element.getBoundingClientRect();
      const first = element.querySelector("button");
      const last = element.querySelector("button:last-of-type");
      if (!first || !last) throw new Error("接口分类为空");
      const firstBounds = first.getBoundingClientRect();
      const scrollbarHeight = element.offsetHeight - element.clientHeight;
      return {
        clientWidth: element.clientWidth,
        scrollWidth: element.scrollWidth,
        scrollbarHeight,
        firstBottom: firstBounds.bottom - groups.top,
        reservedBottom: groups.height - 12,
        scrollLeft: element.scrollLeft,
      };
    });
    assert.ok(groupMetrics.firstBottom <= groupMetrics.reservedBottom + 1,
      `分类文字不能进入横向滚动条槽位：${JSON.stringify({ width, groupMetrics })}`);
    const groups = page.locator(".api-groups");
    await groups.evaluate(element => { element.scrollLeft = element.scrollWidth; });
    const finalGroupVisible = await groups.evaluate(element => {
      const groupBounds = element.getBoundingClientRect();
      const finalButton = element.querySelector("button:last-of-type")?.getBoundingClientRect();
      return Boolean(finalButton && finalButton.left >= groupBounds.left && finalButton.right <= groupBounds.right + 1);
    });
    assert.equal(finalGroupVisible, true, "横向滚动后末尾分类必须完整进入滚动容器视口");
    await groups.evaluate(element => { element.scrollLeft = 0; });
    const firstGroupVisible = await groups.evaluate(element => {
      const groupBounds = element.getBoundingClientRect();
      const firstButton = element.querySelector("button")?.getBoundingClientRect();
      return Boolean(firstButton && firstButton.left >= groupBounds.left && firstButton.right <= groupBounds.right + 1);
    });
    assert.equal(firstGroupVisible, true, "复位后全部接口必须完整进入滚动容器视口");
    await page.screenshot({ path: `${screenshots}/api-reference-directory-${width}.png`, fullPage: true, animations: "disabled" });

    const search = page.getByRole("searchbox", { name: "搜索接口目录" });
    await search.fill("resources");
    await page.locator(".api-operation-list > button").first().click();
    await page.locator(".parameter-row").first().waitFor();
    await page.locator(".api-code-section pre").nth(0).waitFor();
    await page.locator(".api-code-section pre").nth(1).waitFor();
    await page.getByRole("heading", { name: "Python 调用示例", exact: true }).waitFor();
    await page.locator(".api-guides").getByText("第三方鉴权", { exact: true }).waitFor();
    await page.waitForTimeout(350);
    const metrics = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      clientWidth: document.documentElement.clientWidth,
      codeBlocks: document.querySelectorAll(".api-code-section pre").length,
      parameters: document.querySelectorAll(".parameter-row").length,
      guides: document.querySelectorAll(".api-guides section").length,
      overflow: [...document.querySelectorAll('body *')].filter(element => {
        if (element.getBoundingClientRect().right <= document.documentElement.clientWidth + 1) return false;
        let parent = element.parentElement;
        while (parent && parent !== document.body) {
          if (getComputedStyle(parent).overflowX !== 'visible' && parent.getBoundingClientRect().right <= document.documentElement.clientWidth + 1) return false;
          parent = parent.parentElement;
        }
        return true;
      }).slice(0, 8).map(element => ({ tag: element.tagName, class: element.className, width: element.getBoundingClientRect().width })),
      roots: [...document.querySelectorAll('html,body,.workspace,.api-reference,.api-reference-grid,.api-guides,.api-operation-detail,.api-reference-intro')].map(e=>({class:e.className,sw:e.scrollWidth,cw:e.clientWidth,width:e.getBoundingClientRect().width,right:e.getBoundingClientRect().right})),
    }));
    await page.screenshot({ path: `${screenshots}/api-reference-${width}.png`, fullPage: true, animations: "disabled" });
    assert.ok(metrics.scrollWidth <= metrics.clientWidth + 1, `页面不应横向溢出：${JSON.stringify({ width, ...metrics })}`);
    assert.ok(metrics.parameters > 0, "资源目录必须展示查询参数");
    assert.equal(metrics.codeBlocks, 3, "详情必须展示请求、Python 和响应示例");
    assert.ok(metrics.guides > 1, "详情页必须展示接入指南");
    await page.getByRole("heading", { name: "响应字段", exact: true }).waitFor();
    assert.ok(await page.locator(".response-contract").getByText("items[].id", { exact: true }).count(),
      "页码列表必须展开显示嵌套响应字段");
    const pythonSection = page.locator(".python-code-section");
    const httpPythonExample = await pythonSection.locator("pre").innerText();
    assert.ok(httpPythonExample.includes("requests"), "HTTP Python 示例必须使用 requests");
    assert.ok(httpPythonExample.includes("http://127.0.0.1:8000"), "HTTP Python 示例必须保留本机回退地址");
    await page.getByRole("button", { name: "复制 Python 调用示例" }).click();
    assert.equal(await page.evaluate(() => window.__apiReferenceCopiedText), httpPythonExample,
      "复制按钮必须写入当前 Python 示例文本");
    const pythonNote = await pythonSection.locator(".python-example-note").innerText();
    assert.ok(pythonNote.includes("pip install requests") && pythonNote.includes("占位值") && pythonNote.includes("不会发起请求"), "HTTP Python 区域必须说明依赖、占位值与只读行为");
    await search.fill("/logs");
    await page.locator(".api-operation-list > button").filter({ has: page.locator(".http-method.ws") }).click();
    const realtimeExample = await page.locator(".api-code-section pre").first().innerText();
    assert.ok(realtimeExample.includes("ws://"), "HTTP 实时示例必须支持 ws");
    assert.ok(realtimeExample.includes("wss://"), "HTTPS 实时示例必须支持 wss");
    const service = new URL(page.url());
    assert.ok(realtimeExample.includes(`${service.protocol === "https:" ? "wss:" : "ws:"}//${service.host}/api/v1/tasks/`), "当前部署示例必须保留协议和端口");
    const websocketPythonExample = await pythonSection.locator("pre").innerText();
    assert.ok(websocketPythonExample.includes("websocket"), "WebSocket Python 示例必须使用 WebSocket 客户端");
    assert.ok(websocketPythonExample.includes("http://127.0.0.1:8000"), "WebSocket Python 示例必须保留本机回退地址");
    const websocketNote = await pythonSection.locator(".python-example-note").innerText();
    assert.ok(websocketNote.includes("pip install websockets"), "WebSocket Python 区域必须说明 websockets 安装方式");
    await page.getByRole("heading", { name: "消息类型", exact: true }).waitFor();
    assert.ok(await page.locator(".response-contract").getByText("fileId", { exact: true }).count(),
      "WebSocket 文档必须展示 data 帧字段");
    assert.ok(await page.locator(".response-contract").getByText(/4408/).count(),
      "WebSocket 文档必须展示实际关闭码");
    await search.fill("coredumps/{identifier}/content");
    await page.locator(".api-operation-list > button").filter({ hasText: "下载单个Coredump文件" }).click();
    await page.getByRole("heading", { name: "错误响应", exact: true }).waitFor();
    assert.ok(await page.locator(".response-contract").getByText("Content-Range", { exact: true }).count(),
      "二进制下载必须展示范围响应头");
    assert.ok(await page.locator(".response-contract").getByText("409", { exact: true }).count(),
      "稳定源不可用必须展示 409 语义");
    await page.screenshot({ path: `${screenshots}/api-reference-${width}.png`, fullPage: true, animations: "disabled" });
    assert.deepEqual(errors, []);
    await context.close();
  }
  console.log(JSON.stringify({ passed: true, screenshots: `${screenshots}/api-reference-{1440,390,320}.png`, catalogOperations: catalog.operations.length }));
} finally {
  await browser.close();
}
