"""节点运行历史：平台每分钟幂等保留快照，查询严格限制七天和点数。"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

from camera_logs.common.database import now
from camera_logs.node.health import measurements, node_health

RETENTION = timedelta(days=7)
BUCKET_SECONDS = 60
MAX_POINTS = 7 * 24 * 60
logger = logging.getLogger(__name__)


def _bucket(stamp):
    """按 UTC 分钟截断作为幂等键，展示层再统一转换为上海时间。"""
    return stamp.replace(second=0, microsecond=0)


def snapshot(node: dict[str, Any], stamp) -> dict[str, Any]:
    """只保存运维数值和状态，不写设备正文或任何路径外的敏感数据。"""
    health = node_health(node, stamp)
    telemetry = measurements(node, stamp)
    online = health["status"] != "OFFLINE"
    return {
        "nodeId": node["id"], "bucket": _bucket(stamp), "expiresAt": stamp + RETENTION,
        "online": online, "health": health["status"],
        "accepting": bool(node.get("accepting")) if online else False,
        # 离线只保留配置容量与明确状态，不能把最后心跳的动态运行数/资源值伪装成
        # 本分钟采样，图表需要由 null 留出真实缺口。
        "activeTasks": node.get("activeTasks") if online else None, "capacity": node.get("capacity"),
        "writeLatencyMs": node.get("writeLatencyMs") if online else None,
        "cpuPercent": telemetry.get("cpuPercent") if online else None,
        "memoryPercent": telemetry.get("memoryPercent") if online else None,
        "diskPercent": node.get("diskPercent") if online else None,
        # 历史只保存角色和容量，不持久化节点本机的绝对目录路径。
        "storage": [{key: value for key, value in point.items() if key != "path"}
                    for point in (node.get("storage") or [])] if online and telemetry else [],
    }


async def sample_once(repo) -> None:
    """平台侧定时快照；离线节点同样留样，但缺失测量值保持 null 而非伪造零。"""
    stamp = now()
    async for node in repo.db.nodes.find({"deletedAt": None}):
        item = snapshot(node, stamp)
        await repo.db.node_runtime_history.update_one(
            {"nodeId": item["nodeId"], "bucket": item["bucket"]}, {"$set": item}, upsert=True)


async def history_loop(repo) -> None:
    """独立于 Worker tick 的一分钟平台采样，异常退避但不影响调度和采集。"""
    while True:
        try:
            await sample_once(repo)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - 单次遥测存档不能终止平台后台任务。
            logger.warning("节点历史采样失败 type=%s", type(error).__name__)
        await asyncio.sleep(BUCKET_SECONDS)


def aggregate_pipeline(node_id: str, start, end) -> list[dict[str, Any]]:
    """读取有界的一分钟真实桶；缺失分钟保持稀疏，绝不补造中间观测。"""
    return [
        {"$match": {"nodeId": node_id, "bucket": {"$gte": start, "$lt": end}}},
        # 采样键本身为真实分钟；保留排序和一分钟归桶，异常稀疏数据也只能原样返回，
        # 不能由聚合把一个观测拆成多个并不存在的分钟。
        {"$sort": {"bucket": 1}},
        {"$project": {"bucket": {"$dateTrunc": {"date": "$bucket", "unit": "minute", "binSize": 1}},
                       "online": 1, "health": 1, "accepting": 1, "activeTasks": 1, "capacity": 1,
                       "writeLatencyMs": 1, "cpuPercent": 1, "memoryPercent": 1, "diskPercent": 1, "storage": 1}},
        {"$group": {"_id": "$bucket", "online": {"$last": "$online"}, "health": {"$last": "$health"},
                     "accepting": {"$last": "$accepting"}, "activeTasks": {"$last": "$activeTasks"},
                     "capacity": {"$last": "$capacity"}, "storage": {"$last": "$storage"},
                     "writeLatencyMs": {"$avg": "$writeLatencyMs"}, "cpuPercent": {"$avg": "$cpuPercent"},
                     "memoryPercent": {"$avg": "$memoryPercent"}, "diskPercent": {"$avg": "$diskPercent"}}},
        {"$sort": {"_id": 1}},
        {"$project": {"_id": 0, "bucket": "$_id", "online": 1, "health": 1, "accepting": 1,
                       "activeTasks": 1, "capacity": 1, "storage": 1, "writeLatencyMs": 1,
                       "cpuPercent": 1, "memoryPercent": 1, "diskPercent": 1}},
        # 唯一键正常时七天本就不超过 10080 条；额外限制保护历史异常数据或错误替身，
        # 使数据库游标和 HTTP 响应均保持有界。
        {"$limit": MAX_POINTS},
    ]
