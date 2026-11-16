"""验证真实连接工厂在关闭不确定时保留同一传输的重试能力。"""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest
from camera_logs.collection import connections, slave_ssh
from camera_logs.collection.connections import ConnectionCloseUncertain, _connect_ssh, _connect_telnet
from camera_logs.collection.runtime import SessionRuntime
from camera_logs.collection.ssh_admission import SshAdmission, SshSlotUncertain, normalize_ssh_endpoint
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.node.worker import Worker
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


def test_host_ssh_factory_retry_callback_closes_the_original_client_once(monkeypatch):
    """HOST 工厂的真实闭包在首次关闭未知后重试同一 client，且只释放一次名额。"""
    class Client:
        def __init__(self):
            self.close_calls = self.wait_calls = self.abort_calls = 0

        async def create_process(self, **_kwargs):
            raise RuntimeError("shell unavailable")

        def close(self):
            self.close_calls += 1

        def abort(self):
            self.abort_calls += 1

        async def wait_closed(self):
            self.wait_calls += 1
            if self.wait_calls == 1:
                raise ConnectionResetError("close unknown")

    class Admission:
        def __init__(self):
            self.acquire_calls = self.release_calls = 0

        async def acquire(self):
            self.acquire_calls += 1

        async def release(self):
            self.release_calls += 1

    client, admission = Client(), Admission()

    async def connect(*_args, **_kwargs):
        return client

    monkeypatch.setitem(sys.modules, "asyncssh", SimpleNamespace(connect=connect))

    async def scenario():
        with pytest.raises(SshSlotUncertain) as raised:
            await _connect_ssh(
                {"username": "u", "password": "p", "_sshAdmission": admission}, "192.0.2.71", 22,
            )
        retry_close = raised.value.retry_close
        assert retry_close is not None
        await retry_close()
        await retry_close()

    asyncio.run(scenario())

    assert admission.acquire_calls == 1
    assert admission.release_calls == 1
    assert client.close_calls == 2
    assert client.abort_calls == 1


@pytest.mark.parametrize("protocol", ["TELNET_DEVICE", "TELNET_SERIAL"])
def test_telnet_factory_retry_callback_closes_the_observed_writer(monkeypatch, protocol):
    """两类 Telnet 经真实工厂保存的 writer 均可在首次关闭未知后继续重试。"""
    class Writer:
        def __init__(self):
            self.close_calls = self.wait_calls = self.abort_calls = 0

        def close(self):
            self.close_calls += 1

        def abort(self):
            self.abort_calls += 1

        async def wait_closed(self):
            self.wait_calls += 1
            if self.wait_calls == 1:
                raise ConnectionResetError("close unknown")

    writer = Writer()

    async def open_connection(**_kwargs):
        return object(), writer

    async def fail_login(*_args):
        raise RuntimeError("login rejected")

    monkeypatch.setitem(sys.modules, "telnetlib3", SimpleNamespace(open_connection=open_connection))
    monkeypatch.setattr(connections, "_telnet_login", fail_login)

    async def scenario():
        with pytest.raises(ConnectionCloseUncertain) as raised:
            await _connect_telnet(
                {"protocol": protocol, "username": "u", "password": "p"}, "192.0.2.72", 23,
            )
        await raised.value.retry_close()

    asyncio.run(scenario())

    assert writer.close_calls == 2
    assert writer.wait_calls == 2
    assert writer.abort_calls == 1


@pytest.mark.asyncio
async def test_slave_factory_reconciles_actual_extended_port_and_keeps_other_claim(monkeypatch, tmp_path):
    """从机工厂切换端口后，关闭未知只能回收真实扩展端口的本运行 claim。"""
    repo = Repository(AsyncMongoMockClient().db, Settings(
        _env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path, node_id="node-a",
    ))
    await repo.initialize()
    task = {
        "id": "slave-recovery", "runId": "slave-run", "generation": 1, "nodeId": "node-a",
        "protocol": "SSH", "sshTarget": "SLAVE_1", "resourceId": "resource-a", "ip": "192.0.2.73",
        "port": 22, "username": "u", "passwordEncrypted": repo.encrypt("p"), "storageIdentity": "test",
        "desiredState": "RUNNING", "status": "PENDING",
    }
    await repo.db.tasks.insert_one(task)
    await repo.db.runs.insert_one({"id": task["runId"], "taskId": task["id"]})
    await repo.db.endpoint_locks.insert_one({"taskId": task["id"], "runId": task["runId"]})
    actual_port = 18080
    other_config = task | {"id": "other", "runId": "other-run", "nodeId": "node-b", "port": actual_port}
    other = SshAdmission(repo, other_config)
    other_token = await other.acquire()

    class Process:
        def close(self):
            pass

    class Client:
        async def create_process(self, **_kwargs):
            return Process()

        def close(self):
            pass

        async def wait_closed(self):
            return None

    class Bootstrap:
        def __init__(self, connection, *_args):
            self.connection = connection

        async def enter_slave(self, *_args):
            raise RuntimeError("synthetic bootstrap failure")

        async def close(self):
            await self.connection.close()

    async def ssh_connect(*_args, **_kwargs):
        return Client()

    monkeypatch.setitem(sys.modules, "asyncssh", SimpleNamespace(connect=ssh_connect))
    monkeypatch.setattr(slave_ssh, "shared_port", lambda *_args: _value(actual_port))
    monkeypatch.setattr(slave_ssh, "ensure_service", lambda *_args: _value(None))
    monkeypatch.setattr(slave_ssh, "active_task", lambda *_args: _value({"id": "resource-a"}))
    monkeypatch.setattr(slave_ssh, "ShellBootstrap", Bootstrap)
    monkeypatch.setattr(slave_ssh, "record_slave_bootstrap_event", lambda *_args, **_kwargs: _value(None))

    slots = repo.db.ssh_connection_slots
    original_update = type(slots).update_one
    release_cancelled = False

    async def cancel_first_release(collection, selector, update, *args, **kwargs):
        nonlocal release_cancelled
        if "$pull" in update and not release_cancelled:
            release_cancelled = True
            raise asyncio.CancelledError()
        return await original_update(collection, selector, update, *args, **kwargs)

    monkeypatch.setattr(type(slots), "update_one", cancel_first_release)

    async def direct_connect(config):
        admitted = dict(config) | {"_sshAdmission": SshAdmission(repo, config)}
        return await connections.connect(admitted)

    worker = Worker(repo)

    async def admitted_connect(config):
        # 与 Worker.tick 内的嵌套工厂保持同一 SSH 从机分支和 direct_connect 组合。
        return await slave_ssh.connect_slave(worker, config, direct_connect)

    runtime = SessionRuntime(repo, task, admitted_connect)
    worker.active[task["id"]] = runtime
    await asyncio.wait_for(runtime.background, 1)
    assert runtime.connection_uncertain is not None

    await worker.finish_runtime(runtime, "release")

    endpoint = normalize_ssh_endpoint(task["ip"], actual_port)
    slot = await repo.db.ssh_connection_slots.find_one({"_id": endpoint})
    assert release_cancelled
    assert task["id"] not in worker.active
    assert [claim["token"] for claim in slot["claims"]] == [other_token]
    assert slot["claims"][0]["port"] == actual_port
    assert await repo.db.ssh_connection_slots.count_documents({"_id": task["ip"], "claims.taskId": task["id"]}) == 0


async def _value(value):
    """为从机工厂的异步协作者提供简短、无副作用的测试替身。"""
    return value
