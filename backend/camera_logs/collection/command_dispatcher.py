"""单会话命令派发器：维护 FIFO、提示符等待和 PSH 调试握手。"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from .contracts import AsyncConnection, Callback
from .contracts import call_callback as _call
from .psh_dialogue import PshDialogue, PshSwitchError


class BudgetExhausted(RuntimeError):
    """定时命令在写入 socket 前被持久化执行预算拒绝。"""


class CommandNotDispatched(ConnectionError):
    """关闭期间拒绝入队，未预留预算或写入设备。"""


class CommandChannelBlocked(RuntimeError):
    """PSH 恢复未确认，禁止把普通命令写入可能仍等待口令的设备。"""


CommandItem = tuple[int, int, str, str, str | None, float, Callback | None, Callback | None, bool, bool, bytes | None, bytes | None, int, asyncio.Future[Any]]


class CommandCaptureError(ConnectionError):
    """设备监控命令的有限响应无法完整取得，不泄露设备原始输出。"""


class _Capture:
    """由唯一接收器旁路喂入的单命令响应窗口，不拥有连接也不消费日志字节。"""

    def __init__(self, marker: bytes, maximum: int, after_epoch: int, start: bytes | None = None) -> None:
        self.marker, self.maximum, self.after_epoch = marker, maximum, after_epoch
        self.terminator = re.compile(re.escape(marker) + rb"([0-9]{1,3})\r?\n")
        self.start = re.compile(re.escape(start) + rb"\r?\n") if start else None
        self.start_limit = len(start) + 2 if start else 0
        self.data = bytearray()
        self.future: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()

    def feed(self, data: bytes, epoch: int) -> None:
        """保留 marker 前有限字节；所有数据仍由调用方继续写入原始日志。"""
        if epoch <= self.after_epoch or self.future.done():
            return
        self.data.extend(data)
        if self.start is not None:
            opened = self.start.search(self.data)
            if not opened:
                # 等待设备输出开始标记时仅留跨包匹配所需的尾部。
                del self.data[:-self.start_limit]
                return
            del self.data[:opened.end()]
            self.start = None
        matched = self.terminator.search(self.data)
        if (matched and matched.start() > self.maximum
                or not matched and len(self.data) > self.maximum + len(self.marker) + 5):
            self.future.set_exception(CommandCaptureError("监控命令响应超过限制"))
            return
        if matched:
            if int(matched.group(1)) != 0:
                self.future.set_exception(CommandCaptureError("监控命令返回非零状态"))
            else:
                self.future.set_result(bytes(self.data[:matched.start()]))


class CommandDispatcher:
    """绑定一个采集会话的唯一命令发送队列，不直接拥有连接生命周期。"""

    def __init__(
        self,
        task: Mapping[str, Any],
        *,
        resolve_debug_password: Callback | None,
        on_debug: Callback | None,
        connection: Callable[[], AsyncConnection | None],
        accepting: Callable[[], bool],
        stopping: Callable[[], bool],
        closed: Callable[[], bool],
        close_failed_slave: Callback | None = None,
        on_command_written: Callback | None = None,
    ) -> None:
        self._close_failed_slave = close_failed_slave
        self._on_command_written = on_command_written
        self._task = task
        self._connection, self._accepting = connection, accepting
        self._stopping, self._closed = stopping, closed
        self._debug = PshDialogue(task, resolve_debug_password, on_debug)
        self._queue: asyncio.PriorityQueue[CommandItem] = asyncio.PriorityQueue()
        self._counter = 0
        self._command_blocked = False
        self._received_epoch = 0
        self._prompt_waiter: tuple[bytes, asyncio.Future[None], int] | None = None
        self._prompt_tail = b""
        self._capture: _Capture | None = None
        self.sending_future: asyncio.Future[None] | None = None

    def ash_ready(self) -> bool:
        """仅在当前会话已独立确认 ASH 且可安全输入时允许监控恢复。"""
        return self._debug.mode == "ASH" and self.can_send_shell_keepalive()

    def can_send_shell_keepalive(self) -> bool:
        """仅在已确认 shell 且未进入 PSH 恢复时允许生成保活输入。"""
        return not self._command_blocked and self._debug.command_safe

    async def enqueue(
        self,
        command: str,
        newline: str,
        *,
        priority: int,
        prompt: str | None = None,
        timeout_seconds: float = 30,
        before_send: Callback | None = None,
        session_guard: Callback | None = None,
        allow_during_shutdown: bool = False, require_safe_channel: bool = False, capture_marker: bytes | None = None,
        capture_start: bytes | None = None, capture_maximum: int = 0,
    ) -> bytes | None:
        """按优先级和入队序号串行提交命令，失败始终结束本命令等待者。"""
        if not allow_during_shutdown and (not self._accepting() or self._stopping() or self._closed()):
            raise CommandNotDispatched("connection closed")
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._counter += 1
        await self._queue.put((priority, self._counter, command, newline, prompt, timeout_seconds,
                               before_send, session_guard, allow_during_shutdown, require_safe_channel, capture_marker,
                               capture_start, capture_maximum, future))
        return await future

    def observe_received(self, data: bytes) -> None:
        """由唯一接收器按字节顺序调用，供 PSH 对话和提示符等待器消费。"""
        self._received_epoch += 1
        self._debug.feed(data)
        if self._capture:
            self._capture.feed(data, self._received_epoch)
        if self._prompt_waiter:
            needle, waiter, after_epoch = self._prompt_waiter
            combined = self._prompt_tail + data
            if self._received_epoch > after_epoch and needle in combined and not waiter.done():
                waiter.set_result(None)
            self._prompt_tail = combined[-(len(needle) - 1):] if len(needle) > 1 else b""

    async def accept_verified_slave(self, connection: AsyncConnection) -> None:
        """只接收本连接引导器完成ASH与目标IP验证后的模式，禁止依赖任务历史缓存。"""
        if (getattr(connection, "bootstrap_verified", False) is not True
                or getattr(connection, "verified_shell_mode", None) != "ASH"
                or getattr(connection, "verified_target", None) != self._task.get("sshTarget")):
            raise ConnectionError("从机连接尚未通过ASH及目标IP验证")
        self._debug.mode = "ASH"
        await _call(self._debug.on_event, "ALREADY_ASH", {"mode": "ASH"})

    async def observe_initial_mode(self, *, required: bool = False) -> None:
        """初始化 debug 前观察当前设备 shell，ASH 已确认时不重复发送口令。"""
        await self._debug.observe_initial_mode(required=required)

    async def ensure_ash(
        self, *, newline: str = "\n", timeout_seconds: float = 10, session_guard: Callback | None = None,
    ) -> None:
        """经已有 PSH 对话先用 ls 判断 shell；已是 ASH 时不会发送 debug。"""
        await self.enqueue("debug", newline, priority=3, timeout_seconds=timeout_seconds, session_guard=session_guard)

    async def capture_command(
        self, command: str, *, newline: str = "\n", timeout_seconds: float = 10,
        maximum: int = 128 * 1024, session_guard: Callback | None = None,
    ) -> bytes:
        """用随机结束标识完成一次有限监控响应捕获，读操作仍只发生在 reader。"""
        marker = "__CAMERA_LOGS_METRIC_" + uuid.uuid4().hex + "__"
        wrapped = f'({command}); rc=$?; printf "\\n{marker}:%s\\n" "$rc"'
        start = None
        if command == "mount":
            # 完成读取后一次打印挂载表和边界，读取期间的高流量日志无需进入捕获缓冲。
            wrapped = (f'(camera_mount="$(mount)"; rc=$?; '
                       f'printf "\\n{marker}:BEGIN\\n%s\\n{marker}:%s\\n" "$camera_mount" "$rc")')
            start = ("\n" + marker + ":BEGIN").encode()
        result = await self.enqueue(
            wrapped, newline, priority=3, timeout_seconds=timeout_seconds,
            session_guard=session_guard, capture_marker=("\n" + marker + ":").encode(),
            capture_start=start, capture_maximum=maximum,
        )
        return result if isinstance(result, bytes) else b""

    async def write_debug(self, data: bytes) -> None:
        """调试握手逐片发送串口口令，关闭中的会话禁止继续输入。"""
        serial = (self._task.get("protocol") or self._task.get("protocolType")) == "TELNET_SERIAL"
        interval = float(self._task.get("pshSerialCharacterInterval", .1)) if serial else 0
        pieces = [bytes([value]) for value in data] if interval else [data]
        for index, piece in enumerate(pieces):
            if index and interval:
                await asyncio.sleep(interval)
            connection = self._connection()
            if self._stopping() or not self._accepting() or self._closed() or connection is None:
                raise PshSwitchError("PSH 切换会话已经关闭")
            await connection.write(piece)

    async def sender_loop(self) -> None:
        """独占连接写入，重检会话归属与预算后才发送业务字节。"""
        while True:
            (_, _, command, newline, prompt, timeout_seconds, before_send, session_guard,
             allow_during_shutdown, require_safe_channel, capture_marker, capture_start, capture_maximum, future) = await self._queue.get()
            self.sending_future = future
            prompt_future: asyncio.Future[None] | None = None
            capture: _Capture | None = None
            try:
                if future.cancelled():
                    continue
                connection = self._connection()
                if connection is None or self._closed() or ((not self._accepting() or self._stopping()) and not allow_during_shutdown):
                    raise CommandNotDispatched("connection closed")
                if session_guard:
                    await _call(session_guard)
                if future.cancelled():
                    continue
                if self._stopping() and not allow_during_shutdown:
                    raise CommandNotDispatched("connection is stopping")
                if require_safe_channel and not self.can_send_shell_keepalive():
                    # 诊断/恢复命令不能在 PSH 边界自动探测或输入口令。
                    raise CommandChannelBlocked("PSH 命令通道尚未确认，跳过诊断恢复命令")
                if self._command_blocked:
                    # 恢复握手同样占用唯一发送槽；未回到 shell 时本次未进入业务发送阶段，
                    # 因而不能消耗定时预算，也不影响接收器继续保存设备日志。
                    if not await self._debug.recover_command_channel(self.write_debug, newline, timeout_seconds):
                        raise CommandChannelBlocked("PSH 调试恢复未确认，当前会话暂不可发送命令")
                    self._command_blocked = False
                if future.cancelled():
                    continue
                if session_guard:
                    # PSH 恢复可能耗时，业务字节写入前再次确认原会话仍归属当前任务。
                    await _call(session_guard)
                if future.cancelled():
                    continue
                if not allow_during_shutdown and (self._stopping() or not self._accepting() or self._closed()):
                    raise CommandNotDispatched("connection is stopping")
                if before_send and not await _call(before_send):
                    # 进入预算回调前取消不占用；回调已开始的持久预留不退回，但取消后禁写 socket。
                    raise BudgetExhausted("scheduled command budget is exhausted")
                if future.cancelled():
                    continue
                if not allow_during_shutdown and (self._stopping() or not self._accepting() or self._closed()):
                    raise ConnectionError("connection is stopping")
                if command.strip() == "debug":
                    # 一次 debug、解密和口令输入作为一个队列项，后续命令不能穿插为口令。
                    slave = self._task.get("protocol") == "SSH" and self._task.get("sshTarget") in {
                        "SLAVE_1", "SLAVE_2", "SLAVE_3",
                    }
                    await self._debug.ensure_ash(self.write_debug, newline, timeout_seconds,
                                                 verify_current_mode=slave)
                    self._command_blocked = False
                elif prompt:
                    prompt_future = asyncio.get_running_loop().create_future()
                    self._prompt_waiter = (prompt.encode(), prompt_future, self._received_epoch)
                    self._prompt_tail = b""
                if capture_marker is not None:
                    if self._capture is not None:
                        raise CommandCaptureError("已有监控响应正在捕获")
                    capture = self._capture = _Capture(capture_marker, capture_maximum, self._received_epoch, capture_start)
                if command.strip() != "debug":
                    await connection.write((command + newline).encode())
                    await _call(self._on_command_written, command)
                if prompt and command.strip() != "debug":
                    await asyncio.wait_for(prompt_future, timeout_seconds)
                if capture is not None:
                    try:
                        captured = await asyncio.wait_for(capture.future, timeout_seconds)
                    finally:
                        if self._capture is capture:
                            self._capture = None
                    if not future.done():
                        future.set_result(captured)
                    continue
                if not future.done():
                    future.set_result(None)
            except Exception as error:  # noqa: BLE001 - 每个发送失败都必须结束对应等待 future。
                slave_failure = (isinstance(error, PshSwitchError) and self._task.get("protocol") == "SSH"
                                 and self._task.get("sshTarget") in {"SLAVE_1", "SLAVE_2", "SLAVE_3"})
                if slave_failure:
                    # 先关闭再结束等待者，初始化不能在关闭窗口继续向未知父shell发送命令。
                    self._command_blocked = True
                    try:
                        if self._close_failed_slave:
                            await _call(self._close_failed_slave)
                        else:
                            await connection.close()
                    finally:
                        self.fail_queued(ConnectionError("从机身份确认失败，取消本会话排队命令"))
                        if not future.done():
                            future.set_exception(ConnectionError("从机调试确认失败，必须重新验证连接身份"))
                    return
                if not future.done():
                    future.set_exception(error)
                if isinstance(error, PshSwitchError):
                    self._command_blocked = not self._debug.command_safe
            finally:
                if self._prompt_waiter and self._prompt_waiter[1] is prompt_future:
                    if prompt_future is not None and not prompt_future.done():
                        prompt_future.cancel()
                    self._prompt_waiter = None
                    self._prompt_tail = b""
                if capture is not None and self._capture is capture:
                    if not capture.future.done():
                        capture.future.cancel()
                    self._capture = None
                self.sending_future = None
                self._queue.task_done()

    def fail_queued(self, error: Exception) -> None:
        """连接关闭时结束正在发送和仍排队的命令，不能遗留等待 future。"""
        if self.sending_future and not self.sending_future.done():
            self.sending_future.set_exception(error)
        while True:
            try:
                *_, future = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            if not future.done():
                future.set_exception(CommandNotDispatched(str(error)))
            self._queue.task_done()

    def close_debug(self) -> None:
        """关闭对话观察器，后继会话必须重新执行自己的 debug 探测。"""
        self._debug.close()
