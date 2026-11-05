"""同节点标识重复 Worker 的实例围栏回归。"""

import asyncio
import threading
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.logs.job_threads import job_thread
from camera_logs.node.instance import NodeInstanceLost, acquire_node_instance
from camera_logs.node.worker import Worker
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


@pytest.fixture(autouse=True)
def mock_database_clock(monkeypatch):
    """MongoMock 不支持 $$NOW 聚合；生产路径由真实副本集验证覆盖。"""
    async def clock(_repo, _session):
        return now()
    monkeypatch.setattr("camera_logs.node.instance._database_now", clock)


async def _repository(tmp_path):
    settings = Settings(_env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path,
                        node_id="duplicated-node")
    repo = Repository(AsyncMongoMockClient().db, settings)
    await repo.initialize()
    return repo


def _task(repo, identifier, status="COLLECTING"):
    return {"id": identifier, "runId": identifier + "-run", "generation": 1,
            "nodeId": repo.settings.node_id, "desiredState": "RUNNING", "status": status,
            "endpoint": identifier + ":22"}


async def test_only_one_same_node_worker_instance_can_start(tmp_path):
    """两个同时启动的同 NODE_ID Worker 仅一个领取节点实例围栏。"""
    repo = await _repository(tmp_path)
    first, second = Worker(repo), Worker(repo)
    claimed = await asyncio.gather(
        acquire_node_instance(repo, first.instance_id), acquire_node_instance(repo, second.instance_id)
    )
    assert claimed.count(True) == 1
    winner = first if claimed[0] else second
    node = await repo.db.nodes.find_one({"id": repo.settings.node_id})
    assert node["workerInstanceId"] == winner.instance_id


async def test_fresh_owner_rejects_takeover_without_changing_tasks(tmp_path):
    """新鲜心跳的旧实例不可被第二进程覆盖或阻断。"""
    repo = await _repository(tmp_path)
    await repo.db.nodes.insert_one({"id": repo.settings.node_id, "workerInstanceId": "old",
                                    "heartbeat": now(), "accepting": True})
    await repo.db.tasks.insert_one(_task(repo, "fresh"))
    assert not await acquire_node_instance(repo, "new")
    assert (await repo.db.nodes.find_one({"id": repo.settings.node_id}))["workerInstanceId"] == "old"
    assert (await repo.db.tasks.find_one({"id": "fresh"}))["status"] == "COLLECTING"


async def test_fresh_legacy_node_without_instance_fence_rejects_takeover(tmp_path):
    """滚动升级期间旧 Worker 尚未写实例字段时，新进程不得并行接管。"""
    repo = await _repository(tmp_path)
    await repo.db.nodes.insert_one({"id": repo.settings.node_id, "heartbeat": now(), "accepting": True})
    await repo.db.tasks.insert_one(_task(repo, "legacy-fresh"))
    assert not await acquire_node_instance(repo, "new")
    assert (await repo.db.tasks.find_one({"id": "legacy-fresh"}))["status"] == "COLLECTING"


async def test_legacy_controlled_shutdown_proof_can_be_consumed_once(tmp_path):
    """旧版完整受控关闭证明允许一次升级交接，接班者不可复用旧 token 被抢占。"""
    repo = await _repository(tmp_path)
    await repo.db.nodes.insert_one({"id": repo.settings.node_id, "accepting": False, "shutdownToken": "legacy",
                                    "shutdownCompletedAt": now(), "shuttingDownAt": now(), "heartbeat": now()})
    assert await acquire_node_instance(repo, "new")
    assert not await acquire_node_instance(repo, "third")


async def test_stale_takeover_blocks_possible_old_connections(tmp_path):
    """异常接管先阻断旧连接任务，保留其运行与端点归属等待隔离证据。"""
    repo = await _repository(tmp_path)
    await repo.db.nodes.insert_one({"id": repo.settings.node_id, "workerInstanceId": "old",
                                    "heartbeat": now() - timedelta(seconds=16), "accepting": True})
    for status in ("PENDING", "CONNECTING", "COLLECTING", "RECONNECTING", "PAUSING"):
        await repo.db.tasks.insert_one(_task(repo, status.lower(), status))
    assert await acquire_node_instance(repo, "new")
    tasks = [task async for task in repo.db.tasks.find({})]
    assert {task["status"] for task in tasks} == {"BLOCKED"}
    assert all(task["nodeId"] == repo.settings.node_id and task["runId"] for task in tasks)
    assert all("closedReceipt" not in task for task in tasks)
    node = await repo.db.nodes.find_one({"id": repo.settings.node_id})
    assert node["workerInstanceId"] == "new" and node["accepting"] is False


