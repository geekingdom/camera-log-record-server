"""资源级 Coredump 租约协调器回归。"""

import logging
from datetime import UTC, timedelta
from types import SimpleNamespace

import pytest
from camera_logs.collection.coredump_lease import (
    guard_coredump_cleanup,
    guard_coredump_monitor,
    record_coredump_status,
    release_coredump_lease,
)
from camera_logs.collection.runtime import SessionRuntime
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


@pytest.mark.parametrize("task", [
    {"id": "task", "runId": "run", "protocol": "SSH", "sshTarget": "SLAVE_1"},
    {"id": "task", "runId": "run", "protocol": "SSH", "sshTarget": "SLAVE_2"},
    {"id": "task", "runId": "run", "protocol": "SSH", "sshTarget": "SLAVE_3"},
    {"id": "task", "runId": "run", "protocol": "TELNET_SERIAL"},
])
async def test_ineligible_owner_cannot_claim_or_unmount_coredump(task):
    """非法连接在领取和停止卸载两条路径均不得查询或更新资源租约。"""
    class UnexpectedDatabaseAccess:
        def __getattr__(self, _name):
            raise AssertionError("不合格 owner 不应访问 Coredump 租约")

    repo = SimpleNamespace(db=UnexpectedDatabaseAccess())

    assert await guard_coredump_monitor(
        repo, task, session_active=lambda: True, report_status=lambda *_: None,
    ) is False
    assert await guard_coredump_cleanup(repo, task, session_active=lambda: True) is False


async def test_release_coredump_lease_keeps_successor_lease_and_releases_matching_owner(tmp_path):
    """释放条件必须包含任务、运行、代次和节点，避免旧会话缩短后继租约。"""
    repo = Repository(AsyncMongoMockClient().camera_logs, Settings(
        _env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path, node_id="node-a"))
    task = {"id": "task-a", "runId": "run-a", "generation": 3, "nodeId": "node-a", "resourceId": "resource-a"}
    successor_until = now() + timedelta(seconds=70)
    await repo.db.resources.insert_one({"id": "resource-a", "coredumpLeaseTaskId": "task-b",
                                        "coredumpLeaseRunId": "run-b", "coredumpLeaseGeneration": 4,
                                        "coredumpLeaseNodeId": "node-b", "coredumpLeaseUntil": successor_until})

    await release_coredump_lease(repo, task)
    stored = (await repo.db.resources.find_one({"id": "resource-a"}))["coredumpLeaseUntil"].replace(tzinfo=UTC)
    assert stored > now() + timedelta(seconds=60)

    await repo.db.resources.update_one({"id": "resource-a"}, {"$set": {
        "coredumpLeaseTaskId": task["id"], "coredumpLeaseRunId": task["runId"],
        "coredumpLeaseGeneration": task["generation"], "coredumpLeaseNodeId": task["nodeId"],
        "coredumpLeaseUntil": successor_until}})
    await release_coredump_lease(repo, task)
    released = (await repo.db.resources.find_one({"id": "resource-a"}))["coredumpLeaseUntil"].replace(tzinfo=UTC)
    assert released <= now()


async def test_coredump_cleanup_keeps_mount_for_successor_despite_http_failure(tmp_path):
    """HTTP 失败时，旧会话交棒仍须保留给有效的后继采集运行。"""
    repo = Repository(AsyncMongoMockClient().camera_logs, Settings(
        _env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path, node_id="node-a"))
    owner = {"id": "task-a", "runId": "run-a", "generation": 3, "nodeId": "node-a",
             "resourceId": "resource-a", "protocol": "SSH", "desiredState": "STOPPED", "status": "STOPPING"}
    successor = {"id": "task-b", "runId": "run-b", "generation": 4, "nodeId": "node-b",
                 "resourceId": "resource-a", "protocol": "SSH", "desiredState": "RUNNING", "status": "COLLECTING"}
    await repo.db.tasks.insert_many([owner, successor])
    await repo.db.resources.insert_one({
        "id": "resource-a", "deletedAt": None, "healthStatus": "OFFLINE", "enableCoredumpMonitor": True,
        "coredumpLeaseTaskId": owner["id"], "coredumpLeaseRunId": owner["runId"],
        "coredumpLeaseGeneration": owner["generation"], "coredumpLeaseNodeId": owner["nodeId"],
        "coredumpLeaseUntil": now() + timedelta(seconds=60),
    })

    assert await guard_coredump_cleanup(repo, owner, session_active=lambda: True) is False
    stored = await repo.db.resources.find_one({"id": "resource-a"})
    assert stored["coredumpLeaseUntil"].replace(tzinfo=UTC) <= now()


