"""重部署使用新的物理运行，但必须接续同一轮用户启动的定时预算。"""

import pytest
from camera_logs.commands.history import execution_history
from camera_logs.commands.reservation import reserve_scheduled
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.tasks.claim import claim_task
from camera_logs.tasks.control import request_control
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient

pytestmark = pytest.mark.usefixtures("mock_claim_transaction", "mock_reservation_transaction")


async def seed(tmp_path):
    """构造已有两次消耗、旧运行已关闭而启动意图仍保留的升级前任务。"""
    repo = Repository(AsyncMongoMockClient().db, Settings(
        _env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))
    await repo.initialize()
    task = {"id": "task", "resourceId": "resource", "createdBy": "admin", "protocol": "SSH",
            "ip": "192.0.2.1", "port": 22, "nodeId": None, "runId": "old-run", "generation": 1,
            "status": "STOPPED", "desiredState": "RUNNING", "scheduledCommands": [
                {"id": "periodic", "command": "ls", "totalExecutions": 3, "intervalSeconds": 10}]}
    await repo.db.resources.insert_one({"id": "resource", "ip": task["ip"]})
    await repo.db.tasks.insert_one(task.copy())
    await repo.db.runs.insert_one({"id": "old-run", "taskId": "task", "endedAt": now()})
    await repo.db.budgets.insert_one({"_id": "old-run:periodic", "attempts": 2})
    await repo.db.nodes.insert_one({"id": "node", "heartbeat": now(), "accepting": True, "diskPercent": 1})
    return repo, task


async def collecting(repo, task):
    """通过正式领取入口建立新运行，再模拟已完成建连的状态。"""
    claimed = await claim_task(repo, task, "node")
    assert claimed is not None
    await repo.db.tasks.update_one({"id": task["id"]}, {"$set": {"status": "COLLECTING", "sessionId": "session"}})
    return await repo.get("tasks", task["id"])


async def test_redeployment_continues_budget_and_history(tmp_path):
    repo, old = await seed(tmp_path)
    current = await collecting(repo, old)
    assert current["runId"] != old["runId"]
    execution = await reserve_scheduled(repo, current, "periodic", "session")
    assert execution["attempt"] == 3
    assert execution["runId"] == current["runId"]
    assert await reserve_scheduled(repo, current, "periodic", "session") is None
    assert await reserve_scheduled(repo, old, "periodic", "session") is None

    async def listing(*_args):
        return {"items": [execution], "total": 1}

    history = await execution_history(repo, listing, "task", 1, 20)
    assert history["scheduledCommands"][0]["attempts"] == 3


async def test_manual_stop_start_still_creates_fresh_budget(tmp_path):
    repo, _ = await seed(tmp_path)
    user = {"id": "admin", "isAdmin": True, "scopes": ["*"]}
    await request_control(repo, "task", "STOPPED", user)
    await request_control(repo, "task", "RUNNING", user)
    current = await collecting(repo, await repo.get("tasks", "task"))
    execution = await reserve_scheduled(repo, current, "periodic", "session")
    assert execution["attempt"] == 1


async def test_pause_before_redeployment_claim_preserves_budget(tmp_path):
    repo, _ = await seed(tmp_path)
    user = {"id": "admin", "isAdmin": True, "scopes": ["*"]}
    await request_control(repo, "task", "PAUSED", user)
    await request_control(repo, "task", "RUNNING", user, require_paused=True)
    current = await collecting(repo, await repo.get("tasks", "task"))
    execution = await reserve_scheduled(repo, current, "periodic", "session")
    assert execution["attempt"] == 3


async def test_paused_same_run_resume_discards_old_deployment_session_proofs(tmp_path):
    """暂停恢复沿用预算 run，但旧代次会话和部署证明不能进入下一代。"""
    repo, _ = await seed(tmp_path)
    old_proof = {"token": "a" * 32, "generation": 1, "sessionId": "old-session"}
    await repo.db.tasks.update_one({"id": "task"}, {"$set": {
        "status": "PAUSED", "desiredState": "RUNNING", "scheduledBudgetRunId": "old-run",
        "sessionId": "old-session", "deploymentRecovery": {"token": "a" * 32},
    }})
    await repo.db.runs.update_one({"id": "old-run"}, {
        "$unset": {"endedAt": ""},
        "$set": {"sessionId": "old-session", "deploymentClosedProof": old_proof,
                 "deploymentRecovery": {"token": "a" * 32, "generation": 1}},
    })
    await repo.db.files.insert_one({
        "id": "old-file", "taskId": "task", "runId": "old-run", "sessionId": "old-session",
        "deploymentClosedProof": old_proof, "status": "READY",
    })

    claimed = await claim_task(repo, await repo.get("tasks", "task"), "node")

    assert claimed["runId"] == "old-run"
    assert claimed["scheduledBudgetRunId"] == "old-run"
    assert claimed["generation"] == 2
    task = await repo.get("tasks", "task")
    run = await repo.get("runs", "old-run")
    assert "sessionId" not in task
    assert "deploymentRecovery" not in task
    assert "sessionId" not in run
    assert "deploymentClosedProof" not in run
    assert "deploymentRecovery" not in run
    assert (await repo.get("files", "old-file"))["deploymentClosedProof"] == old_proof