async def test_controlled_shutdown_takeover_does_not_block_tasks(tmp_path):
    """受控退出已有完成标记时直接交接，不制造异常隔离状态。"""
    repo = await _repository(tmp_path)
    await repo.db.nodes.insert_one({"id": repo.settings.node_id, "workerInstanceId": "old", "accepting": False,
                                    "shutdownToken": "old", "shutdownCompletedAt": now(), "heartbeat": now()})
    await repo.db.tasks.insert_one(_task(repo, "released", "STOPPED"))
    assert await acquire_node_instance(repo, "new")
    assert (await repo.db.tasks.find_one({"id": "released"}))["status"] == "STOPPED"
    node = await repo.db.nodes.find_one({"id": repo.settings.node_id})
    assert node["shutdownToken"] == "old" and node["shutdownCompletedAt"] is not None


async def test_lost_instance_only_stops_local_runtime(tmp_path):
    """失权 Worker 不能写继任节点心跳或任务收尾，只隔离自己的连接。"""
    repo = await _repository(tmp_path)
    worker = Worker(repo)
    assert await acquire_node_instance(repo, worker.instance_id)
    worker.node_instance_acquired = True
    runtime = SimpleNamespace(task={"id": "local"}, retired=False, stopping=False, stop=AsyncMock())
    worker.active["local"] = runtime
    await repo.db.nodes.update_one({"id": repo.settings.node_id}, {"$set": {"workerInstanceId": "successor"}})
    try:
        await worker.require_node_instance()
    except NodeInstanceLost:
        pass
    else:
        raise AssertionError("失权 Worker 不得继续执行 tick")
    runtime.stop.assert_awaited_once()
    assert worker.active == {}
    assert (await repo.db.nodes.find_one({"id": repo.settings.node_id}))["workerInstanceId"] == "successor"


async def test_lost_instance_keeps_runtime_when_local_stop_is_unknown(tmp_path):
    """本地 stop 失败不构成关闭证据，旧实例必须保留句柄供后续隔离。"""
    repo = await _repository(tmp_path)
    worker = Worker(repo)
    assert await acquire_node_instance(repo, worker.instance_id)
    worker.node_instance_acquired = True
    runtime = SimpleNamespace(task={"id": "local"}, retired=False, stopping=False,
                              stop=AsyncMock(side_effect=OSError("socket still open")))
    worker.active["local"] = runtime
    await repo.db.nodes.update_one({"id": repo.settings.node_id}, {"$set": {"workerInstanceId": "successor"}})
    try:
        await worker.require_node_instance()
    except NodeInstanceLost:
        pass
    assert worker.active["local"] is runtime


async def test_lost_instance_retries_only_local_stop_until_confirmed(tmp_path):
    """失权后的重试只重复本地 stop；首次未知不能让 Worker 恢复业务轮询。"""
    repo = await _repository(tmp_path)
    worker = Worker(repo)
    assert await acquire_node_instance(repo, worker.instance_id)
    worker.node_instance_acquired = True
    runtime = SimpleNamespace(task={"id": "local"}, retired=False, stopping=False,
                              stop=AsyncMock(side_effect=[OSError("still open"), None]))
    worker.active["local"] = runtime
    await repo.db.nodes.update_one({"id": repo.settings.node_id}, {"$set": {"workerInstanceId": "successor"}})
    try:
        await worker.require_node_instance()
    except NodeInstanceLost:
        pass
    assert "local" in worker.active
    await worker.isolate_lost_node_instance()
    assert runtime.stop.await_count == 2 and worker.active == {}


