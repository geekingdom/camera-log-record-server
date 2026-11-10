"""可配置归档和下载目录保留恢复、发布与清理合同。"""

from pathlib import Path

import pytest
from camera_logs.common.config import Settings
from camera_logs.logs import archive_spool, maintenance, work_directories
from test_archive_receipts import published
from test_export_cleanup_ownership import _closed_download
from test_maintenance import repository


@pytest.fixture(autouse=True)
def use_environment_archive_directory_fallback(monkeypatch):
    """本模块验证独立 helper 的环境回退，不继承前序 Worker 的进程快照。"""
    monkeypatch.setattr(work_directories, "_archive_directories", None)


def test_empty_directory_settings_keep_defaults(tmp_path):
    """空环境值不能解释成当前目录。"""
    settings = Settings(_env_file=None, archive_scratch_root='', archive_spool_root='',
                        download_temp_root='', download_output_root='', log_root=tmp_path)
    assert settings.archive_scratch_root is None
    assert settings.archive_spool_root is None
    assert settings.download_temp_root is None
    assert settings.download_output_root is None


def test_manual_storage_root_is_a_sibling_of_api_log_root(tmp_path, monkeypatch):
    """手册正文仅随 API 持久根保存，不依赖 Worker 工作盘或额外环境变量。"""
    api_log_root = tmp_path / "api" / "data"
    monkeypatch.setenv("MANUAL_ROOT", str(tmp_path / "must-not-be-used"))

    settings = Settings(_env_file=None, log_root=api_log_root)

    assert settings.manual_storage_root == tmp_path / "api" / "manuals"


def test_api_data_root_overrides_log_root_parent_for_api_file_storage(tmp_path, monkeypatch):
    """部署器传入 API 持久根时，手册和公告必须与其固定子目录一致。"""
    api_data_root = tmp_path / "api-persistent"
    monkeypatch.setenv("API_DATA_ROOT", str(api_data_root))

    settings = Settings(_env_file=None, log_root=tmp_path / "unrelated" / "logs")

    assert settings.manual_storage_root == api_data_root / "manuals"
    assert settings.announcement_storage_root == api_data_root / "announcements"


def test_announcement_storage_root_is_a_sibling_of_api_log_root(tmp_path):
    """公告文件和手册一样只保存在 API 持久根，不进入 Worker 工作盘。"""
    api_log_root = tmp_path / "api" / "data"

    settings = Settings(_env_file=None, log_root=api_log_root)

    assert settings.announcement_storage_root == tmp_path / "api" / "announcements"


def test_external_spool_is_recoverable(tmp_path, monkeypatch):
    """新清单写入配置目录，重启扫描仍能发现，同时保留旧目录兼容。"""
    spool_root = tmp_path / 'spool'
    monkeypatch.setenv('ARCHIVE_SPOOL_ROOT', str(spool_root))
    target = tmp_path / 'logs' / 'hour.tar.gz'
    spool = archive_spool.persist(target, [{'logPath': 'raw.log'}])
    assert spool.parent == spool_root
    assert archive_spool.load(spool)[0] == target
    found, _, _, _ = maintenance._scanned_pending_archives(tmp_path / 'logs', spool_root)
    assert spool in found


def test_archive_scratch_publishes_across_filesystems(tmp_path, monkeypatch):
    """模拟EXDEV，最终包仍在日志盘原子发布且原始正文仅在成功后删除。"""
    import errno
    import os

    from camera_logs.logs import compression

    scratch = tmp_path / 'scratch'
    monkeypatch.setenv('ARCHIVE_SCRATCH_ROOT', str(scratch))
    replace = os.replace
    attempts = []

    def cross_device(source, target):
        attempts.append((Path(source), Path(target)))
        if Path(source).parent == scratch and Path(target).parent != scratch:
            raise OSError(errno.EXDEV, 'cross-device link')
        return replace(source, target)

    monkeypatch.setattr(compression.os, 'replace', cross_device)
    target, member = published(tmp_path)
    assert target.is_file()
    assert any(source.parent == scratch for source, _ in attempts)
    assert not Path(member['logPath']).exists()
    assert not list(scratch.iterdir())
    assert not list(target.parent.glob('*.partial'))


