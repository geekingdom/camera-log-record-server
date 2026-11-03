"""已释放 coredump 容量声明的有界留存与恢复回归。"""

from datetime import timedelta

import pytest
from camera_logs.common.database import now
from test_coredump_snapshot_races import repository


async def test_snapshot_released_claim_cleanup_requires_no_catalog_or_ledger_reference(tmp_path):
    """重复释放后的旧 token 仅在目录和活动账本均无引用时才可删除。"""
    from camera_logs.coredumps.claim_retention import cleanup_released_snapshot_claims

    repo, stamp = await repository(tmp_path), now()
    for token in ("clear", "referenced", "active"):
        await repo.db.coredump_snapshot_claims.insert_one({
            "id": token, "nodeId": "node-a", "fileId": "file", "bytes": 3,
            "state": "RELEASED", "releasedAt": stamp - timedelta(days=2),
            "cleanupEligibleAt": stamp - timedelta(seconds=1),
        })
    await repo.db.coredump_files.insert_one({
        "id": "frozen", "nodeId": "node-a", "status": "FROZEN",
        "snapshot": {"reservationToken": "referenced"},
    })
    await repo.db.coredump_snapshot_reservations.insert_one(
        {"id": "node-a", "used": 3, "activeTokens": ["active"]},
    )

    assert await cleanup_released_snapshot_claims(repo, timestamp=stamp) == 1
    assert not await repo.db.coredump_snapshot_claims.find_one({"id": "clear"})
    assert (await repo.db.coredump_snapshot_claims.find_one({"id": "referenced"}))["state"] == "RELEASED"
    assert (await repo.db.coredump_snapshot_claims.find_one({"id": "active"}))["state"] == "RELEASED"
    assert await cleanup_released_snapshot_claims(repo, timestamp=stamp) == 0


async def test_snapshot_claim_cleanup_recovers_expired_maintenance_lease(tmp_path):
    """维护进程中断只留下可重试租约，不能让 RELEASED 声明永久积压。"""
    from camera_logs.coredumps.claim_retention import cleanup_released_snapshot_claims

    repo, stamp = await repository(tmp_path), now()
    await repo.db.coredump_snapshot_claims.insert_one({
        "id": "interrupted", "nodeId": "node-a", "fileId": "file", "bytes": 1,
        "state": "PRUNING", "cleanupEligibleAt": stamp - timedelta(days=1),
        "cleanupLeaseUntil": stamp - timedelta(seconds=1),
    })
    await repo.db.coredump_snapshot_reservations.insert_one({"id": "node-a", "used": 0, "activeTokens": []})

    assert await cleanup_released_snapshot_claims(repo, timestamp=stamp) == 1
    assert not await repo.db.coredump_snapshot_claims.find_one({"id": "interrupted"})


async def test_export_released_claim_cleanup_waits_for_replay_or_writer_references(tmp_path):
    """旧请求、未过期产物和物理写入都必须阻止导出容量声明压缩。"""
    from camera_logs.coredumps.claim_retention import cleanup_released_export_claims

    repo, stamp = await repository(tmp_path, quota=200_000), now()
    for token in ("clear", "replay", "writing"):
        await repo.db.coredump_export_reservation_claims.insert_one({
            "id": token, "nodeId": "node-a", "bytes": 1, "state": "RELEASED",
            "releasedAt": stamp - timedelta(days=2), "cleanupEligibleAt": stamp - timedelta(seconds=1),
        })
    await repo.db.coredump_export_reservations.insert_one({"id": "node-a", "used": 0})
    await repo.db.coredump_exports.insert_many([
        {"id": "clear", "status": "FAILED", "executionState": "FINISHED"},
        {"id": "replay", "status": "SUCCEEDED", "executionState": "FINISHED", "expiresAt": stamp + timedelta(hours=1)},
        {"id": "writing", "status": "CANCELLED", "executionState": "WRITING",
         "executionLeaseUntil": stamp + timedelta(hours=1)},
    ])

    assert await cleanup_released_export_claims(repo, timestamp=stamp) == 1
    assert not await repo.db.coredump_export_reservation_claims.find_one({"id": "clear"})
    assert (await repo.db.coredump_export_reservation_claims.find_one({"id": "replay"}))["state"] == "RELEASED"
    assert (await repo.db.coredump_export_reservation_claims.find_one({"id": "writing"}))["state"] == "RELEASED"


