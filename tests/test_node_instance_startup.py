"""节点启动恢复期间实例围栏心跳的回归测试。"""

import asyncio
from datetime import UTC, timedelta

import pytest
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.node import app as node_app
from camera_logs.node.instance import NodeInstanceLost, acquire_node_instance
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


class Listener:
    """记录启动失败或正常退出时日志 listener 是否被停止。"""

    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


class MongoClient:
    """为 lifespan 提供同一个内存数据库。"""

    def __init__(self, database):
        self.database = database
        self.closed = False

    def __getitem__(self, _name):
        return self.database

    async def close(self):
        self.closed = True


class Worker:
    """隔离真实运行时，仅保留启动围栏所需的 Worker 合同。"""

    def __init__(self, _repo):
        self.instance_id = "startup-owner"
        self.node_instance_acquired = False

    def start_maintenance(self):
        return None

    async def run(self):
        await asyncio.Event().wait()

    async def close(self, *, finalize=True):
        return None

    async def close_unowned(self):
        return None

    async def complete_shutdown(self):
        return None


class Cache:
    """跳过共享分片上限缓存，避免它掩盖启动恢复的围栏行为。"""

    async def refresh(self, _repo):
        return None

    async def loop(self, _repo):
        await asyncio.Event().wait()


class Reads:
    """满足节点路由安装后的关闭合同。"""

    async def close(self):
        return None


def _settings(tmp_path):
    """构造不读取本机环境的独立节点设置。"""
    return Settings(_env_file=None, encryption_key=Fernet.generate_key().decode(), log_root=tmp_path,
                    node_id="startup-fence-node", start_background=False)


def _utc(timestamp):
    """兼容 MongoMock 读回的无时区 BSON UTC 时间。"""
    return timestamp.replace(tzinfo=UTC) if timestamp.tzinfo is None else timestamp


def _install_lifespan_fakes(monkeypatch, database, listener):
    """安装与围栏无关的最小替身，保留真实 Repository 与实例 CAS。"""
    client = MongoClient(database)

    class StartupRepository(Repository):
        async def initialize(self):
            return None

    async def no_op(*_args, **_kwargs):
        return None

    monkeypatch.setattr(node_app, "setup_logging", lambda _path: listener)
    monkeypatch.setattr(node_app, "AsyncMongoClient", lambda *_args, **_kwargs: client)
    monkeypatch.setattr(node_app, "Repository", StartupRepository)
    monkeypatch.setattr(node_app, "Worker", Worker)
    monkeypatch.setattr(node_app, "segment_size_cache", lambda _repo: Cache())
    monkeypatch.setattr(node_app, "refresh_service_log_retention", no_op)
    monkeypatch.setattr(node_app, "service_log_retention_loop", no_op)
    from camera_logs.logs import compression, write_io
    from camera_logs.node import files, search_index_routes

    monkeypatch.setattr(files, "install_node_routes", lambda *_args: Reads())
    monkeypatch.setattr(search_index_routes, "install_search_index_routes", lambda *_args: None)
    monkeypatch.setattr(compression, "shutdown_compression", no_op)
    monkeypatch.setattr(write_io, "shutdown", no_op)
    return client


@pytest.fixture(autouse=True)
def mock_database_clock(monkeypatch):
    """MongoMock 不支持 ``$$NOW``，其余 CAS 条件仍由生产函数执行。"""
    async def clock(_repo, _session):
        return now()

    monkeypatch.setattr("camera_logs.node.instance._database_now", clock)


