"""正式 API 回归：任务幂等创建、敏感字段隔离、模板快照和启停契约。"""
import pytest
from camera_logs.common.config import Settings
from camera_logs.common.database import now
from camera_logs.main import create_app
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient


def _fixture_client(tmp_path):
    """创建带固定认证资源的 API 测试库；节点是否预置由调用 fixture 明确选择。"""
    settings = Settings(bootstrap_token="test-admin-token", encryption_key=Fernet.generate_key().decode(),
                        log_root=tmp_path, node_id="test", start_background=False)
    return TestClient(create_app(settings, AsyncMongoMockClient().camera_logs))


def _prepare_client(client, *, add_admission_node: bool):
    """写入各 API 回归共用的认证资源，并按需添加可接入节点。"""
    client.headers["Authorization"] = "Bearer test-admin-token"
    if add_admission_node:
        client.portal.call(client.app.state.repo.db.nodes.insert_one, {
            "id": "test-admission-node", "heartbeat": now(), "accepting": True,
            "diskPercent": 10, "capacity": 200, "capabilities": {"coredumpNfs": True},
        })
    client.portal.call(client.app.state.repo.db.resources.insert_one, {
        "id": "fixture-device", "name": "测试设备", "kind": "HIKVISION_NETWORK",
        "ip": "127.0.0.1", "model": "test-model", "subSerialNumber": "test-serial",
        "authenticatedAt": "2026-09-08T00:00:00Z", "healthStatus": "ONLINE"})


@pytest.fixture
def base_client(tmp_path):
    """不预置采集节点的基础 API fixture，供节点管理与无节点语义专项复用。"""
    with _fixture_client(tmp_path) as result:
        _prepare_client(result, add_admission_node=False)
        yield result


@pytest.fixture
def client(tmp_path):
    """常规 API 创建回归使用的显式可接入节点 fixture。"""
    with _fixture_client(tmp_path) as result:
        _prepare_client(result, add_admission_node=True)
        yield result


@pytest.fixture
def awaitable_mongomock_event_aggregate(client, monkeypatch):
    """将模拟器聚合游标包装为生产 PyMongo 异步接口所需的可等待返回值。"""
    collection_type = type(client.app.state.repo.db.events)
    aggregate = collection_type.aggregate

    async def awaitable_aggregate(self, *args, **kwargs):
        """测试替身只修复调用接口，聚合管道继续由 mongomock 执行。"""
        return aggregate(self, *args, **kwargs)

    monkeypatch.setattr(collection_type, "aggregate", awaitable_aggregate)


def test_task_idempotency_and_password_secrecy(client):
    body = {"name": "camera", "protocol": "SSH", "ip": "127.0.0.1", "port": 22, "username": "root",
            "password": " secret ", "resourceId": "fixture-device"}
    headers = {"Idempotency-Key": "create-task-1"}
    result = client.post("/api/v1/tasks", json=body, headers=headers)
    assert result.status_code == 201, result.text
    task = result.json()
    assert "password" not in task and "passwordEncrypted" not in task
    assert task["hasPassword"]
    stored = client.portal.call(client.app.state.repo.db.tasks.find_one, {"id": task["id"]})
    assert stored["username"] == "root" and client.app.state.repo.decrypt(stored["passwordEncrypted"]) == " secret "
    repeated = client.post("/api/v1/tasks", json=body, headers=headers)
    assert repeated.json()["id"] == task["id"]
    assert client.post("/api/v1/tasks", json=body | {"name": "other"}, headers=headers).status_code == 409
    changed = client.patch(f'/api/v1/tasks/{task["id"]}', json={"version": 1, "name": "changed", "password": ""})
    assert changed.status_code == 200, changed.text
    assert changed.json()["hasPassword"]
    assert client.patch(f'/api/v1/tasks/{task["id"]}', json={"version": 1, "name": "stale"}).status_code == 409