async def test_expired_a_lease_migrates_source_to_b_without_affecting_collection(tmp_path):
    """A 的过期租约只允许 B 原子接管并切换来源，采集任务状态不被挂载流程改写。"""
    repo = Repository(AsyncMongoMockClient().camera_logs, Settings(
        _env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path, node_id="node-b"))
    old_target, new_target = "10.0.0.1:/exports/device", "10.0.0.2:/exports/device"
    owner_a = {"id": "task-a", "runId": "run-a", "generation": 1, "nodeId": "node-a",
               "resourceId": "resource-a", "protocol": "SSH", "sshTarget": "HOST",
               "desiredState": "RUNNING", "status": "COLLECTING"}
    owner_b = {"id": "task-b", "runId": "run-b", "generation": 2, "nodeId": "node-b",
               "resourceId": "resource-a", "protocol": "SSH", "sshTarget": "HOST",
               "desiredState": "RUNNING", "status": "COLLECTING"}
    await repo.db.tasks.insert_many([owner_a, owner_b])
    await repo.db.resources.insert_one({"id": "resource-a", "deletedAt": None, "enableCoredumpMonitor": True,
                                        "coredumpLeaseTarget": old_target, "coredumpLeaseSourceNodeId": "node-a",
                                        "coredumpLeaseTaskId": owner_a["id"], "coredumpLeaseRunId": owner_a["runId"],
                                        "coredumpLeaseGeneration": owner_a["generation"], "coredumpLeaseNodeId": "node-a",
                                        "coredumpLeaseUntil": now() - timedelta(seconds=1)})

    assert await guard_coredump_monitor(
        repo, owner_b, session_active=lambda: True, report_status=lambda *_: None, mount_target=new_target,
        source_node_id="node-b",
    ) is True
    resource = await repo.db.resources.find_one({"id": "resource-a"})
    assert resource["coredumpLeaseTarget"] == new_target
    assert resource["coredumpLeaseSourceNodeId"] == "node-b"
    assert resource["coredumpLeaseTaskId"] == owner_b["id"]
    assert (await repo.db.tasks.find_one({"id": owner_a["id"]}))["status"] == "COLLECTING"


async def test_live_a_lease_rejects_b_source_migration(tmp_path):
    """A 仍续租时 B 只能等待，绝不能提前覆盖来源或向设备写入新来源。"""
    repo = Repository(AsyncMongoMockClient().camera_logs, Settings(
        _env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path, node_id="node-b"))
    owner_a = {"id": "task-a", "runId": "run-a", "generation": 1, "nodeId": "node-a",
               "resourceId": "resource-a", "protocol": "SSH", "sshTarget": "HOST",
               "desiredState": "RUNNING", "status": "COLLECTING"}
    owner_b = {"id": "task-b", "runId": "run-b", "generation": 2, "nodeId": "node-b",
               "resourceId": "resource-a", "protocol": "SSH", "sshTarget": "HOST",
               "desiredState": "RUNNING", "status": "COLLECTING"}
    await repo.db.tasks.insert_many([owner_a, owner_b])
    await repo.db.resources.insert_one({"id": "resource-a", "deletedAt": None, "enableCoredumpMonitor": True,
                                        "coredumpLeaseTarget": "10.0.0.1:/exports/device",
                                        "coredumpLeaseTaskId": owner_a["id"], "coredumpLeaseRunId": owner_a["runId"],
                                        "coredumpLeaseGeneration": owner_a["generation"], "coredumpLeaseNodeId": "node-a",
                                        "coredumpLeaseUntil": now() + timedelta(seconds=60)})

    assert await guard_coredump_monitor(
        repo, owner_b, session_active=lambda: True, report_status=lambda *_: None,
        mount_target="10.0.0.2:/exports/device",
    ) is None
    resource = await repo.db.resources.find_one({"id": "resource-a"})
    assert resource["coredumpLeaseTarget"] == "10.0.0.1:/exports/device"
    assert resource["coredumpLeaseTaskId"] == owner_a["id"]


