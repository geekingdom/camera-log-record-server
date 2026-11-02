"""把操作者展示目录与事件原始来源合并为分页前的有界筛选条件。"""

import re

from fastapi import HTTPException

ACTOR_MATCH_LIMIT = 1000


async def actor_or_ip_clause(db, value: str) -> dict:
    """按显示名、用户名、主体ID或来源IP字面子串查询，不反推任务创建人为操作者。

    历史已删除账户仍保留在用户目录，因此不按当前启用/删除状态排除。用户名和
    展示名先解析成有界ID集合，再交给事件查询；名称变化遵循现有事件展示语义。
    子串查询不能用普通B-tree声称零扫描，事件时间索引继续限制时间范围并维持排序。
    """
    pattern = {"$regex": re.escape(value.strip()), "$options": "i"}
    identifiers = [item["id"] async for item in db.users.find(
        {"$or": [{field: pattern} for field in ("id", "username", "displayName")]}, {"id": 1},
    ).limit(ACTOR_MATCH_LIMIT + 1) if item.get("id")]
    if len(identifiers) > ACTOR_MATCH_LIMIT:
        raise HTTPException(422, "操作者筛选匹配超过1000个账户，请使用更完整的名称或用户名")
    clauses = [{field: pattern} for field in ("actor", "actorName", "clientIp")]
    if identifiers:
        clauses.append({"actor": {"$in": sorted(set(identifiers))}})
    return {"$or": clauses}
