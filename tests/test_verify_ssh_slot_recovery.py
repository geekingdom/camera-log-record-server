"""SSH 名额恢复验证脚本的归档收尾顺序回归。"""

import importlib.util
import tempfile
from pathlib import Path

import pytest

# 按测试文件定位验证器，兼容 pytest 控制台入口不把仓库根加入 sys.path。
_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "verify_ssh_slot_recovery.py"
_SPEC = importlib.util.spec_from_file_location("verify_ssh_slot_recovery", _SCRIPT)
assert _SPEC and _SPEC.loader
verify_ssh_slot_recovery = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(verify_ssh_slot_recovery)


class TrackingTemporaryDirectory:
    """记录验证临时目录是否已经退出，避免测试依赖实际压缩进程的时序。"""

    def __init__(self, *, events: list[str] | None = None, **kwargs) -> None:
        self._directory = tempfile.TemporaryDirectory(**kwargs)
        self.events = events
        self.exited = False

    def __enter__(self) -> str:
        return self._directory.__enter__()

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.exited = True
        if self.events is not None:
            self.events.append("directory")
        self._directory.__exit__(exc_type, exc_value, traceback)


async def test_ssh_slot_recovery_stops_compression_before_removing_temporary_directory(monkeypatch):
    """归档发布必须在 SSH 验证临时日志根删除前完成实际收尾。"""
    temporary_directory = TrackingTemporaryDirectory(prefix="ssh-slot-recovery-test-")
    monkeypatch.setattr(verify_ssh_slot_recovery.tempfile, "TemporaryDirectory",
                        lambda **_kwargs: temporary_directory)

    shutdown_calls = 0

    async def shutdown_compression(*, timeout_seconds: float | None = None) -> None:
        nonlocal shutdown_calls
        shutdown_calls += 1
        assert timeout_seconds == 5
        assert not temporary_directory.exited

    monkeypatch.setattr(verify_ssh_slot_recovery.compression, "shutdown_compression", shutdown_compression)

    async with verify_ssh_slot_recovery.temporary_log_root() as directory:
        assert isinstance(directory, Path)
        assert directory.exists()

    assert shutdown_calls == 1
    assert temporary_directory.exited


async def test_ssh_slot_recovery_closes_runtime_and_server_before_compression_and_directory_exit(monkeypatch):
    """异常离开验证主体时，生产者必须先停，再收敛归档并删除日志根。"""
    events: list[str] = []
    temporary_directory = TrackingTemporaryDirectory(prefix="ssh-slot-recovery-order-test-", events=events)
    monkeypatch.setattr(verify_ssh_slot_recovery.tempfile, "TemporaryDirectory",
                        lambda **_kwargs: temporary_directory)

    async def close_runtime_and_server() -> None:
        events.extend(("runtime", "server"))

    async def shutdown_compression(*, timeout_seconds: float | None = None) -> None:
        assert timeout_seconds == 5
        assert events == ["runtime", "server"]
        events.append("compression")

    monkeypatch.setattr(verify_ssh_slot_recovery.compression, "shutdown_compression", shutdown_compression)

    with pytest.raises(AssertionError, match="模拟验证主体失败"):
        async with verify_ssh_slot_recovery.temporary_log_root(close_runtime_and_server):
            raise AssertionError("模拟验证主体失败")

    assert events == ["runtime", "server", "compression", "directory"]