async def test_unconfigured_b_reuses_latest_source_without_rewriting_source_node(tmp_path):
    """B 未配置本地导出时先刷新 A→C 最新来源，接管也不得将缓存 A 写回。"""
    repo = Repository(AsyncMongoMockClient().camera_logs, Settings(
        _env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path, node_id="node-b"))
    owner_b = {"id": "task-b", "runId": "run-b", "generation": 2, "nodeId": "node-b",
               "resourceId": "resource-a", "protocol": "SSH", "sshTarget": "HOST",
               "desiredState": "RUNNING", "status": "COLLECTING"}
    await repo.db.tasks.insert_one(owner_b)
    await repo.db.resources.insert_one({"id": "resource-a", "deletedAt": None, "enableCoredumpMonitor": True,
                                        "coredumpLeaseTarget": "10.0.0.3:/exports/device",
                                        "coredumpLeaseSourceNodeId": "node-c",
                                        "coredumpLeaseUntil": now() - timedelta(seconds=1)})

    runtime = object.__new__(SessionRuntime)
    runtime.repo, runtime.task = repo, owner_b
    runtime.stopping = runtime.retired = False
    runtime.collector = SimpleNamespace(_closed=SimpleNamespace(is_set=lambda: False),
                                        _coredump_target="10.0.0.1:/exports/device",
                                        _coredump_target_local=False)
    assert await runtime.coredump_guard() is True
    resource = await repo.db.resources.find_one({"id": "resource-a"})
    assert resource["coredumpLeaseTarget"] == "10.0.0.3:/exports/device"
    assert resource["coredumpLeaseSourceNodeId"] == "node-c"
    assert resource["coredumpLeaseTaskId"] == owner_b["id"]
    assert runtime.collector._coredump_target == "10.0.0.3:/exports/device"


async def test_runtime_guard_keeps_local_b_target_after_wait_then_migrates(tmp_path):
    """真实运行时 guard 首次等待 A 时保留 B 目标，待 A 租约结束才以 B 原子接管。"""
    repo = Repository(AsyncMongoMockClient().camera_logs, Settings(
        _env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path, node_id="node-b"))
    owner_a = {"id": "task-a", "runId": "run-a", "generation": 1, "nodeId": "node-a",
               "resourceId": "resource-a", "protocol": "SSH", "sshTarget": "HOST",
               "desiredState": "RUNNING", "status": "COLLECTING"}
    owner_b = {"id": "task-b", "runId": "run-b", "generation": 2, "nodeId": "node-b",
               "resourceId": "resource-a", "protocol": "SSH", "sshTarget": "HOST",
               "desiredState": "RUNNING", "status": "COLLECTING"}
    await repo.db.tasks.insert_many([owner_a, owner_b])
    await repo.db.resources.insert_one({"id": "resource-a", "deletedAt": None, "enableCoredumpMonitor": True,
                                        "coredumpLeaseTarget": "10.0.0.1:/exports/device",
                                        "coredumpLeaseSourceNodeId": "node-a",
                                        "coredumpLeaseTaskId": owner_a["id"], "coredumpLeaseRunId": owner_a["runId"],
                                        "coredumpLeaseGeneration": owner_a["generation"], "coredumpLeaseNodeId": "node-a",
                                        "coredumpLeaseUntil": now() + timedelta(seconds=60)})
    runtime = object.__new__(SessionRuntime)
    runtime.repo, runtime.task = repo, owner_b
    runtime.stopping = runtime.retired = False
    runtime.collector = SimpleNamespace(_closed=SimpleNamespace(is_set=lambda: False),
                                        _coredump_target="10.0.0.2:/exports/device",
                                        _coredump_target_local=True)

    assert await runtime.coredump_guard() is None
    assert runtime.collector._coredump_target == "10.0.0.2:/exports/device"
    assert runtime.collector._coredump_target_local is True

    await repo.db.resources.update_one({"id": "resource-a"}, {"$set": {"coredumpLeaseUntil": now() - timedelta(seconds=1)}})
    assert await runtime.coredump_guard() is True
    resource = await repo.db.resources.find_one({"id": "resource-a"})
    assert resource["coredumpLeaseTarget"] == "10.0.0.2:/exports/device"
    assert resource["coredumpLeaseSourceNodeId"] == "node-b"


