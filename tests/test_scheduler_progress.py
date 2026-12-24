"""模拟部署后删除收尾阻塞，验证运行意图、预算、隔离和调度取消边界。"""

import asyncio

import pytest
from camera_logs.tasks import scheduler
from test_scheduler_batch import _insert_nodes, _insert_pending_tasks, _repository

pytestmark = pytest.mark.usefixtures("mock_claim_transaction")


@pytest.mark.parametrize("nodes", [1, 2])
async def test_claim_during_stalled_cleanup(tmp_path, monkeypatch, nodes):
    """未完成删除、到期和授权维护不得挡住正常任务，旧预算不得重新起算。"""
    repo = await _repository(tmp_path)
    await _insert_nodes(repo, nodes)
    await _insert_pending_tasks(repo, 5)
    await repo.db.tasks.update_one({"id": "task-0"}, {"$set": {
        "status": "STOPPED", "runId": "previous", "scheduledBudgetRunId": "original",
        "recoveryReason": "CONTROLLED_DEPLOYMENT"}})
    await repo.db.tasks.update_one({"id": "task-2"}, {"$set": {"resourceDeleted": True}})
    await repo.db.tasks.update_one({"id": "task-3"}, {"$set": {"desiredState": "STOPPED"}})
    await repo.db.tasks.update_one({"id": "task-4"}, {"$set": {"status": "BLOCKED"}})
    started, ended = set(), set()
    release = asyncio.Event()

    def stalled(name):
        async def wait(_repo):
            started.add(name)
            try:
                await release.wait()
            finally:
                ended.add(name)
        return wait

    stages = {"reconcile_deleted_resources", "reconcile_deleted_tasks", "reconcile_authorized_recoveries"}
    for name in stages:
        monkeypatch.setattr(scheduler, name, stalled(name))
    cycle = asyncio.create_task(scheduler.schedule_once(repo))
    try:
        async with asyncio.timeout(1):
            while not (started == stages and await repo.db.tasks.count_documents({"nodeId": {"$ne": None}}) == 2):
                await asyncio.sleep(.01)
        assert not ended
    finally:
        release.set()
        await asyncio.wait_for(cycle, 1)
    assert ended == stages
    restored = await repo.get("tasks", "task-0")
    assert restored["scheduledBudgetRunId"] == "original" and restored["runId"] != "previous"
    assert restored["nodeId"] and (await repo.get("tasks", "task-1"))["nodeId"]
    assert await repo.db.endpoint_locks.count_documents({}) == 2
    assert (await repo.get("tasks", "task-4"))["status"] == "BLOCKED"


async def test_timeout_does_not_drop_claim_or_leave_background_work(tmp_path, monkeypatch, caplog):
    """资源扫尾和故障转移耗尽各自预算后，正常任务仍可领取且维护协程已回收。"""
    repo = await _repository(tmp_path)
    await _insert_nodes(repo, 1)
    await _insert_pending_tasks(repo, 1)
    ended = []

    async def hang(_repo):
        try:
            await asyncio.Future()
        finally:
            ended.append(True)

    monkeypatch.setattr(scheduler, "reconcile_deleted_resources", hang)
    monkeypatch.setattr(scheduler, "consume_confirmed_failovers", hang)
    monkeypatch.setattr(scheduler, "MAINTENANCE_SECONDS", .05)
    monkeypatch.setattr(scheduler, "RECOVERY_SECONDS", .02)
    await asyncio.wait_for(scheduler.schedule_once(repo), 1)
    assert len(ended) == 2
    assert "phase=deletedResources" in caplog.text and "phase=failover" in caplog.text
    assert (await repo.get("tasks", "task-0"))["nodeId"] == "node-0"


async def test_old_deletion_cannot_claim_serial_task_before_repair(tmp_path):
    """老数据只有关联串口服务器被标记删除时，禁止提前领取仍可见的串口任务。"""
    repo = await _repository(tmp_path)
    await _insert_nodes(repo, 1)
    await _insert_pending_tasks(repo, 2)
    await repo.db.resources.insert_one({"id": "serial", "deletedAt": "old"})
    await repo.db.tasks.update_one({"id": "task-0"}, {"$set": {
        "serialServerResourceId": "serial", "protocol": "TELNET_SERIAL"}})
    await scheduler.schedule_once(repo)
    assert (await repo.get("tasks", "task-0"))["nodeId"] is None
    assert (await repo.get("tasks", "task-1"))["nodeId"] == "node-0"


async def test_outer_cancellation_stops_all_maintenance(tmp_path, monkeypatch):
    """上层取消调度时必须收回所有维护协程，不能跨租约继续工作。"""
    repo = await _repository(tmp_path)
    entered, exited = asyncio.Event(), asyncio.Event()

    async def hang(_repo):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            exited.set()

    monkeypatch.setattr(scheduler, "reconcile_deleted_tasks", hang)
    cycle = asyncio.create_task(scheduler.schedule_once(repo))
    await asyncio.wait_for(entered.wait(), 1)
    cycle.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cycle
    assert exited.is_set()


async def test_scheduler_retries_after_lease_response_timeout(tmp_path, monkeypatch):
    """租约写入成功但应答迟到时跳过本轮，重新取得新围栏后才能领取。"""
    repo = await _repository(tmp_path)
    await _insert_nodes(repo, 1)
    await _insert_pending_tasks(repo, 1)
    collection = type(repo.db.leaders)
    acquire = collection.find_one_and_update
    attempts = []

    async def slow_first(self, *args, **kwargs):
        lock = await acquire(self, *args, **kwargs)
        if self.name != "leaders" or not lock or "fence" not in args[1].get("$inc", {}):
            return lock
        attempts.append(lock["fence"])
        if len(attempts) == 1:
            await asyncio.Future()
        return lock

    monkeypatch.setattr(collection, "find_one_and_update", slow_first)
    monkeypatch.setattr(scheduler, "LEASE_REQUEST_SECONDS", .1)
    loop = asyncio.create_task(scheduler.scheduler_loop(repo))
    try:
        async with asyncio.timeout(5):
            while not await repo.db.tasks.find_one({"id": "task-0", "nodeId": "node-0"}):
                await asyncio.sleep(.02)
        assert attempts == [1, 2]
        assert await repo.db.endpoint_locks.count_documents({}) == 1
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
