"""覆盖真实采集器装配、资源开关、租约、挂载复核与目录状态，设备命令由测试应答。"""

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from camera_logs.collection.collector import Collector
from camera_logs.collection.runtime import SessionRuntime
from camera_logs.collection.runtime_monitors import attach_coredump_monitor
from camera_logs.common.database import now
from camera_logs.resources.monitor_state import resource_monitor_states
from mongomock_motor import AsyncMongoMockClient


class Device:
    """模拟单条设备连接，只在收到正确来源的挂载命令后才返回对应 NFS 行。"""

    def __init__(self, source):
        self.source = source.encode()
        self.commands = []
        self.queue = asyncio.Queue()
        self.queue.put_nowait(b"BusyBox built-in shell (ash)\n# ")
        self.closes = 0

    async def read(self, size=65536):
        return await self.queue.get()

    async def write(self, data):
        marker = re.search(rb"(__CAMERA_LOGS_METRIC_[0-9a-f]+__):%s", data)
        cleanup = re.search(rb"(coredump-unmount-[0-9a-f]+)\s+([0-9a-f]+)", data)
        if marker and data.startswith(b'(camera_mount="$(mount)"'):
            self.commands.append("mount")
            row = (self.source + b" on /core type nfs (rw)" if "gdbcfg" in self.commands
                   else b"rootfs on / type rootfs (rw)")
            await self.queue.put(b"normal-device-log\n" + marker[1] + b":BEGIN\n" + row + b"\n" + marker[1] + b":0\n")
        elif data.startswith(b"gdbcfg ") and b"--nfsmount=" + self.source + b" " in data:
            self.commands.append("gdbcfg")
        elif cleanup:
            self.commands.append("unmount")
            await self.queue.put(cleanup[1] + cleanup[2] + b"\n")

    async def close(self):
        self.closes += 1
        await self.queue.put(b"")


@pytest.mark.parametrize("protocol", ["SSH", "TELNET_DEVICE"])
async def test_runtime_attaches_real_collector_and_confirms_mount(tmp_path, protocol):
    """首次读取缺失、配置后复查，只有当前会话取得实际证据才由检查中变为正常。"""
    db = AsyncMongoMockClient().db
    server, ip = "192.0.2.1", "192.0.2.2"
    task = {"id": "t", "runId": "run", "nodeId": "n", "generation": 1, "resourceId": "r", "protocol": protocol,
            "storageIdentity": "device", "ip": ip, "status": "COLLECTING", "desiredState": "RUNNING"}
    runtime = object.__new__(SessionRuntime)
    runtime.task = task
    runtime.repo = SimpleNamespace(db=db, settings=SimpleNamespace(node_id="n", nfs_server_ip=server,
                                                                  nfs_root=tmp_path))
    runtime.stopping = runtime.retired = False
    device = Device(f"{server}:{tmp_path / ip}")
    chunks = []
    collector = runtime.collector = Collector(task, tmp_path, connection_factory=lambda _: device,
                                              on_log=lambda chunk: chunks.append(chunk.data))
    await db.resources.insert_one({"id": "r", "enableCoredumpMonitor": True})
    await db.tasks.insert_one(dict(task, sessionId=collector.session_id))
    await db.nodes.insert_one({"id": "n", "heartbeat": now()})
    runtime.coredump_monitor_enabled = AsyncMock(wraps=runtime.coredump_monitor_enabled)

    async def state():
        resource = await db.resources.find_one({"id": "r"})
        return (await resource_monitor_states(db, [resource]))["r"]["coredumpMonitorState"]

    await asyncio.wait_for(collector.start(), 3)
    try:
        assert await state() == "CHECKING"
        await asyncio.wait_for(attach_coredump_monitor(runtime, collector), 1)
        async with asyncio.timeout(2):
            while await state() == "CHECKING":
                await asyncio.sleep(0.01)
        runtime.coredump_monitor_enabled.assert_awaited_once()
        assert await state() == "HEALTHY"
        assert device.commands == ["mount", "gdbcfg", "mount"]
        assert (tmp_path / ip).is_dir()
    finally:
        await asyncio.wait_for(collector.stop(), 3)
    assert device.closes == 1 and device.commands[-1] == "unmount"
    assert b"".join(chunks).count(b"normal-device-log") == 2
    assert collector._coredump_monitor is None
