"""模拟调度后磁盘恶化，验证节点在建连前重新检查本机容量。"""

import asyncio
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.node.worker import Worker
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient

pytestmark = pytest.mark.usefixtures("known_node_resources")


def storage_sample(*, log: float = 50, archive: float | None = None, download: float | None = None):
    """模拟遥测线程已完成的实际文件系统快照，不回退到旧 Worker 同步磁盘调用。"""
    points = [{"filesystemId": "log", "roles": ["log"], "status": "OK", "percent": log,
               "totalBytes": 100, "usedBytes": log, "freeBytes": 100 - log}]
    archive_percent, download_percent = archive if archive is not None else 50, download if download is not None else 50
    points.append({"filesystemId": "archive", "roles": ["archiveScratch", "archiveSpool"], "status": "OK", "percent": archive_percent,
                   "totalBytes": 100, "usedBytes": archive_percent, "freeBytes": 100 - archive_percent})
    points.append({"filesystemId": "download", "roles": ["downloadTemp", "downloadOutput"], "status": "OK", "percent": download_percent,
                   "totalBytes": 100, "usedBytes": download_percent, "freeBytes": 100 - download_percent})
    return {"sampledAt": datetime.now(UTC), "scope": "HOST", "status": "OK", "cpuPercent": 10,
            "memoryPercent": 10, "resourceLimits": {"effectiveCpu": 2, "memoryLimitBytes": 1_000_000_000,
                                                        "memoryAvailableBytes": 900_000_000, "source": "TEST"}, "storage": points}


def freeze_telemetry(worker):
    """本组测试只校验 Worker 消费已完成快照，不另启真实采样线程覆盖注入值。"""
    worker.telemetry.start_if_idle = lambda: None
    worker.telemetry.sample_started = time.monotonic()


@pytest.mark.parametrize("percent", [90, 95, 100])
async def test_pending_task_waits_for_disk_recovery_before_connecting(tmp_path, percent):
    repo = Repository(AsyncMongoMockClient().db, Settings(
        encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))
    await repo.initialize()
    await repo.db.tasks.insert_one({"id": "pending", "runId": "run", "nodeId": repo.settings.node_id,
                                    "status": "PENDING", "desiredState": "RUNNING"})
    worker = Worker(repo)
    freeze_telemetry(worker)
    worker.telemetry.value = storage_sample(log=percent)
    worker.last_maintenance = time.monotonic()
    with patch("camera_logs.node.worker.SessionRuntime") as factory:
        await worker.tick()
        factory.assert_not_called()
        assert not worker.active
        task = await repo.get("tasks", "pending")
        assert task["status"] == "PENDING" and task["runId"] == "run"
        assert not (await repo.db.nodes.find_one({}))["accepting"]
    worker.telemetry.value = storage_sample(log=89)
    worker.performance_controller = type("FreshController", (), {"evaluate": lambda *_args, **_kwargs: {"effective": {"bufferMiB": 10, "writeConcurrency": 1, "batchKiB": 1, "flushIntervalMs": 1, "readMiBPerSecond": 1}, "state": "NORMAL", "admissionBlocked": False}})()
    with patch("camera_logs.node.worker.SessionRuntime") as factory:
        await worker.tick()
        factory.assert_called_once()
        assert "pending" in worker.active


async def test_disk_alerts_record_transitions_without_repeating_each_tick(tmp_path):
    repo = Repository(AsyncMongoMockClient().db, Settings(
        encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))
    await repo.initialize()
    worker = Worker(repo)
    freeze_telemetry(worker)
    worker.last_maintenance = time.monotonic()
    for percent in [79, 80, 81, 90, 91, 95, 96, 79]:
        worker.telemetry.value = storage_sample(log=percent)
        await worker.tick()
    events = [event async for event in repo.db.events.find({"type": "DISK_PRESSURE_CHANGED"})]
    assert [event["level"] for event in events] == ["WARNING", "NO_ADMISSION", "CRITICAL", "NORMAL"]


