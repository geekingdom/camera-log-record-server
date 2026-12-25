"""验证重连会话先核对挂载表，临时故障不能永久停止挂载监控。"""

import asyncio
from types import SimpleNamespace

import pytest
from camera_logs.collection import coredump_monitor
from camera_logs.collection.coredump_monitor import monitor_mount, run_monitor

TARGET = "10.0.0.1:/exports/10.0.0.2"
PRESENT = f"{TARGET} on /core type nfs4 (rw)\r\n".encode()
ABSENT = b"rootfs on / type rootfs (rw)\n"


async def test_reconnected_session_adopts_existing_mount_without_reconfiguring():
    """旧连接意外断开留下有效挂载时，新连接应确认并接管，不重复配置。"""
    commands = []

    async def send(command, **kwargs):
        commands.append(command)
        return PRESENT

    async def report(status, error):
        assert status == "MOUNTED"
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await monitor_mount(send, report, TARGET, interval=0)
    assert commands == ["debug", "mount"]


async def test_transient_lease_and_unconfirmed_mount_retry_in_session():
    """租约读取失败、假阳性回显、配置后未挂载都不能冒报成功或永久退出。"""
    commands, events = [], []
    responses = iter([ABSENT + f"echo {TARGET} on /core type nfs (rw)\n".encode(),
                      ABSENT, ABSENT, ABSENT, ABSENT, PRESENT])
    calls = 0

    async def guard():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError
        return True

    async def send(command, **kwargs):
        commands.append(command.split()[0])
        if command == "mount":
            return next(responses)
        return None

    async def report(status, error):
        events.append(status)
        if status == "MOUNTED" or len(events) > 5:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await monitor_mount(send, report, TARGET, guard=guard, interval=0, wait_after_false=True)
    assert events == ["FAILED", "FAILED", "MOUNTED"]
    assert commands == ["debug", "mount", "gdbcfg", "mount", "mount", "mount", "mount", "gdbcfg", "mount"]


async def test_reconnect_recreates_disappeared_local_export(tmp_path):
    """已登记本节点的来源仍须补建丢失的 IP 子目录，临时来源查询异常后继续。"""
    directory = tmp_path / "10.0.0.2"
    target = f"10.0.0.1:{directory}"
    calls, events = [], []

    async def resolve():
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError
        return target

    async def enqueue(*args, **kwargs):
        assert directory.is_dir()

    async def capture(command, **kwargs):
        return f"{target} on /core type nfs (rw)\n".encode()

    async def report(status, error):
        events.append(status)
        if status == "MOUNTED" or len(events) > 3:
            raise asyncio.CancelledError

    collector = SimpleNamespace(task={"ip": "10.0.0.2"}, task_id="t", _enqueue=enqueue,
                                capture_monitor_command=capture)
    with pytest.raises(asyncio.CancelledError):
        await run_monitor(collector, "10.0.0.1", str(tmp_path), report, resolve_target=resolve,
                          wait_after_false=True, interval=0)
    assert events == ["FAILED", "MOUNTED"]
    assert directory.is_dir()


async def test_invalid_mount_output_does_not_trigger_reconfiguration():
    """只收到命令回显时不把空表当作挂载丢失。"""
    commands = []

    async def send(command, **kwargs):
        commands.append(command)
        return b"mount\r\n# "

    async def report(status, error):
        assert (status, error) == ("FAILED", "设备未提供可解析的挂载表")
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await monitor_mount(send, report, TARGET)
    assert commands == ["debug", "mount"]


async def test_mount_command_echo_is_not_treated_as_a_mount_table():
    """设备回显形似挂载行时保持未确认，不能据此向设备重复配置。"""
    commands = []

    async def send(command, **kwargs):
        commands.append(command)
        return f"mount {TARGET} on /core type nfs (rw)\n# ".encode()

    async def report(status, error):
        assert (status, error) == ("FAILED", "设备未提供可解析的挂载表")
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await monitor_mount(send, report, TARGET)
    assert commands == ["debug", "mount"]


async def test_configured_but_absent_mount_has_distinct_safe_reason():
    """已下发配置后的完整表缺失必须和空/回显表区分，且不泄露设备输出。"""
    commands = []

    async def send(command, **kwargs):
        commands.append(command.split()[0])
        return ABSENT

    async def report(status, error):
        assert (status, error) == ("FAILED", "设备配置后未确认 NFS 挂载")
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await monitor_mount(send, report, TARGET)
    assert commands == ["debug", "mount", "gdbcfg", "mount", "mount", "mount"]


async def test_disabled_monitor_does_not_prepare_local_directory(tmp_path):
    """来源准备仅作只读开关检查，禁用时不创建目录也不领取租约。"""
    directory = tmp_path / "10.0.0.2"
    collector = SimpleNamespace(task={"ip": "10.0.0.2"}, task_id="t")

    async def disabled():
        return False

    await run_monitor(collector, "10.0.0.1", str(tmp_path), lambda *_: None,
                      monitor_enabled=disabled, wait_after_false=False)
    assert not directory.exists()


async def test_directory_prepare_failure_has_distinct_safe_reason(tmp_path, monkeypatch):
    """本机目录异常只提供稳定概述，不能把路径或 OS 异常暴露给 API。"""
    collector = SimpleNamespace(task={"ip": "10.0.0.2"}, task_id="t")

    def broken_directory(_directory):
        raise PermissionError(str(tmp_path / "sensitive-path"))

    async def report(status, error):
        assert (status, error) == ("FAILED", "本机核心转储目录准备失败")
        raise asyncio.CancelledError

    monkeypatch.setattr(coredump_monitor, "_ensure_directory", broken_directory)
    with pytest.raises(asyncio.CancelledError):
        await run_monitor(collector, "10.0.0.1", str(tmp_path), report, wait_after_false=True, interval=0)
