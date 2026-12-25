"""节点运行历史：平台每分钟幂等保留快照，查询严格限制七天和点数。"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError

from camera_logs.common.database import now
from camera_logs.common.presentation_time import SHANGHAI
from camera_logs.node.health import measurements, node_health

RETENTION = timedelta(days=7)
BUCKET_SECONDS = 60
HISTORY_WRITE_SECONDS = 2
HISTORY_SAMPLE_SECONDS = 25
HISTORY_CLEANUP_SECONDS = 5
MAX_POINTS = 7 * 24 * 60
HISTORY_CLEANUP_LEASE_SECONDS = 15 * 60
HISTORY_CLEANUP_BATCH_SIZE = 1000
HISTORY_CLEANUP_KEY = "node-runtime-history"
logger = logging.getLogger(__name__)


def _bucket(stamp):
    """按 UTC 分钟截断作为幂等键，展示层再统一转换为上海时间。"""
    return stamp.replace(second=0, microsecond=0)


def snapshot(node: dict[str, Any], stamp) -> dict[str, Any]:
    """只保存运维数值和状态，不写设备正文或任何路径外的敏感数据。"""
    health = node_health(node, stamp)
    telemetry = measurements(node, stamp)
    online = health["status"] != "OFFLINE"
    bucket = _bucket(stamp)
    return {
        # 到期点必须由稳定分钟桶决定。同一分钟内任意实例的迟到重试不能延长保留期，
        # 否则持续覆盖会让历史记录永久不满足清理条件。
        "nodeId": node["id"], "bucket": bucket, "expiresAt": bucket + RETENTION,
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


async def sample_once(repo, *, reference=None) -> tuple[int, int]:
    """保留实际观测时间，单节点慢写不阻断后续节点。"""
    stamp = reference or now()
    saved = failed = 0
    async for node in repo.db.nodes.find({"deletedAt": None}):
        item = snapshot(node, stamp)
        for attempt in range(2):
            try:
                async with asyncio.timeout(HISTORY_WRITE_SECONDS):
                    await repo.db.node_runtime_history.update_one(
                        {"nodeId": item["nodeId"], "bucket": item["bucket"]},
                        {"$set": item}, upsert=True)
            except (PyMongoError, TimeoutError) as error:
                if attempt:
                    failed += 1
                    logger.warning("节点历史写入失败 node=%s bucket=%s type=%s",
                                   item["nodeId"], item["bucket"], type(error).__name__)
            else:
                saved += 1
                break
    return saved, failed


def cleanup_cutoff(stamp: datetime) -> datetime:
    """返回本次应物理删除的到期点；expiresAt 已经等于分钟桶起点加七天。"""
    return stamp.astimezone(UTC)


def cleanup_day(stamp: datetime) -> str:
    """维护完成标记按上海自然日归档，和运维值班的零点口径保持一致。"""
    return stamp.astimezone(SHANGHAI).date().isoformat()


async def cleanup_expired(repo, *, reference: datetime | None = None) -> dict[str, Any]:
    """每日一次清理到期快照，以租约协调多 API 实例且中断后允许安全接管。

    清理只删除已经超过固定 ``expiresAt`` 的独立运维副本，不涉及任务、会话、日志或
    恢复引用。每轮最多删除 1000 条；积压时下一分钟重新领取租约继续，只有确认没有
    到期候选后才记录自然日，异常不会伪造已完成状态。
    """
    stamp = (reference or now()).astimezone(UTC)
    day = cleanup_day(stamp)
    lease_until = stamp + timedelta(seconds=HISTORY_CLEANUP_LEASE_SECONDS)
    maintenance = repo.db.node_runtime_history_maintenance
    query = {
        "_id": HISTORY_CLEANUP_KEY,
        "completedShanghaiDay": {"$ne": day},
        "$or": [{"leaseUntil": {"$lte": stamp}}, {"leaseUntil": None}, {"leaseUntil": {"$exists": False}}],
    }
    document = await maintenance.find_one_and_update(
        query,
        {"$set": {"leaseUntil": lease_until, "owner": getattr(repo.settings, "node_id", "api-history")}},
        return_document=ReturnDocument.AFTER,
    )
    if document is None:
        try:
            await maintenance.insert_one({
                "_id": HISTORY_CLEANUP_KEY,
                "completedShanghaiDay": None,
                "leaseUntil": lease_until,
                "owner": getattr(repo.settings, "node_id", "api-history"),
            })
            document = await maintenance.find_one({"_id": HISTORY_CLEANUP_KEY, "leaseUntil": lease_until})
        except DuplicateKeyError:
            return {"leased": False, "removed": 0, "completed": False}
    if not document or document.get("completedShanghaiDay") == day:
        return {"leased": False, "removed": 0, "completed": False}

    cutoff = cleanup_cutoff(stamp)
    try:
        rows = await repo.db.node_runtime_history.find(
            {"expiresAt": {"$lte": cutoff}}, {"_id": 1}
        ).sort([("expiresAt", 1), ("_id", 1)]).limit(HISTORY_CLEANUP_BATCH_SIZE).to_list(HISTORY_CLEANUP_BATCH_SIZE)
        removed = await repo.db.node_runtime_history.delete_many(
            {"_id": {"$in": [row["_id"] for row in rows]}, "expiresAt": {"$lte": cutoff}}
        ) if rows else None
        more = len(rows) == HISTORY_CLEANUP_BATCH_SIZE and await repo.db.node_runtime_history.find_one(
            {"expiresAt": {"$lte": cutoff}}, {"_id": 1}
        ) is not None
        changes = {"lastBatchAt": stamp, "removed": removed.deleted_count if removed else 0, "leaseUntil": stamp}
        if not more:
            changes |= {"completedShanghaiDay": day, "completedAt": stamp}
        completed = await maintenance.update_one(
            {"_id": HISTORY_CLEANUP_KEY, "leaseUntil": lease_until},
            {"$set": changes},
        )
        if completed.matched_count != 1:
            # 旧持有者失去租约时绝不能把自己的结果伪装成当前日已经完成。
            return {"leased": True, "removed": removed.deleted_count if removed else 0, "completed": False}
        return {"leased": True, "removed": removed.deleted_count if removed else 0, "completed": not more}
    except Exception:
        # 释放本实例仍持有的租约，让下一分钟或其它 API 实例重新读取真实候选。
        await maintenance.update_one({"_id": HISTORY_CLEANUP_KEY, "leaseUntil": lease_until},
                                     {"$set": {"leaseUntil": stamp}})
        raise


async def history_loop(repo) -> None:
    """独立于 Worker tick 的一分钟采样；每日零点后低频清理不影响调度和采集。"""
    attempted_day: str | None = None
    previous_bucket = None
    clock = asyncio.get_running_loop()
    while True:
        stamp = now()
        bucket = _bucket(stamp)
        if previous_bucket is None or bucket > previous_bucket:
            if previous_bucket is not None and bucket - previous_bucket > timedelta(minutes=1):
                skipped = int((bucket - previous_bucket).total_seconds() // BUCKET_SECONDS) - 1
                logger.warning("节点历史采样跳过分钟 count=%d previous=%s current=%s",
                               skipped, previous_bucket, bucket)
            previous_bucket = bucket
            started = clock.time()
            try:
                async with asyncio.timeout(HISTORY_SAMPLE_SECONDS):
                    saved, failed = await sample_once(repo, reference=stamp)
                elapsed = clock.time() - started
                if elapsed >= HISTORY_WRITE_SECONDS or failed:
                    logger.warning("节点历史采样延迟或部分失败 bucket=%s saved=%d failed=%d seconds=%.3f",
                                   bucket, saved, failed, elapsed)
            except Exception as error:  # noqa: BLE001 - 遥测异常不应终止后台采样。
                logger.warning("节点历史采样失败 bucket=%s type=%s seconds=%.3f",
                               bucket, type(error).__name__, clock.time() - started)
            day = cleanup_day(stamp)
            if day != attempted_day:
                try:
                    async with asyncio.timeout(HISTORY_CLEANUP_SECONDS):
                        result = await cleanup_expired(repo, reference=stamp)
                    if result["completed"]:
                        attempted_day = day
                except Exception as error:  # noqa: BLE001 - 清理故障不应终止后台采样。
                    logger.warning("节点历史清理失败 day=%s type=%s", day, type(error).__name__)
        current = now()
        next_bucket = _bucket(current) + timedelta(seconds=BUCKET_SECONDS)
        if previous_bucket is not None and _bucket(current) > previous_bucket:
            # 上轮工作已跨分界，立即采当前真实分钟。
            await asyncio.sleep(0)
        else:
            await asyncio.sleep((next_bucket - current).total_seconds())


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
