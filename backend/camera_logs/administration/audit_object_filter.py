"""审计对象筛选：在不回填历史审计行的前提下关联当前及软删目录。"""

import re

from fastapi import HTTPException

OBJECT_MATCH_LIMIT = 1_000


async def _matching_identifiers(db, collection: str, query: dict) -> set[str]:
    """有界读取关联目录的稳定标识，拒绝会扩大成无界 ``$in`` 的关键词。"""
    items = [item async for item in db[collection].find(query, {"id": 1}).limit(OBJECT_MATCH_LIMIT + 1)]
    if len(items) > OBJECT_MATCH_LIMIT:
        raise HTTPException(422, "对象筛选匹配的关联对象超过1000条，请使用更具体的关键词")
    return {str(item["id"]) for item in items if item.get("id")}


def _combined_identifiers(*groups: set[str]) -> set[str]:
    """合并跨目录匹配结果时仍维持单次对象筛选的上限。"""
    identifiers = set().union(*groups)
    if len(identifiers) > OBJECT_MATCH_LIMIT:
        raise HTTPException(422, "对象筛选匹配的关联对象超过1000条，请使用更具体的关键词")
    return identifiers


async def audit_event_object_clause(db, value: str) -> dict:
    """按审计页面展示对象的名称、IP、ID 和历史快照构造字面匹配条件。

    资源与任务目录不排除 ``deletedAt``，因此已删除实体仍可定位历史审计；已经
    固化在审计行或其受控元数据中的展示快照不依赖目录仍可命中。字面子串无法由
    普通 B-tree 消除扫描，时间和精确字段索引只负责缩小候选范围。
    """
    pattern = {"$regex": re.escape(value.strip()), "$options": "i"}
    resources = await _matching_identifiers(
        db, "resources", {"$or": [{field: pattern} for field in ("id", "name", "ip")]},
    )
    tasks = await _matching_identifiers(
        db, "tasks", {"$or": [{field: pattern} for field in ("id", "name", "ip")]},
    )
    if resources:
        tasks = _combined_identifiers(tasks, await _matching_identifiers(
            db, "tasks", {"resourceId": {"$in": sorted(resources)}},
        ))
    nodes = await _matching_identifiers(
        db, "nodes", {"$or": [{field: pattern} for field in ("id", "name")]},
    )
    files = await _matching_identifiers(
        db, "coredump_files", {"$or": [{field: pattern} for field in ("id", "name", "deviceIp")]},
    )
    if resources:
        files = _combined_identifiers(files, await _matching_identifiers(
            db, "coredump_files", {"resourceId": {"$in": sorted(resources)}},
        ))
    exports = await _matching_identifiers(
        db, "coredump_exports", {"$or": [{field: pattern} for field in ("id", "filename")]},
    )
    jobs = await _matching_identifiers(
        db, "jobs", {"$or": [{field: pattern} for field in ("id", "taskName", "taskIp")]},
    )
    tokens = await _matching_identifiers(
        db, "tokens", {"$or": [{field: pattern} for field in ("id", "name")]},
    )
    users = await _matching_identifiers(
        db, "users", {"$or": [{field: pattern} for field in ("id", "username", "displayName")]},
    )
    target_ids = _combined_identifiers(resources, tasks, nodes, files, exports, jobs, tokens, users)
    snapshot_fields = (
        "targetId", "targetName", "taskId", "taskName", "resourceId", "resourceName", "fileId", "fileName",
        "nodeId", "nodeName", "deviceIp", "name", "filename", "metadata.targetId", "metadata.targetName",
        "metadata.taskId", "metadata.taskName", "metadata.resourceId", "metadata.resourceName", "metadata.deviceIp",
    )
    clauses = [{field: pattern} for field in snapshot_fields]
    if target_ids:
        clauses.append({"targetId": {"$in": sorted(target_ids)}})
    if resources:
        clauses.append({"resourceId": {"$in": sorted(resources)}})
    if tasks:
        clauses.append({"taskId": {"$in": sorted(tasks)}})
    if files:
        clauses.append({"fileId": {"$in": sorted(files)}})
    if nodes:
        clauses.append({"nodeId": {"$in": sorted(nodes)}})
    return {"$or": clauses}
