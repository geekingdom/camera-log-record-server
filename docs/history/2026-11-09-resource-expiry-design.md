# 资源自动到期删除设计

## 范围与开关

平台设置新增 `resourceExpiry.enabled`（默认 `false`）和 `resourceExpiry.days`（整数 `1..365`，默认 `30`）。关闭时维护器在读取平台配置后立即返回，不查询资源集合。历史平台记录缺少字段时，API 公开默认值但不因 GET 改写数据。

## 删除协议

维护作业仅由已取得调度租约的 API 进程触发，并且每 60 秒最多执行一次。每轮按 `createdAt,id` 读取最多 100 个满足 `deletedAt:null` 且 `createdAt <= now-days` 的候选。每个候选都在审计事务内重新读取平台配置、重新计算截止时间，并按候选 `version` 和 `deletedAt:null` 调用 `mark_resource_deletion`。因此管理员关闭开关、改动天数、人工编辑或删除资源都会使旧扫描快照失效，不留下重复审计。

该调用复用资源 API 的软删除协议：关联任务写入停止意图，拥有连接的 Worker 负责关闭连接与端点锁；删除协调器重试收尾。维护器不直接删除任务、运行、原始日志、归档、下载制品，也不将失联/未知连接视为已安全隔离。成功标记写入审计 `actor=system`、`action=system_resource_expired_delete`。

## 索引与容量

需由公共数据库索引维护者安装 `resources_expiry_candidates(deletedAt,createdAt,id)`，支持筛选、稳定排序和有限读取。该索引随着资源数量增长而增长，资源创建和软删除各增加一次索引写入；不使用 TTL，因 TTL 不能执行任务停止、连接隔离和审计事务。真实 MongoDB 必须在目标版本执行 `explain("executionStats")`，确认候选查询为 IXSCAN、无阻塞排序，且扫描键数与 100 条批次同量级；MongoMock 不能作为该结论证据。

## 验证边界

专项测试覆盖默认关闭、启用后软删除并写系统审计/停止意图，以及扫描期间开关被关闭时后续候选不再删除。仍需在真实副本集上验证事务回滚、版本竞争和索引 Explain；这不代表生产中真实设备连接已被验证关闭，目标 Worker 环境仍需观察其既有受控停止收尾。