@pytest.mark.parametrize("restart", [False, True])
async def test_waiting_task_can_stop_without_opening_a_connection(tmp_path, restart):
    repo = Repository(AsyncMongoMockClient().db, Settings(
        encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))
    await repo.initialize()
    await repo.db.tasks.insert_one({"id": "pending", "runId": "run", "nodeId": repo.settings.node_id,
                                    "status": "PENDING", "desiredState": "STOPPED", "restartRequested": restart})
    await repo.db.runs.insert_one({"id": "run"})
    await repo.db.endpoint_locks.insert_one({"taskId": "pending", "runId": "run", "endpoint": "127.0.0.1:22"})
    for identifier, desired in [("start", "RUNNING"), ("stop", "STOPPED")]:
        await repo.db.operations.insert_one({"id": identifier, "taskId": "pending",
                                             "desiredState": desired, "status": "PENDING"})
    worker = Worker(repo)
    freeze_telemetry(worker)
    worker.telemetry.value = storage_sample(log=95)
    worker.last_maintenance = time.monotonic()
    with patch("camera_logs.node.worker.SessionRuntime") as factory:
        await worker.tick()
        factory.assert_not_called()
    task = await repo.get("tasks", "pending")
    assert task["status"] == "STOPPED" and task["nodeId"] is None
    assert task["desiredState"] == ("RUNNING" if restart else "STOPPED")
    assert task["restartRequested"] is False
    assert not await repo.db.endpoint_locks.count_documents({})
    assert (await repo.get("runs", "run"))["endedAt"]
    assert (await repo.get("operations", "start"))["status"] == "FAILED"
    assert (await repo.get("operations", "stop"))["status"] == "SUCCEEDED"


@pytest.mark.parametrize("percent,stopped", [(90, False), (95, True)])
async def test_existing_collection_only_stops_at_critical_disk_pressure(tmp_path, percent, stopped):
    repo = Repository(AsyncMongoMockClient().db, Settings(
        encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))
    await repo.initialize()
    task = {"id": "active", "runId": "run", "nodeId": repo.settings.node_id,
            "status": "COLLECTING", "desiredState": "RUNNING"}
    await repo.db.tasks.insert_one(task)
    runtime = SimpleNamespace(task=task, input_bytes=0, stopping=False, error=None,
                              background=asyncio.get_running_loop().create_future(),
                              background_failure=lambda: None, stop=AsyncMock())
    worker = Worker(repo)
    freeze_telemetry(worker)
    worker.telemetry.value = storage_sample(log=percent)
    worker.active[task["id"]] = runtime
    worker.last_maintenance = time.monotonic()
    await worker.tick()
    await asyncio.gather(*worker.releases.values())
    assert runtime.stop.await_count == int(stopped)
    result = await repo.get("tasks", "active")
    if stopped:
        assert result["status"] == "ERROR" and result["desiredState"] == "STOPPED"
        assert "磁盘" in result["error"]
    else:
        assert result["status"] == "COLLECTING" and task["id"] in worker.active


@pytest.mark.parametrize("role", ["archive", "download"])
async def test_external_storage_pressure_does_not_stop_existing_collection(tmp_path, role):
    """外置归档/下载盘满不能复用正文盘的保护性断开语义。"""
    repo = Repository(AsyncMongoMockClient().db, Settings(
        encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))
    await repo.initialize()
    task = {"id": "active", "runId": "run", "nodeId": repo.settings.node_id,
            "status": "COLLECTING", "desiredState": "RUNNING"}
    await repo.db.tasks.insert_one(task)
    runtime = SimpleNamespace(task=task, input_bytes=0, stopping=False, error=None,
                              background=asyncio.get_running_loop().create_future(),
                              background_failure=lambda: None, stop=AsyncMock())
    worker = Worker(repo)
    freeze_telemetry(worker)
    worker.active[task["id"]] = runtime
    worker.last_maintenance = time.monotonic()
    worker.telemetry.value = storage_sample(log=50, archive=96 if role == "archive" else None,
                                            download=96 if role == "download" else None)
    await worker.tick()
    heartbeat = await repo.get("nodes", repo.settings.node_id)
    assert runtime.stop.await_count == 0
    assert (heartbeat["storageAdmission"]["collectingBlocked"] if role == "archive"
            else heartbeat["storageAdmission"]["downloadBlocked"])
    assert heartbeat["accepting"] is (role == "download")


