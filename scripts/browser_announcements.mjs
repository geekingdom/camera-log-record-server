// 公告浏览器验收：摘要详情分离、已知不回退、草稿定时、Markdown安全及身份切换清理。
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { dashboardFixture } from "./dashboard_fixture.mjs";

const imported = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { chromium } = imported.default || imported;
const baseUrl = process.env.BASE_URL || "http://127.0.0.1:5173";
const screenshots = process.env.BROWSER_SCREENSHOTS || "output/playwright";
const widths = (process.env.BROWSER_ANNOUNCEMENT_WIDTHS || "1440,390,320")
  .split(",")
  .map(Number);
const stamp = "2026-11-09T08:00:00.000Z";
const records = new Map([
  [
    "published-new",
    {
      id: "published-new",
      title: "最新公告",
      body: `# 最新公告\n\n${Array.from({ length: 48 }, (_, index) => `第 ${index + 1} 段公告正文用于验证长内容只在正文区域滚动。`).join("\n\n")}`,
      publishAt: "2026-11-09T07:00:00.000Z",
      createdAt: stamp,
      updatedAt: stamp,
      createdBy: "admin",
      version: 1,
    },
  ],
  [
    "published-old",
    {
      id: "published-old",
      title: "历史公告",
      body: "# 历史正文",
      publishAt: "2026-11-08T07:00:00.000Z",
      createdAt: stamp,
      updatedAt: stamp,
      createdBy: "admin",
      version: 1,
    },
  ],
  [
    "draft",
    {
      id: "draft",
      title: "草稿公告",
      body: "草稿正文",
      publishAt: null,
      createdAt: stamp,
      updatedAt: stamp,
      createdBy: "admin",
      version: 1,
    },
  ],
  [
    "scheduled",
    {
      id: "scheduled",
      title: "定时公告",
      body: "定时正文",
      publishAt: "2026-11-10T07:00:00.000Z",
      createdAt: stamp,
      updatedAt: stamp,
      createdBy: "admin",
      version: 1,
    },
  ],
]);
const acknowledged = new Set();
const detailRequests = [];
const imageUploads = [];
const announcementPatches = [];
let currentUser = {
  id: "admin",
  username: "admin",
  displayName: "管理员",
  isAdmin: true,
  enabled: true,
  mustChangePassword: false,
  scopes: ["*"],
};
function summary(item) {
  const { body, ...value } = item;
  return {
    ...value,
    state:
      item.publishAt === null
        ? "DRAFT"
        : item.id === "scheduled"
          ? "SCHEDULED"
          : "PUBLISHED",
    acknowledged: acknowledged.has(`${currentUser.id}:${item.id}`),
  };
}
function visible(item) {
  return item.publishAt && item.id !== "scheduled";
}
function json(route, body, status = 200) {
  return route.fulfill({
    status,
    contentType: "application/json",
    body: JSON.stringify(body),
  });
}
async function assertDiagramText(diagrams, expected, context) {
  await diagrams.first().waitFor({ timeout: 20_000 });
  await diagrams.nth(3).waitFor({ timeout: 20_000 });
  await assert.equal(
    await diagrams.count(),
    4,
    `${context}必须渲染架构流程图、时序图、类图与状态图四个SVG`,
  );
  const text = (await diagrams.locator("text").allTextContents()).join(" ");
  for (const value of expected)
    assert.ok(text.includes(value), `${context}图表必须保留可见文字：${value}`);
}

