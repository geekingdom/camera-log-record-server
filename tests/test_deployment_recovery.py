"""验证受控 Docker 部署的旧 Worker 关闭证明和保守任务释放。"""

from camera_logs.common import audited_mutations
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.node.deployment_recovery import complete_deployment_recovery, prepare_deployment_recovery
from camera_logs.node.worker_supervisor_process import _write_journal, supervisor_journal_path
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


def repository(tmp_path):
    """创建独立副本库，避免部署证明测试接触开发数据库。"""
    settings = Settings(_env_file=None, encryption_key=Fernet.generate_key().decode(),
                        log_root=tmp_path, node_id="worker-old")
    return Repository(AsyncMongoMockClient().db, settings)


async def transactionless(repo, callback):
    """MongoMock 不支持事务协议，单元测试仅验证 callback 内的精确 CAS 条件。"""
    return await callback(None)


async def insert_owned_run(repo, *, desired_state="RUNNING", session="session-old", run_session=None):
    """插入带精确旧 owner 的任务、运行和端点锁。"""
    task = {"id": "task", "runId": "run", "nodeId": "worker-old", "generation": 7,
            "sessionId": session, "desiredState": desired_state, "status": "COLLECTING",
            "controlClaimVersion": 4, "controlOperationId": "control", "ip": "192.0.2.1", "port": 22}
    await repo.db.tasks.insert_one(task)
    await repo.db.runs.insert_one({"id": "run", "taskId": "task", "nodeId": "worker-old", "generation": 7,
                                   "sessionId": run_session if run_session is not None else session})
    await repo.db.endpoint_locks.insert_one({"taskId": "task", "runId": "run", "endpoint": "192.0.2.1:22"})
    await repo.db.commands.insert_many([
        {"id": "sending", "taskId": "task", "runId": "run", "status": "SENDING"},
        {"id": "queued", "taskId": "task", "runId": "run", "status": "QUEUED"},
    ])
    return task


async def test_complete_proves_stopped_old_run_and_releases_only_matching_running_owner(tmp_path, monkeypatch):
    """Docker 已确认停止后，完整 token 和 owner 才能释放锁供其它健康节点优先领取。"""
    repo = repository(tmp_path)
    await insert_owned_run(repo)
    monkeypatch.setattr(audited_mutations, "mutation_transaction", transactionless)

    prepared = await prepare_deployment_recovery(repo, "worker-old", token="a" * 32)
    await repo.db.tasks.update_one({"id": "task"}, {"$set": {"status": "BLOCKED"}})
    completed = await complete_deployment_recovery(repo, "worker-old", "a" * 32)

    assert prepared["prepared"] == 1 and completed["proved"] == completed["released"] == 1
    task = await repo.db.tasks.find_one({"id": "task"})
    run = await repo.db.runs.find_one({"id": "run"})
    assert task["desiredState"] == "RUNNING" and task["nodeId"] is None and task["status"] == "STOPPED"
    assert await repo.db.endpoint_locks.find_one({"taskId": "task"}) is None
    assert (await repo.db.commands.find_one({"id": "sending"}))["status"] == "UNKNOWN"
    assert (await repo.db.commands.find_one({"id": "queued"}))["status"] == "CANCELLED"
    assert run["deploymentClosedProof"] == {
        "token": "a" * 32, "nodeId": "worker-old", "taskId": "task", "runId": "run",
        "generation": 7, "sessionId": "session-old", "confirmedAt": run["deploymentClosedProof"]["confirmedAt"],
    }


async def test_complete_fixes_legacy_run_session_only_to_frozen_task_owner(tmp_path, monkeypatch):
    """旧 run 缺会话字段时，只能在关闭证明 CAS 中补写 prepare 已冻结的精确身份。"""
    repo = repository(tmp_path)
    await insert_owned_run(repo)
    await repo.db.runs.update_one({"id": "run"}, {"$unset": {"sessionId": ""}})
    monkeypatch.setattr(audited_mutations, "mutation_transaction", transactionless)

    await prepare_deployment_recovery(repo, "worker-old", token="e" * 32)
    await complete_deployment_recovery(repo, "worker-old", "e" * 32)

    run = await repo.db.runs.find_one({"id": "run"})
    assert run["sessionId"] == "session-old"
    assert run["deploymentClosedProof"]["sessionId"] == "session-old"


