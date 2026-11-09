"""作业取消时必须等待快照和搜索工作线程退出的回归测试。"""

from __future__ import annotations

import asyncio
import io
import tarfile
import threading
from datetime import UTC, datetime

import pytest
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.logs import jobs
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


async def repository(tmp_path):
    """创建本地节点仓库和一条可冻结的日志文件记录。"""
    settings = Settings(encryption_key=Fernet.generate_key().decode(), log_root=tmp_path, node_id="node")
    repo = Repository(AsyncMongoMockClient().db, settings)

    async def audit(*_args):
        return None

    repo.audit = audit
    source = tmp_path / "source.log"
    source.write_bytes(b"needle\n")
    file = {
        "id": "file",
        "taskId": "task",
        "runId": "run",
        "sessionId": "session",
        "nodeId": "node",
        "status": "OPEN",
        "bytes": source.stat().st_size,
        "path": str(source),
    }
    await repo.db.files.insert_one(file)
    return repo, file


async def test_download_reserves_both_preparation_stages(tmp_path, monkeypatch):
    """下载准入按源快照与小时重组的最大合计预留，不能只估算原始正文。"""
    repo, file = await repository(tmp_path)
    monkeypatch.setattr(jobs, "OUTPUT_LIMIT", 60)
    monkeypatch.setattr(jobs, "TEMP_LIMIT", 100)
    with pytest.raises(ValueError, match="temporary export storage"):
        await jobs._download(repo, {"id": "admission", "files": [file]})
    assert not (tmp_path / "exports" / ".tmp" / "admission").exists()


async def test_failed_snapshot_is_removed_before_partial_export_continues(tmp_path):
    """生成失败的快照不能在允许缺片时累积占用未计费的临时空间。"""
    repo, file = await repository(tmp_path)
    scratch = tmp_path / "scratch"
    with pytest.raises(ValueError, match="snapshot storage"):
        await jobs._archive(repo, file, scratch, "failed.tar.gz", max_output_bytes=32)
    assert not (scratch / "failed.tar.gz").exists()


async def test_partial_download_cannot_grow_past_shared_snapshot_budget(tmp_path, monkeypatch):
    """两个快照单独都能放下、合计放不下时，仅显式允许缺片才保留首个。"""
    repo, first = await repository(tmp_path)
    second = first | {"id": "second"}
    second.pop("_id", None)
    await repo.db.files.insert_one(second)
    baseline, _ = await jobs._archive(repo, first, tmp_path / "baseline")
    monkeypatch.setattr(jobs, "OUTPUT_LIMIT", baseline.stat().st_size + 1)
    result = await jobs._download(repo, {"id": "partial-budget", "files": [first, second], "allowPartial": True})
    assert result["missing"] == ["second"]
    with tarfile.open(result["resultPath"], "r:gz") as archive:
        assert archive.extractfile("task-unknown-ip-unknown-time-part-000001.log").read() == b"needle\n"
        assert len(archive.getmembers()) == 1
    assert not (tmp_path / "exports" / ".tmp" / "partial-budget").exists()


async def test_same_hour_bad_source_is_excluded_only_after_explicit_partial_choice(tmp_path):
    """同一小时坏来源不能污染健康成员；默认失败，部分导出仅写健康正文和来源明细。"""
    repo, healthy = await repository(tmp_path)
    healthy["hour"] = "2026-11-09T00:00:00+00:00"
    broken = healthy | {"id": "broken", "path": str(tmp_path / "missing.log")}
    broken.pop("_id", None)
    await repo.db.files.insert_one(broken)
    with pytest.raises(FileNotFoundError):
        await jobs._download(repo, {"id": "same-hour-full", "files": [healthy, broken]})
    result = await jobs._download(repo, {"id": "same-hour-partial", "files": [healthy, broken], "allowPartial": True})
    assert result["partialExport"] is True
    assert result["missing"] == ["broken"]
    assert result["unavailableSources"][0]["reason"] == "SOURCE_NOT_FOUND"
    with tarfile.open(result["resultPath"], "r:gz") as archive:
        assert archive.extractfile("task-unknown-ip-unknown-time-part-000001.log").read() == b"needle\n"


async def test_rebuild_all_bad_source_persists_unavailable_and_creates_no_artifact(tmp_path, monkeypatch):
    """后段才暴露的唯一坏源不能留下空 tar/ZIP，也必须可向用户解释。"""
    repo, file = await repository(tmp_path)
    job = {"id": "rebuild-all-bad", "files": [file], "allowPartial": True}
    await repo.db.jobs.insert_one(job)

    def source_failure(*_args, **_kwargs):
        raise jobs.SourceReadError("file", OSError("late source failure"))

    monkeypatch.setattr(jobs, "write_hour_archive", source_failure)
    with pytest.raises(FileNotFoundError, match="no selected archives"):
        await jobs._download(repo, job)
    stored = await repo.db.jobs.find_one({"id": job["id"]})
    assert stored["unavailableSources"] == [{"nodeId": "node", "hour": None, "fileId": "file",
                                              "reason": "SOURCE_READ_FAILED", "message": "归档源文件读取失败。"}]
    assert not (tmp_path / "exports" / job["id"]).exists()


