"""父监督器的本机进程证明与恢复边界。"""

import json
import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.node import worker_supervisor, worker_supervisor_process
from camera_logs.node.worker_supervisor import (
    CleanupProgress,
    Supervisor,
    _set,
    child_process_state,
    cleanup_is_stalled,
    supervisor_journal_path,
)
from camera_logs.worker import wait_for_supervisor_gate
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


def test_supervisor_journal_is_scoped_by_node_not_a_shared_log_root(tmp_path):
    """共享 LOG_ROOT 中不同节点绝不能覆盖同一父进程恢复事实。"""
    left = supervisor_journal_path(SimpleNamespace(log_root=tmp_path, node_id="node-a", database_name="one"))
    right = supervisor_journal_path(SimpleNamespace(log_root=tmp_path, node_id="node-b", database_name="one"))

    assert left != right
    assert left.name == right.name == "state.json"
    assert left.parent.name != "node-a"
    assert right.parent.name != "node-b"
    assert (
        "/"
        not in supervisor_journal_path(
            SimpleNamespace(log_root=tmp_path, node_id="../../unsafe", database_name="one")
        ).parent.name
    )


def test_child_process_state_rejects_pid_reuse(monkeypatch):
    """PID 尚存在但创建时间已变，不能把新进程当作旧 child。"""

    class ReplacementProcess:
        def create_time(self):
            return 200.0

        def is_running(self):
            return True

    monkeypatch.setattr("camera_logs.node.worker_supervisor.psutil.Process", lambda pid: ReplacementProcess())
    journal = {"child": {"pid": 42, "createTime": 100.0, "host": "host-a", "boot": "boot-a"}}

    assert child_process_state(journal, host="host-a", boot="boot-a") == "PID_REUSED"


def test_child_process_state_never_treats_cross_host_journal_as_exit(monkeypatch):
    """共享文件上的另一台主机不能凭本机无 PID 证明旧 child 已退出。"""
    monkeypatch.setattr(
        "camera_logs.node.worker_supervisor.psutil.Process", lambda pid: (_ for _ in ()).throw(Exception())
    )
    journal = {"child": {"pid": 42, "createTime": 100.0, "host": "host-a", "boot": "boot-a"}}

    assert child_process_state(journal, host="host-b", boot="boot-b") == "FOREIGN_HOST"


def test_child_process_state_self_fences_only_a_proven_restarted_container(monkeypatch):
    """DMI 不可读时，随机容器身份加 namespace 跨代才证明旧 PID 已随容器终止。"""
    monkeypatch.setattr(worker_supervisor_process, "_machine", lambda: None)
    monkeypatch.setattr(worker_supervisor_process, "_is_docker_container", lambda: True)
    journal = {"child": {
        "pid": 42, "createTime": 100.0, "host": "container-a", "boot": "old-boot",
        "pidNamespace": 101, "machine": None, "containerIdentity": "a" * 64,
    }}

    assert child_process_state(
        journal, host="container-a", boot="new-boot", pid_namespace=202, container_identity="a" * 64,
    ) == "EXITED"
    # 共享 LOG_ROOT 上的旧日志、重新创建的容器和旧版本 journal 都没有同一私有证明。
    assert child_process_state(
        journal, host="container-a", boot="new-boot", pid_namespace=202, container_identity="b" * 64,
    ) == "FOREIGN_HOST"
    assert child_process_state(
        {"child": journal["child"] | {"containerIdentity": None}}, host="container-a", boot="new-boot",
        pid_namespace=202, container_identity="a" * 64,
    ) == "FOREIGN_HOST"
    monkeypatch.setattr(worker_supervisor_process, "_is_docker_container", lambda: False)
    assert child_process_state(
        journal, host="container-a", boot="new-boot", pid_namespace=202, container_identity="a" * 64,
    ) == "FOREIGN_HOST"


