"""BLOCKED 旧运行收据的自动消费与持久退避回归。"""
# ruff: noqa: F811 - pytest fixture 通过导入名称复用。

from datetime import UTC

from camera_logs.common.database import now
from camera_logs.node.blocked_recovery import recover_blocked_tasks
from camera_logs.node.recovery import finalize_closed_task, finalize_preconnect_closed_task
from test_api import client  # noqa: F401
from test_task_control import _create_task, _set_task, _task


def _closed_blocked_task(client, task, *, desired_state="RUNNING"):
    """构造当前 owner 已有物理关闭证明、但尚未消费的阻塞旧运行。"""
    receipt = {
        "taskId": task["id"], "runId": "old-run", "generation": 7, "nodeId": "old-node",
        "sessionId": "old-session", "instanceId": "old-worker", "closedAt": now(),
    }
    _set_task(client, task["id"], status="BLOCKED", desiredState=desired_state,
              nodeId="old-node", runId="old-run", generation=7, sessionId="old-session",
              closedReceipt=receipt)


def test_auto_recovery_consumes_exact_receipt_and_requeues_running_task(client):
    """RUNNING 不再等待人工 restart-blocked 操作，旧运行关闭后交还调度器。"""
    task, repo = _create_task(client), client.app.state.repo
    _closed_blocked_task(client, task)
    client.portal.call(repo.db.runs.insert_one, {"id": "old-run", "taskId": task["id"]})
    client.portal.call(repo.db.endpoint_locks.insert_one,
                       {"taskId": task["id"], "runId": "old-run", "endpoint": "127.0.0.1:22"})

    recovered = client.portal.call(recover_blocked_tasks, repo)

    assert recovered == 1
    current = _task(client, task["id"])
    assert (current["status"], current["desiredState"], current["nodeId"]) == ("STOPPED", "RUNNING", None)
    assert client.portal.call(repo.db.endpoint_locks.find_one, {"taskId": task["id"]}) is None
    assert client.portal.call(repo.db.runs.find_one, {"id": "old-run"})["endedAt"]
    assert client.portal.call(repo.db.operations.count_documents,
                              {"taskId": task["id"], "action": "restart-blocked"}) == 0


def test_auto_recovery_completes_paused_receipt_without_ending_run_or_releasing_lock(client):
    """PAUSED 的关闭收据只确认连接关闭，暂停预算和可恢复的运行锁必须保留。"""
    task, repo = _create_task(client), client.app.state.repo
    _closed_blocked_task(client, task, desired_state="PAUSED")
    client.portal.call(repo.db.runs.insert_one, {"id": "old-run", "taskId": task["id"], "endedAt": None})
    client.portal.call(repo.db.endpoint_locks.insert_one,
                       {"taskId": task["id"], "runId": "old-run", "endpoint": "127.0.0.1:22"})
    client.portal.call(repo.db.budgets.insert_one, {"_id": "old-run:periodic", "attempts": 3})

    recovered = client.portal.call(recover_blocked_tasks, repo)

    assert recovered == 1
    current = _task(client, task["id"])
    assert (current["status"], current["desiredState"], current["nodeId"], current["runId"]) == (
        "PAUSED", "PAUSED", None, "old-run",
    )
    assert current["pausedAt"]
    assert client.portal.call(repo.db.runs.find_one, {"id": "old-run"})["endedAt"] is None
    assert client.portal.call(repo.db.endpoint_locks.find_one,
                              {"taskId": task["id"], "runId": "old-run"}) is not None
    assert client.portal.call(repo.db.budgets.find_one, {"_id": "old-run:periodic"})["attempts"] == 3


def test_auto_recovery_does_not_release_deleted_running_task(client):
    """软删除墓碑优先于 RUNNING 意图，自动恢复绝不能重新排队。"""
    task, repo = _create_task(client), client.app.state.repo
    _closed_blocked_task(client, task)
    client.portal.call(repo.db.tasks.update_one, {"id": task["id"]}, {"$set": {"deletedAt": now()}})
    client.portal.call(repo.db.runs.insert_one, {"id": "old-run", "taskId": task["id"]})
    client.portal.call(repo.db.endpoint_locks.insert_one,
                       {"taskId": task["id"], "runId": "old-run", "endpoint": "127.0.0.1:22"})

    recovered = client.portal.call(recover_blocked_tasks, repo)

    assert recovered == 1
    current = _task(client, task["id"])
    assert (current["status"], current["desiredState"], current["nodeId"]) == ("STOPPED", "STOPPED", None)
    assert client.portal.call(repo.db.endpoint_locks.find_one, {"taskId": task["id"]}) is None


def test_missing_receipt_is_retried_after_persisted_initial_backoff(client):
    """未知关闭状态只记录下一次检查时间，绝不以心跳或无本地运行对象自动释放。"""
    task, repo = _create_task(client), client.app.state.repo
    _set_task(client, task["id"], status="BLOCKED", desiredState="RUNNING", nodeId="old-node",
              runId="old-run", generation=7, sessionId="old-session")

    recovered = client.portal.call(recover_blocked_tasks, repo)

    assert recovered == 0
    current = client.portal.call(repo.db.tasks.find_one, {"id": task["id"]})
    assert current["blockedRecoveryAttempts"] == 1
    assert current["blockedRecoveryNextAt"] > now().astimezone(UTC).replace(tzinfo=None)
    assert current["status"] == "BLOCKED"
    assert "blockedRecoveryAttempts" not in _task(client, task["id"])


