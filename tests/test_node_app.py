"""节点内部服务装配失败时的资源释放回归。"""

import asyncio
from types import SimpleNamespace

import pytest
from camera_logs.common.config import Settings
from camera_logs.node import app as node_app
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


class Listener:
    """记录日志 listener 是否始终停止。"""

    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


class Client:
    """模拟仅生命周期测试需要的 Mongo client 关闭行为。"""

    def __init__(self, *, close_error=False, **_kwargs):
        self.close_error = close_error
        self.closed = False

    def __getitem__(self, _name):
        return SimpleNamespace()

    async def close(self):
        self.closed = True
        if self.close_error:
            raise RuntimeError("close failed")


def settings(tmp_path):
    """提供不连接真实 Mongo 的最小节点配置。"""
    return Settings(
        _env_file=None,
        encryption_key=Fernet.generate_key().decode(),
        internal_token="internal-test-token",
        log_root=tmp_path,
        node_id="node-test",
        start_background=False,
    )


async def test_initialize_failure_closes_client_and_listener(tmp_path, monkeypatch):
    """Repository 初始化失败后仍必须释放已创建的 client 与日志 listener。"""
    listener, client = Listener(), Client()

    class FailingRepository:
        def __init__(self, *_args):
            pass

        async def initialize(self):
            raise RuntimeError("initialize failed")

    monkeypatch.setattr(node_app, "setup_logging", lambda _path: listener, raising=False)
    monkeypatch.setattr(node_app, "AsyncMongoClient", lambda *_args, **_kwargs: client)
    monkeypatch.setattr(node_app, "Repository", FailingRepository)
    app = node_app.create_worker_app(settings(tmp_path))
    with pytest.raises(RuntimeError, match="initialize failed"):
        async with app.router.lifespan_context(app):
            pass
    assert client.closed and listener.stopped


async def test_client_close_failure_still_stops_listener(tmp_path, monkeypatch):
    """关闭 Mongo 失败也不能遗漏 listener.stop，避免进程退出后日志线程残留。"""
    listener, client = Listener(), Client(close_error=True)

    class FailingRepository:
        def __init__(self, *_args):
            pass

        async def initialize(self):
            raise RuntimeError("initialize failed")

    monkeypatch.setattr(node_app, "setup_logging", lambda _path: listener, raising=False)
    monkeypatch.setattr(node_app, "AsyncMongoClient", lambda *_args, **_kwargs: client)
    monkeypatch.setattr(node_app, "Repository", FailingRepository)
    app = node_app.create_worker_app(settings(tmp_path))
    with pytest.raises(RuntimeError, match="close failed"):
        async with app.router.lifespan_context(app):
            pass
    assert client.closed and listener.stopped


async def test_lifespan_cancels_and_awaits_shared_log_segment_cache(tmp_path, monkeypatch):
    """Worker 生命周期预热共享缓存，退出时必须取消并等待其后台刷新循环。"""
    listener, client = Listener(), Client()
    started, cancelled = asyncio.Event(), asyncio.Event()

    class Cache:
        async def refresh(self, _repo):
            return 10 * 1024 * 1024

        async def loop(self, _repo):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    class Repository:
        def __init__(self, *_args):
            self.db = SimpleNamespace(coredump_exports=SimpleNamespace(update_many=self.update_exports))

        async def initialize(self):
            return None

        async def update_exports(self, *_args, **_kwargs):
            return None

    class Worker:
        def __init__(self, _repo):
            self.closed = False
            self.instance_id = "test-worker-instance"
            self.node_instance_acquired = False

        def start_maintenance(self):
            return None

        async def run(self):
            await asyncio.Event().wait()

        async def close(self):
            self.closed = True

        async def complete_shutdown(self):
            return None

        async def close_unowned(self):
            self.closed = True

    class Reads:
        async def close(self):
            return None

    async def no_op(*_args, **_kwargs):
        return None

    async def acquire(*_args, **_kwargs):
        return True

    monkeypatch.setattr(node_app, "setup_logging", lambda _path: listener)
    monkeypatch.setattr(node_app, "AsyncMongoClient", lambda *_args, **_kwargs: client)
    monkeypatch.setattr(node_app, "Repository", Repository)
    monkeypatch.setattr(node_app, "Worker", Worker)
    monkeypatch.setattr(node_app, "acquire_node_instance", acquire)
    monkeypatch.setattr(node_app, "renew_node_instance_heartbeat", no_op)
    monkeypatch.setattr(node_app, "segment_size_cache", lambda _repo: Cache())
    monkeypatch.setattr(node_app, "refresh_service_log_retention", no_op)
    monkeypatch.setattr(node_app, "service_log_retention_loop", no_op)
    from camera_logs.logs import compression, write_io
    from camera_logs.node import files, recovery, search_index_routes

    monkeypatch.setattr(recovery, "recover_planned_restart_tasks", no_op)
    monkeypatch.setattr(files, "install_node_routes", lambda *_args: Reads())
    monkeypatch.setattr(search_index_routes, "install_search_index_routes", lambda *_args: None)
    monkeypatch.setattr(compression, "shutdown_compression", no_op)
    monkeypatch.setattr(write_io, "shutdown", no_op)
    from camera_logs.logs import job_lease

    monkeypatch.setattr(job_lease, "recover_expired_jobs", no_op)
    app = node_app.create_worker_app(settings(tmp_path))
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(started.wait(), timeout=1)
    assert cancelled.is_set()
    assert client.closed and listener.stopped