@pytest.mark.parametrize("phase", ["CHILD_RUNNING", "DRAINING", "PREPARING", "STOPPING", "EXIT_CONFIRMED", "STARTING"])
def test_container_self_fence_state_is_uniform_for_every_persisted_phase(tmp_path, monkeypatch, phase):
    """阶段机只能消费统一的 EXITED 证明，不能为任一阶段另开超时/boot 放行口。"""
    supervisor = Supervisor(SimpleNamespace(), _settings(tmp_path))
    supervisor.journal = _journal(phase)
    supervisor.journal["child"] |= {"containerIdentity": "a" * 64, "pidNamespace": 101}
    monkeypatch.setattr(worker_supervisor_process, "_machine", lambda: None)
    monkeypatch.setattr(worker_supervisor_process, "_is_docker_container", lambda: True)
    monkeypatch.setattr(worker_supervisor_process, "_host", lambda: "host-a")
    monkeypatch.setattr(worker_supervisor_process, "_boot", lambda: "new-boot")
    monkeypatch.setattr(worker_supervisor_process, "_pid_namespace", lambda: 202)
    monkeypatch.setattr(worker_supervisor_process, "_container_identity", lambda: "a" * 64)

    assert supervisor.state() == "EXITED"


@pytest.mark.asyncio
async def test_self_fenced_running_child_only_enters_existing_recovery_protocol(tmp_path, monkeypatch):
    """自围栏只提供物理退出前提；收据仍必须经原有 prepare/complete 两阶段生成。"""
    repo, settings = await _repository(tmp_path)
    await repo.db.nodes.insert_one({"id": settings.node_id, "workerInstanceId": "old-instance"})
    supervisor = Supervisor(repo, settings)
    supervisor.journal = _journal("CHILD_RUNNING")
    supervisor.journal["child"] |= {"containerIdentity": "a" * 64, "pidNamespace": 101, "machine": None}
    monkeypatch.setattr(worker_supervisor_process, "_host", lambda: "host-a")
    monkeypatch.setattr(worker_supervisor_process, "_boot", lambda: "new-boot")
    monkeypatch.setattr(worker_supervisor_process, "_pid_namespace", lambda: 202)
    monkeypatch.setattr(worker_supervisor_process, "_container_identity", lambda: "a" * 64)
    monkeypatch.setattr(worker_supervisor_process, "_machine", lambda: None)
    monkeypatch.setattr(worker_supervisor_process, "_is_docker_container", lambda: True)
    monkeypatch.setattr(worker_supervisor, "_system_request", AsyncMock(return_value={
        "id": "self-fenced", "targetWorkerInstanceId": "old-instance",
    }))

    await supervisor.running()

    assert supervisor.journal["phase"] == "DRAINING"
    assert supervisor.journal["requestTargetInstanceId"] == "old-instance"
    assert supervisor.journal["oldChild"]["containerIdentity"] == "a" * 64


@pytest.mark.asyncio
async def test_corrupt_journal_never_uses_self_fence_to_spawn(tmp_path, monkeypatch):
    """损坏 JSON 没有 child 身份可绑定，必须留现场并拒绝新 child。"""
    settings = _settings(tmp_path)
    supervisor_journal_path(settings).parent.mkdir(parents=True)
    supervisor_journal_path(settings).write_text("{not-json", encoding="utf-8")
    supervisor = Supervisor(SimpleNamespace(), settings)
    spawn = AsyncMock()
    monkeypatch.setattr(supervisor, "spawn", spawn)

    with pytest.raises(RuntimeError, match="损坏或阶段未知"):
        await supervisor.step()

    spawn.assert_not_called()


def test_cleanup_progress_resets_stall_timer_when_physical_cleanup_advances():
    """数量不变时，只要关闭收据/进度代次变化，就仍在真实推进。"""
    previous = CleanupProgress(tasks=2, version=4, updated_at="2026-11-16T00:00:00")
    advanced = CleanupProgress(tasks=2, version=5, updated_at="2026-11-16T00:00:01")

    assert not cleanup_is_stalled(previous, advanced, stalled_since=10.0, now_monotonic=400.0)
    assert cleanup_is_stalled(previous, previous, stalled_since=10.0, now_monotonic=310.0)


