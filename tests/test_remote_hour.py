"""远端完整小时原包下载的发布证据与回退边界。"""
import asyncio
import hashlib
import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.logs.archive_access import gzip_tar_writer
from camera_logs.logs.naming import segment_name_from_source
from camera_logs.logs.remote_hour import complete_hour_fingerprint, fetch_complete_hour
from camera_logs.node.files import install_node_routes
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient


def _files(payload: bytes) -> list[dict]:
    """构造一个具备全局连续分卷号的冻结完整小时。"""
    received = "2026-12-08T00:00:00+00:00"
    source = "task-192.0.2.1-unknown-time-part-000001.log"
    return [{"id": "first", "nodeId": "remote", "status": "READY", "archiveGroupId": "hour",
             "archiveMember": segment_name_from_source(source, received, received), "bytes": len(payload),
             "sha256": hashlib.sha256(payload).hexdigest(), "taskId": "task", "hour": "2026-12-08T00:00:00+00:00",
             "segmentNumber": 1, "firstReceivedAt": received}]


def _archive(path: Path, files: list[dict], payload: bytes) -> None:
    """生成不带 FNAME 的归档，模拟已原子发布的远端物理包。"""
    with path.open("wb") as output, gzip_tar_writer(output) as bundle:
        info = tarfile.TarInfo(files[0]["archiveMember"])
        info.size = len(payload)
        bundle.addfile(info, io.BytesIO(payload))


@pytest.mark.asyncio
async def test_fetch_complete_hour_streams_one_proven_remote_package(tmp_path, monkeypatch):
    """摘要绑定的单次请求保留原压缩字节，且不会解开 tar 成员。"""
    from camera_logs.logs import remote_hour

    payload, archive = b"complete remote hour\n", tmp_path / "source.tar.gz"
    files = _files(payload)
    _archive(archive, files, payload)
    fingerprint = complete_hour_fingerprint(files, 1024)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()

    def respond(request):
        assert request.url.params == httpx.QueryParams({"completeHour": "v2"})
        assert request.headers["x-camera-complete-hour-members-sha256"] == fingerprint
        return httpx.Response(200, content=archive.read_bytes(), headers={
            "X-Camera-Complete-Hour-Members-Sha256": fingerprint,
            "X-Camera-Archive-Sha256": digest,
            "X-Camera-Archive-Bytes": str(archive.stat().st_size),
        })

    real_client = httpx.AsyncClient
    monkeypatch.setattr(remote_hour.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(respond), **kwargs))
    repo = SimpleNamespace(settings=SimpleNamespace(node_id="local", internal_token="secret"),
                           get=AsyncMock(return_value={"url": "http://remote.test"}))
    target = tmp_path / "target.tar.gz"

    assert await fetch_complete_hour(repo, files, target, 1024, 4096)
    assert target.read_bytes() == archive.read_bytes()
    assert repo.get.await_count == 1


@pytest.mark.asyncio
async def test_fetch_complete_hour_rejects_missing_proof_and_cleans_target(tmp_path, monkeypatch):
    """旧节点或响应证明缺失只触发既有逐分卷回退，不遗留半包。"""
    from camera_logs.logs import remote_hour

    files, target = _files(b"body"), tmp_path / "partial.tar.gz"
    target.write_bytes(b"previous partial")
    real_client = httpx.AsyncClient
    monkeypatch.setattr(remote_hour.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, content=b"not a proof")), **kwargs))
    repo = SimpleNamespace(settings=SimpleNamespace(node_id="local", internal_token="secret"),
                           get=AsyncMock(return_value={"url": "http://remote.test"}))

    assert not await fetch_complete_hour(repo, files, target, 1024, 4096)
    assert not target.exists()


@pytest.mark.asyncio
async def test_fetch_complete_hour_propagates_cancellation_and_cleans_target(tmp_path, monkeypatch):
    """作业取消不得被降级为普通回退，半包仍必须由本函数回收。"""
    from camera_logs.logs import remote_hour

    files, target, entered = _files(b"body"), tmp_path / "cancelled.tar.gz", asyncio.Event()
    fingerprint = complete_hour_fingerprint(files, 1024)

    class Waiting(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await asyncio.Event().wait()
            yield b"body"

    real_client = httpx.AsyncClient
    monkeypatch.setattr(remote_hour.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, stream=Waiting(), headers={
            "X-Camera-Complete-Hour-Members-Sha256": fingerprint,
            "X-Camera-Archive-Sha256": hashlib.sha256(b"body").hexdigest(),
            "X-Camera-Archive-Bytes": "4",
        })), **kwargs))
    repo = SimpleNamespace(settings=SimpleNamespace(node_id="local", internal_token="secret"),
                           get=AsyncMock(return_value={"url": "http://remote.test"}))
    task = asyncio.create_task(fetch_complete_hour(repo, files, target, 1024, 4096))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not target.exists()


def test_node_complete_hour_endpoint_binds_metadata_v2_without_exposing_members(tmp_path):
    """节点只返还压缩证明和不透明摘要；v2 元数据正文不成为内部接口负担。"""
    payload, path = b"node package\n", tmp_path / "hour.tar.gz"
    record = _files(payload)[0] | {"nodeId": "node"}
    _archive(path, [record], payload)
    metadata = {"formatVersion": 2, "archiveSha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "archiveBytes": path.stat().st_size,
                "members": [{"logName": record["archiveMember"], "sourceLogName": "task-192.0.2.1-unknown-time-part-000001.log",
                             "firstReceivedAt": "2026-12-08T00:00:00+00:00",
                             "lastReceivedAt": "2026-12-08T00:00:00+00:00",
                             "rawSize": len(payload), "sha256": record["sha256"]}]}
    Path(str(path) + ".metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    settings = Settings(encryption_key=Fernet.generate_key().decode(), internal_token="node-secret",
                        log_root=tmp_path, node_id="node")
    repo = Repository(AsyncMongoMockClient().db, settings)
    asyncio.run(repo.db.files.insert_one(record | {"path": str(path)}))
    app = FastAPI()
    install_node_routes(app, repo, SimpleNamespace(log_root=tmp_path, active={}))
    fingerprint = complete_hour_fingerprint([record], 10 * 1024 * 1024)

    with TestClient(app) as client:
        response = client.get("/internal/archive/first?completeHour=v2", headers={
            "Authorization": "Bearer node-secret", "X-Camera-Complete-Hour-Members-Sha256": fingerprint,
        })
    assert response.status_code == 200
    assert response.content == path.read_bytes()
    assert response.headers["x-camera-complete-hour-members-sha256"] == fingerprint
    assert response.headers["x-camera-archive-sha256"] == metadata["archiveSha256"]
    assert "unknown-time-part" not in response.headers.values()
