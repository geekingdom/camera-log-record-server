"""coredump 已释放容量声明的有界压缩，保留恢复和重放所需的状态。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from camera_logs.common import audited_mutations
from camera_logs.common.database import now

CLAIM_RELEASE_GRACE = timedelta(days=1)
CLAIM_RECHECK_DELAY = timedelta(hours=1)
CLAIM_PRUNING_LEASE = timedelta(minutes=5)
CLAIM_CLEANUP_BATCH = 100


def cleanup_eligible_at(stamp: datetime | None = None) -> datetime:
    """释放记录至少保留一天，覆盖迟到重试、事务结果不明和周期恢复窗口。"""
    return (stamp or now()) + CLAIM_RELEASE_GRACE


def _utc(value: datetime) -> datetime:
    """Mongo 旧驱动可能返回朴素 UTC，比较维护租约前统一时区。"""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _candidates(node_id: str, stamp: datetime) -> dict[str, Any]:
    """兼容上线前旧 RELEASED 记录，并接管已过期的 PRUNING 维护租约。"""
    return {
        "nodeId": node_id,
        "$or": [
            {"state": "RELEASED", "cleanupEligibleAt": {"$lte": stamp}},
            {"state": "RELEASED", "cleanupEligibleAt": {"$exists": False},
             "releasedAt": {"$lte": stamp - CLAIM_RELEASE_GRACE}},
            {"state": "PRUNING", "cleanupLeaseUntil": {"$lte": stamp}},
        ],
    }


async def _claim_for_pruning(collection: Any, claim: dict[str, Any], stamp: datetime) -> str | None:
    """短租约串行化删除前复核；进程中断后下一轮只能重新复核，不能盲删。"""
    owner = uuid.uuid4().hex
    acquired = await collection.update_one(
        {"id": claim["id"], **_candidates(claim["nodeId"], stamp)},
        {"$set": {"state": "PRUNING", "cleanupOwner": owner,
                  "cleanupLeaseUntil": stamp + CLAIM_PRUNING_LEASE}},
    )
    return owner if acquired.matched_count == 1 else None


async def _finish_pruning(repo: Any, collection: Any, claim: dict[str, Any], owner: str,
                          stamp: datetime, referenced: Any) -> bool:
    """在同一事务内复核引用并删除；PRUNING 是阻止旧 reserve 覆写的持久围栏。"""
    async def commit(session):
        current = await collection.find_one(
            {"id": claim["id"], "nodeId": claim["nodeId"], "state": "PRUNING", "cleanupOwner": owner},
            session=session,
        )
        if current is None:
            return False
        if await referenced(session):
            await collection.update_one(
                {"id": current["id"], "state": "PRUNING", "cleanupOwner": owner},
                {"$set": {"state": "RELEASED", "cleanupEligibleAt": stamp + CLAIM_RECHECK_DELAY,
                          "cleanupBlockedAt": stamp},
                 "$unset": {"cleanupOwner": "", "cleanupLeaseUntil": ""}},
                session=session,
            )
            return False
        deleted = await collection.delete_one(
            {"id": current["id"], "state": "PRUNING", "cleanupOwner": owner}, session=session
        )
        return deleted.deleted_count == 1

    return await audited_mutations.mutation_transaction(repo, commit)


async def cleanup_released_snapshot_claims(repo: Any, *, timestamp: datetime | None = None,
                                            limit: int = CLAIM_CLEANUP_BATCH) -> int:
    """删除无 catalog/账本引用的 RELEASED 快照声明，每轮固定上限且可中断恢复。"""
    stamp, claims, removed = timestamp or now(), repo.db.coredump_snapshot_claims, 0
    cursor = claims.find(_candidates(repo.settings.node_id, stamp)).sort("id", 1).limit(limit)
    async for claim in cursor:
        owner = await _claim_for_pruning(claims, claim, stamp)
        if owner is None:
            continue
        token = claim["id"]
        async def referenced(session, token=token):
            catalog = await repo.db.coredump_files.find_one(
                {"nodeId": repo.settings.node_id,
                 "$or": [{"freezeToken": token}, {"snapshot.reservationToken": token}]}, session=session,
            )
            ledger = await repo.db.coredump_snapshot_reservations.find_one(
                {"id": repo.settings.node_id}, session=session,
            ) or {}
            return bool(catalog or token in ledger.get("activeTokens", []) or int(ledger.get("used", 0)) < 0)

        removed += await _finish_pruning(repo, claims, claim, owner, stamp, referenced)
    return removed


def _export_is_active(document: dict[str, Any] | None, stamp: datetime) -> bool:
    """导出作业或物理写入仍可恢复时，声明必须作为旧请求与清理的事实依据保留。"""
    if not document:
        return False
    if document.get("status") in {"QUEUED", "RUNNING"}:
        return True
    # lease 失效只说明心跳缺失，不能证明线程、文件句柄或目录已经物理关闭。
    if document.get("executionState") == "WRITING":
        return True
    expires = document.get("expiresAt")
    return bool(document.get("status") == "SUCCEEDED" and isinstance(expires, datetime) and _utc(expires) > _utc(stamp))


async def cleanup_released_export_claims(repo: Any, *, timestamp: datetime | None = None,
                                          limit: int = CLAIM_CLEANUP_BATCH) -> int:
    """压缩已收尾导出声明；作业重放、未过期产物、写入租约和异常账本均阻止删除。"""
    stamp, claims, removed = timestamp or now(), repo.db.coredump_export_reservation_claims, 0
    cursor = claims.find(_candidates(repo.settings.node_id, stamp)).sort("id", 1).limit(limit)
    async for claim in cursor:
        owner = await _claim_for_pruning(claims, claim, stamp)
        if owner is None:
            continue
        identifier = claim["id"]

        async def referenced(session, identifier=identifier):
            document = await repo.db.coredump_exports.find_one({"id": identifier}, session=session)
            ledger = await repo.db.coredump_export_reservations.find_one(
                {"id": repo.settings.node_id}, session=session,
            ) or {}
            return _export_is_active(document, stamp) or int(ledger.get("used", 0)) < 0

        removed += await _finish_pruning(repo, claims, claim, owner, stamp, referenced)
    return removed