async def test_startup_recovery_renews_fence_beyond_ordinary_heartbeat_window(tmp_path, monkeypatch):
    """恢复跨过普通失联窗口后，启动续期仍使第二实例不能接管节点。"""
    database = AsyncMongoMockClient().camera_logs
    listener = Listener()
    client = _install_lifespan_fakes(monkeypatch, database, listener)
    from camera_logs.logs import job_lease
    from camera_logs.node import recovery

    recovery_entered = asyncio.Event()
    release_recovery = asyncio.Event()
    startup_sleep_entered = asyncio.Event()
    release_startup_sleep = asyncio.Event()
    renewed_after_expiry = asyncio.Event()
    renewal_count = 0
    startup_sleep_count = 0
    original_renew = node_app.renew_node_instance_heartbeat
    original_sleep = asyncio.sleep

    async def renew(repo, instance_id):
        nonlocal renewal_count
        renewed = await original_renew(repo, instance_id)
        renewal_count += 1
        if renewal_count >= 2:
            renewed_after_expiry.set()
        return renewed

    async def startup_sleep(seconds, *_args, **_kwargs):
        """在首个真实续期后暂停循环，由测试精确安排下一轮续期。"""
        nonlocal startup_sleep_count
        assert seconds == 5
        startup_sleep_count += 1
        if startup_sleep_count == 1:
            startup_sleep_entered.set()
            await release_startup_sleep.wait()
        else:
            await original_sleep(3600)

    async def recover_planned(_repo, _node_id):
        recovery_entered.set()
        await release_recovery.wait()

    async def no_op(*_args, **_kwargs):
        return None

    monkeypatch.setattr(node_app.asyncio, "sleep", startup_sleep)
    monkeypatch.setattr(node_app, "renew_node_instance_heartbeat", renew)
    monkeypatch.setattr(recovery, "recover_planned_restart_tasks", recover_planned)
    monkeypatch.setattr(job_lease, "recover_expired_jobs", no_op)

    app = node_app.create_worker_app(_settings(tmp_path))
    lifespan = app.router.lifespan_context(app)
    entering = asyncio.create_task(lifespan.__aenter__())
    await asyncio.wait_for(recovery_entered.wait(), timeout=1)
    await asyncio.wait_for(startup_sleep_entered.wait(), timeout=1)
    # 模拟恢复跨过 15 秒普通失联阈值且跨过 60 秒启动宽限期：若下一轮 CAS 未真正更新
    # heartbeat，领取逻辑将允许接班者。只放行真实循环的下一次续期后才尝试接管。
    expired = now() - timedelta(seconds=61)
    await database.nodes.update_one(
        {"id": "startup-fence-node"},
        {"$set": {"instanceClaimedAt": expired, "heartbeat": expired}},
    )
    release_startup_sleep.set()
    await asyncio.wait_for(renewed_after_expiry.wait(), timeout=1)
    repo = Repository(database, _settings(tmp_path))
    assert not await acquire_node_instance(repo, "second-owner")
    node = await database.nodes.find_one({"id": "startup-fence-node"})
    assert node["workerInstanceId"] == "startup-owner"
    assert _utc(node["instanceClaimedAt"]) < now() - timedelta(seconds=60)
    assert _utc(node["heartbeat"]) > now() - timedelta(seconds=15)
    assert renewal_count >= 2

    release_recovery.set()
    await entering
    await lifespan.__aexit__(None, None, None)
    assert client.closed and listener.stopped


async def test_lost_startup_heartbeat_blocks_remaining_recovery_side_effects(tmp_path, monkeypatch):
    """启动续期 CAS 失权后，尚未开始的恢复和过期作业回收均不得执行。"""
    database = AsyncMongoMockClient().camera_logs
    listener = Listener()
    _install_lifespan_fakes(monkeypatch, database, listener)
    from camera_logs.logs import job_lease
    from camera_logs.node import recovery

    retention_entered = asyncio.Event()
    release_retention = asyncio.Event()
    heartbeat_lost = asyncio.Event()
    calls = []

    async def renew_lost(*_args, **_kwargs):
        heartbeat_lost.set()
        return False

    async def refresh_retention(_repo):
        retention_entered.set()
        await release_retention.wait()

    async def recover_planned(*_args, **_kwargs):
        calls.append("planned")

    async def recover_jobs(*_args, **_kwargs):
        calls.append("jobs")

    monkeypatch.setattr(node_app, "renew_node_instance_heartbeat", renew_lost)
    monkeypatch.setattr(node_app, "refresh_service_log_retention", refresh_retention)
    monkeypatch.setattr(recovery, "recover_planned_restart_tasks", recover_planned)
    monkeypatch.setattr(job_lease, "recover_expired_jobs", recover_jobs)

    app = node_app.create_worker_app(_settings(tmp_path))
    lifespan = app.router.lifespan_context(app)
    entering = asyncio.create_task(lifespan.__aenter__())
    await asyncio.wait_for(retention_entered.wait(), timeout=1)
    await asyncio.wait_for(heartbeat_lost.wait(), timeout=1)
    release_retention.set()
    with pytest.raises(NodeInstanceLost, match="启动恢复期间节点实例围栏已失效"):
        await entering
    assert calls == []
