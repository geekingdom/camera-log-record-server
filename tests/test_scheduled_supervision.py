"""定时后台错误必须可见并关闭原会话，不能静默丢失后续命令。"""

import asyncio
import logging

from camera_logs.collection.collector import Collector
from test_collector import FakeConnection


async def test_failed_result_callback_closes_session_and_logs_identity(tmp_path, caplog):
    """设备只收到一次命令；不可恢复回写错误唤醒会话收尾并记录任务身份。"""
    connection = FakeConnection()

    async def failed_result(*_args):
        raise ValueError("injected invalid execution update")

    collector = Collector({"id": "task", "runId": "run", "storageIdentity": "synthetic",
        "initialCommands": [], "scheduledCommands": [{"id": "periodic", "command": "probe",
            "totalExecutions": 2, "intervalSeconds": .01}]}, tmp_path,
        connection_factory=lambda _: connection, update_execution=failed_result)
    caplog.set_level(logging.ERROR)
    await collector.start()
    try:
        await asyncio.wait_for(collector.wait_closed(), 1)
        assert connection.closed
        assert connection.sent == [b"probe\n"]
        assert "定时命令后台执行失败" in caplog.text
        assert "task=task" in caplog.text
        assert "command=periodic" in caplog.text
        await collector.stop()
        assert collector.scheduled_failure == "定时命令后台执行失败（ValueError）"
    finally:
        await asyncio.gather(collector.stop(), return_exceptions=True)


async def test_unknown_scheduled_enqueue_failure_marks_unknown_and_closes_session(tmp_path):
    """写入通道报错时设备是否收到命令未知，必须收尾本会话而不能继续复用连接。"""
    connection = FakeConnection()
    updates = []

    async def record_update(*arguments):
        updates.append(arguments)

    collector = Collector({"id": "task", "runId": "run", "storageIdentity": "synthetic",
        "initialCommands": [], "scheduledCommands": [{"id": "periodic", "command": "probe",
            "totalExecutions": 1, "intervalSeconds": .01}]}, tmp_path,
        connection_factory=lambda _: connection, update_execution=record_update)

    async def uncertain_enqueue(*_args, **_kwargs):
        raise ConnectionError("socket write outcome unknown")

    collector._enqueue = uncertain_enqueue
    await collector.start()
    try:
        await asyncio.wait_for(collector.wait_closed(), 1)
        assert connection.closed
        assert [update[1] for update in updates] == ["UNKNOWN"]
        await collector.stop()
        assert collector.scheduled_failure == "定时命令后台执行失败（ConnectionError）"
    finally:
        await asyncio.gather(collector.stop(), return_exceptions=True)


async def test_unreserved_scheduled_write_then_runtime_error_is_unknown_and_closes_session(tmp_path):
    """无预算回调也会先授权再写 socket；写后任意异常不能误报为确定未发送。"""
    class WriteThenFailConnection(FakeConnection):
        async def write(self, data):
            await super().write(data)
            raise RuntimeError("write completed but caller failed")

    connection, updates = WriteThenFailConnection(), []

    async def record_update(*arguments):
        updates.append(arguments)

    collector = Collector({"id": "task", "runId": "run", "storageIdentity": "synthetic",
        "initialCommands": [], "scheduledCommands": [{"id": "periodic", "command": "probe",
            "totalExecutions": 1, "intervalSeconds": .01}]}, tmp_path,
        connection_factory=lambda _: connection, update_execution=record_update)
    await collector.start()
    try:
        await asyncio.wait_for(collector.wait_closed(), 1)
        assert connection.closed and connection.sent == [b"probe\n"]
        assert [update[1] for update in updates] == ["UNKNOWN"]
        await collector.stop()
        assert collector.scheduled_failure == "定时命令后台执行失败（RuntimeError）"
    finally:
        await asyncio.gather(collector.stop(), return_exceptions=True)


async def test_unsent_scheduled_channel_block_is_recorded_without_closing_session(tmp_path):
    """未进入发送预留的通道阻塞应保留采集连接，并留下可审计的未发送事件。"""
    connection = FakeConnection()
    events = []
    collector = Collector({"id": "task", "runId": "run", "storageIdentity": "synthetic"}, tmp_path,
        connection_factory=lambda _: connection,
        on_state=lambda state, details: events.append((state, details)) or collector._closed.set())

    async def blocked_enqueue(*_args, **_kwargs):
        from camera_logs.collection.collector import CommandChannelBlocked
        raise CommandChannelBlocked("shell not confirmed")

    collector._enqueue = blocked_enqueue
    await collector._scheduled_loop(0, {"id": "periodic", "command": "probe",
                                         "totalExecutions": 1, "intervalSeconds": .001})

    assert not connection.closed
    assert [(state, details["commandId"], details["outcome"]) for state, details in events] == [
        ("SCHEDULED_COMMAND_UNSENT", "periodic", "FAILED"),
    ]


