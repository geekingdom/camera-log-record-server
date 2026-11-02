"""Worker 可选工作目录的部署选择回归。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from deploy_work_directories import configured_directories, selected_overrides


def test_empty_work_directories_preserve_legacy_compose_layout(tmp_path):
    """四项空值不能引入绑定挂载，避免覆盖既有命名卷中的历史路径。"""
    environment = tmp_path / "worker.env"
    environment.write_text("ARCHIVE_SCRATCH_ROOT=\nARCHIVE_SPOOL_ROOT=\nDOWNLOAD_TEMP_ROOT=\nDOWNLOAD_OUTPUT_ROOT=\n")

    assert configured_directories(environment) == {}
    assert selected_overrides(environment, tmp_path / "deploy") == []


def test_nonempty_work_directories_select_their_own_worker_mount(tmp_path):
    """每个非空目录独立追加覆盖文件，允许临时盘与持久盘按用途分开选择。"""
    environment = tmp_path / "worker.env"
    environment.write_text(
        "ARCHIVE_SCRATCH_ROOT=/mnt/fast/archive\n"
        "ARCHIVE_SPOOL_ROOT=/mnt/durable/spool\n"
        "DOWNLOAD_TEMP_ROOT=\n"
        "DOWNLOAD_OUTPUT_ROOT=/mnt/durable/exports\n"
    )

    assert configured_directories(environment) == {
        "ARCHIVE_SCRATCH_ROOT": Path("/mnt/fast/archive"),
        "ARCHIVE_SPOOL_ROOT": Path("/mnt/durable/spool"),
        "DOWNLOAD_OUTPUT_ROOT": Path("/mnt/durable/exports"),
    }
    assert [path.name for path in selected_overrides(environment, tmp_path / "deploy")] == [
        "worker-archive-scratch.yml", "worker-archive-spool.yml", "worker-download-output.yml",
    ]


def test_download_temp_and_output_must_not_share_one_directory(tmp_path):
    """同一作业清理临时文件时不能触及已发布下载成品。"""
    environment = tmp_path / "worker.env"
    environment.write_text("DOWNLOAD_TEMP_ROOT='/mnt/worker/downloads'\nDOWNLOAD_OUTPUT_ROOT='/mnt/worker/downloads'\n")

    try:
        configured_directories(environment)
    except ValueError as error:
        assert "不能与" in str(error)
    else:
        raise AssertionError("临时和成品目录相同必须被拒绝")
