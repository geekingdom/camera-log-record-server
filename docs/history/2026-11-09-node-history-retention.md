# 节点趋势默认窗口与七天低频保留

## 范围

节点运维趋势默认打开近 1 小时，提供近 1 天、近 3 天、近 7 天和自定义时间。各窗口都只
读取实际存在的一分钟桶；图表缩放是浏览器内的绝对时间窗口，切换指标组不重置缩放。自定义
日期组件在上海自然日右上角显示小圆点，圆点仅表示该节点该日存在可查询的真实历史桶。

`GET /api/v1/nodes/{node_id}/history` 的查询窗口固定为半开区间 `[start, end)`：默认快捷窗口
由客户端明确传入起止时刻，自定义窗口必须同时提供 `start`、`end`，最长七天，且 `end` 不得
晚于服务器当前时间。服务端聚合始终按 `nodeId` 和 `bucket >= start, bucket < end` 匹配，并在
末端限制至 10080 个一分钟桶。`GET /api/v1/nodes/{node_id}/history-dates?month=YYYY-MM` 也会
额外裁剪 `bucket >= now - 7 days`，因此物理清理尚未来得及执行的旧文档不会误标到日历中。

## 保留与清理

每条快照的 `expiresAt` 固定为 UTC 分钟 `bucket + 7 days`。同一分钟的多实例幂等覆盖或迟到
重试不能延长这个到期时刻。旧的 `node_runtime_history_expires_ttl` Mongo TTL 索引会由普通
`expiresAt` 清理索引替换，避免 TTL 监控器和应用层同时频繁删除同一集合。

主 API 的历史循环在上海日期变更后执行当日维护；首次启动当日也会补做一次。维护通过
`node_runtime_history_maintenance` 中 `_id=node-runtime-history` 的 15 分钟租约串行化。每一轮按
`expiresAt, _id` 读取并删除最多 1000 条，租约持有者只有在确认已无到期候选后才写入当日
`completedShanghaiDay`。删除中断、数据库失败或失去租约时不写完成标记，其他实例或下一分钟
可重新领取；不会删除任务、会话、设备日志或恢复记录。

连续运行且当日到期量不超过 1000 条时，文档在到期后的下一次上海零点清理，物理存在时间为
7 天至小于 8 天。超过单批上限时，清理每分钟续批；若当日候选数为 `D`，额外延迟最多为
`ceil(D / 1000)` 分钟，正常上界为小于 `8 天 + ceil(D / 1000) 分钟`。API 的七天半开查询边界
不依赖此物理删除时机。服务停机、数据库不可用或持续积压时，物理残留会超过该上界直至恢复，
但 API 和日期标记仍严格过滤为最近七天。

## 验证

`tests/test_node_history_storage.py` 覆盖分钟桶固定过期、同日租约只执行一次、批次只删除到期
项、七天查询/自定义窗口以及日期端点的可见边界。真实 Mongo 环境还应运行
`scripts/verify_node_history_mongo.py`，确认普通 `expiresAt` 清理索引、`nodeId,bucket` 查询索引
和升级时旧 TTL 索引的精确迁移行为。