def test_paused_recovery_rejects_foreign_successor_lock(client):
    """暂停收据遇到后继运行锁时不得改变暂停状态或释放任何旧归属。"""
    task, repo = _create_task(client), client.app.state.repo
    _closed_blocked_task(client, task, desired_state="PAUSED")
    client.portal.call(repo.db.endpoint_locks.insert_one,
                       {"taskId": task["id"], "runId": "successor", "endpoint": "127.0.0.1:22"})

    recovered = client.portal.call(recover_blocked_tasks, repo)

    assert recovered == 0
    current = _task(client, task["id"])
    assert (current["status"], current["nodeId"], current["runId"]) == ("BLOCKED", "old-node", "old-run")
    assert client.portal.call(repo.db.endpoint_locks.find_one,
                              {"taskId": task["id"], "runId": "successor"}) is not None


def test_preconnect_cleanup_requires_expected_session_and_can_restart_without_receipt(client):
    """Worker 仅在已证实未创建 socket 且预分配会话仍匹配时可完成旧运行。"""
    task, repo = _create_task(client), client.app.state.repo
    _set_task(client, task["id"], status="BLOCKED", desiredState="RUNNING", nodeId="old-node",
              runId="old-run", generation=7, sessionId="preconnect-session")
    current = client.portal.call(repo.db.tasks.find_one, {"id": task["id"]})
    client.portal.call(repo.db.runs.insert_one, {"id": "old-run", "taskId": task["id"]})
    client.portal.call(repo.db.endpoint_locks.insert_one,
                       {"taskId": task["id"], "runId": "old-run", "endpoint": "127.0.0.1:22"})

    assert client.portal.call(finalize_preconnect_closed_task, repo, current, "preconnect-session")

    current = _task(client, task["id"])
    assert (current["status"], current["desiredState"], current["nodeId"]) == ("STOPPED", "RUNNING", None)
    assert current.get("closedReceipt") is None


def test_automatic_receipt_consumes_existing_manual_restart_operation(client):
    """人工 restart-blocked 已受理时，即使意图仍为 STOPPED 也要按其 PENDING 合同恢复。"""
    task, repo = _create_task(client), client.app.state.repo
    _closed_blocked_task(client, task, desired_state="STOPPED")
    client.portal.call(repo.db.tasks.update_one, {"id": task["id"]}, {"$set": {
        "restartRequested": True, "controlOperationId": "manual-restart",
    }})
    client.portal.call(repo.db.operations.insert_one, {
        "id": "manual-restart", "taskId": task["id"], "desiredState": "RUNNING",
        "action": "restart-blocked", "status": "PENDING", "phase": "WAITING", "createdAt": now(),
    })
    client.portal.call(repo.db.runs.insert_one, {"id": "old-run", "taskId": task["id"]})

    assert client.portal.call(recover_blocked_tasks, repo) == 1

    current = _task(client, task["id"])
    assert (current["status"], current["desiredState"], current["nodeId"]) == ("STOPPED", "RUNNING", None)
    operation = client.portal.call(repo.db.operations.find_one, {"id": "manual-restart"})
    assert operation["status"] == "PENDING" and "phase" not in operation


def test_worker_automatic_recovery_cannot_consume_failover_fenced_receipt(client):
    """Worker 直调自动收据消费也不得绕过 failover 的原节点稳定期围栏。"""
    task, repo = _create_task(client), client.app.state.repo
    _closed_blocked_task(client, task)
    client.portal.call(repo.db.tasks.update_one, {"id": task["id"]}, {"$set": {
        "closedReceipt.reason": "AUTO_FAILOVER_FENCED", "controlClaimVersion": 13,
    }})
    current = client.portal.call(repo.db.tasks.find_one, {"id": task["id"]})

    assert not client.portal.call(lambda: finalize_closed_task(repo, current, automatic=True))

    current = _task(client, task["id"])
    assert (current["status"], current["nodeId"]) == ("BLOCKED", "old-node")
    assert current["controlClaimVersion"] == 13


def test_unconfirmed_or_stale_receipt_scan_does_not_advance_control_fence(client):
    """退避检查只记录时间；缺失或过期收据不能污染用户控制 CAS 围栏。"""
    task, repo = _create_task(client), client.app.state.repo
    _set_task(client, task["id"], status="BLOCKED", desiredState="RUNNING", nodeId="old-node",
              runId="old-run", generation=7, sessionId="old-session", controlClaimVersion=9)

    assert client.portal.call(recover_blocked_tasks, repo) == 0
    assert client.portal.call(repo.db.tasks.find_one, {"id": task["id"]})["controlClaimVersion"] == 9

    _closed_blocked_task(client, task)
    client.portal.call(repo.db.tasks.update_one, {"id": task["id"]}, {"$set": {
        "closedReceipt.generation": 6, "controlClaimVersion": 9,
    }, "$unset": {"blockedRecoveryNextAt": ""}})
    assert client.portal.call(recover_blocked_tasks, repo) == 0
    assert client.portal.call(repo.db.tasks.find_one, {"id": task["id"]})["controlClaimVersion"] == 9
