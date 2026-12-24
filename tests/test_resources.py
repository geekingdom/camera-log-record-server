"""设备资源 API 与海康认证探测的隔离回归测试。"""

import asyncio
from datetime import UTC, timedelta
from types import SimpleNamespace

import httpx
import pytest
from camera_logs.common.config import Settings
from camera_logs.common.database import now
from camera_logs.main import create_app
from camera_logs.resources.authentication import MAX_DEVICE_INFO_BYTES, authenticate_network_resource
from camera_logs.resources.lifecycle import (
    reconcile_deleted_resources,
    reconcile_deleted_tasks,
    reconcile_resource_deletion,
)
from camera_logs.tasks.scheduler import schedule_once
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

pytestmark = pytest.mark.usefixtures("mock_claim_transaction")

DEVICE_INFO = """<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<DeviceInfo xmlns=\"http://www.hikvision.com/ver20/XMLSchema\">
  <model>DS-2CD</model>
  <subSerialNumber>ABC123</subSerialNumber>
  <firmwareVersion>V5.7.0</firmwareVersion>
  <firmwareReleasedDate>20240101</firmwareReleasedDate>
</DeviceInfo>"""


@pytest.fixture
def resource_client(tmp_path):
    """创建独立资源 API 数据库，避免任务测试的预置资源影响结果。"""
    settings = Settings(bootstrap_token="resource-admin", encryption_key=Fernet.generate_key().decode(),
                        log_root=tmp_path, node_id="resources", start_background=False)
    with TestClient(create_app(settings, AsyncMongoMockClient().camera_logs)) as result:
        result.headers["Authorization"] = "Bearer resource-admin"
        # 本 fixture 的创建成功断言需要真实准入条件；新建无节点拒绝另由专项测试覆盖。
        result.portal.call(result.app.state.repo.db.nodes.insert_one, {
            "id": "resource-admission-node", "heartbeat": now(), "accepting": True,
            "diskPercent": 10, "capacity": 200, "capabilities": {"coredumpNfs": True},
        })
        yield result


def test_coredump_monitor_status_exposes_only_a_current_resource_lease(resource_client):
    """资源级状态只承认同资源、同运行、同节点且未过期的实际采集 owner。"""
    repo = resource_client.app.state.repo
    stamp = now()
    resource_client.portal.call(repo.db.resources.insert_one, {
        "id": "camera", "name": "大厅相机", "kind": "HIKVISION_NETWORK", "deletedAt": None,
        "healthStatus": "ONLINE", "enableCoredumpMonitor": True, "coredumpLeaseTaskId": "owner", "coredumpLeaseRunId": "run-a",
        "coredumpLeaseGeneration": 4, "coredumpLeaseNodeId": "node-a",
        "coredumpLeaseUntil": stamp + timedelta(seconds=60),
    })
    resource_client.portal.call(repo.db.tasks.insert_one, {
        "id": "owner", "name": "值守采集", "resourceId": "camera", "runId": "run-a", "generation": 4,
        "nodeId": "node-a", "protocol": "SSH", "enableCoredumpMonitor": True,
        "desiredState": "RUNNING", "status": "COLLECTING", "coredumpMountStatus": "MOUNTED",
        "coredumpMountRunId": "run-a", "sessionId": "s", "coredumpMountSessionId": "s", "coredumpCheckedAt": stamp,
    })
    resource_client.portal.call(repo.db.nodes.insert_one, {"id": "node-a", "heartbeat": stamp})

    active = resource_client.get("/api/v1/resources/camera/coredump-monitor")

    assert active.status_code == 200, active.text
    assert active.json() == {
        "active": True, "ownerTask": {"id": "owner", "name": "值守采集"}, "mountStatus": "MOUNTED",
    }

    resource_client.portal.call(repo.db.tasks.update_one, {"id": "owner"}, {"$set": {"status": "RECONNECTING"}})
    inactive = resource_client.get("/api/v1/resources/camera/coredump-monitor")
    assert inactive.json() == {"active": False, "ownerTask": None, "mountStatus": None}


def test_coredump_monitor_status_hides_mount_status_from_an_old_run(resource_client):
    """租约 owner 可有效，但任务上次运行留下的 MOUNTED 不得被当作当前运行状态。"""
    repo = resource_client.app.state.repo
    stamp = now()
    resource_client.portal.call(repo.db.resources.insert_one, {
        "id": "camera", "kind": "HIKVISION_NETWORK", "deletedAt": None, "healthStatus": "ONLINE",
        "enableCoredumpMonitor": True, "coredumpLeaseTaskId": "owner", "coredumpLeaseRunId": "run-current", "coredumpLeaseGeneration": 2,
        "coredumpLeaseNodeId": "node-a", "coredumpLeaseUntil": stamp + timedelta(seconds=60),
    })
    resource_client.portal.call(repo.db.tasks.insert_one, {
        "id": "owner", "name": "当前采集", "resourceId": "camera", "runId": "run-current", "generation": 2,
        "nodeId": "node-a", "protocol": "SSH", "enableCoredumpMonitor": True,
        "desiredState": "RUNNING", "status": "COLLECTING", "coredumpMountStatus": "MOUNTED",
        "coredumpMountRunId": "run-old",
    })
    resource_client.portal.call(repo.db.nodes.insert_one, {"id": "node-a", "heartbeat": stamp})

    result = resource_client.get("/api/v1/resources/camera/coredump-monitor")

    assert result.json() == {
        "active": True, "ownerTask": {"id": "owner", "name": "当前采集"}, "mountStatus": None,
    }