async def test_complete_proves_frozen_files_after_old_worker_already_released_task(tmp_path, monkeypatch):
    """旧 Worker 优雅收尾先释放 task 时，Docker 停止后的历史文件仍需获得精确 proof。"""
    repo = repository(tmp_path)
    await insert_owned_run(repo)
    await repo.db.files.insert_one({"id": "old-file", "taskId": "task", "runId": "run", "nodeId": "worker-old",
        "sessionId": "earlier", "status": "OPEN", "path": str(tmp_path / "earlier.log"), "bytes": 4})
    monkeypatch.setattr(audited_mutations, "mutation_transaction", transactionless)
    await prepare_deployment_recovery(repo, "worker-old", token="f" * 32)
    await repo.db.tasks.update_one({"id": "task"}, {"$set": {"nodeId": None}, "$unset": {"deploymentRecovery": ""}})

    completed = await complete_deployment_recovery(repo, "worker-old", "f" * 32)

    file = await repo.db.files.find_one({"id": "old-file"})
    assert completed["proved"] == completed["taskChanged"] == 1
    assert file["deploymentClosedProof"]["sessionId"] == "earlier"


async def test_complete_preserves_paused_task_but_still_proves_old_run_for_archive_recovery(tmp_path, monkeypatch):
    """用户在部署窗口暂停后不自动重新采集，已停止旧运行仍有归档恢复证明。"""
    repo = repository(tmp_path)
    await insert_owned_run(repo)
    monkeypatch.setattr(audited_mutations, "mutation_transaction", transactionless)

    await prepare_deployment_recovery(repo, "worker-old", token="b" * 32)
    await repo.db.tasks.update_one({"id": "task"}, {"$set": {"desiredState": "PAUSED", "status": "PAUSED"}})
    completed = await complete_deployment_recovery(repo, "worker-old", "b" * 32)

    task = await repo.db.tasks.find_one({"id": "task"})
    run = await repo.db.runs.find_one({"id": "run"})
    assert completed["proved"] == completed["controlChanged"] == 1 and "released" not in completed
    assert task["desiredState"] == "PAUSED" and task["nodeId"] is None and task["status"] == "PAUSED"
    assert await repo.db.endpoint_locks.find_one({"taskId": "task", "runId": "run"}) is None
    assert run.get("endedAt") is None
    assert run["deploymentClosedProof"]["token"] == "b" * 32


async def test_prepare_rejects_incomplete_or_mismatched_run_identity(tmp_path, monkeypatch):
    """未持有完整会话身份或 run 不一致时不能留下可误用的部署恢复标记。"""
    repo = repository(tmp_path)
    await insert_owned_run(repo, session=None)
    monkeypatch.setattr(audited_mutations, "mutation_transaction", transactionless)

    incomplete = await prepare_deployment_recovery(repo, "worker-old", token="c" * 32)
    assert incomplete["incompleteOwner"] == 1
    assert "deploymentRecovery" not in await repo.db.tasks.find_one({"id": "task"})

    await repo.db.tasks.update_one({"id": "task"}, {"$set": {"sessionId": "session-old"}})
    await repo.db.runs.update_one({"id": "run"}, {"$set": {"sessionId": "other-session"}})
    mismatched = await prepare_deployment_recovery(repo, "worker-old", token="d" * 32)
    assert mismatched["runSessionConflict"] == 1
    assert "deploymentRecovery" not in await repo.db.runs.find_one({"id": "run"})