const browser = await chromium.launch({ headless: true, channel: "chrome" });
try {
  await mkdir(screenshots, { recursive: true });
  for (const width of widths) {
    acknowledged.clear();
    imageUploads.length = 0;
    announcementPatches.length = 0;
    currentUser = {
      id: "admin",
      username: "admin",
      displayName: "管理员",
      isAdmin: true,
      enabled: true,
      mustChangePassword: false,
      scopes: ["*"],
    };
    const height = width === 1440 ? 900 : 844;
    const context = await browser.newContext({ viewport: { width, height } });
    await context.addInitScript(() =>
      sessionStorage.setItem("camera-log-record-token", "announcement-browser"),
    );
    await context.route("**/api/v1/**", async (route) => {
      const request = route.request();
      const url = new URL(request.url());
      const path = url.pathname;
      const method = request.method();
      if (method === "GET" && path === "/api/v1/auth/me")
        return json(route, { user: currentUser });
      if (method === "GET" && path === "/api/v1/dashboard")
        return json(
          route,
          dashboardFixture(undefined, 7, currentUser.isAdmin, true),
        );
      if (method === "GET" && path === "/api/v1/announcements/latest") {
        const item = records.get("published-new");
        return json(route, { item: { ...item, ...summary(item) } });
      }
      if (method === "GET" && path === "/api/v1/announcements") {
        const source =
          url.searchParams.get("manage") === "true"
            ? [...records.values()]
            : [...records.values()].filter(visible);
        return json(route, {
          items: source.map(summary),
          total: source.length,
          page: 1,
          pageSize: 20,
        });
      }
      const identifier = path.match(/^\/api\/v1\/announcements\/([^/]+)$/)?.[1];
      if (method === "GET" && identifier) {
        detailRequests.push(identifier);
        const item = records.get(identifier);
        return item
          ? json(route, { ...item, ...summary(item) })
          : json(route, { detail: "不存在" }, 404);
      }
      const ack = path.match(
        /^\/api\/v1\/announcements\/([^/]+)\/acknowledge$/,
      )?.[1];
      if (method === "POST" && ack) {
        acknowledged.add(`${currentUser.id}:${ack}`);
        const item = records.get(ack);
        return json(route, { ...item, ...summary(item) });
      }
      if (method === "POST" && path === "/api/v1/announcements") {
        const payload = request.postDataJSON();
        if (payload.title === "迟到保存")
          await new Promise((resolve) => setTimeout(resolve, 250));
        const id = `created-${records.size}`;
        const item = {
          id,
          ...payload,
          createdAt: stamp,
          updatedAt: stamp,
          createdBy: currentUser.id,
          version: 1,
        };
        records.set(id, item);
        return json(route, { ...item, ...summary(item) }, 201);
      }
      if (method === "POST" && path === "/api/v1/announcement-images") {
        const payload = request.postDataJSON();
        imageUploads.push(payload);
        assert.ok(!payload.data.startsWith("data:"), "上传图片不得携带 Data URL 前缀");
        assert.equal(Buffer.from(payload.data, "base64").length, 1_048_576, "上传图片必须保留原始1MiB字节");
        return json(route, { id: "uploaded-image", url: "/api/v1/announcement-images/uploaded-image", mime: payload.mime, size: 1_048_576 }, 201);
      }
      if (method === "GET" && path === "/api/v1/announcement-images/uploaded-image") {
        return route.fulfill({ status: 200, contentType: "image/png", body: Buffer.from("89504e470d0a1a0a", "hex") });
      }
      if (method === "PATCH" && identifier) {
        const item = records.get(identifier);
        const payload = request.postDataJSON();
        announcementPatches.push({ identifier, payload });
        Object.assign(item, payload, {
          version: item.version + 1,
          updatedAt: stamp,
        });
        return json(route, { ...item, ...summary(item) });
      }
      if (
        method === "GET" &&
        [
          "/api/v1/resources",
          "/api/v1/tasks",
          "/api/v1/command-templates",
          "/api/v1/nodes",
          "/api/v1/users/creators",
        ].includes(path)
      )
        return json(route, { items: [], total: 0, page: 1, pageSize: 20 });
      if (method === "GET" && path === "/api/v1/api-reference")
        return json(route, { operations: [], generatedAt: stamp });
      if (method === "GET" && path === "/api/v1/users/registration-requests")
        return json(route, { items: [], total: 0, page: 1, pageSize: 1 });
      throw new Error(`未模拟接口：${method} ${path}`);
    });
    const page = await context.newPage();
    const errors = [];
    page.setDefaultTimeout(8_000);
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("console", (message) => {
      if (message.type() === "error") errors.push(message.text());
    });
    console.log(`公告浏览器 ${width}: 登录`);
    await page.goto(`${baseUrl.replace(/\/$/, "")}/#dashboard`, {
      waitUntil: "networkidle",
    });
    console.log(`公告浏览器 ${width}: 最新公告`);
    const detailDialog = page.locator(".announcement-detail-dialog");
    await detailDialog.waitFor();
    await page.locator(".announcement-prose .announcement-content p").first().waitFor();
    const proseMetrics = await page.locator(".announcement-prose").evaluate((element) => ({
      clientHeight: element.clientHeight,
      maxHeight: getComputedStyle(element).maxHeight,
      scrollHeight: element.scrollHeight,
    }));
    assert.equal(
      proseMetrics.scrollHeight > proseMetrics.clientHeight,
      true,
      "长公告正文必须在独立正文区域滚动",
    );
    const dialogBox = await detailDialog.boundingBox();
    const acknowledgementBox = await page
      .getByRole("button", { name: "我已知晓", exact: true })
      .boundingBox();
    assert.ok(
      dialogBox && dialogBox.y >= 0 && dialogBox.y + dialogBox.height <= height,
      `${width}px 详情窗超出视口`,
    );
    assert.ok(
      acknowledgementBox &&
        acknowledgementBox.y >= 0 &&
        acknowledgementBox.y + acknowledgementBox.height <= height,
      `${width}px 已知按钮超出视口`,
    );
    await page.getByRole("button", { name: "我已知晓", exact: true }).click();
    await detailDialog.waitFor({ state: "hidden" });
    await page.reload({ waitUntil: "networkidle" });
    assert.equal(
      await page.locator(".announcement-detail-dialog").isVisible(),
      false,
      "已知最新公告重新加载不能回退到历史未读",
    );
    await page.getByRole("button", { name: "历史公告", exact: true }).click();
    console.log(`公告浏览器 ${width}: 历史列表`);
    await page.getByRole("dialog", { name: "历史公告" }).waitFor();
    const historyRow = page
      .locator(".el-table__body-wrapper tr")
      .filter({ hasText: "历史公告" });
    await historyRow.click();
    await page.getByText("历史正文", { exact: true }).waitFor();
    assert.ok(
      detailRequests.includes("published-old"),
      "点历史摘要必须单独请求公告详情",
    );
    await page
      .getByRole("button", { name: "关闭", exact: true })
      .last()
      .click();
    await page.locator(".el-switch").click();
    const publishedRow = page
      .locator(".el-table__body-wrapper tr")
      .filter({ hasText: "最新公告" });
    await publishedRow.getByRole("button", { name: "编辑", exact: true }).click();
    await page.getByRole("dialog", { name: "编辑公告" }).waitFor();
    assert.equal(
      await page.getByRole("radio", { name: /立即发布/ }).isChecked(),
      true,
      "编辑已发布公告必须显示立即发布，而非把原发布时间误作未来定时",
    );
    const publishedEditor = page.getByRole("dialog", { name: "编辑公告" });
    await publishedEditor.getByRole("button", { name: "保存公告", exact: true }).click();
    await publishedEditor.waitFor({ state: "hidden" });
    const publishedPatch = announcementPatches.find(
      (patch) => patch.identifier === "published-new",
    );
    assert.equal(
      publishedPatch?.payload.publishAt,
      "2026-11-09T07:00:00.000Z",
      "编辑已发布公告后保存必须保留原发布时间，不能重排为新的最新公告",
    );
    assert.equal(
      records.get("published-new")?.publishAt,
      "2026-11-09T07:00:00.000Z",
      "已发布公告保存后存储的发布时间必须保持不变",
    );
    assert.equal(
      acknowledged.has(`${currentUser.id}:published-new`),
      true,
      "已知状态不能因纯编辑已发布公告而丢失",
    );
    assert.equal(
      await page.locator(".el-table__body-wrapper tr").first().innerText().then((text) => text.includes("最新公告")),
      true,
      "纯编辑已发布公告后列表排序位置必须保持不变",
    );
    const scheduledRow = page
      .locator(".el-table__body-wrapper tr")
      .filter({ hasText: "定时公告" });
    await scheduledRow.getByRole("button", { name: "编辑", exact: true }).click();
    await page.getByRole("dialog", { name: "编辑公告" }).waitFor();
    assert.equal(
      await page.getByRole("radio", { name: /定时发布/ }).isChecked(),
      true,
      "编辑未来公告必须保留定时发布方式",
    );
    await page.getByRole("button", { name: "取消", exact: true }).click();
    await page.getByText("草稿公告", { exact: true }).waitFor();
    const draftRow = page
      .locator(".el-table__body-wrapper tr")
      .filter({ hasText: "草稿公告" });
    await draftRow.getByRole("button", { name: "编辑", exact: true }).click();
    await page.getByRole("dialog", { name: "编辑公告" }).waitFor();
    assert.equal(
      await page.getByLabel("公告Markdown正文", { exact: true }).inputValue(),
      "草稿正文",
      "编辑摘要必须先取回正文",
    );
    await page.getByRole("button", { name: "取消", exact: true }).click();
    await page.getByRole("button", { name: "新增公告", exact: true }).click();
    console.log(`公告浏览器 ${width}: 编辑器`);
    await page.getByRole("dialog", { name: "新增公告" }).waitFor();
    await page.locator(".announcement-editor-workbench").waitFor();
    assert.equal(
      await page
        .locator(".announcement-editor-workbench .announcement-editor-status")
        .count(),
      1,
      "编辑器必须提供独立的发布状态区",
    );
    assert.equal(
      await page
        .locator(".announcement-editor-workbench .announcement-preview-empty")
        .isVisible(),
      true,
      "空正文时预览区域必须提供可读空态",
    );
    await page.getByLabel("公告标题", { exact: true }).fill("安全预览");
    const tree =
      "main.py integ <creator> <jsfile>\n└─ main.py: init_run_log（建日志目录）→ init_test_db_table\n  └─ FuncTest(creator, jsfile) #AppBase子类\n    ├─ Init()\n    └─ _exit_tesing()\n      └─ complete_run()\n        ├─ persist_result()\n        ├─ notify_creator()\n        └─ cleanup_context()\n          └─ done";
    const source = `# 安全\n\n<img src=x onerror=alert(1)>\n\n调用链（普通正文）\n${tree}\n\n\`\`\`css\n${tree}\n\`\`\`\n\n\`\`\`mermaid\nflowchart TB\n subgraph Entry["入口层"]\n main["main.py（245 行）<br/>10 个 main_* 分发函数<br/>init_run_log / init_test_db_table / stop_work"]\n integ[integ]\n capa[capa]\n end\n subgraph Framework["应用框架层"]\n AppBase["AppBase.py（1487 行）<br/>任务生命周期 / Excel 装载 / 落库 / XML"]\n TCB["TestCase.py（886 行）<br/>Run/Before/Action/After/FeedBack"]\n end\n main --> integ & capa --> AppBase\n AppBase --> TCB\n TCB --> MTD["mtd_integ_com"] --> TC["tc_* 用例类"]\n\`\`\`\n\n\`\`\`mermaid\nsequenceDiagram\n 用户->>平台: 查看公告\n 平台-->>用户: 已读取\n\`\`\`\n\n\`\`\`mermaid\nclassDiagram\n class AppBase {\n +Init()\n +run()\n }\n class FuncTest\n AppBase <|-- FuncTest\n\`\`\`\n\n\`\`\`mermaid\nstateDiagram-v2\n [*] --> 空闲\n 空闲 --> 发布中: 保存\n 发布中 --> 已发布\n\`\`\``;
    await page
      .locator('input[type="file"][accept*="markdown"]')
      .setInputFiles({
        name: "safe.md",
        mimeType: "text/markdown",
        buffer: Buffer.from(source),
      });
    assert.equal(
      await page.locator(".announcement-content img[onerror]").count(),
      0,
      "Markdown HTML事件属性必须清除",
    );
    const editorPreview = page.locator(
      ".announcement-preview-content .announcement-content",
    );
    const editorDiagrams = editorPreview.locator("svg");
    await assertDiagramText(
      editorDiagrams,
      ["入口层", "AppBase", "用户", "平台", "FuncTest", "空闲", "已发布"],
      "编辑预览",
    );
    assert.ok(
      (await editorPreview.innerText()).includes("<img src=x onerror=alert(1)>"),
      "未知 HTML 标签必须以安全文本显示，不能被静默吞掉",
    );
    const plainLayout = await editorPreview
      .locator("p")
      .filter({ hasText: "main.py integ" })
      .evaluate((element) => ({
        whiteSpace: getComputedStyle(element).whiteSpace,
        text: element.innerText,
      }));
    assert.equal(
      plainLayout.whiteSpace,
      "pre-wrap",
      "普通正文必须保留换行与缩进",
    );
    assert.ok(
      plainLayout.text.includes("<creator> <jsfile>"),
      "普通正文不得吞掉尖括号参数",
    );
    assert.equal(
      plainLayout.text.trimEnd().split("\n").length,
      11,
      "普通正文标题与十行调用链必须保留全部换行",
    );
    const codeLayout = await editorPreview
      .locator("pre")
      .evaluate((element) => ({
        whiteSpace: getComputedStyle(element).whiteSpace,
        text: element.textContent,
      }));
    assert.equal(
      codeLayout.whiteSpace,
      "pre-wrap",
      "围栏代码必须保留缩进并自动折行",
    );
    assert.ok(
      codeLayout.text.includes("<creator> <jsfile>"),
      "围栏代码不得吞掉尖括号参数",
    );
    assert.equal(
      codeLayout.text.trimEnd().split("\n").length,
      10,
      "围栏代码调用链必须保留全部十行",
    );
    await page.locator('input[type="file"][accept^="image/png"]').setInputFiles({
      name: "maximum.png",
      mimeType: "image/png",
      buffer: Buffer.alloc(1_048_576, 1),
    });
    const uploadedImage = editorPreview.locator('img[src="/api/v1/announcement-images/uploaded-image"]');
    await uploadedImage.waitFor();
    assert.equal(imageUploads.length, 1, "1MiB图片必须发起一次上传请求");
    await page.locator('input[type="file"][accept^="image/png"]').setInputFiles({
      name: "too-large.png",
      mimeType: "image/png",
      buffer: Buffer.alloc(1_048_577, 1),
    });
    await page.getByText("请选择不超过1MiB的PNG/JPEG/GIF/WebP图片", { exact: true }).waitFor();
    assert.equal(imageUploads.length, 1, "超过1MiB的图片不得发起上传请求");
    await page.screenshot({
      path: `${screenshots}/announcements-editor-${width}.png`,
      fullPage: false,
      animations: "disabled",
    });
    await page.locator(".announcement-composer").scrollIntoViewIfNeeded();
    const editorLayout = await page
      .locator(".announcement-editor-dialog")
      .evaluate((element) => ({
        width: element.clientWidth,
        scrollWidth: element.scrollWidth,
      }));
    assert.ok(
      editorLayout.scrollWidth <= editorLayout.width + 1,
      `${width}px 编辑器横向溢出`,
    );
    const saveBox = await page
      .getByRole("button", { name: "保存公告", exact: true })
      .boundingBox();
    assert.ok(
      saveBox && saveBox.y >= 0 && saveBox.y + saveBox.height <= height,
      `${width}px 保存公告按钮超出视口`,
    );
    await page.screenshot({
      path: `${screenshots}/announcements-editor-composer-${width}.png`,
      fullPage: false,
      animations: "disabled",
    });
    await page
      .getByRole("dialog", { name: "新增公告" })
      .getByText("定时发布", { exact: true })
      .click();
    await page.getByLabel("发布时间").fill("2026-11-10 15:00:00");
    const createdEditor = page.getByRole("dialog", { name: "新增公告" });
    await createdEditor.getByRole("button", { name: "保存公告", exact: true }).click();
    await createdEditor.waitFor({ state: "hidden" });
    assert.equal(
      [...records.values()].some(
        (item) => item.title === "安全预览" && item.publishAt,
      ),
      true,
      "定时公告必须携带发布时间保存",
    );
    const savedRow = page
      .locator(".el-table__body-wrapper tr")
      .filter({ hasText: "安全预览" })
      .last();
    await savedRow.waitFor();
    // 窄屏表格可能仍横向滚动到操作列；直接点击标题，不能用整行几何中心猜测入口。
    await savedRow.locator(".announcement-title-cell").click();
    await assertDiagramText(
      page.locator(".announcement-detail-dialog .announcement-content svg"),
      ["入口层", "AppBase", "用户", "平台", "FuncTest", "空闲", "已发布"],
      "公告详情",
    );
    await page
      .getByRole("button", { name: "关闭", exact: true })
      .last()
      .click();
    await page.getByRole("button", { name: "新增公告", exact: true }).click();
    await page.getByLabel("公告标题", { exact: true }).fill("迟到保存");
    await page.getByLabel("公告Markdown正文", { exact: true }).fill("旧保存响应不得关闭新编辑器");
    await page.getByRole("button", { name: "保存公告", exact: true }).click();
    await page.locator(".announcement-editor-dialog .el-dialog__headerbtn").click({ force: true });
    await page.getByRole("button", { name: "新增公告", exact: true }).click();
    await page.getByLabel("公告标题", { exact: true }).fill("新编辑器");
    await page.waitForTimeout(350);
    assert.equal(
      await page.getByRole("dialog", { name: "新增公告" }).isVisible(),
      true,
      "关闭保存中的编辑器后，迟到响应不得关闭后来新开的编辑器",
    );
    assert.equal(
      await page.getByLabel("公告标题", { exact: true }).inputValue(),
      "新编辑器",
      "迟到保存响应不得覆盖后来新开的编辑器状态",
    );
    await page.getByRole("button", { name: "取消", exact: true }).click();
    currentUser = {
      ...currentUser,
      id: "ordinary",
      username: "ordinary",
      displayName: "普通用户",
      isAdmin: false,
      scopes: ["tasks:read"],
    };
    await page.reload({ waitUntil: "networkidle" });
    assert.equal(
      await page.getByText("草稿公告", { exact: true }).count(),
      0,
      "降权后必须清空管理员草稿缓存",
    );
    const layout = await page.evaluate(() => ({
      width: innerWidth,
      scroll: document.documentElement.scrollWidth,
    }));
    assert.ok(layout.scroll <= layout.width + 1, `${width}px 页面横向溢出`);
    await page.screenshot({
      path: `${screenshots}/announcements-${width}.png`,
      fullPage: true,
      animations: "disabled",
    });
    assert.deepEqual(errors, []);
    await context.close();
  }
  console.log(
    "公告浏览器验收通过：1440/390、详情、已知、草稿定时、Markdown/Mermaid安全和降权清理",
  );
} finally {
  await browser.close();
}
