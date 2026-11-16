"""验证从机引导关闭异常保留 SSH 名额证据并驱动运行收尾。"""

import asyncio

import pytest
from camera_logs.collection.connections import ConnectionCloseUncertain
from camera_logs.collection.runtime import SessionRuntime
from camera_logs.collection.slave_ssh import close_bootstrap
from camera_logs.collection.ssh_admission import SshSlotUncertain
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.node.worker import Worker
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


class _CloseRaises:
    """模拟底层连接已按适配器规则携带的不确定名额证据。"""

    def __init__(self, uncertainty):
        self.uncertainty = uncertainty

    async def close(self):
        raise self.uncertainty


class _CloseUncertainThenConfirms:
    """首次关闭无收据，运行时重试同一连接后才取得传输关闭证明。"""

    def __init__(self, address, token):
        self.address = address
        self.token = token
        self.calls = 0

    async def close(self):
        self.calls += 1
        if self.calls == 1:
            raise SshSlotUncertain(self.address, self.token, admission_epoch=7)
        raise SshSlotUncertain(
            self.address, self.token, admission_epoch=7, release_confirmed=True,
        )


async def _runtime_with_bootstrap_close_failure(tmp_path, *, token, preconnect=False,
                                                release_confirmed=False):
    """通过真实工厂路径把关闭异常交给运行时，而非直接注入运行时字段。"""
    settings = Settings(_env_file=None, encryption_key=Fernet.generate_key().decode(),
                        log_root=tmp_path, node_id="node-a")
    repo = Repository(AsyncMongoMockClient().db, settings)
    await repo.initialize()
    task = {
        "id": f"task-{token}", "runId": f"run-{token}", "generation": 1,
        "nodeId": "node-a", "protocol": "SSH", "ip": "192.0.2.41", "port": 22,
        "username": "user", "passwordEncrypted": repo.encrypt("test-only"),
        "storageIdentity": "test-device", "desiredState": "RUNNING", "status": "PENDING",
    }
    await repo.db.tasks.insert_one(task)
    await repo.db.runs.insert_one({"id": task["runId"], "taskId": task["id"]})
    await repo.db.endpoint_locks.insert_one({"taskId": task["id"], "runId": task["runId"]})
    claim = {
        "taskId": task["id"], "runId": task["runId"], "generation": task["generation"],
        "nodeId": task["nodeId"], "token": token, "port": task["port"],
        "admissionEpoch": 7,
    }
    await repo.db.ssh_connection_slots.insert_one({"_id": task["ip"], "claims": [claim], "admissionEpoch": 7})

    async def factory(config):
        uncertainty = SshSlotUncertain(
            config["ip"], token, preconnect=preconnect, admission_epoch=7,
            release_confirmed=release_confirmed,
        )
        await close_bootstrap(_CloseRaises(uncertainty), config)

    runtime = SessionRuntime(repo, task, factory)
    worker = Worker(repo)
    worker.active[task["id"]] = runtime
    await asyncio.wait_for(runtime.background, 2)
    return repo, task, runtime, worker


@pytest.mark.asyncio
async def test_bootstrap_confirmed_close_preserves_evidence_and_finishes_worker_cleanup(tmp_path):
    """适配器确认传输关闭后，真实 token 必须让 stop/Worker 精确归零。"""
    repo, task, runtime, worker = await _runtime_with_bootstrap_close_failure(
        tmp_path, token="confirmed-bootstrap-token", release_confirmed=True,
    )

    await worker.finish_runtime(runtime, "release")

    saved = await repo.db.tasks.find_one({"id": task["id"]})
    assert saved["status"] == "STOPPED" and saved["nodeId"] is None
    assert task["id"] not in worker.active
    assert await repo.db.ssh_connection_slots.count_documents({"claims.taskId": task["id"]}) == 0


@pytest.mark.asyncio
async def test_bootstrap_preconnect_evidence_reconciles_and_finishes_without_closed_receipt(tmp_path):
    """尚未建连的申请未知只能走 preconnect 围栏，不能伪造关闭收据。"""
    repo, task, runtime, worker = await _runtime_with_bootstrap_close_failure(
        tmp_path, token="preconnect-bootstrap-token", preconnect=True,
    )

    await worker.finish_runtime(runtime, "release")

    saved = await repo.db.tasks.find_one({"id": task["id"]})
    assert saved["status"] == "STOPPED" and saved["nodeId"] is None
    assert not saved.get("closedReceipt")
    assert task["id"] not in worker.active
    assert await repo.db.ssh_connection_slots.count_documents({"claims.taskId": task["id"]}) == 0


