"""验证四类建连关闭未知都经运行时重试同一对象后完成 Worker 收尾。"""

import asyncio

import pytest
from camera_logs.collection.connections import ConnectionCloseUncertain
from camera_logs.collection.runtime import SessionRuntime
from camera_logs.collection.ssh_admission import SshSlotUncertain
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.node.worker import Worker
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


async def _runtime(tmp_path, *, protocol, factory, claim=None):
    repo = Repository(AsyncMongoMockClient().db, Settings(
        _env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path, node_id="node-a",
    ))
    await repo.initialize()
    task = {"id": f"task-{protocol}", "runId": f"run-{protocol}", "generation": 1, "nodeId": "node-a",
            "protocol": protocol, "ip": "192.0.2.61", "port": 22, "username": "u",
            "passwordEncrypted": repo.encrypt("p"), "storageIdentity": "test", "desiredState": "RUNNING", "status": "PENDING"}
    await repo.db.tasks.insert_one(task)
    await repo.db.runs.insert_one({"id": task["runId"], "taskId": task["id"]})
    await repo.db.endpoint_locks.insert_one({"taskId": task["id"], "runId": task["runId"]})
    if claim:
        await repo.db.ssh_connection_slots.insert_one({"_id": task["ip"], "admissionEpoch": 3, "claims": [claim(task)]})
    runtime, worker = SessionRuntime(repo, task, factory(task)), Worker(repo)
    worker.active[task["id"]] = runtime
    await asyncio.wait_for(runtime.background, 1)
    return repo, task, runtime, worker


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["TELNET_DEVICE", "TELNET_SERIAL"])
async def test_telnet_unknown_close_blocks_reconnect_then_worker_retries_same_writer(tmp_path, protocol):
    calls = closes = 0
    def factory(_task):
        async def connect(_config):
            nonlocal calls
            calls += 1
            async def retry():
                nonlocal closes
                closes += 1
            raise ConnectionCloseUncertain(retry)
        return connect
    repo, task, runtime, worker = await _runtime(tmp_path, protocol=protocol, factory=factory)
    assert calls == 1
    await worker.finish_runtime(runtime, "release")
    assert closes == 1 and task["id"] not in worker.active
    assert (await repo.db.tasks.find_one({"id": task["id"]}))["status"] == "STOPPED"


@pytest.mark.asyncio
async def test_host_admission_unknown_close_retries_then_removes_only_its_claim(tmp_path):
    calls = closes = 0
    def claim(task):
        return {"taskId": task["id"], "runId": task["runId"], "generation": 1, "nodeId": "node-a", "token": "own", "port": 22, "admissionEpoch": 3}
    def factory(task):
        async def connect(_config):
            nonlocal calls
            calls += 1
            async def retry():
                nonlocal closes
                closes += 1
                raise SshSlotUncertain(task["ip"], "own", admission_epoch=3, release_confirmed=True)
            raise SshSlotUncertain(task["ip"], "own", admission_epoch=3, retry_close=retry)
        return connect
    repo, task, runtime, worker = await _runtime(tmp_path, protocol="SSH", factory=factory, claim=claim)
    await repo.db.ssh_connection_slots.update_one({"_id": task["ip"]}, {"$push": {"claims": {"taskId": "other", "runId": "other", "generation": 1, "nodeId": "b", "token": "other", "port": 22, "admissionEpoch": 3}}})
    assert calls == 1
    await worker.finish_runtime(runtime, "release")
    slot = await repo.db.ssh_connection_slots.find_one({"_id": task["ip"]})
    assert closes == 1 and task["id"] not in worker.active
    assert [item["token"] for item in slot["claims"]] == ["other"]


@pytest.mark.asyncio
async def test_host_local_slot_retry_callback_is_idempotent(tmp_path):
    calls = releases = 0
    released = False
    def factory(_task):
        async def connect(_config):
            nonlocal calls
            calls += 1
            async def retry():
                nonlocal releases, released
                if not released:
                    releases += 1
                    released = True
            raise SshSlotUncertain("192.0.2.61", "", retry_close=retry)
        return connect
    _repo, task, runtime, worker = await _runtime(tmp_path, protocol="SSH", factory=factory)
    await worker.finish_runtime(runtime, "release")
    await runtime.stop()
    assert calls == 1 and releases == 1 and task["id"] not in worker.active
