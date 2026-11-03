"""验证服务日志队列有界、关键记录优先和明确的积压丢弃计数。"""
import logging
import time

from camera_logs.common.observability import (
    BoundedLogQueue,
    ExceptionPreservingQueueHandler,
    ResilientQueueListener,
)


def record(level=logging.INFO, *, status=None):
    result = logging.LogRecord("test.queue", level, __file__, 1, "event", (), None)
    if status is not None:
        result.context = {"status": status}
    return result


def test_bounded_queue_aggregates_regular_storm_without_blocking():
    backlog = BoundedLogQueue(capacity=2, critical_reserve=1)
    handler = ExceptionPreservingQueueHandler(backlog)
    for _ in range(20):
        handler.enqueue(record())
    # 普通容量为总容量减关键保留槽，因此只接收首条普通记录。
    assert backlog.pressure()["droppedOrdinary"] == 19


def test_failed_operation_uses_reserved_capacity_without_producer_io():
    backlog = BoundedLogQueue(capacity=2, critical_reserve=1)
    handler = ExceptionPreservingQueueHandler(backlog)
    handler.enqueue(record())
    handler.enqueue(record(logging.INFO, status=500))
    assert backlog.get().levelno == logging.INFO
    assert backlog.get().context["status"] == 500


def test_critical_storm_has_a_hard_limit_and_reports_drops():
    backlog = BoundedLogQueue(capacity=2, critical_reserve=1)
    handler = ExceptionPreservingQueueHandler(backlog)
    for _ in range(10): handler.enqueue(record(logging.ERROR))
    pressure = backlog.pressure()
    assert pressure["queued"] == 2
    assert pressure["droppedCritical"] == 8


def test_slow_sink_does_not_block_producer_and_stop_drains_finite_backlog():
    class SlowHandler(logging.Handler):
        def __init__(self):
            super().__init__()
            self.records = []

        def emit(self, item):
            time.sleep(.01)
            self.records.append(item)

    backlog = BoundedLogQueue(capacity=4, critical_reserve=2)
    sink = SlowHandler()
    listener = ResilientQueueListener(backlog, sink)
    handler = ExceptionPreservingQueueHandler(backlog)
    listener.start()
    started = time.monotonic()
    for _ in range(20):
        handler.enqueue(record())
    assert time.monotonic() - started < .1
    listener.stop(timeout=.2)
    # 监听线程可能已从容量为四的队列取走一条并正在处理，故排空上界为容量加当前记录。
    assert 0 < len(sink.records) <= 5


def test_stop_returns_within_bound_when_sink_is_stuck():
    class StuckHandler(logging.Handler):
        def emit(self, _item): time.sleep(1)
    backlog = BoundedLogQueue(capacity=2, critical_reserve=1)
    listener = ResilientQueueListener(backlog, StuckHandler())
    listener.start()
    ExceptionPreservingQueueHandler(backlog).enqueue(record())
    started = time.monotonic(); listener.stop(timeout=.02)
    assert time.monotonic() - started < .2
    assert listener.shutdown_timed_out


def test_shutdown_control_slot_preserves_all_accepted_critical_records():
    """满载退出只增加一个控制槽，不丢弃已经接受的关键证据。"""
    backlog = BoundedLogQueue(capacity=2, critical_reserve=1)
    handler = ExceptionPreservingQueueHandler(backlog)
    handler.enqueue(record(logging.ERROR))
    handler.enqueue(record(logging.ERROR))
    sentinel = object()
    backlog.put_nowait(sentinel)
    handler.enqueue(record(logging.ERROR))
    assert backlog.get().levelno == logging.ERROR
    assert backlog.get().levelno == logging.ERROR
    assert backlog.get() is sentinel
    assert backlog.pressure()["droppedCritical"] == 1
