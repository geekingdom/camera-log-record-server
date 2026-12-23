"""装配当前采集会话的可选资源监控，失败和等待不进入日志重连路径。"""

import asyncio
import logging
import time

from camera_logs.collection.coredump_lease import bound_coredump_cleanup_guard, release_coredump_lease
from camera_logs.common.coredump_failure_reason import ATTACH_FAILURE_REASON, MISSING_NFS_SOURCE_REASON
from camera_logs.common.resource_monitoring import supports_resource_monitoring
from camera_logs.resource_metrics.runtime import monitor_loop, release_resource_monitor_lease

logger = logging.getLogger(__name__)


def _active(runtime, collector):
    """所有异步查询前后均核验原会话，防止迟到响应装配到已更换连接。"""
    return (not runtime.stopping and not runtime.retired and runtime.collector is collector
            and not collector._closed.is_set())


async def attach_coredump_monitor(runtime, collector, *, retry_seconds=5):
    """等待本地NFS或已登记来源；数据库失败仅重试装配，不访问新设备连接。"""
    if not supports_resource_monitoring(runtime.task):
        return
    last_missing_reported = float("-inf")
    last_failure = float("-inf")
    failures = 0
    while _active(runtime, collector):
        try:
            source = await runtime.coredump_target()
            if not _active(runtime, collector):
                return
            settings = runtime.repo.settings
            if settings.nfs_server_ip or source:
                collector.start_coredump_monitor(
                    settings.nfs_server_ip, str(settings.nfs_root), runtime.on_coredump,
                    guard=runtime.coredump_guard,
                    cleanup_guard=bound_coredump_cleanup_guard(runtime, collector),
                    resolve_target=runtime.coredump_target, monitor_enabled=runtime.coredump_monitor_enabled,
                    wait_after_false=True,
                )
                if failures:
                    logger.info("Coredump监控装配恢复 task=%s failures=%d", runtime.task["id"], failures)
                return
            # 状态读取端会淘汰过旧故障；持续无来源仍应以有限频率刷新公开原因。
            if time.monotonic() - last_missing_reported >= min(60, max(retry_seconds, 1) * 12):
                enabled = await runtime.repo.db.resources.find_one(
                    {"id": runtime.task.get("resourceId"), "enableCoredumpMonitor": True}, {"id": 1},
                )
                if enabled and _active(runtime, collector):
                    await runtime.on_coredump("FAILED", MISSING_NFS_SOURCE_REASON)
                    last_missing_reported = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception:
            if not _active(runtime, collector):
                return
            failures += 1
            # 保持五秒重试；同一会话最多每分钟刷新一次失败证据，避免长期只有“检查中”。
            if time.monotonic() - last_failure >= 60:
                last_failure = time.monotonic()
                logger.exception("可选Coredump监控装配失败，稍后重试 task=%s failures=%d",
                                 runtime.task["id"], failures)
                try:
                    if await runtime.coredump_monitor_enabled() and _active(runtime, collector):
                        await runtime.on_coredump("FAILED", ATTACH_FAILURE_REASON)
                except Exception:
                    # 状态库也可能不可用，不能让二次异常终止后续装配。
                    logger.exception("Coredump装配失败状态记录失败 task=%s", runtime.task["id"])
        await asyncio.sleep(retry_seconds)


async def monitor_session(runtime, collector):
    """并行装配两种监控；取消上层会话时等待所有子协程结束，禁止遗留后台工作。"""
    if not supports_resource_monitoring(runtime.task):
        return
    children = [asyncio.create_task(attach_coredump_monitor(runtime, collector)),
                asyncio.create_task(monitor_loop(runtime, collector))]
    try:
        await asyncio.gather(*children)
    finally:
        for child in children:
            child.cancel()
        await asyncio.gather(*children, return_exceptions=True)


async def stop_session_monitors(runtime):
    """先取消可选采样和装配，之后采集器仍可使用原连接执行最后NFS卸载。"""
    supervisor = getattr(runtime, "resource_monitor_task", None)
    runtime.resource_monitor_task = None
    if supervisor is not None:
        supervisor.cancel()
        await asyncio.gather(supervisor, return_exceptions=True)


async def release_monitor_leases(runtime):
    """连接收尾后分别释放本运行租约，单个数据库异常不能跳过另一个清理。"""
    for label, release in (("资源指标", release_resource_monitor_lease), ("Coredump", release_coredump_lease)):
        try:
            await release(runtime.repo, runtime.task)
        except Exception:
            logger.exception("%s监控租约释放失败 task=%s", label, runtime.task["id"])
