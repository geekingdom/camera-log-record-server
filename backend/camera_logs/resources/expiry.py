"""按管理员配置有界地软删除超过创建保留期的设备资源。"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from camera_logs.common.audited_mutations import mutation_transaction
from camera_logs.common.database import now
from camera_logs.resources.lifecycle import mark_resource_deletion

RESOURCE_EXPIRY_BATCH_SIZE = 100
logger = logging.getLogger(__name__)


def resource_expiry_config(document: dict | None) -> dict:
    """规范化历史平台配置，缺失或非法值一律关闭自动删除。"""
    config = (document or {}).get("resourceExpiry")
    if not isinstance(config, dict) or config.get("enabled") is not True:
        return {"enabled": False, "days": 1}
    days = config.get("days")
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 365:
        return {"enabled": False, "days": 1}
    return {"enabled": True, "days": days}


def _at_or_before(created_at: object, cutoff: datetime) -> bool:
    """兼容旧记录和测试替身丢失的时区信息，缺失时间仍一律不自动删除。"""
    if not isinstance(created_at, datetime):
        return False
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return created_at <= cutoff


async def _expire_resource(repo, candidate: dict) -> bool:
    """事务内重读开关并以版本围栏标记资源，阻止旧扫描越过管理员修改。"""
    candidate_id = candidate["id"]
    candidate_version = candidate.get("version")

    async def commit(session):
        platform = await repo.db.platform_settings.find_one({"id": "platform"}, session=session)
        config = resource_expiry_config(platform)
        if not config["enabled"]:
            return False
        cutoff = now() - timedelta(days=config["days"])
        created_at = candidate.get("createdAt")
        if not _at_or_before(created_at, cutoff):
            return False
        try:
            await mark_resource_deletion(repo, candidate_id, session, now(), version=candidate_version)
        except ValueError:
            # 人工编辑、人工删除或另一维护轮已经取得此对象，不写重复审计。
            return False
        await repo.audit("system", "system_resource_expired_delete", candidate_id, session=session)
        return True

    return await mutation_transaction(repo, commit)


async def expire_resources_once(repo, *, limit: int = RESOURCE_EXPIRY_BATCH_SIZE) -> int:
    """处理一页到期候选，并以进程内游标越过持续 CAS 冲突的最老批次。

    每个候选在调用事务前推进游标：取消仍向上层传播，基础设施异常只记录并隔离
    当前项。到尾部只复位游标，交给下一维护周期从头读取，避免立即盲重试提交结果未知的写入。
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return 0
    batch_limit = min(limit, RESOURCE_EXPIRY_BATCH_SIZE)
    platform = await repo.db.platform_settings.find_one({"id": "platform"})
    config = resource_expiry_config(platform)
    if not config["enabled"]:
        return 0
    cutoff = now() - timedelta(days=config["days"])
    cursor = getattr(repo, "_resource_expiry_cursor", None)
    query = {"deletedAt": None, "createdAt": {"$lte": cutoff}}
    if cursor is not None:
        created_at, identifier = cursor
        query["$or"] = [
            {"createdAt": {"$gt": created_at, "$lte": cutoff}},
            {"createdAt": created_at, "id": {"$gt": identifier}},
        ]
    candidates = [item async for item in repo.db.resources.find(
        query,
        {"id": 1, "version": 1, "createdAt": 1},
    ).sort([("createdAt", 1), ("id", 1)]).limit(batch_limit)]
    if not candidates:
        if cursor is not None:
            # 下一周期才从首项重扫，不能在本周期针对异常项立即重试未知事务结果。
            repo._resource_expiry_cursor = None
        return 0
    expired = 0
    for candidate in candidates:
        repo._resource_expiry_cursor = (candidate.get("createdAt"), candidate["id"])
        try:
            if await _expire_resource(repo, candidate):
                expired += 1
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("资源到期维护单项失败 resource_id=%s", candidate["id"])
    return expired
