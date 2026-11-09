# 2026-11-09 管理功能真实 MongoDB 验收

## 范围

本记录只覆盖本轮新增的资源自动过期删除和节点历史七天低频清理的数据库行为。验证实例为专属 Docker 容器 `camera-nov09-management-mongo`（MongoDB 7.0.31，单节点副本集 `nov09rs`）；没有操作既有容器、默认数据库或生产环境。

脚本 [`scripts/verify_nov09_management_mongo.py`](../../scripts/verify_nov09_management_mongo.py) 使用传入的专属 URI 创建 UUID 随机库，并在 `finally` 中执行 `drop_database`。因此结果不依赖 MongoMock，也不会遗留验证数据。容器由主代理统一收尾。

## 验收项目

- 真实副本集会话以 snapshot read concern 与 majority+journal write concern 提交资源过期删除事务；验证关闭时零删除、候选扫描后关闭开关时事务内二次读取拒绝删除、成功时资源软删除/关联任务停止/审计事件同一提交。
- 先人为建立旧 `node_runtime_history_expires_ttl` TTL 索引，再连续两次运行仓储初始化：旧 TTL 被精确移除，新的 `node_runtime_history_expires_cleanup(expiresAt, _id)` 与唯一分钟桶索引保留。实际设计使用显式有界清理，不让 TTL 监控器决定低频清理时机。
- `explain("executionStats")` 验证资源候选查询命中 `resources_expiry_candidates(deletedAt, createdAt, id)`，节点历史到期查询命中 `node_runtime_history_expires_cleanup(expiresAt, _id)`，并记录真实扫描键/文档数。
- 两个独立 Repository 在同一真实库并发领取节点历史清理租约；每次删除最多 1000 条，续扫直到候选为空并写入上海自然日完成标记。

## 本机结果

2026-11-09 使用生产 `pymongo.AsyncMongoClient` 执行：完整脚本通过。资源候选 Explain 返回 120 keys / 120 documents，节点历史到期 Explain 返回 120 keys / 120 documents，两个并发清理调用的首轮结果分别为 1000 和 0；随后续扫清空余下 501 条并写入完成日。脚本完成后以 `listDatabases` 确认没有 `nov09_management_verify_` 前缀的随机库残留；`py_compile` 和 `ruff check scripts/verify_nov09_management_mongo.py` 同时通过。

## 边界

MongoDB TTL 监控线程通常按约一分钟周期运行，且当前节点历史方案有意以应用租约和显式索引处理物理清理；因此不以短时间观察 TTL 自动删除作为验收依据。用户批量接口的 HTTP 权限隔离仍由路由专项和主代理的整体验收覆盖，本脚本没有启动 API 服务或修改业务代码。
