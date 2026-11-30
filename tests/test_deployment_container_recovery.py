"""精确容器实例绑定后的部署恢复，不以活跃会话快照代替物理退出。"""

import pytest
from camera_logs.common import audited_mutations
from camera_logs.node.deployment_container_recovery import (
    begin_container_recovery,
    finalize_container_recovery,
)
from camera_logs.node.worker_supervisor_process import _write_journal
from test_deployment_recovery import insert_owned_run, repository, transactionless


def journal(instance="instance-old"):
    return {"phase": "CHILD_RUNNING", "targetInstanceId": instance,
            "child": {"pid": 123, "createTime": 1.0, "host": "container", "boot": "boot"}}


async def setup(tmp_path, monkeypatch):
    repo = repository(tmp_path)
    monkeypatch.setattr(audited_mutations, "mutation_transaction", transactionless)
    await repo.db.nodes.insert_one({"id": "worker-old", "workerInstanceId": "instance-old"})
    _write_journal(repo.settings, journal())
    return repo


async def test_final_snapshot_covers_reconnect_and_new_file_after_begin(tmp_path, monkeypatch):
    repo = await setup(tmp_path, monkeypatch)
    await insert_owned_run(repo)
    # 正常新run没有会话字段，runtime只更新task当前session。
    await repo.db.runs.update_one({"id": "run"}, {"$unset": {"sessionId": ""}})
    await begin_container_recovery(repo, "a" * 32, "instance-old")
    await repo.db.tasks.update_one({"id": "task"}, {"$set": {"sessionId": "last-session"}})
    await repo.db.files.insert_one({"id": "last-file", "taskId": "task", "runId": "run", "nodeId": "worker-old",
                                  "sessionId": "last-session", "path": "/logs/last.log", "status": "OPEN"})
    result = await finalize_container_recovery(repo, "a" * 32, "instance-old")
    assert result["released"] == 1
    assert (await repo.db.files.find_one({"id": "last-file"}))["deploymentClosedProof"]["sessionId"] == "last-session"
    assert await finalize_container_recovery(repo, "a" * 32, "instance-old") == result


async def test_begin_allows_pending_claim_but_finalization_requires_resolved_owner(tmp_path, monkeypatch):
    repo = await setup(tmp_path, monkeypatch)
    await insert_owned_run(repo)
    await repo.db.tasks.update_one({"id": "task"}, {"$set": {"sessionId": None}})
    result = await begin_container_recovery(repo, "b" * 32, "instance-old")
    assert result["incompleteOwner"] == 1
    # 真实run不匹配仍应拒绝，不可从容器退出猜测另一运行归属。
    await repo.db.runs.update_one({"id": "run"}, {"$set": {"generation": 99}})
    with pytest.raises(RuntimeError, match="missingRun=1|incompleteOwner=1"):
        await finalize_container_recovery(repo, "b" * 32, "instance-old")
    assert await repo.db.endpoint_locks.find_one({"taskId": "task"})
    assert "shutdownCompletedAt" not in await repo.db.nodes.find_one({"id": "worker-old"})


@pytest.mark.parametrize("change", ["instance", "journal"])
async def test_finalize_rejects_successor_without_touching_task(tmp_path, monkeypatch, change):
    repo = await setup(tmp_path, monkeypatch)
    await insert_owned_run(repo)
    await begin_container_recovery(repo, "c" * 32, "instance-old")
    if change == "instance":
        await repo.db.nodes.update_one({"id": "worker-old"}, {"$set": {"workerInstanceId": "successor"}})
    else:
        _write_journal(repo.settings, journal("successor"))
    with pytest.raises(RuntimeError):
        await finalize_container_recovery(repo, "c" * 32, "instance-old")
    assert (await repo.db.tasks.find_one({"id": "task"}))["nodeId"] == "worker-old"
    assert await repo.db.endpoint_locks.find_one({"taskId": "task"})


async def test_begin_refuses_other_deployment_and_wrong_instance(tmp_path, monkeypatch):
    repo = await setup(tmp_path, monkeypatch)
    with pytest.raises(RuntimeError):
        await begin_container_recovery(repo, "d" * 32, "other")
    await begin_container_recovery(repo, "d" * 32, "instance-old")
    with pytest.raises(RuntimeError, match="部署"):
        await begin_container_recovery(repo, "e" * 32, "instance-old")


async def test_finalize_replays_after_completion_response_lost(tmp_path, monkeypatch):
    repo = await setup(tmp_path, monkeypatch)
    await insert_owned_run(repo, desired_state="PAUSED")
    await begin_container_recovery(repo, "f" * 32, "instance-old")
    result = await finalize_container_recovery(repo, "f" * 32, "instance-old")
    assert result["controlChanged"] == 1
    task = await repo.db.tasks.find_one({"id": "task"})
    assert task["status"] == "PAUSED" and task["runId"] == "run"
    assert "endedAt" not in await repo.db.runs.find_one({"id": "run"})
    assert await finalize_container_recovery(repo, "f" * 32, "instance-old") == result


async def test_finalize_replays_after_runs_complete_but_node_ack_is_lost(tmp_path, monkeypatch):
    """逐run事务已成功而最终响应丢失时，重放不重复释放或触碰后继运行。"""
    from camera_logs.node import deployment_container_recovery as recovery

    repo = await setup(tmp_path, monkeypatch)
    await insert_owned_run(repo)
    await begin_container_recovery(repo, "1" * 32, "instance-old")
    original = recovery.complete_deployment_recovery

    async def completed_then_lost(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("模拟已完成后回应丢失")

    monkeypatch.setattr(recovery, "complete_deployment_recovery", completed_then_lost)
    with pytest.raises(RuntimeError, match="回应丢失"):
        await finalize_container_recovery(repo, "1" * 32, "instance-old")
    # 另一节点已领取同任务；旧run完成证明重放不能取消新运行或其锁。
    await repo.db.tasks.update_one({"id": "task"}, {"$set": {
        "nodeId": "other-node", "runId": "new-run", "generation": 8, "sessionId": "new-session",
    }})
    await repo.db.endpoint_locks.insert_one({"taskId": "task", "runId": "new-run"})
    monkeypatch.setattr(recovery, "complete_deployment_recovery", original)
    await finalize_container_recovery(repo, "1" * 32, "instance-old")
    assert (await repo.db.tasks.find_one({"id": "task"}))["runId"] == "new-run"
    assert await repo.db.endpoint_locks.find_one({"taskId": "task", "runId": "new-run"})