async def test_rebuild_partial_uses_only_healthy_artifact_segments(tmp_path, monkeypatch):
    """同小时后段失效时，重组制品和回执只能声明实际写入的健康成员。"""
    repo, healthy = await repository(tmp_path)
    healthy["hour"] = "2026-11-09T00:00:00+00:00"
    broken_path = tmp_path / "broken.log"
    broken_path.write_bytes(b"broken\n")
    broken = healthy | {"id": "broken", "path": str(broken_path)}
    broken.pop("_id", None)
    await repo.db.files.insert_one(broken)
    original = jobs.write_hour_archive

    def source_failure(destination, sources, **kwargs):
        if any(frozen["id"] == "broken" for frozen, _file, _path, _temporary in sources):
            raise jobs.SourceReadError("broken", OSError("late source failure"))
        return original(destination, sources, **kwargs)

    monkeypatch.setattr(jobs, "write_hour_archive", source_failure)
    result = await jobs._download(repo, {"id": "rebuild-partial", "files": [healthy, broken], "allowPartial": True})
    assert result["partialExport"] is True
    assert result["missing"] == ["broken"]
    assert [segment["fileId"] for segment in result["artifactLogSegments"]] == ["file"]
    assert result["artifactLogSegmentCount"] == 1
    with tarfile.open(result["resultPath"], "r:gz") as archive:
        assert [member.name for member in archive.getmembers()] == ["task-unknown-ip-unknown-time-part-000001.log"]
        assert archive.extractfile(archive.getmembers()[0]).read() == b"needle\n"