def test_task_creation_reuses_latest_authenticated_resource_credentials_without_returning_them(client, monkeypatch):
    """prepare 后资源凭据变化时，事务必须复制最新密文且公开读模型继续脱敏。"""
    repo = client.app.state.repo
    client.portal.call(repo.db.resources.update_one, {"id": "fixture-device"}, {"$set": {
        "username": "resource-admin", "passwordEncrypted": repo.encrypt("resource-secret"),
        "authenticatedAt": "2026-09-08T00:00:00Z",
    }})
    from camera_logs.tasks import api as task_api

    original_create = task_api.create_task_atomic

    async def create_after_credential_change(repository, user, key, payload, build):
        async def prepare(identifier):
            result = await build(identifier)
            await repository.db.resources.update_one({"id": "fixture-device"}, {"$set": {
                "username": "new-resource-admin", "passwordEncrypted": repository.encrypt("new-resource-secret"),
            }})
            return result
        return await original_create(repository, user, key, payload, prepare)

    monkeypatch.setattr(task_api, "create_task_atomic", create_after_credential_change)
    result = client.post("/api/v1/tasks", headers={"Idempotency-Key": "resource-default"}, json={
        "name": "resource-default", "protocol": "SSH", "ip": "127.0.0.1", "port": 22,
        "resourceId": "fixture-device", "useResourceCredentials": True,
    })
    assert result.status_code == 201, result.text
    task = result.json()
    stored = client.portal.call(repo.db.tasks.find_one, {"id": task["id"]})
    assert stored["username"] == "new-resource-admin" and repo.decrypt(stored["passwordEncrypted"]) == "new-resource-secret"
    assert "useResourceCredentials" not in stored
    assert "password" not in task and "passwordEncrypted" not in task


@pytest.mark.parametrize("health_status", [None, "AUTH_FAILED", "OFFLINE", "ERROR"])
def test_network_task_creation_requires_current_successful_authentication(client, health_status):
    """历史认证时间不能替代当前认证成功；Telnet 串口仍走独立准入路径。"""
    repo = client.app.state.repo
    client.portal.call(repo.db.resources.update_one, {"id": "fixture-device"}, {"$set": {
        "healthStatus": health_status,
        "authenticatedAt": "2026-09-08T00:00:00Z",
    }})
    response = client.post("/api/v1/tasks", headers={"Idempotency-Key": f"current-health-{health_status}"}, json={
        "name": "requires-current-health", "protocol": "SSH", "ip": "127.0.0.1", "port": 22,
        "resourceId": "fixture-device", "username": "root", "password": "secret",
    })
    assert response.status_code == 409
    serial = client.post("/api/v1/tasks", headers={"Idempotency-Key": f"serial-health-{health_status}"}, json={
        "name": "serial-ignores-network-health", "protocol": "TELNET_SERIAL", "ip": "127.0.0.1", "port": 9000,
        "resourceId": "fixture-device",
    })
    assert serial.status_code == 201, serial.text


def test_template_snapshot_and_separate_command_ids(client):
    template = client.post("/api/v1/command-templates", headers={"Idempotency-Key": "tpl"},
        json={"name": "基础", "initialCommands": [{"command": "date"}],
              "scheduledCommands": [{"command": "uptime", "totalExecutions": 2, "intervalSeconds": 1}]}).json()
    tasks = [client.post("/api/v1/tasks", headers={"Idempotency-Key": str(i)}, json={
        "name": str(i), "protocol": "TELNET_SERIAL", "ip": "127.0.0.1", "port": 9000+i,
        "resourceId": "fixture-device",
        "sourceTemplateId": template["id"], "sourceTemplateVersion": template["version"],
        "initialCommands": template["initialCommands"], "scheduledCommands": template["scheduledCommands"]}).json() for i in range(2)]
    assert tasks[0]["scheduledCommands"][0]["id"] != tasks[1]["scheduledCommands"][0]["id"]
    assert client.delete(f'/api/v1/command-templates/{template["id"]}?version=1').status_code == 204
    assert client.get(f'/api/v1/tasks/{tasks[0]["id"]}').json()["initialCommands"][0]["command"] == "date"