async def test_cleanup_uses_external_download_roots(tmp_path):
    """已关闭到期作业的两个目录在独立根中仍受同一租约与锁保护。"""
    repo = repository(tmp_path / 'logs')
    repo.settings.log_root.mkdir()
    repo.settings.download_temp_root = tmp_path / 'temp'
    repo.settings.download_output_root = tmp_path / 'output'
    await _closed_download(repo, 'job')
    for root in (repo.settings.download_temp_root, repo.settings.download_output_root):
        folder = root / 'job'
        folder.mkdir(parents=True)
        (folder / 'owned').write_text('test')
    assert await maintenance.cleanup_exports(repo) == 1
    assert not (repo.settings.download_temp_root / 'job').exists()
    assert not (repo.settings.download_output_root / 'job').exists()


async def test_download_with_external_temp_and_output(tmp_path):
    """真实快照、打包与收尾使用独立目录，不再写入旧exports目录。"""
    import tarfile

    from camera_logs.logs.jobs import _download

    root = tmp_path / "logs"
    root.mkdir()
    repo = repository(root)
    repo.settings.download_temp_root = tmp_path / "download-temp"
    repo.settings.download_output_root = tmp_path / "download-output"
    source = root / "raw.log"
    source.write_bytes(b"ordered device log\n")
    record = {"id": "file", "nodeId": "node", "status": "OPEN", "path": str(source),
              "bytes": source.stat().st_size, "taskId": "task", "hour": "2026-11-02T00:00:00+00:00"}
    await repo.db.files.insert_one(record)
    job = {"id": "download", "taskId": "task", "files": [record]}
    result = await _download(repo, job)
    output = Path(result["resultPath"])
    assert output.parent == repo.settings.download_output_root / "download"
    with tarfile.open(output) as bundle:
        assert bundle.extractfile(bundle.getmembers()[0]).read() == source.read_bytes()
    assert not (repo.settings.download_temp_root / "download").exists()
    assert not (root / "exports").exists()


async def test_reconfigured_roots_still_cleanup_legacy_downloads(tmp_path):
    """升级切换工作目录后，旧终态作业仍按原保留期回收，活动读者继续阻止删除。"""
    from camera_logs.logs.export_readers import ExportReader

    repo = repository(tmp_path)
    repo.settings.download_temp_root = tmp_path / "new-temp"
    repo.settings.download_output_root = tmp_path / "new-output"
    await _closed_download(repo, "old", "SUCCEEDED")
    old_output = tmp_path / "exports" / "old"
    old_scratch = tmp_path / "exports" / ".tmp" / "old"
    for folder in (old_output, old_scratch):
        folder.mkdir(parents=True)
        (folder / "owned").write_text("test")
    reader = await ExportReader(repo, "old").acquire()
    assert await maintenance.cleanup_exports(repo) == 0
    assert old_output.exists() and old_scratch.exists()
    await reader.close()
    assert await maintenance.cleanup_exports(repo) == 0  # 重置分页书签。
    assert await maintenance.cleanup_exports(repo) == 1
    assert not old_output.exists() and not old_scratch.exists()


def test_custom_download_root_inside_log_tree_is_not_recovered_as_archive(tmp_path):
    """自定义输出仍可放日志盘，但下载包不能进入原始日志归档恢复扫描。"""
    root = tmp_path / "logs"
    output = root / "custom-exports"
    folder = output / "job"
    folder.mkdir(parents=True)
    (folder / "download.tar.gz").write_bytes(b"export")
    (folder / "download.tar.gz.pending.invalid.json").write_text("{}")
    repo = repository(root)
    repo.settings.download_output_root = output
    options = maintenance._spool_scan_options(repo)
    spools, _, archives, _ = maintenance._scanned_orphan_archives(root, **options)
    assert spools == [] and archives == []
    assert maintenance._scanned_pending_archives(root, **options)[0] == []