async def test_prepare_reads_current_owner_for_each_candidate_after_bulk_session_switch(tmp_path, monkeypatch):
    """扫描后的合法换会话不能让旧快照阻塞同节点其它任务的部署冻结。"""
    repo = repository(tmp_path)
    for index in range(64):
        task_id, run_id = f"task-{index}", f"run-{index}"
        await repo.db.tasks.insert_one({
            "id": task_id, "runId": run_id, "nodeId": "worker-old", "generation": index + 1,
            "sessionId": f"session-old-{index}", "desiredState": "RUNNING", "status": "COLLECTING",
            "controlClaimVersion": index, "controlOperationId": f"control-old-{index}",
        })
        await repo.db.runs.insert_one({
            "id": run_id, "taskId": task_id, "nodeId": "worker-old", "generation": index + 1,
            "sessionId": f"session-old-{index}",
        })

    switched = False

    async def switch_sessions_before_first_transaction(_repo, callback):
        nonlocal switched
        if not switched:
            switched = True
            for index in range(64):
                desired_state = "PAUSED" if index == 1 else "STOPPED" if index == 2 else "RUNNING"
                task_id, run_id = f"task-{index}", f"run-{index}"
                await repo.db.tasks.update_one({"id": task_id}, {"$set": {
                    "sessionId": f"session-new-{index}", "desiredState": desired_state,
                    "controlClaimVersion": index + 100, "controlOperationId": f"control-new-{index}",
                }})
                await repo.db.runs.update_one({"id": run_id}, {"$set": {"sessionId": f"session-new-{index}"}})
        return await callback(None)

    monkeypatch.setattr(audited_mutations, "mutation_transaction", switch_sessions_before_first_transaction)

    prepared = await prepare_deployment_recovery(repo, "worker-old", token="5" * 32)

    assert prepared["candidates"] == prepared["prepared"] == 64
    for index in range(64):
        task = await repo.db.tasks.find_one({"id": f"task-{index}"})
        run = await repo.db.runs.find_one({"id": f"run-{index}"})
        assert task["deploymentRecovery"]["sessionId"] == f"session-new-{index}"
        assert run["deploymentRecovery"]["sessionId"] == f"session-new-{index}"
        assert task["deploymentRecovery"]["controlClaimVersion"] == index + 100
        assert task["deploymentRecovery"]["desiredState"] == (
            "PAUSED" if index == 1 else "STOPPED" if index == 2 else "RUNNING"
        )


async def test_prepare_rejects_missing_run_after_reading_current_task_owner(tmp_path, monkeypatch):
    """当前任务虽有完整 owner，但 run 已消失时不得写入单侧部署恢复标记。"""
    repo = repository(tmp_path)
    await insert_owned_run(repo)
    await repo.db.runs.delete_one({"id": "run"})
    monkeypatch.setattr(audited_mutations, "mutation_transaction", transactionless)

    prepared = await prepare_deployment_recovery(repo, "worker-old", token="6" * 32)

    assert prepared["missingRun"] == 1
    assert "deploymentRecovery" not in await repo.db.tasks.find_one({"id": "task"})


async def test_sessionless_prepare_requires_explicit_instance_fenced_opt_in(tmp_path, monkeypatch):
    """未启动会话默认仍拒绝，确认旧实例已退出时才允许精确 PENDING run 留下 marker。"""
    repo = repository(tmp_path)
    await insert_owned_run(repo, session=None)
    await repo.db.tasks.update_one({"id": "task"}, {"$set": {"status": "PENDING"}})
    await repo.db.nodes.insert_one({"id": "worker-old", "workerInstanceId": "old-instance"})
    monkeypatch.setattr(audited_mutations, "mutation_transaction", transactionless)

    ordinary = await prepare_deployment_recovery(repo, "worker-old", token="7" * 32)
    assert ordinary["incompleteOwner"] == 1
    assert "deploymentRecovery" not in await repo.db.tasks.find_one({"id": "task"})

    await repo.db.tasks.update_one({"id": "task"}, {"$unset": {"sessionId": ""}})
    await repo.db.runs.update_one({"id": "run"}, {"$unset": {"sessionId": ""}})
    unfenced = await prepare_deployment_recovery(repo, "worker-old", token="a" * 32, allow_sessionless=True)
    assert unfenced["incompleteOwner"] == 1
    assert "deploymentRecovery" not in await repo.db.tasks.find_one({"id": "task"})

    prepared = await prepare_deployment_recovery(
        repo, "worker-old", token="8" * 32, expected_instance="old-instance", allow_sessionless=True,
    )
    completed = await complete_deployment_recovery(repo, "worker-old", "8" * 32, expected_instance="old-instance")

    task = await repo.db.tasks.find_one({"id": "task"})
    run = await repo.db.runs.find_one({"id": "run"})
    assert prepared["prepared"] == completed["proved"] == completed["released"] == 1
    assert run["deploymentClosedProof"]["sessionId"] is None and run.get("endedAt") is not None
    assert run.get("deploymentRecovery") is None
    assert task["nodeId"] is None and task["status"] == "STOPPED"
    assert (await repo.db.commands.find_one({"id": "sending"}))["status"] == "UNKNOWN"
    assert (await repo.db.commands.find_one({"id": "queued"}))["status"] == "CANCELLED"