async def test_rebuild_output_limit_is_not_classified_as_source_or_retried(tmp_path, monkeypatch):
    """容量/输出错误必须整体失败，不能隐式变成部分导出或再次重建。"""
    repo, file = await repository(tmp_path)
    calls = 0

    def output_failure(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise ValueError("export output exceeds size limit")

    monkeypatch.setattr(jobs, "write_hour_archive", output_failure)
    with pytest.raises(ValueError, match="export output exceeds size limit"):
        await jobs._download(repo, {"id": "rebuild-output-limit", "files": [file], "allowPartial": True})
    assert calls == 1
    assert not (tmp_path / "exports" / "rebuild-output-limit").exists()


async def test_pin_stage_disappearance_is_attributed_and_partial_export_continues(tmp_path, monkeypatch):
    """pin 与重组之间的竞态消失同样按具体来源归属，并只重新固定健康来源。"""
    repo, healthy = await repository(tmp_path)
    broken_path = tmp_path / "broken.log"
    broken_path.write_bytes(b"broken\n")
    broken = healthy | {"id": "broken", "path": str(broken_path)}
    broken.pop("_id", None)
    await repo.db.files.insert_one(broken)
    original, calls = jobs.pin_hour_sources, 0

    def disappears(sources, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise jobs.SourceReadError("broken", FileNotFoundError("late pin failure"))
        return original(sources, *args, **kwargs)

    monkeypatch.setattr(jobs, "pin_hour_sources", disappears)
    result = await jobs._download(repo, {"id": "pin-race", "files": [healthy, broken], "allowPartial": True})
    assert calls == 2
    assert result["missing"] == ["broken"]
    assert [segment["fileId"] for segment in result["artifactLogSegments"]] == ["file"]


async def test_pin_retry_releases_each_failed_attempt_directory(tmp_path, monkeypatch):
    """连续来源竞态不能把已失败的跨盘 pin 快照留到整个作业结束。"""
    repo, healthy = await repository(tmp_path)
    files = [healthy]
    for identifier in ("broken-first", "broken-second"):
        path = tmp_path / f"{identifier}.log"
        path.write_bytes(b"broken\n")
        broken = healthy | {"id": identifier, "path": str(path)}
        broken.pop("_id", None)
        await repo.db.files.insert_one(broken)
        files.append(broken)
    original, calls = jobs.pin_hour_sources, 0

    def disappears_twice(sources, directory, **kwargs):
        nonlocal calls
        calls += 1
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "large-snapshot.tar.gz").write_bytes(b"reserved")
        if calls == 1:
            raise jobs.SourceReadError("broken-first", FileNotFoundError("first pin failure"))
        if calls == 2:
            assert not directory.with_name("pinned-0").exists()
            raise jobs.SourceReadError("broken-second", FileNotFoundError("second pin failure"))
        assert not directory.with_name("pinned-1").exists()
        return original(sources, directory, **kwargs)

    monkeypatch.setattr(jobs, "pin_hour_sources", disappears_twice)
    result = await jobs._download(repo, {"id": "pin-retry-cleanup", "files": files, "allowPartial": True})
    assert calls == 3
    assert result["missing"] == ["broken-first", "broken-second"]
    assert not (tmp_path / "exports" / ".tmp" / "pin-retry-cleanup").exists()


async def test_pin_retry_stops_when_failed_attempt_cleanup_cannot_complete(tmp_path, monkeypatch):
    """失败 pin 的临时副本无法删除时不能继续重试并继续占用共享预留。"""
    repo, file = await repository(tmp_path)
    original_pin, original_rmtree, calls = jobs.pin_hour_sources, jobs.shutil.rmtree, 0

    def disappears(_sources, directory, **_kwargs):
        nonlocal calls
        calls += 1
        directory.mkdir(parents=True, exist_ok=True)
        raise jobs.SourceReadError("file", FileNotFoundError("pin failure"))

    def cleanup(path, *args, **kwargs):
        if path.name == "pinned-0":
            raise OSError("cannot remove failed pin")
        return original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(jobs, "pin_hour_sources", disappears)
    monkeypatch.setattr(jobs.shutil, "rmtree", cleanup)
    with pytest.raises(OSError, match="cannot remove failed pin"):
        await jobs._download(repo, {"id": "pin-cleanup-failure", "files": [file], "allowPartial": True})
    assert calls == 1
    monkeypatch.setattr(jobs, "pin_hour_sources", original_pin)


async def test_zip_overhead_failure_removes_output_and_releases_reservation(tmp_path, monkeypatch):
    """正文总量未超限但 ZIP 目录超限时，整个下载失败并回收所有作业产物。"""
    repo, _ = await repository(tmp_path)
    files = []
    total = 0
    for number in range(2):
        path = tmp_path / f"hour-{number}.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            member = tarfile.TarInfo("part-000001.log")
            member.size = 1
            archive.addfile(member, io.BytesIO(b"a"))
        file = {"id": f"hour-{number}", "nodeId": "node", "status": "READY", "bytes": 1,
                "path": str(path), "hour": f"2026-09-08T0{number}:00:00+00:00",
                "archiveGroupId": f"group-{number}", "archiveMember": "part-000001.log"}
        await repo.db.files.insert_one(file)
        files.append(file)
        total += path.stat().st_size
    monkeypatch.setattr(jobs, "OUTPUT_LIMIT", total + 1)
    job = {"id": "zip-limit", "files": files}
    with pytest.raises(ValueError, match="export output"):
        await jobs._download(repo, job)
    assert not (tmp_path / "exports" / job["id"]).exists()
    assert not (tmp_path / "exports" / ".tmp" / job["id"]).exists()
    assert job["id"] not in jobs._temp_reservations


async def test_search_reserves_space_before_creating_snapshot(tmp_path, monkeypatch):
    """搜索与下载共用准入配额，空间不足时不能先写入快照。"""
    repo, file = await repository(tmp_path)
    monkeypatch.setattr(jobs, "TEMP_LIMIT", 10)
    monkeypatch.setattr(jobs, "SEARCH_SNAPSHOT_LIMIT", 8, raising=False)
    jobs._temp_reservations["other-download"] = 3
    job = {"id": "quota-search", "keyword": "needle", "files": [file],
           "start": "2026-09-08T00:00:00+00:00", "end": "2026-09-10T00:00:00+00:00"}
    try:
        with pytest.raises(ValueError, match="temporary export storage"):
            await jobs._search(repo, job)
        assert not (tmp_path / "exports" / ".tmp" / job["id"]).exists()
        assert job["id"] not in jobs._temp_reservations
    finally:
        jobs._temp_reservations.pop("other-download", None)


async def test_search_oversized_snapshot_cleans_files_and_reservation(tmp_path, monkeypatch):
    """压缩输出越界时必须失败并回收文件和搜索预留。"""
    repo, file = await repository(tmp_path)
    monkeypatch.setattr(jobs, "SEARCH_SNAPSHOT_LIMIT", 32, raising=False)
    job = {"id": "oversized-search", "keyword": "needle", "files": [file],
           "start": "2026-09-08T00:00:00+00:00", "end": "2026-09-10T00:00:00+00:00"}
    with pytest.raises(ValueError, match="snapshot storage limit"):
        await jobs._search(repo, job)
    assert not (tmp_path / "exports" / ".tmp" / job["id"]).exists()
    assert job["id"] not in jobs._temp_reservations


def test_archive_cancellation_waits_for_snapshot_thread_before_returning(tmp_path, monkeypatch):
    """取消快照时不得让后台线程继续向已经开始回收的临时目录写入。"""
    async def scenario():
        repo, file = await repository(tmp_path)
        entered, release = threading.Event(), threading.Event()

        def snapshot(_source, target, *_args, **_kwargs):
            entered.set()
            release.wait()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"snapshot")

        monkeypatch.setattr(jobs, "snapshot", snapshot)
        task = asyncio.create_task(jobs._archive(repo, file.copy(), tmp_path / "scratch", include_index=True))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_search_cancellation_signals_thread_and_waits_before_removing_scratch(tmp_path, monkeypatch):
    """搜索取消先通知工作线程，再等待线程退出后清理搜索快照目录。"""
    async def scenario():
        repo, file = await repository(tmp_path)
        entered, release, saw_cancelled, thread_exited = (threading.Event() for _ in range(4))
        cleanup_started = threading.Event()
        cleanup_after_thread = []
        job = {
            "id": "search",
            "kind": "SEARCH",
            "status": "RUNNING",
            "actor": "tester",
            "keyword": "needle",
            "start": datetime(2026, 9, 8, tzinfo=UTC).isoformat(),
            "end": datetime(2026, 9, 10, tzinfo=UTC).isoformat(),
            "files": [file.copy()],
        }
        await repo.db.jobs.insert_one(job)

        async def archive(*_args, **_kwargs):
            return tmp_path / "archive.tar.gz", True

        def search_limited(_path, _scanner, _file, _limit, _text_limit, cancelled, _archive_member=None):
            entered.set()
            release.wait()
            if cancelled():
                saw_cancelled.set()
            thread_exited.set()
            return [], 0, False

        original_rmtree = jobs.shutil.rmtree

        def rmtree(path, *args, **kwargs):
            cleanup_started.set()
            cleanup_after_thread.append(thread_exited.is_set())
            return original_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(jobs, "_archive", archive)
        monkeypatch.setattr(jobs, "_search_limited", search_limited)
        monkeypatch.setattr(jobs.shutil, "rmtree", rmtree)
        task = asyncio.create_task(jobs._search(repo, job))
        scratch = tmp_path / "exports" / ".tmp" / job["id"]
        cleanup_before_release = False
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            task.cancel()
            cleanup_before_release = await asyncio.to_thread(cleanup_started.wait, .05)
            if not cleanup_before_release:
                assert not task.done()
                assert scratch.is_dir()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not cleanup_before_release
        assert saw_cancelled.is_set()
        assert cleanup_after_thread == [True]
        assert not scratch.exists()
        assert job["id"] not in jobs._temp_reservations

    asyncio.run(scenario())