async def test_multiple_redeployments_do_not_restore_exhausted_budget(tmp_path):
    repo, old = await seed(tmp_path)
    first = await collecting(repo, old)
    assert (await reserve_scheduled(repo, first, "periodic", "session"))["attempt"] == 3
    for _ in range(2):
        current = await repo.get("tasks", "task")
        await repo.db.endpoint_locks.delete_one({"taskId": "task", "runId": current["runId"]})
        await repo.db.runs.update_one({"id": current["runId"]}, {"$set": {"endedAt": now()}})
        await repo.db.tasks.update_one({"id": "task"}, {"$set": {"status": "STOPPED", "nodeId": None}})
        current = await collecting(repo, await repo.get("tasks", "task"))
        assert current["runId"] != first["runId"]
        assert await reserve_scheduled(repo, current, "periodic", "session") is None
    assert await repo.db.budgets.count_documents({}) == 1


async def test_budget_anchor_retention_and_reset_release(tmp_path):
    from camera_logs.common.run_archive_chunks import archive_chunk

    repo, old = await seed(tmp_path)
    current = await collecting(repo, old)
    old_run = await repo.db.runs.find_one({"id": "old-run"})
    await repo.db.commands.insert_one({"id": "old-command", "taskId": "task", "runId": "old-run", "status": "SENT"})
    assert (await archive_chunk(repo.db, old_run, now(), None))[0] is False
    assert await repo.db.commands.count_documents({"id": "old-command"}) == 1
    assert await repo.db.budgets.count_documents({"_id": "old-run:periodic"}) == 1
    # 待重置不等于已领取，旧预算必须继续保护；节点拒绝准入不能提前切换周期。
    await repo.db.endpoint_locks.delete_many({"taskId": "task"})
    await repo.db.tasks.update_one({"id": "task"}, {"$set": {
        "nodeId": None, "status": "STOPPED", "scheduledBudgetResetPending": True}})
    await repo.db.nodes.update_one({"id": "node"}, {"$set": {"accepting": False}})
    snapshot = await repo.get("tasks", "task")
    assert await claim_task(repo, snapshot, "node") is None
    assert (await archive_chunk(repo.db, old_run, now(), None))[0] is False
    assert (await repo.get("tasks", "task"))["scheduledBudgetResetPending"] is True
    await repo.db.nodes.update_one({"id": "node"}, {"$set": {"accepting": True}})
    reset = await collecting(repo, await repo.get("tasks", "task"))
    assert reset["scheduledBudgetRunId"] == reset["runId"] != current["scheduledBudgetRunId"]
    assert "scheduledBudgetResetPending" not in reset
    assert (await archive_chunk(repo.db, old_run, now(), None))[0] is True
    assert await repo.db.budgets.count_documents({"_id": "old-run:periodic"}) == 0
    assert (await reserve_scheduled(repo, reset, "periodic", "session"))["attempt"] == 1


def test_budget_coordination_fields_are_not_public():
    from camera_logs.common.database import public

    assert public({"id": "task", "scheduledBudgetRunId": "private", "scheduledBudgetResetPending": True}) == {"id": "task"}


async def test_explicit_blocked_restart_opens_new_budget(tmp_path):
    from camera_logs.tasks.recovery import request_blocked_restart

    repo, _ = await seed(tmp_path)
    await repo.db.tasks.update_one({"id": "task"}, {"$set": {
        "status": "BLOCKED", "nodeId": "old-node", "sessionId": "old-session",
        "closedReceipt": {"taskId": "task", "runId": "old-run", "nodeId": "old-node",
                          "generation": 1, "sessionId": "old-session", "instanceId": "old-instance", "closedAt": now()},
    }})
    await request_blocked_restart(repo, "task", {"id": "admin", "isAdmin": True, "scopes": ["*"]})
    current = await collecting(repo, await repo.get("tasks", "task"))
    assert (await reserve_scheduled(repo, current, "periodic", "session"))["attempt"] == 1


async def test_explicit_isolation_restart_opens_new_budget(tmp_path):
    from camera_logs.node.recovery import confirm_task_isolation

    repo, _ = await seed(tmp_path)
    await repo.db.tasks.update_one({"id": "task"}, {"$set": {"status": "BLOCKED", "nodeId": "old-node"}})
    await confirm_task_isolation(repo, "task", {"id": "admin", "isAdmin": True, "scopes": ["*"]}, "旧实例已物理隔离")
    current = await collecting(repo, await repo.get("tasks", "task"))
    assert (await reserve_scheduled(repo, current, "periodic", "session"))["attempt"] == 1


async def test_new_physical_run_discards_old_session_and_marker(tmp_path):
    """正常重部署的新run尚未建连时不能沿用上代会话，逻辑预算仍连续。"""
    repo, task = await seed(tmp_path)
    await repo.db.tasks.update_one({"id": task["id"]}, {"$set": {
        "sessionId": "old-session", "deploymentRecovery": {"token": "a" * 32},
    }})
    claimed = await claim_task(repo, await repo.get("tasks", "task"), "node")
    assert claimed["runId"] != "old-run" and claimed["scheduledBudgetRunId"] == "old-run"
    assert "sessionId" not in claimed and "deploymentRecovery" not in claimed
    assert (await repo.db.budgets.find_one({"_id": "old-run:periodic"}))["attempts"] == 2