def test_auth_and_invalid_commands(client):
    assert client.get("/api/v1/tasks", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.post("/api/v1/tasks", headers={"Idempotency-Key": "bad"},
        json={"name": "bad", "protocol": "SSH", "ip": "x", "port": 0}).status_code == 422


def test_coredump_listing_hides_historical_flag_files_and_exposes_source_stability(client):
    """历史标志文件不参与搜索或分页，采集器观测到的稳定状态仍可供排障读取。"""
    repo = client.app.state.repo
    observed = "2026-09-10T01:02:03+00:00"
    displayed = "2026-09-10T09:02:03+08:00"
    client.portal.call(repo.db.coredump_files.insert_many, [
        {"id": "flag-root", "resourceId": "fixture-device", "nodeId": "test", "name": "coredump_flag.cdf",
         "receivedAt": observed},
        {"id": "flag-none", "resourceId": "fixture-device", "nodeId": "test", "name": "文件(none)/coredump_flag.cdf",
         "receivedAt": observed},
        {"id": "core", "resourceId": "fixture-device", "nodeId": "test", "name": "文件(none)/core-001.gz",
         "receivedAt": observed, "sourceState": "STABLE", "sourceObservedAt": observed,
         "sourceUnchangedSince": observed, "sourceStableAt": observed},
    ])

    response = client.get("/api/v1/resources/fixture-device/coredumps?name=core&pageSize=1")

    assert response.status_code == 200, response.text
    assert response.json() == {
        "items": [{"id": "core", "resourceId": "fixture-device", "nodeId": "test",
                   "name": "文件(none)/core-001.gz", "receivedAt": displayed, "sourceState": "STABLE",
                   "sourceObservedAt": displayed, "sourceUnchangedSince": displayed, "sourceStableAt": displayed}],
        "total": 1, "page": 1, "pageSize": 1,
    }
    assert client.portal.call(repo.db.coredump_files.count_documents, {"name": "coredump_flag.cdf"}) == 1
    assert client.get("/api/v1/resources/fixture-device/coredumps?name=coredump_flag.cdf").json()["total"] == 0


def test_task_list_combines_creator_filters_and_resource_deletion_time(client):
    """任务列表组合筛选创建者和既有条件，只把关联资源的删除时间投影给已删除资源任务。"""
    repo = client.app.state.repo
    client.portal.call(repo.db.resources.insert_one, {
        "id": "deleted-device", "name": "已删除设备", "deletedAt": "2026-09-09T10:00:00Z",
    })
    client.portal.call(repo.db.tasks.insert_many, [
        {"id": "owned-match", "name": "匹配任务", "ip": "192.0.2.10", "resourceId": "deleted-device",
         "createdBy": "owner-a", "status": "STOPPED", "resourceDeleted": True},
        {"id": "owned-other-status", "name": "匹配任务", "ip": "192.0.2.10", "resourceId": "deleted-device",
         "createdBy": "owner-a", "status": "COLLECTING", "resourceDeleted": True},
        {"id": "other-owner-same-filter", "name": "匹配任务", "ip": "192.0.2.10", "resourceId": "deleted-device",
         "createdBy": "owner-b", "status": "STOPPED", "resourceDeleted": True},
        {"id": "other-owner", "name": "匹配任务", "ip": "192.0.2.10", "resourceId": "fixture-device",
         "createdBy": "owner-b", "status": "STOPPED"},
    ])

    response = client.get("/api/v1/tasks?createdBy=owner-a&status=STOPPED&search=%E5%8C%B9%E9%85%8D&resourceId=deleted-device")
    assert response.status_code == 200, response.text
    assert [item["id"] for item in response.json()["items"]] == ["owned-match"]
    assert response.json()["items"][0]["resourceDeletedAt"] == "2026-09-09T18:00:00+08:00"
    owner_b = client.get("/api/v1/tasks?createdBy=owner-b").json()["items"]
    assert "resourceDeletedAt" not in next(item for item in owner_b if item["id"] == "other-owner")


def test_task_list_sorts_full_result_set_and_resource_deletion_time(client):
    """任务表排序在分页前完成，关联资源删除时间也不能退化为当前页内排序。"""
    repo = client.app.state.repo
    client.portal.call(repo.db.resources.insert_many, [
        {"id": "deleted-earlier", "deletedAt": "2026-09-09T09:00:00Z"},
        {"id": "deleted-later", "deletedAt": "2026-09-09T11:00:00Z"},
    ])
    client.portal.call(repo.db.tasks.insert_many, [
        {"id": "task-b", "name": "sort-case-b", "ip": "192.0.2.12", "status": "STOPPED",
         "desiredState": "STOPPED", "createdAt": "2026-09-10T10:00:00Z"},
        {"id": "task-a", "name": "sort-case-b", "ip": "192.0.2.11", "status": "STOPPED",
         "desiredState": "STOPPED", "createdAt": "2026-09-10T10:00:00Z"},
        {"id": "task-c", "name": "sort-case-a", "ip": "192.0.2.13", "status": "STOPPED",
         "desiredState": "STOPPED", "createdAt": "2026-09-10T09:00:00Z"},
        {"id": "deleted-a", "name": "sort-case-d", "resourceId": "deleted-earlier", "resourceDeleted": True},
        {"id": "deleted-b", "name": "sort-case-c", "resourceId": "deleted-later", "resourceDeleted": True},
    ])

    by_name = client.get("/api/v1/tasks?search=sort-case&sortBy=name&sortOrder=asc&pageSize=2")
    by_deleted = client.get("/api/v1/tasks?search=sort-case&sortBy=resourceDeletedAt&sortOrder=desc&pageSize=2")
    default = client.get("/api/v1/tasks?search=sort-case&pageSize=3")

    assert by_name.status_code == by_deleted.status_code == default.status_code == 200
    assert [item["id"] for item in by_name.json()["items"]] == ["task-c", "task-a"]
    assert [item["id"] for item in by_deleted.json()["items"]] == ["deleted-b", "deleted-a"]
    assert [item["id"] for item in default.json()["items"]] == ["task-a", "task-b", "task-c"]
    assert client.get("/api/v1/tasks?sortBy=name").status_code == 422
    assert client.get("/api/v1/tasks?sortBy=unknown&sortOrder=asc").status_code == 422


def test_stop_idempotence_and_start_endpoints(client):
    task = client.post("/api/v1/tasks", headers={"Idempotency-Key": "serial"},
        json={"name": "serial", "protocol": "TELNET_SERIAL", "ip": "127.0.0.1", "port": 9900,
              "resourceId": "fixture-device"}).json()
    for _ in range(2):
        result = client.post(f'/api/v1/tasks/{task["id"]}/stop')
        assert result.status_code == 202
        assert client.get(f'/api/v1/operations/{result.json()["id"]}').json()["status"] == "SUCCEEDED"


def test_task_archive_revision_stays_private_after_retention(client):
    """归档清理更新任务并发版本后，已有任务的列表、详情和编辑仍须通过严格响应校验。"""
    created = client.post("/api/v1/tasks", headers={"Idempotency-Key": "archive-task"}, json={
        "name": "归档任务", "protocol": "SSH", "ip": "127.0.0.1", "port": 22,
        "username": "root", "password": "fixture", "resourceId": "fixture-device",
    })
    assert created.status_code == 201
    task = created.json()
    tasks = client.app.state.repo.db.tasks
    query = {"id": task["id"]}
    client.portal.call(tasks.update_one, query, {"$inc": {"recordArchiveRevision": 1268}})
    path = f"/api/v1/tasks/{task['id']}"
    listing = client.get("/api/v1/tasks")
    detail = client.get(path)
    changed = client.patch(path, json={"version": task["version"], "name": "归档后编辑"})
    assert listing.status_code == detail.status_code == changed.status_code == 200
    for item in (listing.json()["items"][0], detail.json(), changed.json()):
        assert item["id"] == task["id"]
        assert "recordArchiveRevision" not in item
    assert client.portal.call(tasks.find_one, query)["recordArchiveRevision"] == 1268
