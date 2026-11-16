"""以有界状态汇总请求事件持久化的重复故障，保留首次、持续与恢复证据。"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

MAX_ACTIVE_REQUEST_PERSISTENCE_FAILURES = 256
REQUEST_PERSISTENCE_SUMMARY_SECONDS = 60.0
MAX_REQUEST_PERSISTENCE_ROUTE_KEY_CHARS = 256


@dataclass(frozen=True)
class RequestPersistenceDiagnostic:
    """一次日志决策的稳定快照，不保存异常正文或请求敏感数据。"""

    kind: str
    failure_count: int
    suppressed_count: int = 0


@dataclass
class _FailureState:
    """同一路由和异常类型的一段连续失败，仅在进程内短暂保存。"""

    failure_count: int
    pending_suppressed_count: int
    last_reported_at: float


class RequestPersistenceDiagnostics:
    """按路由/异常类型聚合失败日志，不改变每次请求的实际持久化尝试。

    成功后保留当前聚合窗口；下一次窗口外成功输出恢复计数。所有键按访问顺序限制数量，避免故障路由
    或异常类型无限扩张时占用服务内存。调用方只读取决策并自行写运行日志，
    本类不创建任务、不执行 I/O，也不触碰请求事件集合。
    """

    def __init__(
        self,
        *,
        max_active_failures: int = MAX_ACTIVE_REQUEST_PERSISTENCE_FAILURES,
        summary_seconds: float = REQUEST_PERSISTENCE_SUMMARY_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_active_failures <= 0:
            raise ValueError("max_active_failures 必须为正数")
        if summary_seconds <= 0:
            raise ValueError("summary_seconds 必须为正数")
        self._max_active_failures = max_active_failures
        self._summary_seconds = summary_seconds
        self._monotonic = monotonic
        self._failures: OrderedDict[tuple[str, str], _FailureState] = OrderedDict()
        self._lock = threading.Lock()

    def record_failure(self, route: str, error: BaseException) -> RequestPersistenceDiagnostic:
        """记录已发生的失败；首次立即可见，持续故障按间隔产生汇总快照。"""
        # 匹配不到声明路由时 path 来自客户端；限制状态键文本，键数量和键大小均有上界。
        key = (route[:MAX_REQUEST_PERSISTENCE_ROUTE_KEY_CHARS], type(error).__name__)
        current = self._monotonic()
        with self._lock:
            state = self._failures.get(key)
            if state is None:
                self._failures[key] = _FailureState(1, 0, current)
                self._trim_locked()
                return RequestPersistenceDiagnostic("first_failure", failure_count=1)
            self._failures.move_to_end(key)
            state.failure_count += 1
            state.pending_suppressed_count += 1
            if current - state.last_reported_at < self._summary_seconds:
                # 调用方需要知道这是主动抑制，不能退回成逐次 WARNING。
                return RequestPersistenceDiagnostic(
                    "suppressed",
                    failure_count=state.failure_count,
                    suppressed_count=state.pending_suppressed_count,
                )
            diagnostic = RequestPersistenceDiagnostic(
                "continued_failure",
                failure_count=state.failure_count,
                suppressed_count=state.pending_suppressed_count,
            )
            state.pending_suppressed_count = 0
            state.last_reported_at = current
            return diagnostic

    def record_success(self, route: str) -> RequestPersistenceDiagnostic | None:
        """窗口结束后的成功输出累计恢复计数；窗口内的成功不重置失败告警预算。"""
        route = route[:MAX_REQUEST_PERSISTENCE_ROUTE_KEY_CHARS]
        current = self._monotonic()
        with self._lock:
            matched = [key for key in self._failures if key[0] == route]
            if not matched:
                return None
            # 偶发失败穿插成功时保留窗口，否则每次超时都会重新打首条 WARNING。
            count = 0
            for key in matched:
                state = self._failures[key]
                if current - state.last_reported_at >= self._summary_seconds:
                    count += self._failures.pop(key).failure_count
            return RequestPersistenceDiagnostic("recovered", failure_count=count) if count else None

    def _trim_locked(self) -> None:
        """仅保留最近活动的有限状态；淘汰不会影响后续真实持久化尝试。"""
        while len(self._failures) > self._max_active_failures:
            self._failures.popitem(last=False)
