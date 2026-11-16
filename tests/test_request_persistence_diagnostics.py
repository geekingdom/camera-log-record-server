"""请求事件持久化故障日志的有界聚合状态测试。"""

from camera_logs.common.request_persistence_diagnostics import RequestPersistenceDiagnostics


def test_failure_state_is_bounded_and_evicted_key_restarts_as_first_failure():
    """异常路由不断增多时仅保留固定数量状态，淘汰不跳过任何失败的诊断首条。"""
    diagnostics = RequestPersistenceDiagnostics(max_active_failures=2, summary_seconds=60)

    assert diagnostics.record_failure("/api/v1/one", TimeoutError()).kind == "first_failure"
    assert diagnostics.record_failure("/api/v1/two", OSError()).kind == "first_failure"
    assert diagnostics.record_failure("/api/v1/three", RuntimeError()).kind == "first_failure"

    assert len(diagnostics._failures) == 2
    # 最旧键被淘汰后，新一轮仍保留首次失败，而不是静默丢弃故障证据。
    assert diagnostics.record_failure("/api/v1/one", TimeoutError()).kind == "first_failure"


def test_intermittent_success_does_not_reset_warning_window():
    """成功与失败交错时按时间窗口限告警，窗口外成功保留累计恢复计数。"""
    clock = [0.0]
    diagnostics = RequestPersistenceDiagnostics(monotonic=lambda: clock[0])
    assert diagnostics.record_failure("/poll", TimeoutError()).kind == "first_failure"
    for instant in (1, 10, 30, 59):
        clock[0] = instant
        assert diagnostics.record_success("/poll") is None
        assert diagnostics.record_failure("/poll", TimeoutError()).kind == "suppressed"
    clock[0] = 61
    recovered = diagnostics.record_success("/poll")
    assert recovered.kind == "recovered" and recovered.failure_count == 5
    assert diagnostics.record_success("/poll") is None