def test_resource_presence_fields_exclude_flag_and_deleted_source(resource_client):
    """列表批量补齐和详情单项读取都按可见 Coredump 语义返回布尔字段。"""
    repo = resource_client.app.state.repo
    resource_client.portal.call(repo.db.resources.insert_many, [
        {"id": "visible", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.81", "deletedAt": None},
        {"id": "flag", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.82", "deletedAt": None},
        {"id": "missing", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.83", "deletedAt": None},
    ])
    resource_client.portal.call(repo.db.coredump_files.insert_many, [
        {"id": "visible-file", "resourceId": "visible", "name": "core.bin"},
        {"id": "flag-file", "resourceId": "flag", "name": "nested/coredump_flag.cdf"},
        {"id": "missing-file", "resourceId": "missing", "name": "gone.bin", "sourcePresent": False},
    ])
    page = resource_client.get("/api/v1/resources?pageSize=10").json()
    values = {item["id"]: item["hasCoredumps"] for item in page["items"]}
    assert values == {"visible": True, "flag": False, "missing": False}
    assert resource_client.get("/api/v1/resources/visible").json()["hasCoredumps"] is True
    assert resource_client.get("/api/v1/resources/flag").json()["hasCoredumps"] is False


def test_resource_presence_filter_pipeline_limits_lookup_to_one_file():
    """MongoMock 不支持 lookup let；结构断言保证真实 Mongo 在分页前执行存在性筛选。"""
    from camera_logs.coredumps.presence import resource_presence_pipeline

    pipeline = resource_presence_pipeline({"deletedAt": None}, page=2, page_size=20, has_coredumps=True)
    lookup = pipeline[1]["$lookup"]
    assert lookup["let"] == {"resourceId": "$id"}
    assert lookup["pipeline"][-2:] == [{"$project": {"_id": 1}}, {"$limit": 1}]
    assert pipeline[2] == {"$set": {"hasCoredumps": {"$gt": [{"$size": "$_coredumpPresence"}, 0]}}}
    assert pipeline[3] == {"$match": {"hasCoredumps": True}}


def test_resource_list_passes_task_sort_to_production_pager(resource_client, monkeypatch):
    """路由只验证排序参数传递；完整 Mongo 排序语义由专用真实库脚本覆盖。"""
    calls = []

    async def page(_db, _query, page, page_size, *, has_coredumps, sort_by, sort_order):
        calls.append((page, page_size, has_coredumps, sort_by, sort_order))
        return {"items": [{"id": "resource-b", "hasCoredumps": False, "taskCount": 2,
                            "activeTaskCount": 0, "unsettledTaskCount": 0}], "total": 2,
                "page": page, "pageSize": page_size}

    monkeypatch.setattr("camera_logs.resources.api.page_resources", page)
    response = resource_client.get("/api/v1/resources?sortBy=tasks&sortOrder=desc&page=2&pageSize=20")

    assert response.status_code == 200
    assert calls == [(2, 20, None, "tasks", "desc")]
    from camera_logs.resources.listing import resource_sort
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        resource_sort("tasks", None)


def test_resource_presence_requires_a_frozen_valid_snapshot_when_source_is_missing():
    """冻结快照是可用副本；RETIRING/DELETING 或空快照引用不能继续显示红点。"""
    from camera_logs.coredumps.presence import visible_coredump_query

    conditions = visible_coredump_query()["$or"]
    assert {"status": "FROZEN", "snapshot.path": {"$exists": True, "$ne": None}} in conditions
    assert {"status": "FROZEN", "snapshot.reservationToken": {"$exists": True, "$ne": None}} in conditions


@pytest.mark.asyncio
async def test_network_authentication_parses_namespaced_hikvision_xml():
    """Digest 成功响应必须解析并返回由设备提供的只读元数据。"""
    requests = []

    async def respond(request):
        requests.append(request)
        assert str(request.url) == "http://192.0.2.8/ISAPI/System/deviceInfo"
        if len(requests) == 1:
            return httpx.Response(401, headers={"WWW-Authenticate": 'Digest realm="camera", nonce="abc", qop="auth"'})
        assert request.headers["Authorization"].startswith("Digest ")
        return httpx.Response(200, text=DEVICE_INFO)

    result = await authenticate_network_resource(
        ip="192.0.2.8", username="admin", password="secret", auth_type="DIGEST",
        transport=httpx.MockTransport(respond),
    )

    assert result == {"model": "DS-2CD", "subSerialNumber": "ABC123", "softwareVersion": "V5.7.0 20240101"}


@pytest.mark.asyncio
async def test_network_authentication_accepts_comments_but_rejects_utf16_entities():
    """注释是正常 XML，而以 UTF-16 编码的实体声明仍必须被安全解析器拒绝。"""
    comment = httpx.MockTransport(lambda _: httpx.Response(200, text=DEVICE_INFO.replace("\n  <model>", "\n  <!-- device -->\n  <model>")))
    result = await authenticate_network_resource(ip="192.0.2.8", username="a", password="b", auth_type="BASIC", transport=comment)
    assert result["model"] == "DS-2CD"

    entity_xml = """<?xml version="1.0" encoding="UTF-16"?>
<!DOCTYPE DeviceInfo [<!ENTITY model "DS-2CD">]>
<DeviceInfo><model>&model;</model><subSerialNumber>SN1</subSerialNumber>
<firmwareVersion>V5</firmwareVersion><firmwareReleasedDate>20240101</firmwareReleasedDate></DeviceInfo>""".encode("utf-16")
    entity = httpx.MockTransport(lambda _: httpx.Response(200, content=entity_xml))
    with pytest.raises(ValueError, match="设备信息格式无效"):
        await authenticate_network_resource(ip="192.0.2.8", username="a", password="b", auth_type="BASIC", transport=entity)


@pytest.mark.asyncio
async def test_network_authentication_brackets_ipv6_url_for_basic_auth():
    """IPv6 字面量访问 ISAPI 时必须生成可解析的方括号 URL。"""
    async def respond(request):
        assert str(request.url) == "http://[2001:db8::8]/ISAPI/System/deviceInfo"
        assert request.headers["Authorization"].startswith("Basic ")
        return httpx.Response(200, text=DEVICE_INFO)

    result = await authenticate_network_resource(
        ip="2001:db8::8", username="admin", password="secret", auth_type="BASIC",
        transport=httpx.MockTransport(respond),
    )

    assert result["subSerialNumber"] == "ABC123"


@pytest.mark.asyncio
async def test_network_authentication_rejects_invalid_xml_and_maps_device_errors():
    """成功状态的非法设备信息和设备端失败都不能被当作已认证。"""
    invalid = httpx.MockTransport(lambda _: httpx.Response(200, text="<DeviceInfo>"))
    with pytest.raises(ValueError, match="设备信息格式无效"):
        await authenticate_network_resource(ip="192.0.2.9", username="a", password="b", auth_type="BASIC", transport=invalid)

    denied = httpx.MockTransport(lambda _: httpx.Response(401))
    with pytest.raises(PermissionError, match="设备凭据错误"):
        await authenticate_network_resource(ip="192.0.2.9", username="a", password="b", auth_type="BASIC", transport=denied)

    unavailable = httpx.MockTransport(lambda _: httpx.Response(503))
    with pytest.raises(RuntimeError, match="设备异常"):
        await authenticate_network_resource(ip="192.0.2.9", username="a", password="b", auth_type="BASIC", transport=unavailable)

    malformed = httpx.MockTransport(lambda _: httpx.Response(200, text="<OtherInfo/>"))
    with pytest.raises(ValueError, match="设备信息格式无效"):
        await authenticate_network_resource(ip="192.0.2.9", username="a", password="b", auth_type="BASIC", transport=malformed)

    missing_serial = httpx.MockTransport(lambda _: httpx.Response(200, text="""
        <DeviceInfo><model>DS-2CD</model><firmwareVersion>V5</firmwareVersion>
        <firmwareReleasedDate>20240101</firmwareReleasedDate></DeviceInfo>"""))
    result = await authenticate_network_resource(ip="192.0.2.9", username="a", password="b", auth_type="BASIC", transport=missing_serial)
    assert result["subSerialNumber"] == ""
    empty_identity = httpx.MockTransport(lambda _: httpx.Response(200, text="""
        <DeviceInfo><model> </model><subSerialNumber/>
        <firmwareVersion>V5</firmwareVersion><firmwareReleasedDate>20240101</firmwareReleasedDate>
        </DeviceInfo>"""))
    result = await authenticate_network_resource(ip="192.0.2.9", username="a", password="b",
                                                 auth_type="BASIC", transport=empty_identity)
    assert result["model"] == result["subSerialNumber"] == ""

    entity = httpx.MockTransport(lambda _: httpx.Response(200, text="<!DOCTYPE foo [<!ENTITY x 'x'>]><DeviceInfo/>"))
    with pytest.raises(ValueError, match="设备信息格式无效"):
        await authenticate_network_resource(ip="192.0.2.9", username="a", password="b", auth_type="BASIC", transport=entity)

    timeout = httpx.MockTransport(lambda _: (_ for _ in ()).throw(httpx.ReadTimeout("slow")))
    with pytest.raises(RuntimeError, match="设备异常"):
        await authenticate_network_resource(ip="192.0.2.9", username="a", password="b", auth_type="BASIC", transport=timeout)

    oversized = httpx.MockTransport(lambda _: httpx.Response(200, content=b"x" * (MAX_DEVICE_INFO_BYTES + 1)))
    with pytest.raises(ValueError, match="设备信息格式无效"):
        await authenticate_network_resource(ip="192.0.2.9", username="a", password="b", auth_type="BASIC", transport=oversized)


def test_resource_authenticate_create_list_and_hide_password(resource_client, monkeypatch):
    """网络设备只有服务端认证成功后才能持久化，公开结果绝不带口令。"""
    calls = 0

    async def verified(**kwargs):
        nonlocal calls
        calls += 1
        assert kwargs["ip"] == "192.0.2.10"
        return {"model": "DS-2CD", "subSerialNumber": "SN1", "softwareVersion": "V5.7"}

    monkeypatch.setattr("camera_logs.resources.api.authenticate_network_resource", verified)
    body = {"name": "大厅摄像机", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.10",
            "username": "admin", "password": "secret", "authType": "DIGEST"}

    preview = resource_client.post("/api/v1/resources/authenticate", json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json() == {"model": "DS-2CD", "subSerialNumber": "SN1", "softwareVersion": "V5.7"}

    assert resource_client.post("/api/v1/resources", json=body).status_code == 422
    created = resource_client.post("/api/v1/resources", json=body, headers={"Idempotency-Key": "resource-create"})
    assert created.status_code == 201, created.text
    resource = created.json()
    assert resource["name"] == "大厅摄像机"
    assert resource["version"] == 1
    assert resource["model"] == "DS-2CD"
    assert resource["healthStatus"] == "ONLINE"
    assert "password" not in resource and "passwordEncrypted" not in resource
    task = resource_client.post("/api/v1/tasks", headers={"Idempotency-Key": "immediate-network-task"}, json={
        "name": "认证后立即采集", "protocol": "SSH", "ip": "192.0.2.10", "port": 22,
        "resourceId": resource["id"], "username": "admin", "password": "secret",
    })
    assert task.status_code == 201, task.text
    repeated = resource_client.post("/api/v1/resources", json=body, headers={"Idempotency-Key": "resource-create"})
    assert repeated.json()["id"] == resource["id"]
    assert calls == 2
    assert resource_client.get(f"/api/v1/resources/{resource['id']}").json()["id"] == resource["id"]
    listed = resource_client.get("/api/v1/resources?search=大厅&kind=HIKVISION_NETWORK").json()
    assert listed["total"] == 1 and listed["items"][0]["id"] == resource["id"]


def test_readding_authenticated_hikvision_resource_keeps_coredump_history(resource_client, monkeypatch):
    """重添同一已认证设备时目录 ID、首次发现和已写发现事件均继续有效。"""
    from camera_logs.common.database import now
    from camera_logs.coredumps.resource_identity import stable_source_key

    repo = resource_client.app.state.repo
    timestamp = now().replace(microsecond=0)
    old_resource = {
        "id": "deleted-camera", "name": "旧相机", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.120",
        "model": "DS-2CD", "subSerialNumber": "SN-120", "deletedAt": timestamp,
    }
    source = {"device": 9, "inode": 12, "size": 4, "mtimeNs": 1, "ctimeNs": 1}
    resource_client.portal.call(repo.db.resources.insert_one, old_resource)
    resource_client.portal.call(repo.db.coredump_files.insert_one, {
        "id": "historic-core", "resourceId": old_resource["id"], "nodeId": "resources",
        "deviceIp": old_resource["ip"], "name": "historic.core", "source": source,
        "sourceKey": "legacy-key", "version": 1, "size": 4, "receivedAt": timestamp,
        "firstSeenAt": timestamp, "sourcePresent": True, "sourceState": "STABLE",
        "sourceStableAt": timestamp, "discoveryEventRecordedAt": timestamp,
    })
    resource_client.portal.call(repo.db.events.insert_one, {
        "id": "coredump-discovered:historic-core", "type": "COREDUMP_DISCOVERED",
        "resourceId": old_resource["id"], "fileId": "historic-core", "createdAt": timestamp,
    })

    async def verified(**_kwargs):
        return {"model": "DS-2CD", "subSerialNumber": "SN-120", "softwareVersion": "V5.8"}

    monkeypatch.setattr("camera_logs.resources.api.authenticate_network_resource", verified)
    created = resource_client.post("/api/v1/resources", headers={"Idempotency-Key": "readd-core-history"}, json={
        "name": "新相机", "kind": "HIKVISION_NETWORK", "ip": old_resource["ip"],
        "username": "admin", "password": "secret", "authType": "DIGEST",
    })
    assert created.status_code == 201, created.text
    new_resource = created.json()
    catalog = resource_client.portal.call(repo.db.coredump_files.find_one, {"id": "historic-core"})
    assert catalog["resourceId"] == new_resource["id"]
    assert catalog["firstSeenAt"].replace(tzinfo=UTC) == timestamp
    assert catalog["receivedAt"].replace(tzinfo=UTC) == timestamp
    assert catalog["sourceKey"] == stable_source_key("resources", new_resource, "historic.core", 9, 12)
    assert resource_client.get(f"/api/v1/resources/{new_resource['id']}/coredumps").json()["items"][0]["id"] == "historic-core"
    assert resource_client.portal.call(repo.db.coredump_files.count_documents, {"id": "historic-core"}) == 1
    event = resource_client.portal.call(repo.db.events.find_one, {"fileId": "historic-core"})
    assert event["resourceId"] == old_resource["id"]
    assert event["createdAt"].replace(tzinfo=UTC) == timestamp
    resource_client.portal.call(repo.db.resources.update_one, {"id": new_resource["id"]},
                                {"$set": {"coredumpCatalogFenceAt": timestamp}})
    assert "coredumpCatalogFenceAt" not in resource_client.get(f"/api/v1/resources/{new_resource['id']}").json()


async def test_coredump_history_does_not_associate_without_complete_device_identity(tmp_path):
    """旧设备身份不完整时，即使 IP 相同也不可把历史 Core 交给新资源。"""
    from camera_logs.common.config import Settings
    from camera_logs.common.database import Repository
    from camera_logs.coredumps.resource_identity import reassociate_coredump_history
    from cryptography.fernet import Fernet
    from mongomock_motor import AsyncMongoMockClient

    repo = Repository(AsyncMongoMockClient().db, Settings(_env_file=None, encryption_key=Fernet.generate_key().decode(),
                                                           log_root=tmp_path / "logs", nfs_root=tmp_path / "nfs"))
    await repo.initialize()
    await repo.db.resources.insert_one({"id": "old", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.121",
                                        "model": "DS-2CD", "subSerialNumber": "", "deletedAt": now()})
    await repo.db.coredump_files.insert_one({"id": "old-core", "resourceId": "old", "deviceIp": "192.0.2.121"})
    await repo.db.resources.insert_one({"id": "different-serial", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.121",
                                        "model": "DS-2CD", "subSerialNumber": "SN-other", "deletedAt": now()})
    await repo.db.coredump_files.insert_one({"id": "different-serial-core", "resourceId": "different-serial",
                                             "deviceIp": "192.0.2.121"})
    await repo.db.resources.insert_one({"id": "changed-after-discovery", "kind": "HIKVISION_NETWORK",
                                        "ip": "192.0.2.121", "model": "DS-2CD", "subSerialNumber": "SN-121",
                                        "deletedAt": now()})
    await repo.db.coredump_files.insert_one({
        "id": "old-identity-core", "resourceId": "changed-after-discovery", "deviceIp": "192.0.2.121",
        "deviceIdentity": {"ip": "192.0.2.121", "model": "DS-2CD", "subSerialNumber": "SN-before-change"},
    })
    new_resource = {"id": "new", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.121",
                    "model": "DS-2CD", "subSerialNumber": "SN-121"}
    assert await reassociate_coredump_history(repo, new_resource) == 0
    assert (await repo.db.coredump_files.find_one({"id": "old-core"}))["resourceId"] == "old"
    assert (await repo.db.coredump_files.find_one({"id": "different-serial-core"}))["resourceId"] == "different-serial"
    assert (await repo.db.coredump_files.find_one({"id": "old-identity-core"}))["resourceId"] == "changed-after-discovery"


def test_batch_create_authenticates_all_then_commits_once_and_replays_without_password(resource_client, monkeypatch):
    """批量创建先完成所有探测，成功后一次落库；同键成功重放不再访问设备或泄露凭据。"""
    calls = []

    async def verified(**kwargs):
        calls.append(kwargs["ip"])
        return {"model": "DS-2CD", "subSerialNumber": "SN-" + kwargs["ip"], "softwareVersion": "V5.7"}

    monkeypatch.setattr("camera_logs.resources.batch_creation.authenticate_network_resource", verified)
    body = {"items": [
        {"name": " ", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.71", "username": "admin", "password": "first"},
        {"kind": "HIKVISION_NETWORK", "ip": "192.0.2.72", "username": "admin", "password": "second"},
    ]}
    headers = {"Idempotency-Key": "batch-create-once"}

    created = resource_client.post("/api/v1/resources/batch", json=body, headers=headers)
    assert created.status_code == 201, created.text
    items = created.json()["items"]
    assert [item["name"] for item in items] == ["192.0.2.71", "192.0.2.72"]
    assert all("password" not in item and "passwordEncrypted" not in item for item in items)
    assert calls == ["192.0.2.71", "192.0.2.72"]
    repo = resource_client.app.state.repo
    assert resource_client.portal.call(repo.db.resources.count_documents, {}) == 2
    stored = resource_client.portal.call(repo.db.resources.find_one, {"id": items[0]["id"]})
    assert "passwordEncrypted" in stored and repo.decrypt(stored["passwordEncrypted"]) == "first"
    assert resource_client.portal.call(repo.db.authentication_records.count_documents, {"source": "CREATE"}) == 2
    assert resource_client.portal.call(repo.db.audit.count_documents, {"action": "create_resource"}) == 2

    repeated = resource_client.post("/api/v1/resources/batch", json=body, headers=headers)
    assert repeated.status_code == 201
    assert [item["id"] for item in repeated.json()["items"]] == [item["id"] for item in items]
    assert calls == ["192.0.2.71", "192.0.2.72"]


def test_batch_create_returns_sanitized_item_failures_without_creating_any_resource(resource_client, monkeypatch):
    """任意设备认证失败时返回索引、IP和安全类别，既不落库也不回显设备口令。"""
    async def verified(**kwargs):
        if kwargs["ip"] == "192.0.2.82":
            raise PermissionError("设备凭据错误: " + kwargs["password"])
        return {"model": "DS-2CD", "subSerialNumber": "SN", "softwareVersion": "V5.7"}

    monkeypatch.setattr("camera_logs.resources.batch_creation.authenticate_network_resource", verified)
    secret = "must-not-appear"
    response = resource_client.post("/api/v1/resources/batch", headers={"Idempotency-Key": "batch-failure"}, json={"items": [
        {"kind": "HIKVISION_NETWORK", "ip": "192.0.2.81", "username": "admin", "password": "ok"},
        {"kind": "HIKVISION_NETWORK", "ip": "192.0.2.82", "username": "admin", "password": secret},
    ]})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "BATCH_AUTHENTICATION_FAILED"
    assert response.json()["error"]["details"] == {"items": [{"index": 1, "ip": "192.0.2.82", "code": "AUTH_FAILED"}]}
    assert response.json()["error"]["requestId"]
    assert secret not in response.text
    repo = resource_client.app.state.repo
    assert resource_client.portal.call(repo.db.resources.count_documents, {}) == 0
    assert resource_client.portal.call(repo.db.audit.count_documents, {"action": "authenticate_resource_credentials_rejected"}) == 1


def test_batch_create_limits_authentication_concurrency_and_rejects_conflict_without_new_resources(resource_client, monkeypatch):
    """认证最多四路并行；任一活动地址冲突时整批资源文档均不得新增。"""
    active = peak = 0

    async def verified(**kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(.01)
        active -= 1
        return {"model": "DS-2CD", "subSerialNumber": kwargs["ip"], "softwareVersion": "V5.7"}

    monkeypatch.setattr("camera_logs.resources.batch_creation.authenticate_network_resource", verified)
    body = {"items": [{"kind": "HIKVISION_NETWORK", "ip": f"192.0.2.{90 + index}",
                         "username": "admin", "password": "secret"} for index in range(5)]}
    response = resource_client.post("/api/v1/resources/batch", json=body, headers={"Idempotency-Key": "batch-concurrency"})
    assert response.status_code == 201 and peak == 4

    repo = resource_client.app.state.repo
    resource_client.portal.call(repo.db.resources.insert_one, {
        "id": "existing", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.110", "deletedAt": None,
    })
    conflict = resource_client.post("/api/v1/resources/batch", headers={"Idempotency-Key": "batch-conflict"}, json={"items": [
        {"kind": "HIKVISION_NETWORK", "ip": "192.0.2.111", "username": "admin", "password": "first"},
        {"kind": "HIKVISION_NETWORK", "ip": "192.0.2.110", "username": "admin", "password": "second"},
    ]})
    assert conflict.status_code == 409
    assert resource_client.portal.call(repo.db.resources.count_documents, {}) == 6


def test_resource_credential_reveal_is_owner_only_no_store_and_audited(resource_client):
    """资源列表保持脱敏，只有资源写权限的创建者才可主动读取一次凭据。"""
    from camera_logs.common.security import actor

    repo = resource_client.app.state.repo
    resource_client.portal.call(repo.db.resources.insert_one, {
        "id": "credential", "kind": "HIKVISION_NETWORK", "deletedAt": None, "createdBy": "owner",
        "username": "admin", "passwordEncrypted": repo.encrypt("secret"),
    })
    owner = {"id": "owner", "isAdmin": False, "scopes": ["resources:write", "tasks:read"]}
    resource_client.app.dependency_overrides[actor] = lambda: owner
    revealed = resource_client.post("/api/v1/resources/credential/credential")
    assert revealed.status_code == 200 and revealed.json() == {"username": "admin", "password": "secret"}
    assert revealed.headers["cache-control"] == "no-store"
    assert (resource_client.portal.call(repo.db.audit.find_one, {"action": "reveal_resource_credential"}))["targetId"] == "credential"
    resource_client.app.dependency_overrides[actor] = lambda: owner | {"id": "other"}
    assert resource_client.post("/api/v1/resources/credential/credential").status_code == 403
    resource_client.app.dependency_overrides.clear()


def test_network_authentication_previews_write_sanitized_audit_events(resource_client, monkeypatch):
    """认证预览审计只保留操作者、有限结果类别和安全目标，不保存认证输入或设备正文。"""
    body = {"name": "审计摄像机", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.66",
            "username": "audit-admin", "password": "audit-secret", "authType": "DIGEST"}
    repo = resource_client.app.state.repo

    async def verified(**kwargs):
        return {"model": "DS-2CD", "subSerialNumber": "AUDIT-SN", "softwareVersion": "V5.8"}

    monkeypatch.setattr("camera_logs.resources.api.authenticate_network_resource", verified)
    assert resource_client.post("/api/v1/resources/authenticate", json=body).status_code == 200
    resource_client.portal.call(repo.db.resources.insert_one, {
        "id": "audit-resource", "name": "已保存设备", "kind": "HIKVISION_NETWORK", "ip": body["ip"],
        "model": "DS-2CD", "subSerialNumber": "AUDIT-SN", "version": 1,
    })
    assert resource_client.post("/api/v1/resources/audit-resource/authenticate", json=body).status_code == 200
    manual = resource_client.portal.call(repo.db.authentication_records.find_one, {"resourceId": "audit-resource", "source": "MANUAL"})
    assert manual["result"] == "SUCCESS" and manual["identityChanged"] is False

    async def denied(**kwargs):
        raise PermissionError("设备凭据错误")

    monkeypatch.setattr("camera_logs.resources.api.authenticate_network_resource", denied)
    assert resource_client.post("/api/v1/resources/audit-resource/authenticate", json=body).status_code == 401
    failed = resource_client.portal.call(repo.db.authentication_records.find_one, {"resourceId": "audit-resource", "result": "AUTH_FAILED"})
    assert failed["modelBefore"] == failed["modelAfter"] == "DS-2CD"

    async def unavailable(**kwargs):
        raise RuntimeError("设备异常")

    monkeypatch.setattr("camera_logs.resources.api.authenticate_network_resource", unavailable)
    assert resource_client.post("/api/v1/resources/authenticate", json=body).status_code == 502

    assert resource_client.post("/api/v1/resources/audit-resource/authenticate", json=body).status_code == 502
    assert resource_client.portal.call(repo.db.authentication_records.find_one,
                                       {"resourceId": "audit-resource", "source": "MANUAL", "result": "ERROR"})

    async def offline(**kwargs):
        from camera_logs.resources.authentication import DeviceOfflineError
        raise DeviceOfflineError("device offline")

    monkeypatch.setattr("camera_logs.resources.api.authenticate_network_resource", offline)
    assert resource_client.post("/api/v1/resources/audit-resource/authenticate", json=body).status_code == 503
    assert resource_client.portal.call(repo.db.authentication_records.find_one,
                                       {"resourceId": "audit-resource", "source": "MANUAL", "result": "OFFLINE"})

    resource_client.portal.call(repo.db.resources.insert_one, {
        "id": "audit-serial", "name": "串口服务器", "kind": "SERIAL_SERVER", "ip": "192.0.2.67", "version": 1,
    })
    assert resource_client.post("/api/v1/resources/audit-serial/authenticate", json={
        "name": "串口服务器", "kind": "SERIAL_SERVER", "ip": "192.0.2.67",
    }).status_code == 200

    async def identity_changed(**kwargs):
        return {"model": "DS-2CD-CHANGED", "subSerialNumber": "REPLACED", "softwareVersion": "V5.8"}

    monkeypatch.setattr("camera_logs.resources.api.authenticate_network_resource", identity_changed)
    assert resource_client.post("/api/v1/resources/audit-resource/authenticate", json=body).status_code == 200

    async def audits():
        return [item async for item in repo.db.audit.find({}).sort("createdAt", 1)]

    events = resource_client.portal.call(audits)
    assert [(item["actor"], item["action"], item["targetId"]) for item in events] == [
        ("bootstrap", "authenticate_resource_succeeded", "ip:192.0.2.66"),
        ("bootstrap", "authenticate_resource_succeeded", "audit-resource"),
            ("bootstrap", "authenticate_resource_credentials_rejected", "audit-resource"),
            ("bootstrap", "authenticate_resource_device_error", "ip:192.0.2.66"),
            ("bootstrap", "authenticate_resource_device_error", "audit-resource"),
            ("bootstrap", "authenticate_resource_device_error", "audit-resource"),
            ("bootstrap", "authenticate_resource_succeeded", "audit-resource"),
    ]
    assert "audit-secret" not in str(events)
    assert "audit-admin" not in str(events)
    assert "DS-2CD" not in str(events)


def test_serial_resource_does_not_accept_network_credentials(resource_client):
    """串口服务器只保存名称和地址，避免把无效认证配置写入资源。"""
    response = resource_client.post("/api/v1/resources", headers={"Idempotency-Key": "serial-create"},
                                    json={"name": "串口机", "kind": "SERIAL_SERVER", "ip": "192.0.2.11"})
    assert response.status_code == 201, response.text
    assert response.json()["kind"] == "SERIAL_SERVER"
    assert resource_client.post("/api/v1/resources", json={"name": "bad", "kind": "SERIAL_SERVER", "ip": "192.0.2.12",
                                                              "username": "admin", "password": "secret"}).status_code == 422


def test_failed_authentication_does_not_save_resource(resource_client, monkeypatch):
    """认证失败时不得在数据库写入半成品资源记录。"""
    async def denied(**kwargs):
        raise PermissionError("设备凭据错误")

    monkeypatch.setattr("camera_logs.resources.api.authenticate_network_resource", denied)
    response = resource_client.post("/api/v1/resources", headers={"Idempotency-Key": "failed-create"}, json={
        "name": "失败设备", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.12", "username": "a", "password": "b"})

    assert response.status_code == 401
    assert resource_client.portal.call(resource_client.app.state.repo.db.resources.count_documents, {}) == 0


def test_user_bound_token_shares_resource_reads_but_cannot_modify_other_owners(resource_client):
    """基础共享读取不授予他人对象的修改权限。"""
    repo = resource_client.app.state.repo
    resource_client.portal.call(repo.db.resources.insert_many, [
        {"id": "resource-allowed", "name": "允许", "kind": "SERIAL_SERVER", "ip": "192.0.2.20"},
        {"id": "resource-denied", "name": "拒绝", "kind": "SERIAL_SERVER", "ip": "192.0.2.21"},
    ])
    resource_client.portal.call(repo.db.tasks.insert_many, [
        {"id": "task-allowed", "resourceId": "resource-allowed"},
        {"id": "task-hidden", "resourceId": "resource-allowed"},
        {"id": "task-denied", "resourceId": "resource-denied"},
    ])
    user = resource_client.post("/api/v1/users", json={
        "username": "resource-reader", "displayName": "资源查询用户", "password": "example-password-123", "scopes": [],
    }).json()
    token = resource_client.post("/api/v1/service-tokens", json={"name": "资源只读", "userId": user["id"]}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    listed = resource_client.get("/api/v1/resources", headers=headers)
    assert {item["id"] for item in listed.json()["items"]} == {"resource-allowed", "resource-denied"}
    assert next(item for item in listed.json()["items"] if item["id"] == "resource-allowed")["taskCount"] == 2
    assert resource_client.get("/api/v1/resources/resource-allowed", headers=headers).status_code == 200
    assert resource_client.get("/api/v1/resources/resource-denied", headers=headers).status_code == 200
    assert resource_client.post("/api/v1/resources/authenticate", headers=headers, json={
        "name": "探测", "kind": "SERIAL_SERVER", "ip": "192.0.2.22"}).status_code == 403
    patch = {"version": 1, "name": "改名", "kind": "SERIAL_SERVER", "ip": "192.0.2.20"}
    assert resource_client.patch("/api/v1/resources/resource-allowed", headers=headers, json=patch).status_code == 403
    assert resource_client.delete("/api/v1/resources/resource-allowed?version=1", headers=headers).status_code == 403


def test_network_resource_patch_reauthenticates_and_allows_identity_change(resource_client, monkeypatch):
    """资源编辑可接受认证到的新身份，但仍拒绝修改固定 IP 和类型。"""
    calls = []

    async def verified(**kwargs):
        calls.append(kwargs)
        return {"model": "DS-2CD", "subSerialNumber": "SN1", "softwareVersion": "V5.8"}

    monkeypatch.setattr("camera_logs.resources.api.authenticate_network_resource", verified)
    body = {"name": "原名称", "description": "机柜 A", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.30", "username": "admin", "password": "old"}
    created = resource_client.post("/api/v1/resources", headers={"Idempotency-Key": "patch-create"}, json=body).json()
    patched_body = body | {"name": "新名称", "password": ""}

    patched = resource_client.patch(f"/api/v1/resources/{created['id']}", json=patched_body | {"version": 1})
    assert patched.status_code == 200, patched.text
    assert patched.json()["name"] == "新名称"
    assert patched.json()["description"] == "机柜 A"
    assert patched.json()["version"] == 2
    assert patched.json()["softwareVersion"] == "V5.8"
    assert calls[-1]["password"] == "old"
    omitted_description = {key: value for key, value in patched_body.items() if key != "description"}
    preserved = resource_client.patch(f"/api/v1/resources/{created['id']}", json=omitted_description | {"version": 2})
    assert preserved.status_code == 200, preserved.text
    assert preserved.json()["description"] == "机柜 A"
    assert resource_client.patch(f"/api/v1/resources/{created['id']}", json=patched_body | {"version": 1}).status_code == 409
    assert resource_client.patch(f"/api/v1/resources/{created['id']}", json=patched_body | {"version": 3, "ip": "192.0.2.31"}).status_code == 422


def test_resource_task_summary_distinguishes_collecting_from_unsettled_tasks(resource_client):
    """资源列表只将实际采集计为采集中，删除确认仍保留未收束任务风险。"""
    repo = resource_client.app.state.repo
    states = [
        ("COLLECTING", "RUNNING", 1, 1),
        ("BLOCKED", "RUNNING", 0, 1),
        ("BLOCKED", "STOPPED", 0, 1),
        ("STOPPED", "STOPPED", 0, 0),
        ("PAUSED", "PAUSED", 0, 1),
    ]
    for index, (status, desired_state, active, unsettled) in enumerate(states, start=39):
        resource = resource_client.post(
            "/api/v1/resources", headers={"Idempotency-Key": f"task-summary-{index}"},
            json={"name": f"摘要串口{index}", "kind": "SERIAL_SERVER", "ip": f"192.0.2.{index}"},
        ).json()
        resource_client.portal.call(repo.db.tasks.insert_one, {
            "id": f"summary-{index}", "resourceId": resource["id"], "status": status,
            "desiredState": desired_state,
        })

        summary = resource_client.get(f"/api/v1/resources/{resource['id']}")

        assert summary.status_code == 200, summary.text
        assert summary.json()["taskCount"] == 1
        assert summary.json()["activeTaskCount"] == active
        assert summary.json()["unsettledTaskCount"] == unsettled


def test_task_creation_rejects_coredump_monitor_on_serial_server_resource(resource_client):
    """SSH 语法合法也不能把 Coredump 监控绑定到非海康网络资源。"""
    resource = resource_client.post(
        "/api/v1/resources", headers={"Idempotency-Key": "serial-coredump-resource"},
        json={"name": "串口服务器", "kind": "SERIAL_SERVER", "ip": "192.0.2.99"},
    ).json()

    response = resource_client.post("/api/v1/tasks", headers={"Idempotency-Key": "serial-coredump-task"}, json={
        "name": "串口错误监控", "protocol": "SSH", "ip": "192.0.2.99", "port": 22,
        "resourceId": resource["id"], "username": "root", "password": "secret", "enableCoredumpMonitor": True,
    })

    assert response.status_code == 422
    assert "coredump" in response.text.lower()


def test_soft_delete_stops_linked_tasks_and_keeps_deleted_resource_readable(resource_client):
    """软删除保留资源和历史任务，但停止主资源或串口资源引用的采集。"""
    resource = resource_client.post("/api/v1/resources", headers={"Idempotency-Key": "delete-serial"},
                                    json={"name": "串口", "kind": "SERIAL_SERVER", "ip": "192.0.2.40"}).json()
    repo = resource_client.app.state.repo
    resource_client.portal.call(repo.db.tasks.insert_many, [
        {"id": "primary", "resourceId": resource["id"], "desiredState": "RUNNING", "restartRequested": True},
        {"id": "serial", "resourceId": "network", "serialServerResourceId": resource["id"], "desiredState": "RUNNING", "restartRequested": True},
        {"id": "paused", "resourceId": resource["id"], "status": "PAUSED", "nodeId": None,
         "runId": "paused-run", "desiredState": "RUNNING", "restartRequested": True},
    ])
    resource_client.portal.call(repo.db.endpoint_locks.insert_one, {"taskId": "paused", "runId": "paused-run"})
    resource_client.portal.call(repo.db.runs.insert_one, {"id": "paused-run"})
    resource_client.portal.call(repo.db.operations.insert_one, {
        "id": "resume", "taskId": "paused", "desiredState": "RUNNING", "status": "PENDING"})

    deleted = resource_client.delete(f"/api/v1/resources/{resource['id']}?version=1")
    assert deleted.status_code == 202, deleted.text
    assert deleted.json()["deletedAt"]
    assert deleted.json()["taskCount"] == 0
    assert deleted.json()["activeTaskCount"] == 0
    for identifier in ("primary", "serial", "paused"):
        task = resource_client.portal.call(repo.db.tasks.find_one, {"id": identifier})
        assert task["desiredState"] == "STOPPED"
        assert task["restartRequested"] is False
        assert task["resourceDeleted"] is True
    assert resource_client.portal.call(repo.db.endpoint_locks.count_documents, {"taskId": "paused"}) == 0
    assert resource_client.portal.call(repo.db.runs.find_one, {"id": "paused-run"})["endedAt"]
    assert resource_client.portal.call(repo.db.operations.find_one, {"id": "resume"})["status"] == "CANCELLED"
    assert resource_client.get("/api/v1/resources").json()["total"] == 0
    archived = resource_client.get("/api/v1/resources?includeDeleted=true").json()
    assert archived["items"][0]["id"] == resource["id"]
    assert resource_client.get(f"/api/v1/resources/{resource['id']}").json()["deletedAt"]
    assert deleted.json()["deletionState"] == "PENDING"
    resource_client.portal.call(repo.db.tasks.update_many, {"resourceId": resource["id"]}, {"$set": {"status": "STOPPED"}})
    resource_client.portal.call(repo.db.tasks.update_one, {"id": "serial"}, {"$set": {"status": "STOPPED"}})
    completed = resource_client.delete(f"/api/v1/resources/{resource['id']}?version=1")
    assert completed.status_code == 202
    assert completed.json()["deletionState"] == "DONE"


def test_pending_deletion_retries_after_stop_sweep_failure(resource_client, monkeypatch):
    """首次删除的扫尾失败需保留 PENDING，重复删除能继续停止任务并标记完成。"""
    resource = resource_client.post("/api/v1/resources", headers={"Idempotency-Key": "retry-delete"},
                                    json={"name": "重试串口", "kind": "SERIAL_SERVER", "ip": "192.0.2.50"}).json()
    repo = resource_client.app.state.repo
    resource_client.portal.call(repo.db.tasks.insert_one, {
        "id": "retry-task", "resourceId": resource["id"], "desiredState": "RUNNING", "status": "PENDING"})

    async def unavailable(*args, **kwargs):
        raise RuntimeError("temporary database failure")

    monkeypatch.setattr("camera_logs.resources.api.reconcile_resource_deletion", unavailable)
    with pytest.raises(RuntimeError, match="temporary database failure"):
        resource_client.delete(f"/api/v1/resources/{resource['id']}?version=1")
    stored = resource_client.portal.call(repo.db.resources.find_one, {"id": resource["id"]})
    assert stored["deletionState"] == "PENDING"
    # API 返回前的连接收尾可失败，但资源、关联任务和审计的删除意图已经同事务提交。
    task_after_commit = resource_client.portal.call(repo.db.tasks.find_one, {"id": "retry-task"})
    assert task_after_commit["deletedAt"] is not None
    assert task_after_commit["desiredState"] == "STOPPED"
    assert task_after_commit["resourceDeleted"] is True
    monkeypatch.setattr("camera_logs.resources.api.reconcile_resource_deletion", reconcile_resource_deletion)
    retried = resource_client.delete(f"/api/v1/resources/{resource['id']}?version=1")
    assert retried.status_code == 202
    assert retried.json()["deletionState"] == "PENDING"
    assert resource_client.portal.call(repo.db.tasks.find_one, {"id": "retry-task"})["desiredState"] == "STOPPED"
    resource_client.portal.call(repo.db.tasks.update_one, {"id": "retry-task"}, {"$set": {"status": "STOPPED"}})
    completed = resource_client.delete(f"/api/v1/resources/{resource['id']}?version=1")
    assert completed.json()["deletionState"] == "DONE"


def test_paused_lock_cleanup_retries_after_lock_release_failure():
    """暂停任务被调度器停止后，删除重试仍按同一 run 完成锁回收。"""
    async def scenario():
        database = AsyncMongoMockClient().db
        await database.resources.insert_one({"id": "retry-resource", "deletedAt": "then", "deletionState": "PENDING"})
        await database.tasks.insert_one({"id": "paused-retry", "resourceId": "retry-resource", "status": "PAUSED",
                                        "nodeId": None, "runId": "paused-retry-run", "desiredState": "RUNNING"})
        await database.endpoint_locks.insert_one({"taskId": "paused-retry", "runId": "paused-retry-run"})
        await database.runs.insert_one({"id": "paused-retry-run"})

        class FailingLocks:
            async def delete_one(self, query):
                raise RuntimeError("lock storage unavailable")

        failing_db = SimpleNamespace(resources=database.resources, tasks=database.tasks, operations=database.operations,
                                     endpoint_locks=FailingLocks(), runs=database.runs)
        with pytest.raises(RuntimeError, match="lock storage unavailable"):
            await reconcile_resource_deletion(SimpleNamespace(db=failing_db), "retry-resource")
        stopped = await database.tasks.find_one({"id": "paused-retry"})
        pending = await database.resources.find_one({"id": "retry-resource"})
        # 上轮失败后，调度器仍会把无节点的停止任务从 PAUSED 推进到 STOPPED。
        await database.tasks.update_one({"id": "paused-retry"}, {"$set": {"status": "STOPPED"}})
        await reconcile_resource_deletion(SimpleNamespace(db=database), "retry-resource")
        return (stopped, pending, await database.resources.find_one({"id": "retry-resource"}),
                await database.endpoint_locks.count_documents({"taskId": "paused-retry"}),
                await database.runs.find_one({"id": "paused-retry-run"}))

    stopped, pending, resource, lock_count, run = asyncio.run(scenario())
    assert stopped["desiredState"] == "STOPPED"
    assert pending["deletionState"] == "PENDING"
    assert resource["deletionState"] == "DONE"
    assert lock_count == 0
    assert run["endedAt"]


def test_deleted_task_queue_rotates_past_timed_out_item(monkeypatch):
    """首项存储卡住时，游标先前移，后续任务仍在同一轮得到收尾机会。"""
    async def scenario():
        database = AsyncMongoMockClient().db
        await database.tasks.insert_many([
            {"id": "a-stuck", "deletedAt": "then", "deletionState": "PENDING"},
            {"id": "b-ready", "deletedAt": "then", "deletionState": "PENDING"},
        ])
        calls = []

        async def reconcile(_repo, identifier, **_kwargs):
            calls.append(identifier)
            if identifier == "a-stuck":
                await asyncio.sleep(.05)

        monkeypatch.setattr("camera_logs.resources.lifecycle.DELETION_RECONCILE_ITEM_TIMEOUT_SECONDS", .01)
        monkeypatch.setattr("camera_logs.resources.lifecycle.reconcile_task_deletion", reconcile)
        repo = SimpleNamespace(db=database)
        await reconcile_deleted_tasks(repo, limit=2)
        return calls, repo._deleted_task_reconcile_cursor

    calls, cursor = asyncio.run(scenario())
    assert calls == ["a-stuck", "b-ready"]
    assert cursor == "b-ready"


def test_deleted_task_queue_wraps_cursor_before_revisiting_first_item(monkeypatch):
    """有限页大小下，连续周期按 ID 轮转，不会一直只扫描历史首项。"""
    async def scenario():
        database = AsyncMongoMockClient().db
        await database.tasks.insert_many([
            {"id": identifier, "deletedAt": "then", "deletionState": "PENDING"}
            for identifier in ("a", "b", "c")
        ])
        calls = []

        async def reconcile(_repo, identifier, **_kwargs):
            calls.append(identifier)

        monkeypatch.setattr("camera_logs.resources.lifecycle.reconcile_task_deletion", reconcile)
        repo = SimpleNamespace(db=database)
        for _ in range(4):
            await reconcile_deleted_tasks(repo, limit=1)
        return calls

    assert asyncio.run(scenario()) == ["a", "b", "c", "a"]


def test_deleted_resource_queue_marks_legacy_tasks_without_repeating_task_cleanup(monkeypatch):
    """资源后台只批量补旧标记；连接和锁收尾必须留给独立任务队列。"""
    async def scenario():
        database = AsyncMongoMockClient().db
        await database.resources.insert_one({"id": "legacy", "deletedAt": "then", "deletionState": "PENDING"})
        await database.tasks.insert_many([
            {"id": f"task-{index}", "resourceId": "legacy", "deletedAt": None,
             "desiredState": "RUNNING", "status": "PENDING"}
            for index in range(3)
        ])
        calls = []

        async def task_cleanup(*args, **kwargs):
            calls.append((args, kwargs))

        monkeypatch.setattr("camera_logs.resources.lifecycle.reconcile_task_deletion", task_cleanup)
        repo = SimpleNamespace(db=database)
        await reconcile_deleted_resources(repo, limit=1)
        return ([item async for item in database.tasks.find({}).sort("id", 1)], calls,
                await database.resources.find_one({"id": "legacy"}))

    tasks, calls, resource = asyncio.run(scenario())
    assert calls == []
    assert all(task["deletedAt"] == "then" and task["resourceDeleted"] is True for task in tasks)
    assert resource["deletionState"] == "PENDING"


def test_resource_reconciliation_repairs_already_deleted_task_missing_deletion_state():
    """旧任务已有删除时间但缺少 PENDING/DONE 时，仍可进入独立任务收尾队列。"""
    async def scenario():
        database = AsyncMongoMockClient().db
        await database.resources.insert_one({"id": "old-resource", "deletedAt": "resource-time", "deletionState": "DONE"})
        await database.tasks.insert_one({
            "id": "old-task", "resourceId": "old-resource", "deletedAt": "task-time",
            "desiredState": "STOPPED", "status": "STOPPED",
        })
        repo = SimpleNamespace(db=database)
        await reconcile_resource_deletion(repo, "old-resource")
        return await database.tasks.find_one({"id": "old-task"}), await database.resources.find_one({"id": "old-resource"})

    task, resource = asyncio.run(scenario())
    assert task["deletedAt"] == "task-time"
    assert task["deletionState"] == "DONE"
    assert task["resourceDeleted"] is True
    assert resource["deletionState"] == "DONE"


def test_active_task_keeps_resource_deletion_pending_until_node_and_lock_release(resource_client):
    """仍归属活跃节点的任务不会让软删除提前宣告完成。"""
    resource = resource_client.post("/api/v1/resources", headers={"Idempotency-Key": "active-delete"},
                                    json={"name": "活跃串口", "kind": "SERIAL_SERVER", "ip": "192.0.2.61"}).json()
    repo = resource_client.app.state.repo
    resource_client.portal.call(repo.db.tasks.insert_one, {
        "id": "active-task", "resourceId": resource["id"], "nodeId": "node-1", "runId": "active-run",
        "desiredState": "RUNNING", "status": "COLLECTING",
    })
    resource_client.portal.call(repo.db.endpoint_locks.insert_one, {"taskId": "active-task", "runId": "active-run"})

    deleted = resource_client.delete(f"/api/v1/resources/{resource['id']}?version=1")
    assert deleted.status_code == 202
    assert deleted.json()["deletionState"] == "PENDING"
    active = resource_client.portal.call(repo.db.tasks.find_one, {"id": "active-task"})
    assert active["nodeId"] == "node-1"
    assert active["desiredState"] == "STOPPED"

    resource_client.portal.call(repo.db.tasks.update_one, {"id": "active-task"},
                                    {"$set": {"nodeId": None, "status": "STOPPED"}})
    resource_client.portal.call(repo.db.endpoint_locks.delete_many, {"taskId": "active-task"})
    completed = resource_client.delete(f"/api/v1/resources/{resource['id']}?version=1")
    assert completed.status_code == 202
    assert completed.json()["deletionState"] == "DONE"


def test_scheduler_reconciles_pending_resource_deletions(tmp_path):
    """调度周期会重试 API 崩溃遗留的 PENDING 资源删除，不依赖用户再次点击。"""
    async def scenario():
        database = AsyncMongoMockClient().db
        await database.resources.insert_one({"id": "pending-resource", "deletedAt": "then", "deletionState": "PENDING"})
        await database.tasks.insert_one({"id": "pending-task", "resourceId": "pending-resource", "nodeId": None,
                                        "desiredState": "RUNNING", "status": "PENDING"})
        repo = SimpleNamespace(db=database, settings=SimpleNamespace(cluster_capacity=10))
        # 资源补标、任务连接收尾和资源 DONE 核验是相互独立的维护队列；并行执行
        # 时第三个周期观察第二个周期才确认的任务终态，不能依赖协程调度顺序。
        for _ in range(3):
            await schedule_once(repo)
        return await database.resources.find_one({"id": "pending-resource"}), await database.tasks.find_one({"id": "pending-task"})

    resource, task = asyncio.run(scenario())
    assert resource["deletionState"] == "DONE"
    assert task["desiredState"] == "STOPPED"


def test_done_resource_reconciles_legacy_visible_task_and_paused_run():
    """旧版已完成资源仍需隐藏漏标任务，并由补偿收尾释放暂停运行锁。"""
    async def scenario():
        database = AsyncMongoMockClient().db
        await database.resources.insert_one({"id": "legacy-resource", "deletedAt": "then", "deletionState": "DONE"})
        await database.tasks.insert_one({
            "id": "legacy-task", "resourceId": "legacy-resource", "deletedAt": None,
            "nodeId": None, "runId": "legacy-run", "status": "PAUSED", "desiredState": "RUNNING",
        })
        await database.endpoint_locks.insert_one({"taskId": "legacy-task", "runId": "legacy-run"})
        await database.runs.insert_one({"id": "legacy-run"})
        await reconcile_resource_deletion(SimpleNamespace(db=database), "legacy-resource")
        return (
            await database.resources.find_one({"id": "legacy-resource"}),
            await database.tasks.find_one({"id": "legacy-task"}),
            await database.endpoint_locks.count_documents({"taskId": "legacy-task"}),
        )

    resource, task, lock_count = asyncio.run(scenario())
    assert resource["deletionState"] == "DONE"
    assert task["deletedAt"] == "then"
    assert task["status"] == "STOPPED"
    assert task["resourceDeleted"] is True
    assert lock_count == 0


def test_resource_list_batches_embedded_task_reads_per_page(resource_client, monkeypatch):
    """资源列表的内嵌任务按分页资源批量读取，保留每资源 ID 排序和上限。"""
    repo = resource_client.app.state.repo
    resource_client.portal.call(repo.db.resources.insert_many, [
        {"id": "batch-a", "name": "批量 A", "kind": "SERIAL_SERVER", "ip": "192.0.2.171"},
        {"id": "batch-b", "name": "批量 B", "kind": "SERIAL_SERVER", "ip": "192.0.2.172"},
    ])
    resource_client.portal.call(repo.db.tasks.insert_many, [
        {"id": "b-task", "resourceId": "batch-a", "deletedAt": None},
        {"id": "a-task", "resourceId": "batch-a", "deletedAt": None},
        {"id": "c-task", "resourceId": "batch-b", "deletedAt": None},
    ])
    collection_type = type(repo.db.tasks)
    original_find = collection_type.find
    original_aggregate = collection_type.aggregate
    reads = {"find": 0, "taskAggregate": 0, "resourceAggregate": 0}

    def count_task_reads(self, *args, **kwargs):
        if self.name == "tasks":
            reads["find"] += 1
        return original_find(self, *args, **kwargs)

    def count_task_aggregates(self, *args, **kwargs):
        if self.name == "tasks":
            reads["taskAggregate"] += 1
        if self.name == "resources":
            reads["resourceAggregate"] += 1
        return original_aggregate(self, *args, **kwargs)

    monkeypatch.setattr(collection_type, "find", count_task_reads)
    monkeypatch.setattr(collection_type, "aggregate", count_task_aggregates)
    response = resource_client.get("/api/v1/resources?pageSize=2&taskLimit=1")

    assert response.status_code == 200, response.text
    values = {item["id"]: item for item in response.json()["items"]}
    # MongoMock lookup 兼容由 conftest 改写；仍是一条资源聚合，不产生逐资源读取。
    assert reads == {"find": 0, "taskAggregate": 1, "resourceAggregate": 1}
    assert values["batch-a"]["tasks"] == [{"id": "a-task", "resourceId": "batch-a"}]
    assert values["batch-a"]["tasksTruncated"] is True
    assert values["batch-b"]["tasks"] == [{"id": "c-task", "resourceId": "batch-b"}]