async def test_expired_writing_lease_is_not_physical_close_proof(tmp_path):
    """WRITING 即使心跳租约过期也必须保留 claim，避免并发线程继续写入时回收容量。"""
    from camera_logs.coredumps.claim_retention import cleanup_released_export_claims

    repo, stamp = await repository(tmp_path, quota=200_000), now()
    await repo.db.coredump_export_reservation_claims.insert_one({
        "id": "late-writer", "nodeId": "node-a", "bytes": 1, "state": "RELEASED",
        "releasedAt": stamp - timedelta(days=2), "cleanupEligibleAt": stamp - timedelta(seconds=1),
    })
    await repo.db.coredump_export_reservations.insert_one({"id": "node-a", "used": 0})
    await repo.db.coredump_exports.insert_one({
        "id": "late-writer", "status": "CANCELLED", "executionState": "WRITING",
        "executionLeaseUntil": stamp - timedelta(hours=1),
    })

    assert await cleanup_released_export_claims(repo, timestamp=stamp) == 0
    assert (await repo.db.coredump_export_reservation_claims.find_one({"id": "late-writer"}))["state"] == "RELEASED"


async def test_deleted_claim_rejects_late_reserve_without_current_execution_fence(tmp_path):
    """清理后迟到的旧 worker 不能仅凭旧作业 ID 再次写入配额账本。"""
    from camera_logs.coredumps.claim_retention import cleanup_released_export_claims
    from camera_logs.coredumps.jobs import _reserve

    repo, stamp = await repository(tmp_path, quota=200_000), now()
    await repo.db.coredump_export_reservation_claims.insert_one({
        "id": "replayed", "nodeId": "node-a", "bytes": 1, "state": "RELEASED",
        "releasedAt": stamp - timedelta(days=2), "cleanupEligibleAt": stamp - timedelta(seconds=1),
    })
    await repo.db.coredump_export_reservations.insert_one({"id": "node-a", "used": 0})
    assert await cleanup_released_export_claims(repo, timestamp=stamp) == 1

    with pytest.raises(RuntimeError, match="写入围栏"):
        await _reserve(repo, {"id": "replayed", "workerInstanceId": "late-worker",
                              "estimatedBytes": 1, "sources": []})
    assert not await repo.db.coredump_export_reservation_claims.find_one({"id": "replayed"})
    assert (await repo.db.coredump_export_reservations.find_one({"id": "node-a"}))["used"] == 0


async def test_deleted_snapshot_claim_rejects_late_reserve_without_freezing_fence(tmp_path):
    """快照 token 被压缩后，只有仍由 catalog 持有的 FREEZING 版本可再次预留。"""
    from camera_logs.coredumps.claim_retention import cleanup_released_snapshot_claims
    from camera_logs.coredumps.snapshots import _reserve

    repo, stamp = await repository(tmp_path), now()
    await repo.db.coredump_snapshot_claims.insert_one({
        "id": "old-freeze", "nodeId": "node-a", "fileId": "file", "version": 1, "bytes": 3,
        "state": "RELEASED", "releasedAt": stamp - timedelta(days=2),
        "cleanupEligibleAt": stamp - timedelta(seconds=1),
    })
    await repo.db.coredump_snapshot_reservations.insert_one({"id": "node-a", "used": 0, "activeTokens": []})
    assert await cleanup_released_snapshot_claims(repo, timestamp=stamp) == 1

    with pytest.raises(RuntimeError, match="冻结围栏"):
        await _reserve(repo, "old-freeze", "file", 3, version=1)
    assert not await repo.db.coredump_snapshot_claims.find_one({"id": "old-freeze"})


async def test_pruning_snapshot_release_is_already_released(tmp_path):
    """清理租约不会使迟到的幂等释放重新扣费或报告失败。"""
    from camera_logs.coredumps.snapshots import _release
    repo = await repository(tmp_path)
    await repo.db.coredump_snapshot_claims.insert_one({"id": "pruning", "nodeId": "node-a", "bytes": 3, "state": "PRUNING"})
    await repo.db.coredump_snapshot_reservations.insert_one({"id": "node-a", "used": 0, "activeTokens": []})
    await _release(repo, "pruning")
    assert (await repo.db.coredump_snapshot_reservations.find_one({"id": "node-a"}))["used"] == 0
