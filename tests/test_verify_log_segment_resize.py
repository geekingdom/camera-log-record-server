"""日志分片尺寸验证脚本的资源收尾顺序回归。"""

import importlib.util
import tempfile
from pathlib import Path

# 按测试文件定位验证器，兼容 pytest 控制台入口不把仓库根加入 sys.path。
_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "verify_log_segment_resize.py"
_SPEC = importlib.util.spec_from_file_location("verify_log_segment_resize", _SCRIPT)
assert _SPEC and _SPEC.loader
verify_log_segment_resize = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(verify_log_segment_resize)


class TrackingTemporaryDirectory:
    """记录验证临时目录是否已经退出，避免测试依赖实际压缩进程的时序。"""

    def __init__(self, **kwargs) -> None:
        self._directory = tempfile.TemporaryDirectory(**kwargs)
        self.exited = False

    def __enter__(self) -> str:
        return self._directory.__enter__()

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.exited = True
        self._directory.__exit__(exc_type, exc_value, traceback)


async def test_segment_resize_script_stops_compression_before_removing_temporary_directory(monkeypatch):
    """归档发布后衍生的索引进程必须在临时根目录仍存在时完全收尾。"""
    temporary_directory = TrackingTemporaryDirectory(prefix="segment-resize-test-")

    monkeypatch.setattr(verify_log_segment_resize, "TemporaryDirectory", lambda **_kwargs: temporary_directory)

    async def fake_verify(root: Path) -> dict:
        assert root.exists()
        return {"verified": True}

    shutdown_calls = 0

    async def shutdown_compression(*, timeout_seconds: float | None = None) -> None:
        nonlocal shutdown_calls
        shutdown_calls += 1
        assert timeout_seconds == 5
        assert not temporary_directory.exited

    monkeypatch.setattr(verify_log_segment_resize, "verify", fake_verify)
    monkeypatch.setattr(verify_log_segment_resize.compression, "shutdown_compression", shutdown_compression)

    await verify_log_segment_resize.main()

    assert shutdown_calls == 1
    assert temporary_directory.exited