async def test_slow_write_blocks_new_connection_without_stopping_existing_collection(tmp_path):
    """写入延迟超限只关闭本地准入，恢复后允许排队任务建立新会话。"""
    repo = Repository(AsyncMongoMockClient().db, Settings(
        encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))
    await repo.initialize()
    active_task = {"id": "active", "runId": "active-run", "nodeId": repo.settings.node_id,
                   "status": "COLLECTING", "desiredState": "RUNNING"}
    pending_task = {"id": "pending", "runId": "pending-run", "nodeId": repo.settings.node_id,
                    "status": "PENDING", "desiredState": "RUNNING"}
    await repo.db.tasks.insert_many([active_task, pending_task])
    metrics = {"p99Ms": 100.0, "samples": 3, "pendingMs": 250.0, "windowSeconds": 60}
    collector = SimpleNamespace(session_id="session", write_latency=SimpleNamespace(snapshot=lambda: dict(metrics)))
    runtime = SimpleNamespace(
        task=active_task,
        collector=collector,
        input_bytes=0,
        stopping=False,
        error=None,
        background=asyncio.get_running_loop().create_future(),
        background_failure=lambda: None,
        stop=AsyncMock(),
    )
    worker = Worker(repo)
    freeze_telemetry(worker)
    worker.telemetry.value = storage_sample()
    worker.active[active_task["id"]] = runtime
    worker.last_maintenance = time.monotonic()
    with patch("camera_logs.node.worker.SessionRuntime") as factory:
        await worker.tick()
        factory.assert_not_called()
        heartbeat = await repo.get("nodes", repo.settings.node_id)
        assert heartbeat["accepting"] is False
        assert heartbeat["writeLatencyMs"] == 250.0
        assert heartbeat["writeLatencySamples"] == 3
        assert heartbeat["writeLatencyWindowSeconds"] == 60
        assert heartbeat["writeIoLatencyMs"] == 0.0
        assert heartbeat["writeIoLatencyP99Ms"] == 0.0
        assert heartbeat["writeIoLatencySamples"] == 0
        assert runtime.stop.await_count == 0

        metrics.update({"p99Ms": 0.0, "samples": 0, "pendingMs": 0.0})
        await worker.tick()
        factory.assert_called_once()
        heartbeat = await repo.get("nodes", repo.settings.node_id)
        assert heartbeat["accepting"] is True
        assert heartbeat["writeLatencyMs"] == 0.0
        assert heartbeat["writeLatencySamples"] == 0
        assert heartbeat["writeIoLatencyMs"] == 0.0
        assert heartbeat["writeIoLatencyP99Ms"] == 0.0
        assert heartbeat["writeIoLatencySamples"] == 0
        assert runtime.stop.await_count == 0


async def test_worker_reports_actual_write_io_latency_separately_from_batch_wait(tmp_path):
    """节点心跳保留总等待准入指标，并单列真实写盘耗时供 AUTO 判断。"""
    repo = Repository(AsyncMongoMockClient().db, Settings(
        encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))
    await repo.initialize()
    total = {"p99Ms": 100.0, "samples": 3, "pendingMs": 250.0, "windowSeconds": 60}
    io = {"p99Ms": 12.0, "samples": 2, "pendingMs": 8.0, "windowSeconds": 60}
    collector = SimpleNamespace(
        write_latency=SimpleNamespace(snapshot=lambda: dict(total)),
        write_io_latency=SimpleNamespace(snapshot=lambda: dict(io)),
    )
    worker = Worker(repo)
    worker.active["active"] = SimpleNamespace(collector=collector)

    assert worker.write_latency() == {
        "writeLatencyMs": 250.0,
        "writeLatencySamples": 3,
        "writeLatencyPendingMs": 250.0,
        "writeLatencyWindowSeconds": 60,
        "writeIoLatencyMs": 12.0,
        "writeIoLatencyP99Ms": 12.0,
        "writeIoLatencySamples": 2,
        "writeIoLatencyPendingMs": 8.0,
        "writeIoLatencyWindowSeconds": 60,
    }