def _settings(tmp_path):
    return SimpleNamespace(log_root=tmp_path, node_id="node-a", database_name="restart-tests", internal_token="test-token")


async def _repository(tmp_path):
    settings = Settings(_env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path,
                        node_id="node-a", database_name="restart-tests", internal_token="test-token")
    repo = Repository(AsyncMongoMockClient()[settings.database_name], settings)
    await repo.initialize()
    return repo, settings


def _journal(phase="PREPARING"):
    return {
        "phase": phase,
        "requestId": "request-a",
        "requestTargetInstanceId": "old-instance",
        "targetInstanceId": "old-instance",
        "recoveryToken": "a" * 32,
        "child": {"pid": 12, "createTime": 1.0, "host": "host-a", "boot": "boot-a"},
    }


@pytest.mark.asyncio
async def test_preparing_replays_the_same_persisted_token_after_database_retry(tmp_path, monkeypatch):
    """父进程在 prepare 成功后崩溃时，接班者只能重放原 token。"""
    settings = _settings(tmp_path)
    database = SimpleNamespace(nodes=SimpleNamespace(find_one=AsyncMock(return_value={"workerInstanceId": "old-instance"})))
    repo = SimpleNamespace(db=database)
    supervisor = Supervisor(repo, settings)
    supervisor.journal = _journal()
    replayed = []

    async def prepare(_repo, _node_id, *, token, expected_instance):
        assert expected_instance == "old-instance"
        replayed.append(token)

    monkeypatch.setattr(worker_supervisor, "prepare_deployment_recovery", prepare)

    await supervisor.preparing()
    supervisor.journal["phase"] = "PREPARING"
    await supervisor.preparing()

    assert replayed == ["a" * 32, "a" * 32]
    assert supervisor.journal["phase"] == "STOPPING"


@pytest.mark.asyncio
async def test_terminal_request_cas_never_regresses_completed_request(tmp_path):
    """迟到父进程不能把已经完成的请求写回 STARTING 或 RETRYING。"""
    settings = _settings(tmp_path)
    collection = SimpleNamespace(
        update_one=AsyncMock(return_value=SimpleNamespace(matched_count=0)),
        find_one=AsyncMock(return_value={"status": "COMPLETED"}),
    )
    repo = SimpleNamespace(db=SimpleNamespace(worker_restart_requests=collection))

    changed = await _set(repo, settings, _journal(), "RETRYING", error="late")

    assert not changed
    query = collection.update_one.await_args.args[0]
    assert set(query["status"]["$nin"]) == {"COMPLETED", "FAILED"}
    assert query["targetWorkerInstanceId"] == "old-instance"


@pytest.mark.asyncio
async def test_step_refuses_mismatched_persisted_token_before_prepare_or_spawn(tmp_path, monkeypatch):
    """journal token 与真实请求不一致时，不能继续任何恢复或创建新 child。"""
    repo, settings = await _repository(tmp_path)
    await repo.db.worker_restart_requests.insert_one({"id": "request-a", "nodeId": "node-a", "targetWorkerInstanceId": "old-instance", "recoveryToken": "b" * 32, "status": "PREPARING", "active": True})
    supervisor = Supervisor(repo, settings)
    supervisor.journal = _journal()
    prepare = AsyncMock()
    spawn = AsyncMock()
    monkeypatch.setattr(worker_supervisor, "prepare_deployment_recovery", prepare)
    monkeypatch.setattr(supervisor, "spawn", spawn)

    with pytest.raises(RuntimeError, match="不匹配"):
        await supervisor.step()

    prepare.assert_not_awaited()
    spawn.assert_not_called()


