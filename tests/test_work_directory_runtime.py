"""验证运行中 Worker 的外置归档目录配置可穿透 spawn 压缩子进程。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from camera_logs.common.config import Settings
from camera_logs.logs import compression
from camera_logs.logs.work_directories import archive_directory, reset_archive_directories
from camera_logs.node.worker import Worker


@pytest.fixture(autouse=True)
async def reset_archive_runtime():
    """每项恢复默认快照并关闭进程池，避免模块级 Worker 配置跨用例泄漏。"""
    try:
        yield
    finally:
        await compression.shutdown_compression()
        reset_archive_directories()


def test_worker_settings_override_environment_for_archive_directories(tmp_path, monkeypatch):
    """注入的 Worker Settings 与环境不同时，归档目录必须采用注入值。"""
    environment_scratch = tmp_path / "environment-scratch"
    configured_scratch = tmp_path / "configured-scratch"
    monkeypatch.setenv("ARCHIVE_SCRATCH_ROOT", str(environment_scratch))
    settings = Settings(_env_file=None, archive_scratch_root=configured_scratch)

    Worker(SimpleNamespace(settings=settings))

    assert archive_directory("archive_scratch_root") == configured_scratch.resolve()


async def test_spawn_archive_process_receives_worker_directory_snapshot(tmp_path, monkeypatch):
    """压缩池使用父 Worker 快照，spawn 子进程不得重新读取冲突环境变量。"""
    environment_scratch = tmp_path / "environment-scratch"
    configured_scratch = tmp_path / "configured-scratch"
    monkeypatch.setenv("ARCHIVE_SCRATCH_ROOT", str(environment_scratch))
    settings = Settings(_env_file=None, archive_scratch_root=configured_scratch)
    Worker(SimpleNamespace(settings=settings))

    observed = await compression._run_in_pool(archive_directory, "archive_scratch_root")

    assert observed == configured_scratch.resolve()
    assert observed != environment_scratch.resolve()
