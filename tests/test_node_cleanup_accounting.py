"""验证回收失败的退避、真实占用与前端运行计数不互相混淆。"""

from types import SimpleNamespace
from unittest.mock import Mock

from camera_logs.node.cleanup import cleanup_due, cleanup_progress_signature, defer_cleanup, runtime_counts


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
    worker = SimpleNamespace(
        active={"a": running, "b": stopped, "c": stopping, "d": unknown},
        cleanup_backoff={id(unknown): (1, 100)},
    )
    assert runtime_counts(worker) == {"activeTasks": 1, "cleanupTasks": 3}
    assert len(worker.active) == 4


def test_cleanup_progress_signature_changes_only_when_cleanup_identity_or_phase_changes():
    """心跳不能每 tick 伪造进展；同一待收尾对象的签名必须稳定。"""
    runtime = SimpleNamespace(
        task={"id": "task-a", "runId": "run-a", "generation": 3}, stopping=True, retired=False
    )
    worker = SimpleNamespace(active={"task-a": runtime}, cleanup_backoff={})

    stable = cleanup_progress_signature(worker)
    assert cleanup_progress_signature(worker) == stable
    runtime.retired = True
    assert cleanup_progress_signature(worker) != stable


def test_cleanup_physical_close_advances_without_changing_queue_count():
    """同一回收对象已关闭传输或发布尾部目录也要重置停滞时间。"""
    collector = SimpleNamespace(_connection_closed=False)
    runtime = SimpleNamespace(task={"runId": "run"}, stopping=True, collector=collector,
                              catalog_dirty={"file": 1})
    worker = SimpleNamespace(active={"task": runtime}, cleanup_backoff={})
    previous = cleanup_progress_signature(worker)
    collector._connection_closed = True
    advanced = cleanup_progress_signature(worker)
    assert advanced != previous
    runtime.catalog_dirty.clear()
    assert cleanup_progress_signature(worker) != advanced