@pytest.mark.asyncio
async def test_report_error_mongo_failure_keeps_journal_for_next_step(tmp_path, monkeypatch):
    """故障上报本身失败只吞掉观测错误，下一轮仍可进入同一持久阶段。"""
    repo, settings = await _repository(tmp_path)
    supervisor = Supervisor(repo, settings)
    supervisor.journal = _journal("PREPARING")
    monkeypatch.setattr(worker_supervisor, "_set", AsyncMock(side_effect=OSError("mongo down")))

    await supervisor.report_error(OSError("first failure"))

    assert supervisor.journal["phase"] == "PREPARING"


@pytest.mark.asyncio
async def test_stopping_escalates_to_kill_but_waits_for_os_exit_before_complete(tmp_path, monkeypatch):
    """SIGKILL 的发送成功不是退出证明，下一阶段仍必须是 STOPPING。"""
    repo, settings = await _repository(tmp_path)
    journal = _journal("STOPPING") | {"stoppingAt": (worker_supervisor.now() - timedelta(seconds=91)).isoformat(), "termSent": False}
    supervisor = Supervisor(repo, settings)
    supervisor.journal = journal
    sent = []
    monkeypatch.setattr(worker_supervisor, "child_process_state", lambda _journal: "LIVE")
    monkeypatch.setattr(worker_supervisor, "_terminate_exact", lambda _journal, *, kill=False: sent.append(kill) or True)
    monkeypatch.setattr(worker_supervisor, "_set", AsyncMock(return_value=True))
    repo.audit = AsyncMock(side_effect=worker_supervisor.DuplicateKeyError("duplicate"))
    complete = AsyncMock()
    monkeypatch.setattr(worker_supervisor, "complete_deployment_recovery", complete)

    await supervisor.stopping()

    assert sent == [False, True]
    assert supervisor.journal["phase"] == "STOPPING"
    assert supervisor.journal["killSent"] is True
    complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_starting_child_exit_retries_without_releasing_old_journal(tmp_path, monkeypatch):
    """新 child 退出只能进入 RETRYING；旧关闭 token 不会被覆盖或提前清除。"""
    settings = _settings(tmp_path)
    journal = _journal("STARTING") | {"targetInstanceId": "new-instance", "oldTargetInstanceId": "old-instance"}
    repo = SimpleNamespace(db=SimpleNamespace(nodes=SimpleNamespace(find_one=AsyncMock(return_value=None))))
    supervisor = Supervisor(repo, settings)
    supervisor.journal = journal
    supervisor.child = SimpleNamespace(poll=lambda: 0)
    monkeypatch.setattr(worker_supervisor, "child_process_state", lambda _journal: "EXITED")
    statuses = []

    async def record(_repo, _settings, seen, status, *, error=None):
        statuses.append((status, seen["recoveryToken"], error))
        return True

    monkeypatch.setattr(worker_supervisor, "_set", record)
    monkeypatch.setattr(worker_supervisor, "start_child", lambda _settings: (SimpleNamespace(), "retry-instance", journal["child"]))
    monkeypatch.setattr(worker_supervisor, "prepare_deployment_recovery", AsyncMock())
    monkeypatch.setattr(worker_supervisor, "complete_deployment_recovery", AsyncMock())
    monkeypatch.setattr(worker_supervisor.asyncio, "sleep", AsyncMock())

    await supervisor.starting()

    assert statuses[0][0] == "RETRYING"
    assert statuses[0][1] == "a" * 32


@pytest.mark.asyncio
async def test_unknown_pid_state_is_not_an_exit_and_blocks_a_spawn(tmp_path, monkeypatch):
    """无权限或身份不完整不能当作旧 child 已退出，防止重复连接。"""
    supervisor = Supervisor(SimpleNamespace(), _settings(tmp_path))
    supervisor.journal = _journal("CHILD_RUNNING")
    monkeypatch.setattr(worker_supervisor, "child_process_state", lambda _journal: "UNKNOWN")

    with pytest.raises(RuntimeError, match="无法确认"):
        await supervisor.running()


