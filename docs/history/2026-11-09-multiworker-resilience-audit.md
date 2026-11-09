# 2026-11-09 多 Worker 韧性审查

## 范围与边界

本次仅审查节点实例围栏、任务故障转移、调度准入、节点内部 HTTP、设备 Coredump NFS
挂载和相关用户反馈。不包含日志下载和 Core 导出作业。本次没有操作常驻 API:8000、Vite:5173
或共享 MongoDB:27019；验证使用进程内 MongoMock 和临时目录。

## 审查矩阵

| 场景 | 当前处理与证据 | 结论 |
| --- | --- | --- |
| 节点失联且旧连接未知 | 调度器只将旧 owner 置为 `BLOCKED`；没有精确关闭收据不释放端点锁或重新采集。`tests/test_node_failover.py` 覆盖普通收据、计划重启和超时接管。 | 保留“不确定连接不重复采集”不变量。 |
| 可达旧 Worker 的围栏 HTTP 超时/错误 | 内部 fence 必须返回完整的 `AUTO_FAILOVER_FENCED` 收据；单请求和全轮均有预算，owner 级 `failoverFenceRetryAt` 退避后再试。慢请求取消、非精确 2xx 和 Mongo 消费失败均有回归。 | 不把 HTTP 成功或超时当作物理关闭。 |
| 数据库失联及恢复 | Worker 自围栏先停止本机连接，恢复后才写精确收据；停止失败保留本机句柄并专属退避。 | 数据库异常不解除旧 owner，也不让普通收尾抢占自围栏。 |
| 单 Worker/同 NODE_ID 重启 | 启动以 Mongo 实例围栏竞争；过期接管先阻断可能持有连接的任务，失权 Worker 仅关闭本地运行实例。 | 未引入“只有一个节点就强制回退”的例外；原节点必须持续健康后才可回退。 |
| 健康节点迁移与准入 | 自动迁移释放后排除故障原节点；候选仍受容量、资源路由、NFS 能力、磁盘、输入速率、写入压力和资源压力约束；原节点连续健康窗口后只在没有其他候选时回退。 | 自动迁移不绕过准入。 |
| 无健康候选时的用户反馈 | 收据消费会清空旧错误，原调度分支仅写 `PENDING`，任务诊断曾显示“无错误记录”。新增回归并修复为明确的自动重试提示。 | 已修复，未改变领取条件。 |
| Coredump NFS 挂载/失挂 | 复用唯一采集连接；`mount` 未确认时报告 `REMOUNTING` 后重挂，失败报告脱敏异常类型并继续日志采集；清理以任务、运行、代次、节点和资源租约围栏，只卸载本会话目标。 | 设备端失挂不会建立额外连接或误卸载后继挂载。 |
| Worker 日志目录与 NFS | `NFS_ROOT` 是 Worker 对设备导出的 Coredump 根，不是多节点 `LOG_ROOT` 共享存储。多节点日志根本地化，跨节点由目录 API 汇总。 | 未发现将 NFS Coredump 根误用为日志目录的路径。若现场把 `LOG_ROOT` 自行挂为 NFS，当前配置没有“期望挂载身份”合同，不能把本机 `statvfs` 当作仍挂载的证明；应在部署层提供明确挂载健康契约后再实现拒写，不能凭猜测改变正常本地部署。 |

## 修复

`scheduler.schedule_once()` 在已持有 `failoverExcludedNodeId` 的释放任务暂时没有合格候选时，仍保持
`PENDING`，并写入：`故障转移已确认旧连接关闭，暂未找到可接收任务的健康节点，将自动重试`。

领取成功仍由既有 `claim_task()` 清空 `error` 及故障转移字段。该提示不声称已迁移，也不改变精确收据、
原节点排除、容量或 NFS 能力检查。

## 验证

- `codegraph sync .` 已执行；影响分析覆盖 `consume_confirmed_failovers`、`request_reachable_worker_fencing`、`close_for_failover`、`owns_node_instance` 和 `write_admission`。
- `.venv/bin/python -m pytest -q tests/test_node_failover.py tests/test_scheduler_batch.py tests/test_scheduler_races.py tests/test_scheduler_saved_admission.py tests/test_node_health_selection.py`：53 passed。
- `.venv/bin/python -m pytest -q tests/test_node_http_pool.py tests/test_worker_capacity.py tests/test_coredump_monitor.py tests/test_coredump_cleanup.py tests/test_coredump_lease.py tests/test_multi_node_lifecycle_instances.py tests/test_worker_failures.py tests/test_worker_supervision.py`：90 passed。
- 上述两组均通过 Ruff 定向检查。测试采用 MongoMock；真实副本集事务语义和实体设备 NFS 挂载/失挂仍需目标环境验收。
