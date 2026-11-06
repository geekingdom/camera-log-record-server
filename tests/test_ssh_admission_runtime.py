"""准入结果未知必须阻塞运行，不能把尚无连接对象当作已关闭证明。"""

import asyncio

import pytest
from camera_logs.collection.runtime import SessionRuntime
from camera_logs.collection.ssh_admission import SshSlotUncertain
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.node.worker import Worker
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


@pytest.mark.asyncio
async def test_unknown_factory_reservation_reconciles_preconnect_slot_without_closed_receipt(tmp_path):
    settings = Settings(_env_file=None, encryption_key=Fernet.generate_key().decode(),
                        log_root=tmp_path, node_id="node-a")
    repo = Repository(AsyncMongoMockClient().db, settings)
    await repo.initialize()
    task = {"id": "task-a", "runId": "run-a", "generation": 1, "nodeId": "node-a",
            "protocol": "SSH", "ip": "192.0.2.1", "port": 22, "username": "user",
            "passwordEncrypted": repo.encrypt("test-only"), "storageIdentity": "test-device",
            "desiredState": "RUNNING", "status": "PENDING"}
    await repo.db.tasks.insert_one(task)

    await repo.db.ssh_connection_slots.insert_one({"_id": "192.0.2.1", "claims": [{
        "taskId": task["id"], "runId": task["runId"], "generation": task["generation"],
        "nodeId": task["nodeId"], "token": "unknown-token", "port": task["port"],
    }]})

    async def unknown(_config):
        raise SshSlotUncertain("192.0.2.1", "unknown-token", preconnect=True)

    runtime = SessionRuntime(repo, task, unknown)
    worker = Worker(repo)
    worker.active[task["id"]] = runtime
    await asyncio.wait_for(runtime.background, 2)
    await worker.finish_runtime(runtime, "release")
    saved = await repo.db.tasks.find_one({"id": task["id"]})
    assert saved["status"] == "STOPPED" and saved["nodeId"] is None
    assert not saved.get("closedReceipt")
    assert await repo.db.ssh_connection_slots.count_documents({"claims.taskId": task["id"]}) == 0
    assert runtime.catalog_task.done()


@pytest.mark.asyncio
async def test_confirmed_closed_admission_release_reconciles_unknown_slot_without_blocking_stop(tmp_path):
    """SSH 传输已确认关闭时，未知的 Mongo 名额删除可精确补齐，不能卡住运行收尾。"""
    settings = Settings(_env_file=None, encryption_key=Fernet.generate_key().decode(),
                        log_root=tmp_path, node_id="node-a")
    repo = Repository(AsyncMongoMockClient().db, settings)
    await repo.initialize()
    task = {"id": "task-closed", "runId": "run-closed", "generation": 1, "nodeId": "node-a",
            "protocol": "SSH", "ip": "192.0.2.9", "port": 22}
    await repo.db.ssh_connection_slots.insert_one({"_id": task["ip"], "claims": [{
        "taskId": task["id"], "runId": task["runId"], "generation": task["generation"],
        "nodeId": task["nodeId"], "token": "closed-token", "port": task["port"],
    }]})

    runtime = object.__new__(SessionRuntime)
    runtime.stopping = False
    runtime.tail_changed = asyncio.Condition()
    runtime.collector = None
    runtime.catalog_dirty = {}
    runtime.catalog_task = asyncio.create_task(asyncio.sleep(0))
    runtime.background = asyncio.create_task(asyncio.sleep(0))
    runtime.repo = repo
    runtime.task = task
    runtime.preconnect_slot_reconciled = False
    runtime.connection_uncertain = SshSlotUncertain(
        task["ip"], "closed-token", release_confirmed=True,
    )
    runtime.error = str(runtime.connection_uncertain)
    await asyncio.gather(runtime.catalog_task, runtime.background)

    await runtime.stop()

    assert runtime.connection_uncertain is None
    assert runtime.error is None
    assert await repo.db.ssh_connection_slots.count_documents({"claims.taskId": task["id"]}) == 0


@pytest.mark.asyncio
async def test_confirmed_closed_admission_release_finishes_worker_runtime(tmp_path):
    """收尾已确认连接关闭后，Worker 必须移除 active 运行而非无限 BLOCKED。"""
    settings = Settings(_env_file=None, encryption_key=Fernet.generate_key().decode(),
                        log_root=tmp_path, node_id="node-a")
    repo = Repository(AsyncMongoMockClient().db, settings)
    await repo.initialize()
    task = {"id": "task-worker-closed", "runId": "run-worker-closed", "generation": 1,
            "nodeId": "node-a", "protocol": "SSH", "ip": "192.0.2.10", "port": 22,
            "username": "user", "passwordEncrypted": repo.encrypt("test-only"),
            "storageIdentity": "test-device", "desiredState": "RUNNING", "status": "PENDING"}
    await repo.db.tasks.insert_one(task)
    await repo.db.runs.insert_one({"id": task["runId"], "taskId": task["id"]})
    await repo.db.endpoint_locks.insert_one({"taskId": task["id"], "runId": task["runId"]})
    await repo.db.ssh_connection_slots.insert_one({"_id": task["ip"], "claims": [{
        "taskId": task["id"], "runId": task["runId"], "generation": task["generation"],
        "nodeId": task["nodeId"], "token": "closed-worker-token", "port": task["port"],
    }]})

    async def confirmed_closed(_config):
        raise SshSlotUncertain(task["ip"], "closed-worker-token", release_confirmed=True)

    runtime = SessionRuntime(repo, task, confirmed_closed)
    worker = Worker(repo)
    worker.active[task["id"]] = runtime
    await asyncio.wait_for(runtime.background, 2)

    await worker.finish_runtime(runtime, "release")

    saved = await repo.db.tasks.find_one({"id": task["id"]})
    assert saved["status"] == "STOPPED" and saved["nodeId"] is None
    assert task["id"] not in worker.active
    assert await repo.db.ssh_connection_slots.count_documents({"claims.taskId": task["id"]}) == 0


@pytest.mark.asyncio
async def test_repeated_unknown_stop_does_not_grow_stored_traceback(tmp_path):
    """未知连接不得假冒关闭；反复停止也不能把历史异常栈无限留在内存和日志。"""
    runtime = object.__new__(SessionRuntime)
    runtime.collector = None
    runtime.catalog_dirty = {}
    runtime.catalog_task = asyncio.create_task(asyncio.sleep(0))
    runtime.background = asyncio.create_task(asyncio.sleep(0))
    runtime.task = {"id": "uncertain"}
    runtime.tail_changed = asyncio.Condition()
    runtime.connection_uncertain = SshSlotUncertain("192.0.2.1", "token")
    await asyncio.gather(runtime.catalog_task, runtime.background)
    lengths = []
    for _ in range(100):
        with pytest.raises(SshSlotUncertain) as info:
            await runtime.stop()
        import traceback
        lengths.append(len(traceback.extract_tb(info.value.__traceback__)))
    assert len(set(lengths)) == 1
    assert runtime.connection_uncertain.__traceback__ is None