async def test_sessionless_prepare_rejects_run_with_real_session(tmp_path, monkeypatch):
    """无会话任务不能借允许开关冻结已有真实会话的 run。"""
    repo = repository(tmp_path)
    await insert_owned_run(repo, session=None, run_session="real-session")
    await repo.db.tasks.update_one({"id": "task"}, {"$set": {"status": "PENDING"}})
    await repo.db.nodes.insert_one({"id": "worker-old", "workerInstanceId": "old-instance"})
    monkeypatch.setattr(audited_mutations, "mutation_transaction", transactionless)

    prepared = await prepare_deployment_recovery(
        repo, "worker-old", token="9" * 32, expected_instance="old-instance", allow_sessionless=True,
    )

    assert prepared["runSessionConflict"] == 1
    assert "deploymentRecovery" not in await repo.db.tasks.find_one({"id": "task"})
    assert "deploymentRecovery" not in await repo.db.runs.find_one({"id": "run"})


async def test_prepare_skips_candidate_that_departed_target_node_after_scan(tmp_path, monkeypatch):
    """扫描后已迁走的任务由后继负责，prepare 只记录正常 skip 而不触碰它。"""
    repo = repository(tmp_path)
    await insert_owned_run(repo)
    moved = False

    async def move_before_transaction(_repo, callback):
        nonlocal moved
        if not moved:
            moved = True
            await repo.db.tasks.update_one({"id": "task"}, {"$set": {"nodeId": "worker-new"}})
        return await callback(None)

    monkeypatch.setattr(audited_mutations, "mutation_transaction", move_before_transaction)

    prepared = await prepare_deployment_recovery(repo, "worker-old", token="b" * 32)

    assert prepared["candidates"] == prepared["ownerDeparted"] == 1
    task = await repo.db.tasks.find_one({"id": "task"})
    assert task["nodeId"] == "worker-new" and "deploymentRecovery" not in task


async def test_complete_old_proof_does_not_touch_successor_run_or_lock(tmp_path, monkeypatch):
    """部署停止期间已迁移的新运行不妨碍旧文件证明，且后继归属与锁不变。"""
    repo = repository(tmp_path)
    await insert_owned_run(repo)
    monkeypatch.setattr(audited_mutations, "mutation_transaction", transactionless)
    await prepare_deployment_recovery(repo, "worker-old", token="1" * 32)
    await repo.db.tasks.update_one({"id": "task"}, {"$set": {
        "nodeId": "worker-new", "runId": "run-new", "sessionId": "session-new",
    }, "$unset": {"deploymentRecovery": ""}})
    await repo.db.endpoint_locks.update_one({"taskId": "task"}, {"$set": {"runId": "run-new"}})
    before = await repo.db.tasks.find_one({"id": "task"})
    result = await complete_deployment_recovery(repo, "worker-old", "1" * 32)
    assert result["proved"] == result["taskChanged"] == 1
    assert await repo.db.tasks.find_one({"id": "task"}) == before
    assert (await repo.db.endpoint_locks.find_one({"taskId": "task"}))["runId"] == "run-new"


async def test_complete_preserves_already_released_paused_run(tmp_path, monkeypatch):
    """旧Worker已完成暂停收尾清空node时，部署证明不能结束仍需保留预算的run。"""
    repo = repository(tmp_path)
    await insert_owned_run(repo)
    monkeypatch.setattr(audited_mutations, "mutation_transaction", transactionless)
    await prepare_deployment_recovery(repo, "worker-old", token="2" * 32)
    await repo.db.tasks.update_one({"id": "task"}, {"$set": {
        "nodeId": None, "desiredState": "PAUSED", "status": "PAUSED",
    }, "$unset": {"deploymentRecovery": ""}})
    await complete_deployment_recovery(repo, "worker-old", "2" * 32)
    assert not (await repo.db.runs.find_one({"id": "run"})).get("endedAt")
    assert (await repo.db.tasks.find_one({"id": "task"}))["status"] == "PAUSED"