async def test_rejected_instance_startup_only_closes_local_resources(tmp_path, monkeypatch):
    """重复 NODE_ID 启动被拒绝时，finally 不能撤销原 Worker 的节点准入。"""
    listener = Listener()
    database = AsyncMongoMockClient().camera_logs
    await database.nodes.insert_one({"id": "node-test", "workerInstanceId": "owner", "accepting": True})
    await database.tasks.insert_one({"id": "task", "nodeId": "node-test", "status": "COLLECTING"})

    class MongoClient:
        def __getitem__(self, _name):
            return database

        async def close(self):
            return None

    async def reject(*_args, **_kwargs):
        return False

    monkeypatch.setattr(node_app, "setup_logging", lambda _path: listener)
    monkeypatch.setattr(node_app, "AsyncMongoClient", lambda *_args, **_kwargs: MongoClient())
    monkeypatch.setattr(node_app, "acquire_node_instance", reject)
    app = node_app.create_worker_app(settings(tmp_path))

    with pytest.raises(RuntimeError, match="已有活动 Worker 实例"):
        async with app.router.lifespan_context(app):
            pass

    node = await database.nodes.find_one({"id": "node-test"})
    task = await database.tasks.find_one({"id": "task"})
    assert node["workerInstanceId"] == "owner" and node["accepting"] is True
    assert task["status"] == "COLLECTING" and task["nodeId"] == "node-test"
    assert listener.stopped


async def test_health_rejects_worker_that_lost_instance_fence(tmp_path):
    """Worker 已停止副作用后，内部健康检查不能继续报告正常。"""
    app = node_app.create_worker_app(settings(tmp_path))
    app.state.worker = SimpleNamespace(node_instance_lost=True)
    endpoint = next(route.endpoint for route in app.routes if route.path == "/health")
    with pytest.raises(Exception) as error:
        await endpoint()
    assert getattr(error.value, "status_code", None) == 503


async def test_internal_ready_returns_only_the_exact_running_worker_instance(tmp_path):
    """父监督器不能把代理到旧实例的一般 health 200 当作新 child 就绪。"""
    app = node_app.create_worker_app(settings(tmp_path))
    app.state.worker = SimpleNamespace(node_instance_lost=False, instance_id="fresh-instance")
    endpoint = next(route.endpoint for route in app.routes if route.path == "/internal/worker-ready")
    request = SimpleNamespace(headers={"authorization": "Bearer internal-test-token"})

    assert await endpoint(request) == {"ready": True, "instanceId": "fresh-instance"}


@pytest.mark.parametrize("failed_pool", [None, "compression", "write"])
async def test_shutdown_proof_waits_for_global_pools_and_rejects_failure(tmp_path, monkeypatch, failed_pool):
    """压缩和写入池均成功结束才出完成证明，任一失败仍回收其余资源但不出证明。"""
    from camera_logs.logs import compression, job_lease, write_io
    from camera_logs.node import recovery
    from test_node_instance_startup import Listener, Worker, _install_lifespan_fakes, _settings

    database = AsyncMongoMockClient().camera_logs
    listener = Listener()
    client = _install_lifespan_fakes(monkeypatch, database, listener)
    compression_entered, write_entered = asyncio.Event(), asyncio.Event()
    release_compression, release_write = asyncio.Event(), asyncio.Event()
    completed = []

    class RecordingWorker(Worker):
        async def close(self):
            return None

        async def complete_shutdown(self):
            completed.append(True)

    async def accepted(*_args):
        return True

    async def no_op(*_args):
        return None

    async def close_compression(**_kwargs):
        compression_entered.set()
        await release_compression.wait()
        if failed_pool == "compression":
            raise RuntimeError("compression failed")

    async def close_write():
        write_entered.set()
        await release_write.wait()
        if failed_pool == "write":
            raise RuntimeError("write failed")

    monkeypatch.setattr(node_app, "Worker", RecordingWorker)
    monkeypatch.setattr(node_app, "acquire_node_instance", accepted)
    monkeypatch.setattr(node_app, "renew_node_instance_heartbeat", accepted)
    monkeypatch.setattr(recovery, "recover_planned_restart_tasks", no_op)
    monkeypatch.setattr(job_lease, "recover_expired_jobs", no_op)
    monkeypatch.setattr(compression, "shutdown_compression", close_compression)
    monkeypatch.setattr(write_io, "shutdown", close_write)
    app = node_app.create_worker_app(_settings(tmp_path))
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
    try:
        await asyncio.wait_for(compression_entered.wait(), 1)
        assert not completed and not write_entered.is_set()
        release_compression.set()
        await asyncio.wait_for(write_entered.wait(), 1)
        assert not completed
        release_write.set()
        if failed_pool:
            with pytest.raises(RuntimeError, match=f"{failed_pool} failed"):
                await exiting
            assert not completed
        else:
            await exiting
            assert completed == [True]
        assert client.closed and listener.stopped
    finally:
        release_compression.set()
        release_write.set()
        await asyncio.gather(exiting, return_exceptions=True)
