"""跨节点下载不可用源的预检和执行期公开提示回归。"""
# ruff: noqa: F811

import httpx
import pytest
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.common.models import DownloadCreate
from camera_logs.logs.job_submission import _validate_files, submit_job, unavailable_sources
from camera_logs.logs.jobs import _download, _unavailable_source
from cryptography.fernet import Fernet
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient
from test_api import client  # noqa: F401


def test_default_download_refuses_catalog_gap_with_safe_node_hour_and_file_details():
    """默认不允许部分下载；用户必须在看见受影响节点和小时后明确选择。"""
    body = DownloadCreate(taskId="task", hourIds=["h1", "h2"])
    files = [{"id": "healthy", "nodeId": "node-a", "hour": "h1", "status": "READY", "bytes": 1},
             {"id": "offline", "nodeId": "node-b", "hour": "h2", "status": "DELETED", "bytes": 1}]
    with pytest.raises(HTTPException) as raised:
        _validate_files(files, body, "DOWNLOAD")
    assert raised.value.status_code == 409
    details = raised.value.unavailable
    assert details == [{"nodeId": "node-b", "hour": "h2", "fileId": "offline", "reason": "CATALOG_UNAVAILABLE", "message": "日志片段当前不可用。"}]


def test_partial_download_rejects_when_every_selected_hour_is_unavailable():
    """部分授权不是空制品授权，全部不可用时仍不应创建成功下载。"""
    body = DownloadCreate(taskId="task", hourIds=["h1"], allowPartial=True)
    with pytest.raises(HTTPException, match="均无可用"):
        _validate_files([{"id": "gone", "nodeId": "node-b", "hour": "h1", "status": "DELETED", "bytes": 1}], body, "DOWNLOAD")


def test_execution_failure_maps_timeout_404_and_401_without_remote_url_or_body():
    """实际读取竞态只能公开固定原因，不能传回认证信息或节点地址。"""
    frozen = {"id": "file", "nodeId": "node-a", "hour": "h1"}
    request = httpx.Request("GET", "http://internal.example/secret")
    for error, reason in ((httpx.TimeoutException("secret", request=request), "NODE_TIMEOUT"),
                          (httpx.HTTPStatusError("secret", request=request, response=httpx.Response(404, request=request)), "SOURCE_NOT_FOUND"),
                          (httpx.HTTPStatusError("secret", request=request, response=httpx.Response(401, request=request)), "NODE_UNAUTHORIZED")):
        item = _unavailable_source(frozen, error)
        assert item["reason"] == reason and item["nodeId"] == "node-a"
        assert "internal.example" not in str(item) and "secret" not in str(item)


def test_missing_hour_preflight_keeps_only_safe_hour_identity():
    """没有任何目录记录的小时仍可让界面解释影响范围。"""
    body = DownloadCreate(taskId="task", hourIds=["missing"])
    assert unavailable_sources([], body) == [{"nodeId": None, "hour": "missing", "fileId": None,
                                               "reason": "HOUR_MISSING", "message": "该小时没有可用日志片段。"}]


async def test_partial_submission_preserves_missing_hour_through_execution(tmp_path):
    """没有目录记录的小时必须从提交预检保留到最终部分下载回执。"""
    settings = Settings(encryption_key=Fernet.generate_key().decode(), log_root=tmp_path, node_id="node-a")
    repo = Repository(AsyncMongoMockClient().db, settings)

    async def audit(*_args, **_kwargs):
        return None

    repo.audit = audit
    hour, absent_hour = "2026-11-09T00:00:00+00:00", "2026-11-09T01:00:00+00:00"
    source = tmp_path / "source.log"
    source.write_bytes(b"healthy\n")
    await repo.db.nodes.insert_one({"id": "node-a", "heartbeat": now(), "accepting": False,
                                    "storageAdmission": {"downloadBlocked": False}})
    await repo.db.tasks.insert_one({"id": "task", "name": "任务", "ip": "192.0.2.1", "nodeId": "node-a"})
    await repo.db.files.insert_one({"id": "healthy", "taskId": "task", "nodeId": "node-a", "hour": hour,
                                    "status": "OPEN", "bytes": source.stat().st_size, "path": str(source)})
    submitted = await submit_job(repo, "actor", "missing-hour-key",
                                 DownloadCreate(taskId="task", hourIds=[hour, absent_hour], allowPartial=True), "DOWNLOAD")
    assert submitted["unavailableSources"] == [{"nodeId": None, "hour": absent_hour, "fileId": None,
                                                   "reason": "HOUR_MISSING", "message": "该小时没有可用日志片段。"}]
    result = await _download(repo, submitted)
    assert result["partialExport"] is True
    assert result["unavailableSources"] == submitted["unavailableSources"]
    assert result["missing"] == []


def test_download_api_returns_only_whitelisted_unavailable_details(client):
    """全局 HTTP 处理器必须保留专用安全明细，且不能把目录路径或任意字典出站。"""
    repo = client.app.state.repo
    client.portal.call(repo.db.tasks.insert_one, {"id": "preflight-task", "name": "预检任务", "ip": "192.0.2.9"})
    client.portal.call(repo.db.files.insert_one, {
        "id": "unavailable-file", "taskId": "preflight-task", "nodeId": "node-b", "hour": "h1",
        "status": "BLOCKED", "path": "/private/never-returned", "bytes": 1,
    })
    response = client.post("/api/v1/downloads", headers={"Idempotency-Key": "unavailable-preflight"},
                           json={"taskId": "preflight-task", "hourIds": ["h1"]})
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "UNAVAILABLE_SOURCES"
    assert error["details"] == {"unavailable": [{"nodeId": "node-b", "hour": "h1", "fileId": "unavailable-file",
                                                     "reason": "CATALOG_UNAVAILABLE", "message": "日志片段当前不可用。"}]}
    assert "/private/never-returned" not in response.text


def test_download_status_response_accepts_failed_and_partial_execution_details(client):
    """真实详情路由的失败与部分成功投影均需经过运行时响应模型校验。"""
    repo = client.app.state.repo
    client.portal.call(repo.db.jobs.insert_many, [
        {"id": "failed-download", "kind": "DOWNLOAD", "taskId": "task", "nodeId": "node-a", "status": "FAILED",
         "progress": 40, "createdAt": "2026-11-09T00:00:00+00:00", "unavailableSources": [{"nodeId": "node-b", "hour": "h1", "fileId": "f1", "reason": "NODE_UNAVAILABLE", "message": "采集节点文件暂不可用。"}]},
        {"id": "partial-download", "kind": "DOWNLOAD", "taskId": "task", "nodeId": "node-a", "status": "SUCCEEDED",
         "progress": 100, "createdAt": "2026-11-09T00:00:00+00:00", "partialExport": True,
         "unavailableSources": [{"nodeId": "node-b", "hour": "h1", "fileId": "f1", "reason": "NODE_UNAVAILABLE", "message": "采集节点文件暂不可用。"}]},
    ])
    failed, partial = client.get("/api/v1/downloads/failed-download"), client.get("/api/v1/downloads/partial-download")
    assert failed.status_code == partial.status_code == 200
    assert failed.json()["unavailableSources"][0]["nodeId"] == "node-b"
    assert partial.json()["partialExport"] is True and partial.json()["unavailableSources"][0]["fileId"] == "f1"