async def test_coredump_mounted_event_deduplicates_by_session_but_keeps_status_fresh(tmp_path):
    """连续成功挂载不刷审计，故障恢复和新会话仍须形成独立事件。"""
    repo = Repository(AsyncMongoMockClient().camera_logs, Settings(
        _env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path, node_id="node-a"))
    task = {"id": "task-a", "runId": "run-a", "generation": 3, "nodeId": "node-a"}
    await repo.db.tasks.insert_one(task | {"sessionId": "session-a"})
    collector = SimpleNamespace(session_id="session-a")

    await record_coredump_status(repo, task, collector, "MOUNTED", None, logging.getLogger(__name__))
    await record_coredump_status(repo, task, collector, "MOUNTED", None, logging.getLogger(__name__))
    stored = await repo.db.tasks.find_one({"id": task["id"]})
    assert stored["coredumpMountStatus"] == "MOUNTED" and stored["coredumpCheckedAt"] is not None
    assert await repo.db.events.count_documents({"taskId": task["id"], "status": "MOUNTED"}) == 1

    await record_coredump_status(repo, task, collector, "FAILED", "TimeoutError", logging.getLogger(__name__))
    await record_coredump_status(repo, task, collector, "MOUNTED", None, logging.getLogger(__name__))
    await repo.db.tasks.update_one({"id": task["id"]}, {"$set": {"sessionId": "session-b"}})
    collector.session_id = "session-b"
    await record_coredump_status(repo, task, collector, "MOUNTED", None, logging.getLogger(__name__))

    events = [event async for event in repo.db.events.find({"taskId": task["id"]})]
    assert [(event["sessionId"], event["status"]) for event in events] == [
        ("session-a", "MOUNTED"), ("session-a", "FAILED"),
        ("session-a", "MOUNTED"), ("session-b", "MOUNTED"),
    ]


async def test_coredump_mounted_retries_after_event_insert_failure(tmp_path):
    """仅成功发布才建立去重签名，事件存储失败后不能吞掉下一次成功通知。"""
    repo = Repository(AsyncMongoMockClient().camera_logs, Settings(
        _env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path, node_id="node-a"))
    task = {"id": "task-a", "runId": "run-a", "generation": 3, "nodeId": "node-a"}
    await repo.db.tasks.insert_one(task | {"sessionId": "session-a"})
    collector = SimpleNamespace(session_id="session-a")
    original_insert = repo.db.events.insert_one
    calls = 0

    async def insert_one(document):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("模拟事件存储失败")
        return await original_insert(document)

    failing_repo = SimpleNamespace(
        settings=repo.settings,
        db=SimpleNamespace(events=SimpleNamespace(insert_one=insert_one), tasks=repo.db.tasks),
    )
    await record_coredump_status(failing_repo, task, collector, "MOUNTED", None, logging.getLogger(__name__))
    await record_coredump_status(failing_repo, task, collector, "MOUNTED", None, logging.getLogger(__name__))

    assert calls == 2
    assert await repo.db.events.count_documents({"taskId": task["id"], "status": "MOUNTED"}) == 1


async def test_late_cleanup_preserves_reconnected_session_status():
    """同一运行旧会话的收尾事件继续留痕，但不得覆盖新会话刚确认的挂载。"""
    db = AsyncMongoMockClient().db
    repo = SimpleNamespace(db=db, settings=SimpleNamespace(node_id="n"))
    task = {"id": "t", "runId": "r", "generation": 1, "nodeId": "n"}
    await db.tasks.insert_one(task | {"sessionId": "new", "coredumpMountStatus": "MOUNTED"})
    await record_coredump_status(repo, task, SimpleNamespace(session_id="old"), "UNMOUNT_FAILED",
                                 "ConnectionError", logging.getLogger(__name__))
    assert (await db.tasks.find_one({"id": "t"}))["coredumpMountStatus"] == "MOUNTED"
    assert await db.events.count_documents({"sessionId": "old", "status": "UNMOUNT_FAILED"}) == 1


async def test_repeated_coredump_failure_refreshes_current_status_without_event_spam(tmp_path, monkeypatch):
    """相同原因限频写审计，但当前会话状态持续刷新，原因变化立即留下事件。"""
    repo = Repository(AsyncMongoMockClient().camera_logs, Settings(
        _env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path, node_id="node-a"))
    task = {"id": "task-a", "runId": "run-a", "generation": 3, "nodeId": "node-a"}
    collector = SimpleNamespace(session_id="session-a")
    await repo.db.tasks.insert_one(task | {"sessionId": collector.session_id})
    stamp = now()
    monkeypatch.setattr("camera_logs.collection.coredump_lease.now", lambda: stamp)
    logger = logging.getLogger(__name__)
    await record_coredump_status(repo, task, collector, "FAILED", "TimeoutError", logger)
    first = await repo.db.tasks.find_one({"id": task["id"]})
    stamp += timedelta(seconds=60)
    await record_coredump_status(repo, task, collector, "FAILED", "TimeoutError", logger)
    latest = await repo.db.tasks.find_one({"id": task["id"]})
    assert latest["coredumpCheckedAt"] > first["coredumpCheckedAt"]
    assert await repo.db.events.count_documents({"taskId": task["id"]}) == 1
    await record_coredump_status(repo, task, collector, "FAILED", "MountNotConfirmed", logger)
    assert await repo.db.events.count_documents({"taskId": task["id"]}) == 2
