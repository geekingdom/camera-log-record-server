"""装配采集节点内部 HTTP 服务、运行监督与进程级资源生命周期。"""

import asyncio
import os
import secrets
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, Request
from pymongo import AsyncMongoClient

from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.common.observability import (
    refresh_service_log_retention,
    service_log_retention_loop,
    setup_logging,
)
from camera_logs.logs.segment_size import segment_size_cache
from camera_logs.node.instance import NodeInstanceLost, acquire_node_instance, renew_node_instance_heartbeat
from camera_logs.node.worker import Worker
from camera_logs.node.worker_restart import accept_restart_request


def create_worker_app(settings=None):
    """创建节点内部服务；启动失败和正常退出都会按依赖反序释放资源。"""
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app):
        listener = client = None
        worker_task = retention_task = segment_size_task = startup_heartbeat_task = reads = worker = None
        worker_closed = global_pools_closed = False
        node_instance_acquired = False
        try:
            listener = setup_logging(settings.log_root.parent / "service-logs" / settings.node_id)
            client = AsyncMongoClient(
                settings.mongo_uri, serverSelectionTimeoutMS=5000, tz_aware=True, w="majority", journal=True
            )
            repo = Repository(client[settings.database_name], settings)
            await repo.initialize()
            worker = Worker(repo)
            # 在所有恢复、维护和读写副作用之前领取实例围栏。同 NODE_ID 的另一
            # 进程不能借启动恢复窗口重复建立采集连接或领取后台作业。
            if not await acquire_node_instance(repo, worker.instance_id):
                raise RuntimeError("同一 NODE_ID 已有活动 Worker 实例，拒绝启动")
            worker.node_instance_acquired = True
            node_instance_acquired = True
            # 清除旧实例的重启排空标记；否则接班者会永久拒绝新任务准入。
            nodes = getattr(repo.db, "nodes", None)
            if nodes is not None:  # 生命周期替身只提供本测试所需集合。
                await nodes.update_one(
                    {"id": settings.node_id, "workerInstanceId": worker.instance_id},
                    {"$unset": {"restartShuttingDown": "", "restartDrainAcknowledgedAt": ""}},
                )

            async def renew_startup_heartbeat():
                """恢复期仍续写实例 CAS 心跳，直到常规 Worker 监督接管。"""
                while True:
                    if not await renew_node_instance_heartbeat(repo, worker.instance_id):
                        raise NodeInstanceLost("启动恢复期间节点实例围栏已失效")
                    await asyncio.sleep(5)

            async def require_startup_owner():
                """每个启动副作用前读取续期任务结果，失权立即终止装配。"""
                if startup_heartbeat_task.done():
                    startup_heartbeat_task.result()

            startup_heartbeat_task = asyncio.create_task(renew_startup_heartbeat())
            # 每个独立节点直接读取共享配置，避免 API 进程内热更新无法传到其它主机。
            await require_startup_owner()
            await refresh_service_log_retention(repo)
            # 采集 Writer 在锁内只读此共享内存缓存；每秒后台刷新使运行中任务的
            # 下一物理分片使用管理员最新保存的上限，不把 Mongo 往返加入整点写入。
            segment_cache = segment_size_cache(repo)
            await require_startup_owner()
            await segment_cache.refresh(repo)
            # deploy-all 的计划重启可能与调度器的心跳扫描交错；新 Worker 先消费
            # 同节点计划窗口产生的 BLOCKED 任务，再开始新一轮调度。
            from camera_logs.node.recovery import recover_planned_restart_tasks

            await require_startup_owner()
            await recover_planned_restart_tasks(repo, settings.node_id)
            from camera_logs.logs.job_lease import recover_expired_jobs

            await require_startup_owner()
            await recover_expired_jobs(repo)
            # coredump 导出没有可安全重放的源复制阶段；Worker 重启后把遗留运行项明确标失败。
            await require_startup_owner()
            await repo.db.coredump_exports.update_many(
                {"coordinatorNodeId": settings.node_id, "status": "RUNNING", "leaseUntil": {"$lt": now()}},
                {"$set": {"status": "FAILED", "error": "WORKER_RESTART", "updatedAt": now()}},
            )
            app.state.repo, app.state.worker = repo, worker
            from camera_logs.node.files import install_node_routes

            reads = install_node_routes(app, repo, worker)
            from camera_logs.node.search_index_routes import install_search_index_routes

            install_search_index_routes(app, repo)
            # 历史归档校验可耗时较长，复用周期维护槽在后台恢复，避免拖住所有新采集。
            worker.start_maintenance()
            worker_task = asyncio.create_task(worker.run())
            await require_startup_owner()
            startup_heartbeat_task.cancel()
            await asyncio.gather(startup_heartbeat_task, return_exceptions=True)
            startup_heartbeat_task = None
            retention_task = asyncio.create_task(service_log_retention_loop(repo))
            segment_size_task = asyncio.create_task(segment_cache.loop(repo))
            # 仅在围栏、恢复、后台任务均完成装配后，才允许父监督器确认精确 child 就绪。
            app.state.worker_ready = True
            yield
        finally:
            app.state.worker_ready = False
            try:
                if retention_task is not None:
                    retention_task.cancel()
                    await asyncio.gather(retention_task, return_exceptions=True)
                if segment_size_task is not None:
                    segment_size_task.cancel()
                    await asyncio.gather(segment_size_task, return_exceptions=True)
                if startup_heartbeat_task is not None:
                    startup_heartbeat_task.cancel()
                    await asyncio.gather(startup_heartbeat_task, return_exceptions=True)
                if worker_task is not None:
                    worker_task.cancel()
                    await asyncio.gather(worker_task, return_exceptions=True)
                if worker is not None and node_instance_acquired:
                    await worker.close()
                    worker_closed = True
                elif worker is not None:
                    # 启动领取被拒绝时没有节点所有权，只清理本地资源，绝不能撤销
                    # 原 Worker 的准入或写入其 shutdown 标记。
                    await worker.close_unowned()
            finally:
                try:
                    if reads is not None:
                        await reads.close()
                finally:
                    try:
                        from camera_logs.logs.archive_catalog_recovery import shutdown_reconciler
                        from camera_logs.logs.compression import shutdown_compression

                        await shutdown_reconciler()
                        await shutdown_compression(timeout_seconds=5)
                        global_pools_closed = True
                    finally:
                        try:
                            from camera_logs.logs.write_io import shutdown as shutdown_write_io

                            await shutdown_write_io()
                            if worker_closed and global_pools_closed:
                                await worker.complete_shutdown()
                        finally:
                            try:
                                if client is not None:
                                    await client.close()
                            finally:
                                if listener is not None:
                                    listener.stop()

    app = FastAPI(title="采集节点内部服务", lifespan=lifespan)
    from camera_logs.node.slave_routes import install_slave_routes

    install_slave_routes(app, settings)
    from camera_logs.node.failover import install_failover_routes

    install_failover_routes(app, settings)

    @app.get("/health")
    async def health():
        """提供不依赖业务鉴权的节点存活检查。"""
        worker = getattr(app.state, "worker", None)
        if worker is None or getattr(worker, "node_instance_lost", False):
            raise HTTPException(503, "节点实例围栏未持有")
        return {"status": "ok"}

    @app.get("/internal/worker-ready")
    async def worker_ready(request: Request):
        """供本机父监督器核验精确新实例，不能由公开 health 或反向代理替代。"""
        expected = "Bearer " + settings.internal_token
        if not settings.internal_token or not secrets.compare_digest(
            request.headers.get("authorization", ""), expected
        ):
            raise HTTPException(401)
        worker = getattr(app.state, "worker", None)
        if (
            worker is None
            or getattr(worker, "node_instance_lost", False)
            or not getattr(app.state, "worker_ready", True)
        ):
            raise HTTPException(503, "节点实例尚未就绪")
        return {"ready": True, "instanceId": worker.instance_id}

    @app.get("/internal/tail/{task_id}")
    async def tail(
        task_id: str,
        request: Request,
        cursor: str = "",
        waitSeconds: float = Query(
            0, ge=0, le=1, description="内部实时 tail 在无新帧时最多等待的秒数，0 表示立即返回，最大 1 秒。"
        ),
    ):
        """以内部令牌读取当前节点内存帧，可有界等待新帧，缺少运行时立即返回空窗口。"""
        expected = "Bearer " + settings.internal_token
        if not settings.internal_token or not secrets.compare_digest(
            request.headers.get("authorization", ""), expected
        ):
            raise HTTPException(401)
        runtime = app.state.worker.active.get(task_id)
        if runtime is None:
            return {"frames": [], "gap": False}
        result = await runtime.wait_tail(cursor, waitSeconds)
        # 等待期间运行实例被停止或被同任务的新实例替换时，旧缓冲不能继续对外发布。
        if app.state.worker.active.get(task_id) is not runtime:
            return {"frames": [], "gap": False}
        return result

    @app.post("/internal/worker-restart", status_code=202)
    async def worker_restart(request: Request):
        """仅由精确旧实例受理重启，父监督器随后验证进程退出。"""
        expected = "Bearer " + settings.internal_token
        if not settings.internal_token or not secrets.compare_digest(
            request.headers.get("authorization", ""), expected
        ):
            raise HTTPException(401)
        if os.environ.get("CAMERA_LOGS_WORKER_SUPERVISED") != "1":
            raise HTTPException(409, "当前 Worker 未由受控监督器启动，不能执行远程重启；请升级 Worker 入口")
        body = await request.json()
        request_id = body.get("requestId") if isinstance(body, dict) else None
        target = body.get("targetWorkerInstanceId") if isinstance(body, dict) else None
        worker = getattr(app.state, "worker", None)
        if not isinstance(request_id, str) or not isinstance(target, str) or worker is None:
            raise HTTPException(422, "重启请求缺少精确实例标识")
        if target != worker.instance_id or not await accept_restart_request(
            app.state.repo, request_id, worker.instance_id
        ):
            raise HTTPException(409, "目标 Worker 实例已变化或请求已处理")
        return {"requestId": request_id, "status": "ACCEPTED"}

    return app
