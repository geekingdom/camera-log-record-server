// 部分导出浏览器专项入口；沿用调用方 BASE_URL，避免在生产预览验收中写死本机端口。
if (!process.env.BROWSER_BASE_URL && process.env.BASE_URL) process.env.BROWSER_BASE_URL = process.env.BASE_URL;
await import("./browser_archive_viewer.mjs");
await import("./browser_coredump_ui.mjs");
