"""重启请求必须原子授权审计、幂等且不因远端响应丢失覆盖已受理状态。"""

from datetime import timedelta

# ruff: noqa: F811 - pytest跨文件fixture作为同名参数使用。
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from camera_logs.common.database import now
from test_api import client  # noqa: F401


def seed_node(client, node_id="restart-node", *, online=True):
    repo = client.app.state.repo
    client.portal.call(repo.db.node_configs.insert_one, {"id": node_id, "deletedAt": None})
    client.portal.call(repo.db.nodes.insert_one, {
        "id": node_id, "workerInstanceId": "instance-1", "url": "http://worker:18081",
        "heartbeat": now() if online else now()-timedelta(minutes=2), "accepting": False,
    })
    return repo


def test_restart_is_audited_idempotent_and_allows_disabled_admission(client, monkeypatch):
    repo = seed_node(client)
    async def accept(*args, **kwargs):
        await repo.db.worker_restart_requests.update_one({"id": kwargs["json"]["requestId"]}, {"$set": {"status": "ACCEPTED"}})
        return SimpleNamespace(status_code=202)
    post = AsyncMock(side_effect=accept)
    monkeypatch.setattr(client.app.state.node_http, "post", post)
    url = "/api/v1/admin/nodes/restart-node/worker-restarts"
    headers = {"Idempotency-Key": "one-restart"}
    first = client.post(url, headers=headers)
    assert first.status_code == 202 and first.json()["status"] == "ACCEPTED"
    repeated = client.post(url, headers=headers)
    assert repeated.json()["requestId"] == first.json()["requestId"] and post.await_count == 1
    assert client.post(url, headers={"Idempotency-Key": "another"}).status_code == 409
    assert client.post(url).status_code == 422
    stored = client.portal.call(repo.db.worker_restart_requests.find_one, {"id": first.json()["requestId"]})
    assert stored["active"] is True and "expiresAt" not in stored
    assert client.portal.call(repo.db.audit.count_documents, {"action": "request_worker_restart"}) == 1
    assert "targetWorkerInstanceId" not in first.json()
    seed_node(client, "another-node")
    assert client.post("/api/v1/admin/nodes/another-node/worker-restarts", headers=headers).status_code == 409



def test_unknown_http_result_keeps_worker_acceptance(client, monkeypatch):
    repo = seed_node(client)
    async def accepted_then_timeout(*args, **kwargs):
        await repo.db.worker_restart_requests.update_one({"id": kwargs["json"]["requestId"]}, {"$set": {"status": "ACCEPTED"}})
        raise httpx.ReadTimeout("response lost")
    monkeypatch.setattr(client.app.state.node_http, "post", AsyncMock(side_effect=accepted_then_timeout))
    response = client.post("/api/v1/admin/nodes/restart-node/worker-restarts", headers={"Idempotency-Key": "unknown"})
    assert response.status_code == 202 and response.json()["status"] == "ACCEPTED"
    assert response.json()["error"] is None


def test_old_worker_rejection_becomes_terminal_and_replay_does_not_restart(client, monkeypatch):
    repo = seed_node(client)
    post = AsyncMock(return_value=SimpleNamespace(status_code=404))
    monkeypatch.setattr(client.app.state.node_http, "post", post)
    url = "/api/v1/admin/nodes/restart-node/worker-restarts"
    response = client.post(url, headers={"Idempotency-Key": "unsupported"})
    assert response.status_code == 202 and response.json()["status"] == "FAILED"
    assert "版本不支持" in response.json()["error"]
    repeated = client.post(url, headers={"Idempotency-Key": "unsupported"})
    assert repeated.json()["requestId"] == response.json()["requestId"] and post.await_count == 1
    stored = client.portal.call(repo.db.worker_restart_requests.find_one, {"id": response.json()["requestId"]})
    assert stored["active"] is False and stored["expiresAt"] > now().replace(tzinfo=None)


def test_offline_node_is_rejected(client, monkeypatch):
    seed_node(client, online=False)
    post = AsyncMock()
    monkeypatch.setattr(client.app.state.node_http, "post", post)
    response = client.post("/api/v1/admin/nodes/restart-node/worker-restarts", headers={"Idempotency-Key": "offline"})
    assert response.status_code == 409 and "离线" in response.text
    post.assert_not_awaited()


def test_restart_routes_require_authentication(client):
    """匿名请求既不能创建重启，也不能读取管理员运维状态。"""
    client.headers.pop("Authorization", None)
    assert client.post("/api/v1/admin/nodes/node/worker-restarts",
                       headers={"Idempotency-Key": "unauthorized"}).status_code == 403
    # 写请求先经过 CSRF 防护；只读请求由登录认证返回 401。
    assert client.post("/api/v1/admin/nodes/node/worker-restarts", headers={
        "Idempotency-Key": "unauthorized", "X-Requested-With": "XMLHttpRequest",
    }).status_code == 401
    assert client.get("/api/v1/admin/nodes/node/worker-restarts/request").status_code == 401


def test_node_status_during_restart_keeps_internal_progress_private(client):
    """排空期间新增内部字段不能破坏节点状态响应合同或泄露控制状态。"""
    repo = seed_node(client)
    private = {"restartShuttingDown": True, "restartDrainAcknowledgedAt": now(),
               "cleanupProgressVersion": 2, "cleanupProgressUpdatedAt": now(),
               "deploymentSupervisorJournal": {"token": "private-proof", "digest": "private-digest"},
               "deploymentContainerRecovery": {"token": "private-container-proof", "expectedInstance": "old"},
               "instanceRecoveryVersion": 4}
    client.portal.call(repo.db.nodes.update_one, {"id": "restart-node"}, {"$set": private})
    response = client.get("/api/v1/nodes")
    assert response.status_code == 200, response.text
    node = next(item for item in response.json()["items"] if item["id"] == "restart-node")
    assert not set(private).intersection(node)
