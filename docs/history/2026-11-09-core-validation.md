# 2026-11-09 核心采集真实回归

## 范围与环境

本记录只覆盖本机回环真实协议回归，不访问用户正在运行的 API `8000`、Vite `5173` 或 MongoDB `27019`。三个脚本均显式使用专属副本集 `mongodb://127.0.0.1:27119/?replicaSet=nov09rs&directConnection=true`、UUID 随机数据库、动态 API/Worker 端口和临时日志根；结束后由脚本的 `finally` 删除其随机库和临时目录。

## 通过的真实 Worker 回归

- `MONGO_URI=... .venv/bin/python scripts/verify_node_auto_failover.py --isapi-test-port 18089` 退出码 0。A 的精确自围栏关闭收据、旧 run 和端点锁收尾完成后，B 才创建新的 run；两次连接、峰值活动连接均为 1，A/B 各自产生一份归档，最终活动连接为 0。
- `MONGO_URI=... .venv/bin/python scripts/verify_worker_sigterm_resume.py --isapi-test-port 18080` 退出码 0。SIGTERM 后旧 SSH 连接和名额均已释放、旧 run 已结束，才启动同 nodeId 的替换 Worker；新 run 与 session 均不同，两个会话各归档 12 行，最终任务为 `STOPPED`。

## 隔离浏览器链路

首次执行发现下载作业状态响应的运行时合同遗漏：`GET /api/v1/downloads/{id}` 返回 500，FastAPI 拒绝 `partialExport` 与 `unavailableSources` 两个未声明字段。下载/API 合同补齐 `JOB` 和 `DOWNLOAD_HISTORY` 后，以项目既有 `frontend/node_modules/playwright/index.js` 注入 `PLAYWRIGHT_MODULE` 重跑：`scripts/verify_isolated_browser_smoke.py --browser-script browser_smoke.mjs` 退出码 0。随机库 `isolated_browser_smoke_a64afa4f2e7048718cac8c54264207b7` 中真实 API、Worker、WebSocket 和小时下载均通过，并生成 `live-desktop.png`、`archives-mobile.png`、`logs-workspace-desktop.png`、`archives-workspace-mobile.png` 四张截图；脚本最终报告 `temporaryDatabaseDropped=true`、`temporaryLogDirectoryDropped=true`。

## 清理与边界

随后通过 `list_database_names()` 检查，`node_auto_failover_`、`sigterm_resume_` 和 `isolated_browser_smoke_` 前缀均无残留随机库；进程检查只见原有 `8000` 服务，未见本轮 API、Worker、Vite 或回环源进程。主机没有 NFS 客户端挂载，APFS 的 `NFS exported` 本地标记不能作为 NFS 验证，因此本轮不声明 NFS 通过。

## 最终代码复验

最终阶段再次运行隔离真实 Worker/WebSocket/小时下载通过，随机库 `isolated_browser_smoke_99050560c08a43dda37c9a3687770dbe` 与临时日志根已清理。双Worker下载验证同时通过单小时、多小时、B不可达时完整失败/部分成功/全部不可用失败及源归档摘要不变，清理随机库和两个临时日志根。后端最终全量2378通过，归档恢复及存储27项独立复验通过。