async def test_unsent_unexpected_enqueue_failure_records_event_and_continues(tmp_path):
    """发送前未知异常留下失败事件，后续周期仍使用同一连接正常发送。"""
    connection, events, updates = FakeConnection(), [], []
    completed = asyncio.Event()

    async def update(_identifier, status, _detail):
        updates.append(status)
        if status == "SENT":
            completed.set()

    collector = Collector({"id": "task", "runId": "run", "storageIdentity": "synthetic",
        "initialCommands": [], "scheduledCommands": [{"id": "periodic", "command": "probe",
            "totalExecutions": 2, "intervalSeconds": .01}]}, tmp_path,
        connection_factory=lambda _: connection, update_execution=update,
        on_state=lambda state, detail: events.append((state, detail)))
    original, calls = collector._enqueue, 0

    async def fail_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError("synthetic enqueue failure")
        return await original(*args, **kwargs)

    collector._enqueue = fail_once
    await collector.start()
    try:
        await asyncio.wait_for(completed.wait(), 1)
        assert not connection.closed and connection.sent == [b"probe\n"]
        assert updates == ["FAILED", "SENT"]
        failures = [detail for state, detail in events if state == "SCHEDULED_COMMAND_UNSENT"]
        assert len(failures) == 1 and failures[0]["errorType"] == "ValueError"
    finally:
        await collector.stop()


async def test_worker_releases_after_uncertain_scheduled_write(tmp_path, mock_reservation_transaction):
    """设备写入结果未知仍保留审计，完成关闭后 Worker 应能释放原运行。"""
    from camera_logs.collection.runtime import SessionRuntime
    from camera_logs.node.cleanup import runtime_counts
    from camera_logs.node.worker import Worker
    from test_debug_runtime import repository

    class Device(FakeConnection):
        async def write(self, data):
            await super().write(data)
            raise ConnectionError("injected write failure")

        async def close(self):
            await super().close()
            await self._received.put(None)

    repo, task = await repository(tmp_path)
    task["generation"] = 1
    task["scheduledCommands"] = [{"id": "periodic", "command": "probe",
                                 "totalExecutions": 2, "intervalSeconds": .01}]
    await repo.db.tasks.update_one({"id": task["id"]}, {"$set": task})
    connection = Device()
    runtime = SessionRuntime(repo, task, lambda _: connection)
    worker = Worker(repo)
    worker.active[task["id"]] = runtime
    await asyncio.wait_for(runtime.background, 3)
    await worker.finish_runtime(runtime, "release")

    stored = await repo.get("tasks", task["id"])
    assert connection.closed and connection.sent == [b"probe\n"]
    assert stored["nodeId"] is None and stored["status"] == "ERROR"
    assert stored["closedReceipt"]["sessionId"] == runtime.collector.session_id
    assert await repo.db.endpoint_locks.count_documents({"taskId": task["id"]}) == 0
    assert await repo.db.commands.count_documents({"taskId": task["id"], "status": "UNKNOWN"}) == 1
    assert runtime_counts(worker) == {"activeTasks": 0, "cleanupTasks": 0}


async def test_eof_during_scheduled_enqueue_does_not_record_uncertain_write(tmp_path):
    """原会话关闭后拒绝入队时，没有发送、预算或需要隔离的运行失败。"""
    closing = asyncio.Event()
    allow_close = asyncio.Event()
    attempted = asyncio.Event()

    class Device(FakeConnection):
        async def close(self):
            closing.set()
            await allow_close.wait()
            await super().close()

    conn, updates, reserves = Device(), [], []
    collector = Collector({"id": "t", "runId": "r", "storageIdentity": "synthetic",
        "scheduledCommands": [{"id": "p", "command": "probe", "totalExecutions": 1, "intervalSeconds": .02}]},
        tmp_path, connection_factory=lambda _: conn, update_execution=lambda *args: updates.append(args),
        reserve_execution=lambda *args: reserves.append(args))
    original = collector._enqueue

    async def enqueue(*args, **kwargs):
        try:
            return await original(*args, **kwargs)
        finally:
            attempted.set()

    collector._enqueue = enqueue
    await collector.start()
    try:
        await conn._received.put(None)
        await asyncio.wait_for(closing.wait(), 1)
        await asyncio.wait_for(attempted.wait(), 1)
    finally:
        allow_close.set()
        await asyncio.wait_for(collector.stop(), 2)
    assert collector.scheduled_failure is None
    assert conn.sent == updates == reserves == []