async def test_controlled_deployment_retires_exact_old_supervisor_journal(tmp_path, monkeypatch):
    """容器停止已获外部证明后，只退役 prepare 固化的旧 CHILD_RUNNING journal。"""
    repo = repository(tmp_path)
    monkeypatch.setattr(audited_mutations, "mutation_transaction", transactionless)
    journal = {"phase": "CHILD_RUNNING", "targetInstanceId": "old-instance", "child": {
        "pid": 42, "createTime": 10.0, "host": "old-container", "boot": "old-boot",
    }}
    _write_journal(repo.settings, journal)
    await repo.db.nodes.insert_one({"id": "worker-old", "workerInstanceId": "old-instance"})

    prepared = await prepare_deployment_recovery(repo, "worker-old", token="3" * 32)
    assert prepared["supervisorJournalPrepared"] == 1
    marker = (await repo.db.nodes.find_one({"id": "worker-old"}))["deploymentSupervisorJournal"]
    assert marker["token"] == "3" * 32 and marker["targetInstanceId"] == "old-instance"

    completed = await complete_deployment_recovery(repo, "worker-old", "3" * 32)
    assert completed["supervisorJournalRetired"] == 1
    assert not supervisor_journal_path(repo.settings).exists()
    assert "deploymentSupervisorJournal" not in await repo.db.nodes.find_one({"id": "worker-old"})


async def test_controlled_deployment_never_retires_replaced_supervisor_journal(tmp_path, monkeypatch):
    """prepare 后出现新 child 时摘要不一致，complete 保留新启动证明并阻止后续启动。"""
    repo = repository(tmp_path)
    monkeypatch.setattr(audited_mutations, "mutation_transaction", transactionless)
    _write_journal(repo.settings, {"phase": "CHILD_RUNNING", "targetInstanceId": "old-instance", "child": {
        "pid": 42, "createTime": 10.0, "host": "old-container", "boot": "old-boot",
    }})
    await repo.db.nodes.insert_one({"id": "worker-old", "workerInstanceId": "old-instance"})
    await prepare_deployment_recovery(repo, "worker-old", token="4" * 32)
    replacement = {"phase": "CHILD_RUNNING", "targetInstanceId": "new-instance", "child": {
        "pid": 43, "createTime": 11.0, "host": "new-container", "boot": "new-boot",
    }}
    _write_journal(repo.settings, replacement)

    completed = await complete_deployment_recovery(repo, "worker-old", "4" * 32)
    assert completed["supervisorJournalChanged"] == 1
    assert supervisor_journal_path(repo.settings).read_text()
    assert (await repo.db.nodes.find_one({"id": "worker-old"}))["deploymentSupervisorJournal"]["token"] == "4" * 32


async def test_paused_container_exit_resolves_sending_without_resending(tmp_path, monkeypatch):
    """已物理退出的暂停运行不能永久显示发送中，预算不回滚且不重发未知命令。"""
    repo = repository(tmp_path)
    await insert_owned_run(repo, desired_state="PAUSED")
    monkeypatch.setattr(audited_mutations, "mutation_transaction", transactionless)
    await prepare_deployment_recovery(repo, "worker-old", token="a" * 32)
    await complete_deployment_recovery(repo, "worker-old", "a" * 32)
    assert (await repo.db.commands.find_one({"id": "sending"}))["status"] == "UNKNOWN"
    assert (await repo.db.commands.find_one({"id": "queued"}))["status"] == "CANCELLED"
    assert (await repo.db.tasks.find_one({"id": "task"}))["runId"] == "run"


async def test_already_archived_file_retires_stale_preparation_marker(tmp_path, monkeypatch):
    """原文件已归档为READY时不再需要raw关闭证明，但旧临时marker应精确清除。"""
    repo = repository(tmp_path)
    await insert_owned_run(repo)
    monkeypatch.setattr(audited_mutations, "mutation_transaction", transactionless)
    await repo.db.files.insert_one({"id": "file", "taskId": "task", "runId": "run", "nodeId": "worker-old",
        "sessionId": "session-old", "path": "/logs/original.log", "status": "OPEN"})
    await prepare_deployment_recovery(repo, "worker-old", token="b" * 32)
    await repo.db.files.update_one({"id": "file"}, {"$set": {"status": "READY", "path": "/logs/archive.tar.gz"}})
    await complete_deployment_recovery(repo, "worker-old", "b" * 32)
    stored = await repo.db.files.find_one({"id": "file"})
    assert "deploymentRecovery" not in stored
    assert stored["status"] == "READY" and stored["path"] == "/logs/archive.tar.gz"
