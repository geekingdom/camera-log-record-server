"""集中解析归档和下载工作目录，保留未配置时的历史布局及原子发布。"""

from __future__ import annotations

import errno
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from camera_logs.common.config import Settings

_ARCHIVE_DIRECTORY_NAMES = ("archive_scratch_root", "archive_spool_root")
_archive_directories: dict[str, Path | None] | None = None


def _directory_value(value: Any) -> Path | None:
    """将可选目录规整为绝对路径，空值继续表达历史默认布局。"""
    return Path(value).resolve() if value is not None else None


def configure_archive_directories(settings: Any) -> dict[str, Path | None]:
    """绑定本 Worker 的归档目录快照，避免注入配置被子模块重新读取环境覆盖。"""
    global _archive_directories
    _archive_directories = {
        name: _directory_value(getattr(settings, name, None))
        for name in _ARCHIVE_DIRECTORY_NAMES
    }
    return dict(_archive_directories)


def install_archive_directories(directories: dict[str, Path | None]) -> None:
    """由 spawn 压缩子进程安装父 Worker 已确认的目录快照。"""
    global _archive_directories
    _archive_directories = {
        name: _directory_value(directories.get(name))
        for name in _ARCHIVE_DIRECTORY_NAMES
    }


def reset_archive_directories() -> None:
    """清除进程级 Worker 快照，仅供独立 helper 与测试回到环境回退路径。"""
    global _archive_directories
    _archive_directories = None


def archive_directories_snapshot() -> dict[str, Path | None]:
    """返回可 pickle 的配置副本，供新建压缩进程池的 initializer 传递。"""
    if _archive_directories is None:
        return configure_archive_directories(Settings())
    return dict(_archive_directories)


def archive_directory(name: str) -> Path | None:
    """读取当前 Worker 快照；独立调用仍从环境/.env回退以兼容既有 helper。"""
    if name not in _ARCHIVE_DIRECTORY_NAMES:
        raise ValueError(f"unsupported archive directory: {name}")
    if _archive_directories is not None:
        return _archive_directories[name]
    return _directory_value(getattr(Settings(), name))


def download_roots(settings: Any) -> tuple[Path, Path]:
    """输出与临时目录独立回退；只设置输出目录不会悄然改变原临时目录。"""
    root = Path(settings.log_root)
    output = getattr(settings, "download_output_root", None)
    temporary = getattr(settings, "download_temp_root", None)
    return (Path(output) if output else root / "exports",
            Path(temporary) if temporary else root / "exports" / ".tmp")


def publish_archive_file(source: Path, target: Path) -> None:
    """跨盘先拷贝到目标同目录并fsync再replace；失败保留旧包及恢复清单。"""
    try:
        os.replace(source, target)
        return
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
    descriptor, name = tempfile.mkstemp(prefix=target.name + ".", suffix=".partial", dir=target.parent)
    staging = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as output, source.open("rb") as incoming:
            shutil.copyfileobj(incoming, output, length=1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
        os.replace(staging, target)
        source.unlink()
    finally:
        staging.unlink(missing_ok=True)
