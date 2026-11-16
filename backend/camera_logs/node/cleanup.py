"""节点收尾重试与运行计数；保留未知连接句柄，不将回收对象伪装成运行任务。"""

import hashlib
import json
import time


def defer_cleanup(worker, runtime):
    """每个本地实例独立按10秒递增，达到60秒后持续重试，不因失败次数永久放弃。"""
    attempt = min(6, worker.cleanup_backoff.get(id(runtime), (0, 0))[0] + 1)
    worker.cleanup_backoff[id(runtime)] = (attempt, time.monotonic() + attempt * 10)


def cleanup_due(worker, runtime):
    """未知关闭仍占用容量；只有该实例的退避到期才允许再次物理收尾。"""
    return time.monotonic() >= worker.cleanup_backoff.get(id(runtime), (0, 0))[1]


def runtime_counts(worker):
    """分开上报运行和待回收实例；总持有量仍用于真实准入，不能按展示数释放名额。"""
    cleaning = 0
    for runtime in worker.active.values():
        background = getattr(runtime, "background", None)
        if (
            getattr(runtime, "stopping", False)
            or getattr(runtime, "retired", False)
            or (background is not None and background.done())
            or id(runtime) in worker.cleanup_backoff
        ):
            cleaning += 1
    return {"activeTasks": len(worker.active) - cleaning, "cleanupTasks": cleaning}


def cleanup_progress_signature(worker):
    """生成待回收对象及阶段的稳定签名，只有真实收尾状态变化才推进监督器计时。"""
    pending = []
    for task_id, runtime in worker.active.items():
        background = getattr(runtime, "background", None)
        cleaning = (
            getattr(runtime, "stopping", False)
            or getattr(runtime, "retired", False)
            or (background is not None and background.done())
            or id(runtime) in worker.cleanup_backoff
        )
        if not cleaning:
            continue
        task = getattr(runtime, "task", {})
        collector = getattr(runtime, "collector", None)
        closed = getattr(collector, "_closed", None)
        uncertainty = getattr(runtime, "connection_uncertain", None)
        pending.append(
            (
                task_id,
                task.get("runId"),
                task.get("generation"),
                bool(getattr(runtime, "stopping", False)),
                bool(getattr(runtime, "retired", False)),
                bool(background is not None and background.done()),
                id(runtime) in worker.cleanup_backoff,
                bool(getattr(collector, "_connection_closed", False)),
                bool(closed is not None and closed.is_set()),
                bool(getattr(uncertainty, "release_confirmed", False)),
                bool(getattr(runtime, "preconnect_slot_reconciled", False)),
                getattr(runtime, "input_bytes", 0),
                len(getattr(runtime, "catalog_dirty", {})),
            )
        )
    encoded = json.dumps(sorted(pending), separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()
