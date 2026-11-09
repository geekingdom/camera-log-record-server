"""为尚未执行的日志和 Coredump 导出选择协调节点并有界收尾离线队列。"""

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException

from camera_logs.common import audited_mutations
from camera_logs.common.database import now
from camera_logs.node.health import node_health

EXPORT_QUEUE_BATCH = 100


def _download_ready(node: dict[str, Any], timestamp: datetime) -> bool:
    """协调者只要求在线且下载目录可写，不能误套用新采集的 accepting 准入。"""
    return (
        not node.get("deletedAt")
        and not node.get("isolated") and not node.get("configurationMismatch")
        and node_health(node, timestamp)["status"] != "OFFLINE"
        and not (node.get("storageAdmission") or {}).get("downloadBlocked")
    )


async def choose_coordinator(repo: Any, preferred_node_ids: Iterable[str | None], *, nodes=None) -> str:
    """来源节点仍可用时优先使用；否则稳定回退到其它可下载节点。"""
    timestamp = now()
    if nodes is None:
        nodes = [node async for node in repo.db.nodes.find({}, {"id": 1, "heartbeat": 1, "deletedAt": 1, "isolated": 1, "configurationMismatch": 1, "storageAdmission": 1})]
    by_id = {node.get("id"): node for node in nodes if isinstance(node.get("id"), str)}
    preferred = [identifier for identifier in preferred_node_ids if isinstance(identifier, str)]
    seen: set[str] = set()
    for identifier in preferred + sorted(by_id):
        if identifier in seen:
            continue
        seen.add(identifier)
        candidate = by_id.get(identifier)
        if candidate and _download_ready(candidate, timestamp):
            return identifier
    raise HTTPException(503, "没有健康且可下载的节点，暂不能创建导出")


def _expired(document: dict[str, Any], timestamp: datetime) -> bool:
    """未领取作业到执行或制品期限后只终态化，绝不再安排文件写入。"""
    value = document.get("executionExpiresAt", document.get("expiresAt"))
    if not isinstance(value, datetime):
        return False
    return (value.replace(tzinfo=UTC) if value.tzinfo is None else value) <= timestamp


async def _maintain_one(repo: Any, collection_name: str, document: dict[str, Any], nodes) -> bool:
    """以 QUEUED 与未执行字段为围栏重选协调者；事务同时保留操作审计。"""
    timestamp = now()
    coordinator_key = "nodeId" if collection_name == "jobs" else "coordinatorNodeId"
    original = document.get(coordinator_key)
    condition = {"id": document["id"], "status": "QUEUED", "workerInstanceId": {"$exists": False},
                 "executionToken": {"$exists": False}, coordinator_key: original}
    if _expired(document, timestamp):
        status, error, action = "EXPIRED", "QUEUED_EXPORT_EXPIRED", "expire_export_coordinator"
        replacement = None
    else:
        try:
            replacement = await choose_coordinator(repo, [original], nodes=nodes)
        except HTTPException:
            status, error, action = "FAILED", "NO_DOWNLOAD_COORDINATOR", "fail_export_coordinator"
            replacement = None
        else:
            if replacement == original:
                return False
            status, error, action = None, None, "reroute_export_coordinator"

    async def commit(session):
        if status is None:
            changed = await repo.db[collection_name].update_one(
                condition, {"$set": {coordinator_key: replacement, "updatedAt": timestamp}}, session=session,
            )
        else:
            changed = await repo.db[collection_name].update_one(
                condition, {"$set": {"status": status, "error": error, "errorMessage": "没有可用下载协调节点，作业未开始。" if status == "FAILED" else "排队超过有效期，作业未开始。", "completedAt": timestamp, "updatedAt": timestamp}},
                session=session,
            )
        if changed.matched_count != 1:
            return False
        await repo.audit("system", action, document["id"], session=session)
        return True

    return await audited_mutations.mutation_transaction(repo, commit)


async def maintain_queued_exports(repo: Any, *, limit: int = EXPORT_QUEUE_BATCH) -> int:
    """每轮按游标最多读取100项队列，未领取项才迁移，避免已领取队列放大扫描。"""
    remaining, changed = min(max(int(limit), 0), EXPORT_QUEUE_BATCH), 0
    nodes = [node async for node in repo.db.nodes.find({}, {"id": 1, "heartbeat": 1, "deletedAt": 1, "isolated": 1, "configurationMismatch": 1, "storageAdmission": 1})]
    collections = ("jobs", "coredump_exports")
    start = int(getattr(repo, "_export_coordination_collection", 0)) % len(collections)
    repo._export_coordination_collection = start + 1
    for collection_name in collections[start:] + collections[:start]:
        if not remaining:
            break
        cursors = getattr(repo, "_export_coordination_cursors", {})
        query = {"status": "QUEUED"}
        if cursor_id := cursors.get(collection_name): query["id"] = {"$gt": cursor_id}
        documents = [item async for item in repo.db[collection_name].find(query).sort([("id", 1)]).limit(remaining)]
        if not documents and cursor_id:
            cursors.pop(collection_name, None)
            documents = [item async for item in repo.db[collection_name].find({"status": "QUEUED"}).sort([("id", 1)]).limit(remaining)]
        for document in documents:
            cursors[collection_name] = document["id"]; repo._export_coordination_cursors = cursors
            remaining -= 1
            # 字段存在即表示已经有执行者；None 同样不能当作未领取重新协调。
            if "workerInstanceId" in document or "executionToken" in document:
                continue
            changed += int(await _maintain_one(repo, collection_name, document, nodes))
    return changed
