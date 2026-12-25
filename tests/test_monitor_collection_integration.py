"""双监控与日志采集共用会话的集成回归：故障隔离、重连复查和停止回收。"""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import pytest
from camera_logs.collection.collector import Collector
from camera_logs.collection.coredump_cleanup import CoredumpMountCleanup
from camera_logs.collection.coredump_monitor import run_monitor
from camera_logs.resource_metrics.runtime import sample_once
from mongomock_motor import AsyncMongoMockClient


class MonitorConnection:
    """以读队列模拟设备；命令响应只经 Collector 的唯一接收器回流。"""

    def __init__(self, mount_responses: list[bytes]) -> None:
        self.mount_responses = iter(mount_responses)
        self.received: asyncio.Queue[bytes] = asyncio.Queue()
        self.writes: list[bytes] = []
        self.close_calls = 0

    async def read(self, _size: int = 65536) -> bytes:
        return await self.received.get()

    async def write(self, data: bytes) -> None:
        """根据 dispatcher 的封装命令返回完整 marker，绝不直接调用 observe_received。"""
        self.writes.append(data)
        # 清理脚本把 marker 分为两个 shell 参数输出，匹配后在模拟设备回显中重新拼回。
        unmount = re.search(rb"(coredump-unmount-[0-9a-f]+)\s+([0-9a-f]+)", data)
        if unmount:
            await self.received.put(unmount.group(1) + unmount.group(2) + b"\n")
            return
        marker = re.search(rb"(__CAMERA_LOGS_METRIC_[0-9a-f]+__)", data)
        if marker is None:
            return
        if b'camera_mount="$(mount)"' in data:
            body, status = b"\n" + marker[1] + b":BEGIN\n" + next(self.mount_responses), b"0"
        elif b"(top -bn1);" in data:
            # CPU 命令本身失败；采样器只能记录 PARTIAL，不能影响接收器或其它监控。
            body, status = b"top: synthetic failure\n", b"1"
        elif b"(ps);" in data:
            body, status = b"", b"0"
        else:
            raise AssertionError(f"unexpected dispatcher command: {data!r}")
        await self.received.put(body + b"\n" + marker.group(1) + b":" + status + b"\n")

    async def close(self) -> None:
        self.close_calls += 1
        await self.received.put(b"")


def _task() -> dict[str, object]:
    """采集器用串口路径避开协议握手；资源采样运行时另按 SSH 身份领取租约。"""
    return {
        "id": "monitor-task",
        "runId": "monitor-run",
        "storageIdentity": "monitor-device",
        "ip": "10.0.0.34",
        "protocolType": "TELNET_SERIAL",
        "initialCommands": [],
        "scheduledCommands": [],
    }


async def _resource_runtime(database, collector):
    """建立真实租约查询所需的最小 Mongo 状态，CPU 规则特意返回非零退出码。"""
    task = {
        "id": "monitor-task", "runId": "monitor-run", "resourceId": "camera-1",
        "protocol": "SSH", "nodeId": None, "generation": None,
    }
    await database.tasks.insert_one(task | {"desiredState": "RUNNING", "status": "COLLECTING"})
    await database.resources.insert_one({"id": "camera-1", "deletedAt": None, "enableResourceMonitor": True})
    await database.platform_settings.insert_one({
        "id": "platform", "version": 1,
        "resourceMonitor": {
            "items": [{
                "id": "cpu-idle", "name": "CPU idle", "command": "top -bn1",
                "pattern": r"(\d+(?:\.\d+)?)%\s*idle", "unit": "%", "enabled": True,
            }],
            "processRules": [],
        },
    })
    return SimpleNamespace(repo=SimpleNamespace(db=database), task=task, stopping=False, retired=False,
                           collector=collector)


@pytest.mark.asyncio
async def test_parallel_monitors_isolate_mount_and_cpu_failures_keep_logs_ordered_and_recheck_on_reconnect(tmp_path):
    """挂载和 CPU 失败均不阻塞原始日志；新会话复查挂载，两个会话停止都回收。"""
    root = tmp_path / "coredump"
    target = f"10.0.0.1:{root}/10.0.0.34"
    absent = b"rootfs on / type rootfs (rw)\n"
    present = f"{target} on /core type nfs (rw)\n".encode()
    logs, events = [], []
    first_connection = MonitorConnection([absent] * 4)
    first = Collector(_task(), tmp_path, connection_factory=lambda _task: first_connection,
                      on_log=lambda chunk: logs.append(chunk.data))
    await first.start()
    # 真实 dispatcher 已确认 shell 时 debug 是无写入握手；所有监控命令仍进入它的 FIFO。
    first._commands._debug.mode = "ASH"
    cleanup = CoredumpMountCleanup(lambda: True)
    first._coredump_cleanup, first._coredump_report = cleanup, lambda status, error: events.append((status, error))

    async def report(status, error):
        events.append((status, error))

    first._coredump_monitor = asyncio.create_task(
        run_monitor(first, "10.0.0.1", str(root), report, cleanup=cleanup, interval=.001)
    )
    runtime = await _resource_runtime(AsyncMongoMockClient().db, first)
    sampling = asyncio.create_task(sample_once(runtime, first))
    for value in (b"first\n", b"second\n", b"third\n"):
        await first_connection.received.put(value)
    await asyncio.wait_for(sampling, 1)
    async with asyncio.timeout(3):
        while not any(status == "FAILED" for status, _error in events):
            await asyncio.sleep(0)

    stored = await runtime.repo.db.resource_metric_hours.find_one({"resourceId": "camera-1"})
    assert stored["samples"][0]["status"] == "FAILED"
    await first.stop()
    assert first_connection.close_calls == 1
    assert ("UNMOUNTED", None) in events
    persisted = b"".join(logs)
    assert persisted.index(b"first\n") < persisted.index(b"second\n") < persisted.index(b"third\n")

    # 运行时重连创建的是新 Collector/dispatcher：即使前一会话曾尝试挂载，也必须先读 mount。
    second_connection = MonitorConnection([present])
    second = Collector(_task(), tmp_path, connection_factory=lambda _task: second_connection)
    await second.start()
    second._commands._debug.mode = "ASH"
    reconnected_events = []
    second_cleanup = CoredumpMountCleanup(lambda: True)
    second._coredump_cleanup = second_cleanup
    second._coredump_report = lambda status, error: reconnected_events.append((status, error))

    async def reconnected_report(status, error):
        reconnected_events.append((status, error))

    second._coredump_monitor = asyncio.create_task(
        run_monitor(second, "10.0.0.1", str(root), reconnected_report,
                    cleanup=second_cleanup, interval=.001)
    )
    async with asyncio.timeout(3):
        while ("MOUNTED", None) not in reconnected_events:
            await asyncio.sleep(0)
    await second.stop()

    assert sum(b'camera_mount="$(mount)"' in write for write in second_connection.writes) >= 1
    assert not any(b"gdbcfg" in write for write in second_connection.writes)
    assert ("UNMOUNTED", None) in reconnected_events
    assert second_connection.close_calls == 1