async def test_worker_write_diagnostic_snapshot_selects_slowest_session_and_shared_metrics(tmp_path, monkeypatch):
    """诊断只关联最慢会话，并同时保留共享缓冲、写槽和 loop 采样以区分压力来源。"""
    repo = Repository(AsyncMongoMockClient().db, Settings(
        encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))
    worker = Worker(repo)
    fast = {"p99Ms": 20.0, "samples": 1, "pendingMs": 0.0, "windowSeconds": 60}
    slow = {"p99Ms": 100.0, "samples": 2, "pendingMs": 900.0, "windowSeconds": 60}
    worker.active = {
        "fast": SimpleNamespace(task={"id": "fast", "runId": "fast-run"}, collector=SimpleNamespace(
            session_id="fast-session", write_latency=SimpleNamespace(snapshot=lambda: dict(fast)))),
        "slow": SimpleNamespace(task={"id": "slow", "runId": "slow-run"}, collector=SimpleNamespace(
            session_id="slow-session", write_latency=SimpleNamespace(snapshot=lambda: dict(slow)))),
    }
    monkeypatch.setattr("camera_logs.collection.buffering.snapshot", lambda: {"reservedBytes": 7, "limitBytes": 9, "oldestPendingMs": 900})
    monkeypatch.setattr("camera_logs.logs.write_io.snapshot", lambda: {"active": 4, "waiting": 79})

    snapshot = worker.write_diagnostic_snapshot()
    assert snapshot["task"] == {"taskId": "slow", "runId": "slow-run", "sessionId": "slow-session"}
    assert snapshot["endToEnd"]["pendingMs"] == 900.0
    assert snapshot["buffer"]["limitBytes"] == 9 and snapshot["writeExecutor"]["waiting"] == 79


async def test_write_pressure_events_only_record_threshold_crossings(tmp_path):
    """连续的相同写压状态只更新心跳，不重复写入节点压力事件。"""
    repo = Repository(AsyncMongoMockClient().db, Settings(
        encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))
    await repo.initialize()
    metrics = {"p99Ms": 201.0, "samples": 1, "pendingMs": 0.0, "windowSeconds": 60}
    collector = SimpleNamespace(session_id="session", write_latency=SimpleNamespace(snapshot=lambda: dict(metrics)))
    task = {"id": "active", "runId": "run", "nodeId": repo.settings.node_id,
            "status": "COLLECTING", "desiredState": "RUNNING"}
    runtime = SimpleNamespace(
        task=task,
        collector=collector,
        input_bytes=0,
        stopping=False,
        error=None,
        background=asyncio.get_running_loop().create_future(),
        background_failure=lambda: None,
        stop=AsyncMock(),
    )
    await repo.db.tasks.insert_one(task)
    worker = Worker(repo)
    freeze_telemetry(worker)
    worker.telemetry.value = storage_sample()
    worker.active[task["id"]] = runtime
    worker.last_maintenance = time.monotonic()
    await worker.tick()
    await worker.tick()
    metrics["p99Ms"] = 200.0
    await worker.tick()
    await worker.tick()
    events = [event async for event in repo.db.events.find({"type": "WRITE_PRESSURE_CHANGED"})]
    assert [event["level"] for event in events] == ["NO_ADMISSION", "NORMAL"]
    assert [event["previousLevel"] for event in events] == ["NORMAL", "NO_ADMISSION"]


