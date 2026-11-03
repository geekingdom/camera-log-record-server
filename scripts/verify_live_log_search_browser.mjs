import assert from "node:assert/strict";
// 使用真实 Chromium 执行实时日志搜索快照的性能验收；不连接 API、不产生业务数据。
const modulePath = process.env.PLAYWRIGHT_MODULE || "/Users/geekingdommac/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright/index.mjs";
const { chromium } = await import(modulePath);

const browser = await chromium.launch({
  headless: true,
  executablePath: process.env.PLAYWRIGHT_EXECUTABLE_PATH || undefined,
});
try {
  const page = await browser.newPage();
  await page.goto(process.env.BASE_URL || process.env.BROWSER_BASE_URL || "http://127.0.0.1:5173/", { waitUntil: "networkidle" });
  const evidence = await page.evaluate(async () => {
    const { LiveLogSearch } = await import("/src/features/logs/liveLogSearch.ts");
    const lines = Array.from({ length: 120_000 }, (_, index) =>
      `\u001b[31mstream-${String(index).padStart(6, "0")} ${index % 97 === 0 ? "needle" : "payload"}\u001b[0m`,
    );
    const run = query => {
      const search = new LiveLogSearch();
      const started = performance.now();
      search.begin(lines, query);
      let slices = 0;
      do { slices += 1; } while (search.scan(250));
      return { query: query || "empty", milliseconds: +(performance.now() - started).toFixed(2), slices, hits: search.matches.length };
    };
    const noHit = run("absent");
    const completed = new LiveLogSearch();
    completed.begin(lines, "absent");
    while (completed.scan(250)) { /* 完成一次有限扫描。 */ }
    const started = performance.now();
    for (let index = 0; index < 100; index += 1) completed.scan(250);
    return [run(""), noHit, run("needle"), run("stream"), {
      query: "absent-completed-repeat", milliseconds: +(performance.now() - started).toFixed(3), slices: 0, hits: completed.matches.length,
    }];
  });
  assert.deepEqual(evidence.map(item => item.hits), [0, 0, 1000, 1000, 0]);
  assert.equal(evidence[4].slices, 0);
  console.log(JSON.stringify({ passed: true, lineCount: 120000, evidence }));
} finally {
  await browser.close();
}
