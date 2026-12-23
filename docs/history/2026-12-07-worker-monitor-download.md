# 监控、节点恢复及下载验收

## 本地对照

使用 scripts/verify_archive_download_fastpath.py 的 _create_ready_hour 构造 READY 输入，每片原文 8 MiB。对同一批包调用 09aa24f 与本轮的 jobs._download，包含固定、校验、小时包准备、发布或 ZIP 封装，使用本机临时目录和模拟数据库。逐包对比原包字节、解包后的成员名及 SHA-256，检查作业临时目录已回收。下表为单次短测，未覆盖历史重组耗时、真实网络或持续负载。

|原文总量|片数|旧版秒|新版秒|成品字节|
|---|---:|---:|---:|---:|
|单小时 128 MiB|16|0.454|0.120|5767274|
|双小时 256 MiB|32|1.120|0.454|11533215|
|单小时 512 MiB|64|7.180|0.473|23066785|
|双小时 1 GiB|128|15.766|1.803|46133580|

两组大样本的新旧输出 SHA-256 一致。

- 单小时 `00086c8f87c150bc0d5a06339e00ef183f9e5cc1bb883ee38437ac29a069c383`
- 双小时 `bf441a2108afc075543814e309fafd88f7cf837b9ee79c71c55bc5ae41c17a0a`

先前逐片查找会反复解压同一小时包，收集完来源就已报 99%。现在逐包顺序校验，记录选中成员偏移，完整合格包同盘复用、跨盘复制，含内部索引或非完整选择时重组。按选中原文字节优先健康的来源节点。进度区分来源、固定校验、小时生成、制品发布与完成，浏览器接收单独处理。

## 恢复与采集

- verify_deployment_recovery 和 verify_deployment_container_recovery 通过真实 Mongo 副本集校验运行归属、事务回滚、64 任务交接、暂停预算与重放。
- Docker 隔离网络与 Mongo 7 中，非特权 Worker 在 DMI 不可读时经 SIGKILL 和同容器重启恢复就绪，实例身份更新。旧版格式记录在同代拒连时拒绝推断退出，跨代且命名空间编号复用时可由 PID 1 时间辅助核验。
- verify_worker_supervisor_recovery、verify_planned_restart_recovery 和 verify_node_auto_failover 的单节点与双节点场景通过。监控模拟连接覆盖重连、挂载失败、并行采样、日志保序与停止回收。
- verify_cross_worker_download 验证远端不可达、严格失败与部分导出、原包不变，verify_isolated_browser_smoke 验证真实 Worker、WebSocket 与小时下载。隔离库、容器与临时文件已清理。
- 本机未操作公司服务器，尚需现场观察物理断电、设备固件的命令回显和 NFS 网络可达性。