@pytest.mark.asyncio
async def test_bootstrap_genuinely_unknown_close_keeps_claim_and_blocks_worker_cleanup(tmp_path):
    """没有预建连或传输关闭证明时，收尾绝不能释放真实占位。"""
    repo, task, runtime, worker = await _runtime_with_bootstrap_close_failure(
        tmp_path, token="unknown-bootstrap-token",
    )

    with pytest.raises(SshSlotUncertain):
        await worker.finish_runtime(runtime, "release")

    saved = await repo.db.tasks.find_one({"id": task["id"]})
    assert saved["status"] == "BLOCKED"
    assert task["id"] in worker.active
    assert await repo.db.ssh_connection_slots.count_documents({"claims.token": "unknown-bootstrap-token"}) == 1


@pytest.mark.asyncio
async def test_bootstrap_unknown_close_retries_same_connection_and_recovers_worker_cleanup(tmp_path):
    """首次无关闭收据时保留连接；stop 重试取得收据后才允许精确释放。"""
    settings = Settings(_env_file=None, encryption_key=Fernet.generate_key().decode(),
                        log_root=tmp_path, node_id="node-a")
    repo = Repository(AsyncMongoMockClient().db, settings)
    await repo.initialize()
    task = {
        "id": "task-retry-close", "runId": "run-retry-close", "generation": 1,
        "nodeId": "node-a", "protocol": "SSH", "ip": "192.0.2.42", "port": 22,
        "username": "user", "passwordEncrypted": repo.encrypt("test-only"),
        "storageIdentity": "test-device", "desiredState": "RUNNING", "status": "PENDING",
    }
    await repo.db.tasks.insert_one(task)
    await repo.db.runs.insert_one({"id": task["runId"], "taskId": task["id"]})
    await repo.db.endpoint_locks.insert_one({"taskId": task["id"], "runId": task["runId"]})
    await repo.db.ssh_connection_slots.insert_one({"_id": task["ip"], "admissionEpoch": 7, "claims": [{
        "taskId": task["id"], "runId": task["runId"], "generation": task["generation"],
        "nodeId": task["nodeId"], "token": "retry-close-token", "port": task["port"],
        "admissionEpoch": 7,
    }]})
    connection = _CloseUncertainThenConfirms(task["ip"], "retry-close-token")

    async def factory(config):
        await close_bootstrap(connection, config)

    runtime = SessionRuntime(repo, task, factory)
    worker = Worker(repo)
    worker.active[task["id"]] = runtime
    await asyncio.wait_for(runtime.background, 2)

    await worker.finish_runtime(runtime, "release")

    saved = await repo.db.tasks.find_one({"id": task["id"]})
    assert connection.calls == 2
    assert saved["status"] == "STOPPED" and saved["nodeId"] is None
    assert task["id"] not in worker.active
    assert await repo.db.ssh_connection_slots.count_documents({"claims.taskId": task["id"]}) == 0


@pytest.mark.asyncio
async def test_runtime_stop_retries_non_ssh_close_without_admission_reconciliation():
    """Telnet 等没有 SSH 名额的传输必须重试原句柄，不能套用名额释放逻辑。"""
    runtime = object.__new__(SessionRuntime)
    runtime.stopping = False
    runtime.tail_changed = asyncio.Condition()
    runtime.collector = None
    runtime.catalog_dirty = {}
    runtime.catalog_task = asyncio.create_task(asyncio.sleep(0))
    runtime.background = asyncio.create_task(asyncio.sleep(0))
    runtime.task = {"id": "telnet-close"}
    runtime.connection_uncertain = None
    attempts = 0

    async def retry_close():
        nonlocal attempts
        attempts += 1

    runtime.close_uncertain = ConnectionCloseUncertain(retry_close)
    runtime.error = str(runtime.close_uncertain)
    await asyncio.gather(runtime.catalog_task, runtime.background)

    await runtime.stop()

    assert attempts == 1
    assert runtime.close_uncertain is None
    assert runtime.error is None
