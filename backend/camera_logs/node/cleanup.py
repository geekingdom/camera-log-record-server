"""节点收尾重试与运行计数；保留未知连接句柄，不将回收对象伪装成运行任务。"""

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
        if (getattr(runtime, "stopping", False) or getattr(runtime, "retired", False)
                or (background is not None and background.done())
                or id(runtime) in worker.cleanup_backoff):
            cleaning += 1
    return {"activeTasks": len(worker.active) - cleaning, "cleanupTasks": cleaning}
