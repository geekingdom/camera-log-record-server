"""验证回收失败的退避、真实占用与前端运行计数不互相混淆。"""

from types import SimpleNamespace
from unittest.mock import Mock

from camera_logs.node.cleanup import cleanup_due, defer_cleanup, runtime_counts


def test_cleanup_backoff_increases_by_ten_and_retries_forever(monkeypatch):
    """第六次以后每60秒重试，不指数退避，也不永久退出恢复。"""
    worker = SimpleNamespace(cleanup_backoff={})
    runtime = object()
    clock = [100.0]
    monkeypatch.setattr("camera_logs.node.cleanup.time.monotonic", lambda: clock[0])
    for delay in [10, 20, 30, 40, 50, 60, 60, 60]:
        defer_cleanup(worker, runtime)
        assert worker.cleanup_backoff[id(runtime)][1] == clock[0] + delay
        assert not cleanup_due(worker, runtime)
        clock[0] += delay
        assert cleanup_due(worker, runtime)


def test_closed_or_stopping_handles_are_not_reported_as_running():
    """只读计数不能丢掉待回收句柄，未确认资源仍占用真实节点容量。"""
    running = SimpleNamespace(background=SimpleNamespace(done=Mock(return_value=False)))
    stopped = SimpleNamespace(background=SimpleNamespace(done=Mock(return_value=True)))
    stopping = SimpleNamespace(stopping=True)
    unknown = SimpleNamespace()
    worker = SimpleNamespace(active={"a": running, "b": stopped, "c": stopping, "d": unknown},
                             cleanup_backoff={id(unknown): (1, 100)})
    assert runtime_counts(worker) == {"activeTasks": 1, "cleanupTasks": 3}
    assert len(worker.active) == 4
