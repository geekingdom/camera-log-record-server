"""无健康接入节点时拒绝所有创建入口，已有记录和幂等重放保持可用。"""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from camera_logs.common.config import Settings
from camera_logs.common.database import now
from camera_logs.main import create_app
from camera_logs.users.write_gate import serialize_creation
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

RESOURCE = {"kind": "HIKVISION_NETWORK", "ip": "192.0.2.10", "username": "admin", "password": "test"}
AVAILABILITY = "/api/v1/admission/availability"


@pytest.fixture
def isolated(tmp_path):
    """显式空集群，独立于各业务测试的正常准入数据。"""
    settings = Settings(bootstrap_token="admission", encryption_key=Fernet.generate_key().decode(),
                        log_root=tmp_path, start_background=False)
    with TestClient(create_app(settings, AsyncMongoMockClient().admission)) as client:
        client.headers["Authorization"] = "Bearer admission"
        yield client


def post(client, endpoint, key, body):
    return client.post("/api/v1/" + endpoint, headers={"Idempotency-Key": key}, json=body)


def add_node(client, **overrides):
    client.portal.call(client.app.state.repo.db.nodes.insert_one, {
        "id": "a", "heartbeat": now(), "diskPercent": 10, "accepting": True, "capacity": 2, **overrides,
    })


def test_empty_cluster_create_and_replay(isolated, monkeypatch):
    client = isolated
    db = client.app.state.repo.db
    calls = []

    async def verify(**kwargs):
        calls.append(kwargs["ip"])
        return {"model": "DS", "subSerialNumber": "SN", "softwareVersion": "V5"}

    monkeypatch.setattr("camera_logs.resources.api.authenticate_network_resource", verify)
    assert not client.get(AVAILABILITY).json()["available"]
    assert post(client, "resources", "one", RESOURCE).status_code == 409
    assert post(client, "resources/batch", "many", {"items": [RESOURCE]}).status_code == 409
    assert not calls
    add_node(client)
    assert client.get(AVAILABILITY).json() == {"available": True, "reason": ""}
    created = post(client, "resources", "one", RESOURCE)
    assert created.status_code == 201, created.text
    task = {"name": "test", "resourceId": created.json()["id"], "protocol": "SSH",
            "ip": RESOURCE["ip"], "port": 22, "username": "admin", "password": "test"}
    saved = post(client, "tasks", "task", task)
    assert saved.status_code == 201, saved.text
    client.portal.call(db.node_configs.insert_one, {"id": "a", "accepting": False})
    assert not client.get(AVAILABILITY).json()["available"]
    for auto in (True, False):
        assert post(client, "tasks", "new", task | {"autoStart": auto}).status_code == 409
    assert post(client, "tasks", "task", task).json()["id"] == saved.json()["id"]
    assert post(client, "resources", "one", RESOURCE).json()["id"] == created.json()["id"]
    assert client.portal.call(db.tasks.count_documents, {}) == 1
    assert client.portal.call(db.operations.count_documents, {}) == 0
    assert calls == [RESOURCE["ip"]]


@pytest.mark.parametrize("changes", [{"accepting": False}, {"diskPercent": 90}, {"isolated": True},
                                    {"configurationMismatch": True}, {"capacity": 0}, {"expired": True}])
def test_node_ineligible(isolated, changes):
    if changes.get("expired"):
        changes = {"heartbeat": now() - timedelta(seconds=30)}
    add_node(isolated, **changes)
    assert not isolated.get(AVAILABILITY).json()["available"]
    assert post(isolated, "resources", "one", RESOURCE).status_code == 409


def test_capacity_and_dedicated_routing(isolated):
    add_node(isolated, capacity=1)
    db = isolated.app.state.repo.db
    isolated.portal.call(db.node_configs.insert_one, {
        "id": "a", "isGeneralNode": False, "resourceNetworks": ["198.51.100.0/24"],
    })
    assert isolated.get(AVAILABILITY).json()["available"]
    assert post(isolated, "resources", "one", RESOURCE).status_code == 409
    isolated.portal.call(db.tasks.insert_one, {"id": "active", "nodeId": "a"})
    assert not isolated.get(AVAILABILITY).json()["available"]


def test_admission_rechecked_after_device_authentication(isolated, monkeypatch):
    """设备认证期间停用唯一节点，不能凭先前成功的预检写入资源或幂等记录。"""
    add_node(isolated)
    db = isolated.app.state.repo.db

    async def disable(**_kwargs):
        await db.node_configs.insert_one({"id": "a", "accepting": False})
        return {"model": "DS", "subSerialNumber": "SN", "softwareVersion": "V5"}

    monkeypatch.setattr("camera_logs.resources.api.authenticate_network_resource", disable)
    assert post(isolated, "resources", "delayed", RESOURCE).status_code == 409
    assert not isolated.portal.call(db.resources.find_one, {"ip": RESOURCE["ip"]})
    assert not isolated.portal.call(db.idempotency.find_one, {"key": "delayed"})


def test_cluster_capacity_and_task_nfs(isolated):
    """有心跳的节点也可能因集群已满或无法提供所需 NFS 而不能接收新任务。"""
    add_node(isolated)
    db = isolated.app.state.repo.db
    isolated.portal.call(db.resources.insert_one, {
        **RESOURCE, "id": "core", "enableCoredumpMonitor": True, "healthStatus": "ONLINE", "authenticatedAt": now(),
    })
    body = {"name": "core", "resourceId": "core", "protocol": "SSH", "ip": RESOURCE["ip"],
            "port": 22, "username": "admin", "password": "test"}
    denied = post(isolated, "tasks", "needs-nfs", body)
    assert denied.status_code == 409 and "NFS" in denied.text
    isolated.portal.call(db.platform_settings.update_one, {"id": "platform"}, {"$set": {"clusterCapacity": 1}}, True)
    isolated.portal.call(db.tasks.insert_one, {"id": "other", "nodeId": "b"})
    assert "容量" in isolated.get(AVAILABILITY).json()["reason"]


async def test_same_account_creation_serialization_and_cancellation():
    """同账号提交顺序执行，取消中间等待者不会卡住后续请求或阻塞其他账号。"""
    repo = SimpleNamespace()
    entered = []

    async def create(actor, index):
        async with serialize_creation(repo, actor):
            entered.append(index)

    async with asyncio.timeout(2):
        async with serialize_creation(repo, "a"):
            first = asyncio.create_task(create("a", 1))
            cancelled = asyncio.create_task(create("a", 2))
            last = asyncio.create_task(create("a", 3))
            await asyncio.sleep(0)
            await create("b", 4)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            assert entered == [4]
        await asyncio.gather(first, last)
    assert entered == [4, 1, 3]
    assert not repo._creation_locks
