"""管理员触发 Worker 重启的实例围栏与受控恢复状态测试。"""


import pytest
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.node.worker_restart import (
    RESTART_ACCEPTED,
    RESTART_COMPLETED,
    RESTART_STARTING,
    accept_restart_request,
    public_restart_request,
)
from camera_logs.node.worker_supervisor import child_environment
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


@pytest.mark.asyncio
async def test_only_the_target_worker_instance_can_accept_restart(tmp_path):
    """迟到控制消息不能由同节点的新实例接收。"""
    repository = Repository(AsyncMongoMockClient().db, Settings(
        encryption_key=Fernet.generate_key().decode(), log_root=tmp_path,
    ))
    await repository.initialize()
    await repository.db.worker_restart_requests.insert_one({
        "id": "restart-1", "nodeId": repository.settings.node_id,
        "targetWorkerInstanceId": "old-instance", "status": "PENDING",
    })

    assert not await accept_restart_request(repository, "restart-1", "new-instance")
    assert (await repository.db.worker_restart_requests.find_one({"id": "restart-1"}))["status"] == "PENDING"

    assert await accept_restart_request(repository, "restart-1", "old-instance")
    assert (await repository.db.worker_restart_requests.find_one({"id": "restart-1"}))["status"] == RESTART_ACCEPTED


def test_restart_response_never_discloses_worker_instance_and_only_completed_is_success():
    """HTTP 受理和旧子进程退出均不能伪报为完成。"""
    accepted = public_restart_request({
        "id": "restart-1", "nodeId": "node-1", "targetWorkerInstanceId": "secret",
        "status": RESTART_ACCEPTED,
    })
    starting = public_restart_request({"id": "restart-1", "nodeId": "node-1", "status": RESTART_STARTING})
    completed = public_restart_request({"id": "restart-1", "nodeId": "node-1", "status": RESTART_COMPLETED})

    assert accepted == {"requestId": "restart-1", "nodeId": "node-1", "status": RESTART_ACCEPTED,
                        "error": None, "updatedAt": None}
    assert starting["status"] == RESTART_STARTING
    assert completed["status"] == RESTART_COMPLETED
    assert "targetWorkerInstanceId" not in accepted


def test_supervisor_child_keeps_worker_service_effective_environment(monkeypatch):
    """Docker/.env.worker 已注入的 Worker 配置只能原样继承，不能借重启改成 API 环境。"""
    monkeypatch.setenv("NODE_ID", "worker-three")
    monkeypatch.setenv("NODE_URL", "http://worker-three:18081")
    monkeypatch.setenv("MONGO_URI", "mongodb://worker-replica")
    monkeypatch.setenv("LOG_ROOT", "/mounted/worker-logs")
    monkeypatch.setenv("NFS_ROOT", "/mounted/nfs")
    monkeypatch.setenv("INTERNAL_TOKEN", "worker-only-token")

    environment = child_environment("fresh-instance")

    assert {key: environment[key] for key in ("NODE_ID", "NODE_URL", "MONGO_URI", "LOG_ROOT", "NFS_ROOT", "INTERNAL_TOKEN")} == {
        "NODE_ID": "worker-three", "NODE_URL": "http://worker-three:18081", "MONGO_URI": "mongodb://worker-replica",
        "LOG_ROOT": "/mounted/worker-logs", "NFS_ROOT": "/mounted/nfs", "INTERNAL_TOKEN": "worker-only-token",
    }
    assert environment["CAMERA_LOGS_WORKER_CHILD"] == "1"
    assert environment["CAMERA_LOGS_WORKER_INSTANCE_ID"] == "fresh-instance"