async def test_lost_instance_run_drains_global_dispatchers_without_completion(tmp_path, monkeypatch):
    """失权清理完本地连接后必须停止全局 I/O，且不写受控关闭完成收据。"""
    repo = await _repository(tmp_path)
    worker = Worker(repo)
    worker.node_instance_acquired = True
    closed, dispatchers = AsyncMock(), AsyncMock()

    async def lost_tick():
        raise NodeInstanceLost("lost")

    monkeypatch.setattr(worker.event_loop_watchdog, "start", lambda: None)
    monkeypatch.setattr(worker, "tick", lost_tick)
    monkeypatch.setattr(worker, "close_unowned", closed)
    monkeypatch.setattr(worker, "shutdown_unowned_dispatchers", dispatchers)
    await worker.run()
    closed.assert_awaited_once()
    dispatchers.assert_awaited_once()
    assert not worker.shutdown_ready


async def test_shutdown_waits_for_shielded_physical_job_thread(tmp_path):
    """取消导出协程不等于真实写盘停止；线程放行前不能产生关闭完成证明。"""
    repo = await _repository(tmp_path)
    worker = Worker(repo)
    assert await acquire_node_instance(repo, worker.instance_id)
    worker.node_instance_acquired = True
    started, release = threading.Event(), threading.Event()

    def physical_write():
        started.set()
        if not release.wait(5):
            raise TimeoutError("测试写盘线程未放行")

    job = asyncio.create_task(job_thread(physical_write))
    worker.jobs.add(job)
    closing = None
    try:
        assert await asyncio.to_thread(started.wait, 1)
        closing = asyncio.create_task(worker.close())
        async with asyncio.timeout(1):
            while not job.cancelling():
                await asyncio.sleep(0)
        assert not closing.done() and not worker.shutdown_ready
        node = await repo.db.nodes.find_one({"id": repo.settings.node_id})
        assert "shutdownCompletedAt" not in node
        release.set()
        await closing
        assert worker.shutdown_ready
        node = await repo.db.nodes.find_one({"id": repo.settings.node_id})
        assert "shutdownCompletedAt" not in node  # 全局执行器仍须由 app 确认。
        await worker.complete_shutdown()
        node = await repo.db.nodes.find_one({"id": repo.settings.node_id})
        assert node["shutdownCompletedAt"]
    finally:
        release.set()
        await asyncio.gather(*([closing] if closing is not None else []), job, return_exceptions=True)


async def test_tick_losing_owner_after_snapshot_does_not_claim_background_jobs(tmp_path, monkeypatch):
    """心跳成功不授权整轮无限执行；快照之后失权不得领取日志或 coredump 作业。"""
    repo = await _repository(tmp_path)
    worker = Worker(repo)
    assert await acquire_node_instance(repo, worker.instance_id)
    worker.node_instance_acquired = True
    worker.last_maintenance = worker.last_archive_pump = worker.last_coredump_scan = time.monotonic()
    monkeypatch.setattr(worker.telemetry, "start_if_idle", lambda: None)
    claimed = AsyncMock()
    monkeypatch.setattr("camera_logs.logs.job_lease.claim_job", claimed)
    await repo.db.coredump_exports.insert_one({"id": "untouched", "coordinatorNodeId": repo.settings.node_id,
                                               "status": "QUEUED"})

    async def lose_after_snapshot(*_args):
        await repo.db.nodes.update_one({"id": repo.settings.node_id}, {"$set": {"workerInstanceId": "successor"}})

    monkeypatch.setattr(worker, "stop_unresponsive_health_failed_runtimes", lose_after_snapshot)
    try:
        with pytest.raises(NodeInstanceLost):
            await worker.tick()
        claimed.assert_not_awaited()
        assert (await repo.db.coredump_exports.find_one({"id": "untouched"}))["status"] == "QUEUED"
        assert not worker.active and not worker.jobs
    finally:
        await worker.close_unowned()


async def test_unowned_compression_failure_still_closes_write_executor(tmp_path, monkeypatch):
    """失权压缩清理失败不能跳过写入池收尾，也不能生成受控完成证明。"""
    worker = Worker(await _repository(tmp_path))
    close_write = AsyncMock()
    monkeypatch.setattr("camera_logs.logs.compression.shutdown_compression",
                        AsyncMock(side_effect=RuntimeError("compression failed")))
    monkeypatch.setattr("camera_logs.logs.write_io.shutdown", close_write)
    with pytest.raises(RuntimeError, match="compression failed"):
        await worker.shutdown_unowned_dispatchers()
    close_write.assert_awaited_once()
    assert not worker.shutdown_ready
