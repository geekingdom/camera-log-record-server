// 启动仅用于验收的生产预览，复用布局测试，结束后关闭监听而不影响开发服务。
import { execFile } from "node:child_process";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { preview } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));
const repository = fileURLToPath(new URL("../..", import.meta.url));
// 所有脚本在独立生产预览端口执行；新增工作台功能不得依赖本机5173开发服务。
const scripts = [
  "browser_workspace_layout", "browser_table_scroll", "browser_api_reference", "browser_account_templates",
  "browser_template_navigation", "browser_default_resource_navigation", "browser_dashboard",
  "browser_resource_bulk_delete", "browser_task_bulk_operations", "browser_task_soft_delete",
  "browser_coredump_shared_monitor", "browser_blocked_recovery", "browser_command_history",
  "browser_resource_authentication_records", "browser_node_dashboard", "browser_node_history",
  "browser_live_terminal_workbench", "browser_archive_viewer", "browser_live_ranges", "browser_resource_metrics",
  "browser_archive_date_picker", "browser_download_history",
  "browser_resource_monitor_settings",
  "browser_common_commands", "browser_task_command_suggestions", "browser_task_creation_defaults", "browser_task_default_template",
  "browser_node_performance_policy", "browser_node_admission",
  "browser_ssh_target_editor",
  "browser_resource_manual_authentication",
  "browser_resource_identity_filters",
  "browser_resource_batch", "browser_request_diagnostics", "frontend/scripts/verify-resource-sharing.mjs",
  "browser_resources",
  "browser_user_deletion", "browser_user_auth",
  "browser_registration_approval", "browser_accounts_layout", "browser_announcements", "browser_manuals", "browser_partial_exports",
  "browser_event_actor_filter", "browser_workspace_selection_refresh",
  "browser_ansi", "browser_live_socket_lifecycle", "browser_session_recovery", "browser_resource_quiet_refresh",
];
const server = await preview({ root, preview: { host: "127.0.0.1", port: 0, strictPort: true } });
try {
  const address = server.httpServer.address();
  // 两类脚本必须访问同一个独立预览，不能继承开发服务或其它环境的地址。
  const previewUrl = `http://127.0.0.1:${address.port}`;
  const environment = { ...process.env, BASE_URL: previewUrl, BROWSER_BASE_URL: previewUrl,
    PLAYWRIGHT_MODULE: process.env.PLAYWRIGHT_MODULE || fileURLToPath(new URL("../node_modules/playwright/index.mjs", import.meta.url)) };
  for (const script of scripts) {
    const file = script.includes("/") ? script : `scripts/${script}.mjs`;
    const result = await promisify(execFile)(process.execPath, [file], {
      cwd: repository,
      env: environment,
      timeout: 180_000,
      maxBuffer: 4 * 1024 * 1024,
    });
    process.stdout.write(result.stdout);
    process.stderr.write(result.stderr);
  }
} finally {
  await new Promise((resolve, reject) => server.httpServer.close(error => error ? reject(error) : resolve()));
}