def test_normal_child_identity_is_persisted_before_the_supervised_worker_can_continue(tmp_path, monkeypatch):
    """普通运行也必须留下 PID 身份，父崩溃后才不会盲目 spawn 第二 child。"""
    settings = _settings(tmp_path)
    supervisor = Supervisor(SimpleNamespace(), settings)
    child = SimpleNamespace(terminate=lambda: None)
    identity = {"pid": 12, "createTime": 1.0, "host": "host-a", "boot": "boot-a"}
    monkeypatch.setattr(worker_supervisor, "start_child", lambda _settings: (child, "instance-a", identity))

    supervisor.spawn(restarting=False)

    assert supervisor.journal["phase"] == "CHILD_RUNNING"
    assert supervisor.journal["targetInstanceId"] == "instance-a"
    assert supervisor.journal["child"] == identity


def test_worker_start_gate_rejects_missing_or_mismatched_journal(tmp_path, monkeypatch):
    """父在 spawn 后崩溃且尚未落盘身份时，child 不得建立业务连接。"""
    gate = tmp_path / "state.json"
    monkeypatch.setenv("CAMERA_LOGS_WORKER_START_GATE", str(gate))
    monkeypatch.setenv("CAMERA_LOGS_WORKER_INSTANCE_ID", "instance-a")
    clock = iter([0.0, 16.0, 0.0, 16.0])
    monkeypatch.setattr("camera_logs.worker.time.monotonic", lambda: next(clock))

    with pytest.raises(RuntimeError, match="未持久确认"):
        wait_for_supervisor_gate()

    gate.write_text(json.dumps({"targetInstanceId": "other", "child": {"pid": os.getpid()}}))
    with pytest.raises(RuntimeError, match="未持久确认"):
        wait_for_supervisor_gate()


def test_corrupt_journal_can_use_only_checked_same_inode_copy(tmp_path, monkeypatch):
    """模拟支持 xattr 的卷。损坏副本、其它 inode 或无副本均不得冒认原实例。"""
    settings = _settings(tmp_path)
    copies = {}

    def save(fd, name, value):
        copies[os.fstat(fd).st_ino, name] = value

    def load(fd, name):
        return copies.get((os.fstat(fd).st_ino, name), b"")

    monkeypatch.setattr(os, "setxattr", save, raising=False)
    monkeypatch.setattr(os, "getxattr", load, raising=False)
    worker_supervisor_process._write_journal(settings, _journal("CHILD_RUNNING"))
    path = supervisor_journal_path(settings)
    path.write_bytes(b"{")
    assert worker_supervisor_process._read_journal(settings) == _journal("CHILD_RUNNING")
    key = next(iter(copies))
    copies[key] = copies[key][:-1]
    assert worker_supervisor_process._read_journal(settings) == {"phase": "CORRUPT"}
    worker_supervisor_process._write_journal(settings, _journal("STARTING"))
    path.write_bytes(b"")
    assert worker_supervisor_process._read_journal(settings) == _journal("STARTING")
    def missing_copy(*args):
        raise FileNotFoundError

    monkeypatch.setattr(os, "getxattr", missing_copy)
    assert worker_supervisor_process._read_journal(settings) == {"phase": "CORRUPT"}
    path.unlink()
    assert worker_supervisor_process._read_journal(settings) is None


async def test_transient_corrupt_state_does_not_stay_cached(tmp_path):
    """卷恢复后重新识别有效状态，不能永久缓存损坏或凭文件消失另起进程。"""
    settings = _settings(tmp_path)
    supervisor = Supervisor(SimpleNamespace(), settings)
    supervisor.journal = {"phase": "CORRUPT"}
    worker_supervisor_process._write_journal(settings, _journal("CHILD_RUNNING"))
    await supervisor.step()
    assert supervisor.journal == _journal("CHILD_RUNNING")
    assert supervisor.child is None