async def test_search_discards_each_temporary_snapshot_before_next_file(tmp_path, monkeypatch):
    """历史范围扩大时不能把全部搜索快照一直保留到整项作业结束。"""
    repo, file = await repository(tmp_path)
    previous = []

    async def archive(_repo, _file, scratch, **_kwargs):
        assert all(not path.exists() for path in previous)
        path = scratch / f"snapshot-{len(previous)}.tar.gz"
        path.write_bytes(b"temporary")
        previous.append(path)
        return path, True

    monkeypatch.setattr(jobs, "_archive", archive)
    monkeypatch.setattr(jobs, "_search_limited", lambda *_args: ([], 0, False))
    job = {"id": "sequential", "files": [file.copy(), file.copy()], "keyword": "needle",
        "start": "2026-09-08T00:00:00+00:00", "end": "2026-09-10T00:00:00+00:00"}
    assert (await jobs._search(repo, job))["results"] == []
    assert len(previous) == 2 and all(not path.exists() for path in previous)


async def test_download_cancel_keeps_reservation_until_snapshot_exits(tmp_path, monkeypatch):
    """下载取消后的快照线程不能绕过临时目录清理或提前释放并发配额。"""
    repo, file = await repository(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def snapshot(_source, target, *_args, **_kwargs):
        entered.set()
        release.wait()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"late snapshot")

    monkeypatch.setattr(jobs, "snapshot", snapshot)
    job = {"id": "download-cancel", "files": [file.copy()]}
    task = asyncio.create_task(jobs._download(repo, job))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and job["id"] in jobs._temp_reservations
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert job["id"] not in jobs._temp_reservations
    assert not (tmp_path / "exports" / ".tmp" / job["id"]).exists()
    assert not (tmp_path / "exports" / job["id"]).exists()


async def test_finished_cleanup_releases_reservation_without_waiting_for_admission_scan(monkeypatch):
    """释放已清理空间只需移除事件循环中的条目，不应被新作业的扫描锁阻塞。"""
    lock = asyncio.Lock()
    monkeypatch.setattr(jobs, "_temp_reservation_lock", lock)
    monkeypatch.setattr(jobs, "_temp_reservations", {"finished": 10})
    async with lock:
        await asyncio.wait_for(jobs._release_temp("finished"), .1)
    assert jobs._temp_reservations == {}
