"""验证真实下载作业对完整小时包的直接复用、历史回退和损坏隔离。"""

import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.logs import download_stages, hour_download, jobs
from camera_logs.logs.compression import publish_hour_archive
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


def _published(root, hour):
    """使用生产发布器生成有两片和外部索引的完整归档。"""
    directory = root / str(hour)
    directory.mkdir()
    target = directory / "hour.tar.gz"
    stamp = f"2026-12-01T{hour:02d}:00:00+00:00"
    segments = []
    for number in (1, 2):
        raw = f"hour-{hour} part-{number}\n".encode() * 100
        log = directory / f"task-192.0.2.1-unknown-time-part-{number:06d}.log"
        index = log.with_suffix(".index.jsonl")
        log.write_bytes(raw)
        index.write_bytes(b"")
        segments.append({
            "taskId": "task", "runId": "run", "sessionId": "session", "hourStart": stamp,
            "logPath": str(log), "sourceLogName": log.name,
            "logName": hour_download.segment_name_from_source(log.name, stamp, stamp),
            "firstReceivedAt": stamp, "lastReceivedAt": stamp, "firstSequence": number, "lastSequence": number,
            "rawSize": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
            "indexName": index.name, "indexBytes": 0, "indexSha256": hashlib.sha256(b"").hexdigest(),
        })
    publish_hour_archive(segments, target, create_index=False)
    files = [{
        "id": f"{hour}-{n}", "nodeId": "node", "status": "READY", "hour": stamp,
        "archiveGroupId": str(hour), "archiveMember": segment["logName"], "path": str(target),
        "bytes": segment["rawSize"], "sha256": segment["sha256"], "segmentNumber": n,
        "archiveBytes": target.stat().st_size, "indexPath": str(directory / segment["indexName"]),
    } for n, segment in enumerate(segments, 1)]
    return target, files


@pytest.mark.parametrize("cross_disk", [True, False])
@pytest.mark.parametrize("legacy", [True, False, "no_metadata"])
async def test_two_hours_store_exact_archives_without_index_io(tmp_path, monkeypatch, cross_disk, legacy):
    """完整包只打包原始压缩字节。历史包只扫描一次，新包绝不打开解压器。"""
    repo = Repository(AsyncMongoMockClient().db, Settings(
        _env_file=None, log_root=tmp_path, node_id="node", encryption_key=Fernet.generate_key().decode()))
    job = {"id": "two", "files": [], "kind": "DOWNLOAD"}
    archives = []
    for hour in (1, 2):
        path, files = _published(tmp_path, hour)
        if legacy:
            metadata = Path(str(path) + ".metadata.json")
            doc = json.loads(metadata.read_text())
            del doc["archiveSha256"], doc["archiveBytes"]
            metadata.write_text(json.dumps(doc))
            if legacy == "no_metadata":
                metadata.unlink()
        archives.append(path.read_bytes())
        job["files"].extend(files)
        await repo.db.files.insert_many(files)

    def forbidden(*args, **kwargs):
        pytest.fail("完整下载不得解包重组或读取旁路索引")

    def cross(*args):
        raise OSError("synthetic EXDEV")

    if cross_disk:
        monkeypatch.setattr(hour_download.os, "link", cross)
    monkeypatch.setattr(jobs, "write_hour_archive", forbidden)
    monkeypatch.setattr(jobs, "pin_rebuild_index", forbidden)
    monkeypatch.setattr(hour_download, "snapshot", forbidden)
    if not legacy:
        monkeypatch.setattr(download_stages.gzip, "GzipFile", forbidden)
    result = await jobs._download(repo, job)
    with zipfile.ZipFile(io.BytesIO(Path(result["resultPath"]).read_bytes())) as output:
        assert [item.compress_type for item in output.infolist()] == [zipfile.ZIP_STORED] * 2
        assert [output.read(item) for item in output.infolist()] == archives
    assert not (tmp_path / "exports" / ".tmp" / "two").exists()


async def test_mismatched_compressed_digest_cannot_publish(tmp_path):
    """即便压缩包大小相同，发布摘要不一致时也不能生成制品。"""
    path, files = _published(tmp_path, 1)
    metadata = Path(str(path) + ".metadata.json")
    doc = json.loads(metadata.read_text())
    doc["archiveSha256"] = "0" * 64
    metadata.write_text(json.dumps(doc))
    repo = Repository(AsyncMongoMockClient().db, Settings(
        _env_file=None, log_root=tmp_path, node_id="node", encryption_key=Fernet.generate_key().decode()))
    await repo.db.files.insert_many(files)
    with pytest.raises(FileNotFoundError, match="unavailable"):
        await jobs._download(repo, {"id": "bad", "files": files, "kind": "DOWNLOAD"})
    assert not (tmp_path / "exports" / "bad").exists()
    assert not (tmp_path / "exports" / ".tmp" / "bad").exists()


async def test_missing_manifest_never_exports_extra_or_corrupt_members(tmp_path):
    """无清单时按真实内容确认范围，部分选择不可直接带走其它分卷。"""
    path, files = _published(tmp_path, 1)
    Path(str(path) + ".metadata.json").unlink()
    repo = Repository(AsyncMongoMockClient().db, Settings(
        _env_file=None, log_root=tmp_path, node_id="node", encryption_key=Fernet.generate_key().decode()))
    await repo.db.files.insert_many(files)
    result = await jobs._download(repo, {"id": "partial", "files": files[:1], "kind": "DOWNLOAD"})
    with hour_download.tarfile.open(result["resultPath"], "r:gz") as bundle:
        assert len(bundle.getmembers()) == 1
        assert hashlib.sha256(bundle.extractfile(bundle.getmembers()[0]).read()).hexdigest() == files[0]["sha256"]
    files[1]["sha256"] = "0" * 64
    await repo.db.files.update_one({"id": files[1]["id"]}, {"$set": {"sha256": files[1]["sha256"]}})
    with pytest.raises(FileNotFoundError, match="unavailable"):
        await jobs._download(repo, {"id": "invalid", "files": files, "kind": "DOWNLOAD"})
    assert not (tmp_path / "exports" / "invalid").exists()