async def test_input_rate_limit_blocks_new_runtime_but_keeps_existing(tmp_path):
    """已分配任务也需本机复核输入速率；降低流量后准入恢复，不停止旧运行。"""
    repo = Repository(AsyncMongoMockClient().db, Settings(
        encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))
    await repo.initialize()
    active = {"id": "active", "runId": "run", "nodeId": repo.settings.node_id,
              "status": "COLLECTING", "desiredState": "RUNNING"}
    await repo.db.tasks.insert_many([active, {"id": "pending", "runId": "new-run",
        "nodeId": repo.settings.node_id, "status": "PENDING", "desiredState": "RUNNING"}])
    await repo.db.node_configs.insert_one({"id": repo.settings.node_id, "inputRateLimitMiB": 1})
    runtime = SimpleNamespace(task=active, input_bytes=0, stopping=False, error=None,
        background=asyncio.get_running_loop().create_future(), background_failure=lambda: None, stop=AsyncMock())
    worker = Worker(repo)
    freeze_telemetry(worker)
    worker.telemetry.value = storage_sample()
    worker.active["active"] = runtime
    worker.last_maintenance = time.monotonic()
    with patch.object(worker.input_rate, "sample", side_effect=[1024 * 1024, 0]), \
         patch("camera_logs.node.worker.SessionRuntime") as factory:
        await worker.tick()
        factory.assert_not_called()
        assert not (await repo.get("nodes", repo.settings.node_id))["accepting"]
        runtime.stop.assert_not_awaited()
        await worker.tick()
        factory.assert_called_once()
        assert (await repo.get("nodes", repo.settings.node_id))["accepting"]
        runtime.stop.assert_not_awaited()


async def test_unknown_or_stale_storage_blocks_new_collection_and_download_but_not_active_runtime(tmp_path):
    """首轮、超时或过期采样只能保守关闭新准入，不能据此断开既有接收器。"""
    repo = Repository(AsyncMongoMockClient().db, Settings(
        encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))
    await repo.initialize()
    active_task = {"id": "active", "runId": "active-run", "nodeId": repo.settings.node_id,
                   "status": "COLLECTING", "desiredState": "RUNNING"}
    pending_task = {"id": "pending", "runId": "pending-run", "nodeId": repo.settings.node_id,
                    "status": "PENDING", "desiredState": "RUNNING"}
    await repo.db.tasks.insert_many([active_task, pending_task])
    runtime = SimpleNamespace(task=active_task, input_bytes=0, stopping=False, error=None,
                              background=asyncio.get_running_loop().create_future(),
                              background_failure=lambda: None, stop=AsyncMock())
    worker = Worker(repo)
    freeze_telemetry(worker)
    worker.telemetry.value.pop("storage", None)  # 明确注入首轮尚无存储样本。
    worker.active[active_task["id"]] = runtime
    worker.last_maintenance = time.monotonic()

    with patch("camera_logs.node.worker.SessionRuntime") as factory:
        await worker.tick()
        heartbeat = await repo.get("nodes", repo.settings.node_id)
        factory.assert_not_called()
        runtime.stop.assert_not_awaited()
        assert heartbeat["storageAdmission"] == {"collectingBlocked": True, "downloadBlocked": True}
        assert heartbeat["accepting"] is False

        worker.telemetry.value = storage_sample()
        worker.telemetry.sample_started -= 16
        await worker.tick()
        heartbeat = await repo.get("nodes", repo.settings.node_id)
        factory.assert_not_called()
        runtime.stop.assert_not_awaited()
        assert heartbeat["storageAdmission"] == {"collectingBlocked": True, "downloadBlocked": True}

        worker.telemetry.value = storage_sample()
        worker.telemetry.sample_started = time.monotonic()
        await worker.tick()
        factory.assert_called_once()
        assert heartbeat["accepting"] is False
        assert (await repo.get("nodes", repo.settings.node_id))["accepting"] is True
