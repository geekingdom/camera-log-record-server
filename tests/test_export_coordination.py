"""导出协调节点的选择、队列迁移和终态围栏回归。"""

from datetime import timedelta

import pytest
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.logs.export_coordination import choose_coordinator, maintain_queued_exports
from cryptography.fernet import Fernet
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient


def repository(tmp_path):
    return Repository(AsyncMongoMockClient().db, Settings(_env_file=None, encryption_key=Fernet.generate_key().decode(),
                                                           log_root=tmp_path, node_id="node-a", start_background=False))


async def node(repo, identifier, *, heartbeat=None, blocked=False):
    await repo.db.nodes.insert_one({"id": identifier, "heartbeat": heartbeat or now(), "accepting": False,
                                    "storageAdmission": {"downloadBlocked": blocked}})


@pytest.mark.usefixtures("mock_claim_transaction")
async def test_selection_prefers_healthy_source_but_falls_back_without_accepting(tmp_path):
    repo = repository(tmp_path)
    await node(repo, "source-offline", heartbeat=now() - timedelta(seconds=31))
    await node(repo, "fallback")
    assert await choose_coordinator(repo, ["source-offline", "fallback"]) == "fallback"
    assert await choose_coordinator(repo, ["source-offline"]) == "fallback"


@pytest.mark.usefixtures("mock_claim_transaction")
async def test_selection_rejects_when_no_online_download_node(tmp_path):
    repo = repository(tmp_path)
    await node(repo, "blocked", blocked=True)
    with pytest.raises(HTTPException, match="健康且可下载") as raised:
        await choose_coordinator(repo, ["blocked"])
    assert raised.value.status_code == 503


@pytest.mark.usefixtures("mock_claim_transaction")
async def test_maintenance_cas_reroutes_queued_but_never_running(tmp_path):
    repo = repository(tmp_path)
    await node(repo, "old", heartbeat=now() - timedelta(seconds=31))
    await node(repo, "new")
    await repo.db.jobs.insert_many([
        {"id": "queued", "kind": "DOWNLOAD", "status": "QUEUED", "nodeId": "old", "actor": "u", "createdAt": now(),
         "executionExpiresAt": now() + timedelta(hours=1)},
        {"id": "running", "kind": "DOWNLOAD", "status": "RUNNING", "nodeId": "old", "actor": "u", "createdAt": now(),
         "executionToken": "token", "workerInstanceId": "worker", "executionExpiresAt": now() + timedelta(hours=1)},
    ])
    assert await maintain_queued_exports(repo) == 1
    assert (await repo.db.jobs.find_one({"id": "queued"}))["nodeId"] == "new"
    assert (await repo.db.jobs.find_one({"id": "running"}))["nodeId"] == "old"
    assert await repo.db.audit.count_documents({"action": "reroute_export_coordinator", "targetId": "queued"}) == 1


@pytest.mark.usefixtures("mock_claim_transaction")
async def test_maintenance_expires_before_reroute_and_keeps_batch_bounded(tmp_path):
    repo = repository(tmp_path)
    await node(repo, "new")
    for number in range(101):
        await repo.db.jobs.insert_one({"id": f"job-{number:03}", "kind": "DOWNLOAD", "status": "QUEUED", "nodeId": "missing",
                                       "actor": "u", "createdAt": now() + timedelta(seconds=number),
                                       "executionExpiresAt": now() - timedelta(seconds=1)})
    assert await maintain_queued_exports(repo) == 100
    assert await repo.db.jobs.count_documents({"status": "EXPIRED"}) == 100
    assert (await repo.db.jobs.find_one({"id": "job-100"}))["status"] == "QUEUED"


@pytest.mark.usefixtures("mock_claim_transaction")
async def test_rotation_reaches_offline_suffix_and_coredump_collection(tmp_path):
    repo = repository(tmp_path)
    await node(repo, "healthy")
    await node(repo, "offline", heartbeat=now() - timedelta(seconds=31))
    for number in range(100):
        await repo.db.jobs.insert_one({"id": f"a{number:03}", "status": "QUEUED", "nodeId": "healthy", "createdAt": now()})
    await repo.db.jobs.insert_one({"id": "z-offline", "status": "QUEUED", "nodeId": "offline", "createdAt": now()})
    await repo.db.coredump_exports.insert_one({"id": "core", "status": "QUEUED", "coordinatorNodeId": "offline", "createdAt": now()})
    assert await maintain_queued_exports(repo) == 0
    assert await maintain_queued_exports(repo) == 2
    assert (await repo.db.coredump_exports.find_one({"id": "core"}))["coordinatorNodeId"] == "healthy"
    assert (await repo.db.jobs.find_one({"id": "z-offline"}))["nodeId"] == "healthy"


@pytest.mark.usefixtures("mock_claim_transaction")
async def test_maintenance_skips_claimed_pages_and_eventually_reaches_both_queue_candidates(tmp_path):
    """已领取 QUEUED 项也推进游标；字段值为 null 时仍不能被重新协调。"""
    repo = repository(tmp_path)
    await node(repo, "healthy")
    await node(repo, "offline", heartbeat=now() - timedelta(seconds=31))
    for collection, coordinator in ((repo.db.jobs, "nodeId"), (repo.db.coredump_exports, "coordinatorNodeId")):
        prefix = "job" if collection.name == "jobs" else "core"
        await collection.insert_many([
            {"id": f"{prefix}-claimed-{number:04}", "status": "QUEUED", coordinator: "offline",
             "workerInstanceId": None if number % 2 else "worker", "executionToken": "token"}
            for number in range(1000)
        ])
        await collection.insert_one({"id": f"{prefix}-pending", "status": "QUEUED", coordinator: "offline"})

    for _ in range(22):
        await maintain_queued_exports(repo)

    assert (await repo.db.jobs.find_one({"id": "job-pending"}))["nodeId"] == "healthy"
    assert (await repo.db.coredump_exports.find_one({"id": "core-pending"}))["coordinatorNodeId"] == "healthy"
    assert await repo.db.audit.count_documents({"action": "reroute_export_coordinator", "targetId": "job-pending"}) == 1
    assert await repo.db.audit.count_documents({"action": "reroute_export_coordinator", "targetId": "core-pending"}) == 1
