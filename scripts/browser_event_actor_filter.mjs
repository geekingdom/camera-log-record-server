// 操作者/来源IP筛选验收：路由替身只记录请求，不访问真实平台数据。
import assert from 'node:assert/strict';
import { mkdir } from 'node:fs/promises';
const imported = await import(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { chromium } = imported.default || imported;
const browser = await chromium.launch({ headless: true, channel: 'chrome' });
try {
  await mkdir('output/playwright', { recursive: true });
  for (const width of [1440, 390, 320]) {
    const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
    const queries = [];
    await context.route('**/api/v1/**', route => {
      if (new URL(route.request().url()).pathname === "/api/v1/announcements/latest") return route.fulfill({ contentType: "application/json", body: JSON.stringify({ item: null }) });
      const url = new URL(route.request().url());
      if (url.pathname === '/api/v1/auth/me') return route.fulfill({ json: { user: {
        id: 'admin', username: 'admin', displayName: '验收管理员', isAdmin: true, scopes: ['*'], mustChangePassword: false,
      } } });
      if (['/api/v1/audit-events', '/api/v1/request-events'].includes(url.pathname)) queries.push(url);
      if (url.pathname === '/api/v1/users/registration-requests')
        return route.fulfill({ json: { items: [], page: 1, pageSize: 1, total: 0 } });
      return route.fulfill({ json: { items: [], page: 1, pageSize: 20, total: 0, hasMore: false, nextCursor: null } });
    });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(process.env.BASE_URL || 'http://127.0.0.1:5173');
    await page.getByRole('tab', { name: '审计与事件', exact: true }).click();
    await page.setViewportSize({ width, height: 1000 });
    for (const [tab, endpoint, text] of [['审计记录', '/api/v1/audit-events', '张三'], ['请求记录', '/api/v1/request-events', '192.0.2.7']]) {
      await page.getByRole('tab', { name: tab, exact: true }).click();
      const input = page.getByLabel('按操作者或来源IP筛选', { exact: true });
      await input.fill(text);
      const request = page.waitForResponse(response => {
        const url = new URL(response.url());
        return url.pathname === endpoint && url.searchParams.get('actorOrIp') === text;
      });
      await input.press('Enter');
      await request;
      assert.equal(queries.at(-1).searchParams.get('actorOrIp'), text);
      assert.equal(queries.at(-1).searchParams.has('actor'), false);
      assert.equal(queries.at(-1).searchParams.has('clientIp'), false);
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
      await page.screenshot({ path: `output/playwright/actor-filter-${tab === '审计记录' ? 'audit' : 'request'}-${width}.png`, fullPage: true });
    }
    assert.deepEqual(errors, []);
    await context.close();
  }
  console.log(JSON.stringify({ passed: true, actorOrIp: true, viewports: [1440, 390, 320] }));
} finally {
  await browser.close();
}
