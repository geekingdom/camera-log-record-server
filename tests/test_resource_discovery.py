"""第三方资源发现、组合过滤及关联任务摘要的权限回归。"""
# ruff: noqa: F811
import pytest
from test_resources import resource_client  # noqa: F401


def test_resource_identity_filters_and_task_summaries(resource_client):
    repo = resource_client.app.state.repo
    resource_client.portal.call(repo.db.resources.insert_many, [
        {"id": "camera", "name": "大厅摄像机", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.10",
         "model": "DS-2CD", "subSerialNumber": "SN-001", "softwareVersion": "V5.10 build 260612"},
        {"id": "other", "name": "其他", "kind": "SERIAL_SERVER", "ip": "192.0.2.11"},
    ])
    resource_client.portal.call(repo.db.tasks.insert_many, [
        {"id": "a", "name": "SSH采集", "protocol": "SSH", "resourceId": "camera", "ip": "192.0.2.10",
         "port": 22, "status": "STOPPED", "desiredState": "STOPPED", "passwordEncrypted": "hidden"},
        {"id": "b", "protocol": "TELNET_SERIAL", "resourceId": "camera", "serialServerResourceId": "other"},
    ])
    for params in ({"search": "SN-001"}, {"search": "260612"}, {"model": "DS-2CD"},
                   {"name": "大厅", "ip": "192.0.2.10", "subSerialNumber": "SN-001"}):
        response = resource_client.get("/api/v1/resources", params=params)
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["items"]] == ["camera"]
    limited = resource_client.get("/api/v1/resources/camera?taskLimit=1").json()
    assert limited["taskCount"] == 2 and limited["tasksTruncated"] is True
    assert limited["tasks"][0]["id"] == "a"
    assert limited["tasks"][0]["protocol"] == "SSH"
    assert "passwordEncrypted" not in limited["tasks"][0]
    assert resource_client.get("/api/v1/resources?name=其他&model=DS-2CD").json()["total"] == 0


def test_resources_filter_by_creator_without_relaxing_other_filters(resource_client):
    """创建人筛选是精确条件，仍应与软删除和名称等现有条件取交集。"""
    repo = resource_client.app.state.repo
    resource_client.portal.call(repo.db.resources.insert_many, [
        {"id": "owner-active", "name": "相机", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.31", "createdBy": "owner"},
        {"id": "other-active", "name": "相机", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.32", "createdBy": "other"},
        {"id": "owner-deleted", "name": "相机", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.33", "createdBy": "owner", "deletedAt": "2026-09-09T00:00:00Z"},
    ])

    response = resource_client.get("/api/v1/resources", params={"createdBy": "owner", "name": "相机"})
    assert response.status_code == 200
    assert [item["id"] for item in response.json()["items"]] == ["owner-active"]

    archived = resource_client.get("/api/v1/resources", params={"createdBy": "owner", "includeDeleted": "true"})
    assert {item["id"] for item in archived.json()["items"]} == {"owner-active", "owner-deleted"}


def test_resources_mine_filter_includes_owned_and_shared_resources(resource_client):
    """仅看自己由服务端身份绑定，同时保留共享、搜索、软删除与分页语义。"""
    repo = resource_client.app.state.repo
    resource_client.portal.call(repo.db.resources.insert_many, [
        {"id": "mine-owned", "name": "我的资源", "kind": "SERIAL_SERVER", "ip": "192.0.2.41",
         "createdBy": "bootstrap", "sharedUserIds": [], "deletedAt": None},
        {"id": "mine-shared", "name": "我的共享资源", "kind": "SERIAL_SERVER", "ip": "192.0.2.42",
         "createdBy": "other", "sharedUserIds": ["bootstrap"], "deletedAt": None},
        {"id": "other-private", "name": "我的私有诱饵", "kind": "SERIAL_SERVER", "ip": "192.0.2.43",
         "createdBy": "other", "sharedUserIds": [], "deletedAt": None},
        {"id": "mine-deleted", "name": "已删除我的资源", "kind": "SERIAL_SERVER", "ip": "192.0.2.44",
         "createdBy": "bootstrap", "sharedUserIds": [], "deletedAt": "2026-10-28T00:00:00Z"},
    ])

    current = resource_client.get("/api/v1/resources", params={"mine": "true", "search": "我的"})
    assert current.status_code == 200
    assert {item["id"] for item in current.json()["items"]} == {"mine-owned", "mine-shared"}
    assert current.json()["total"] == 2

    archived = resource_client.get("/api/v1/resources", params={"mine": "true", "includeDeleted": "true"})
    assert archived.status_code == 200
    assert {item["id"] for item in archived.json()["items"]} == {"mine-owned", "mine-shared", "mine-deleted"}
    assert archived.json()["total"] == 3


def test_tasks_mine_filter_includes_created_and_explicitly_shared_resource_tasks(resource_client):
    """任务仅看自己以当前身份匹配创建者或主资源显式共享，不能由客户端指定其他用户。"""
    repo = resource_client.app.state.repo
    resource_client.portal.call(repo.db.resources.insert_many, [
        {"id": "mine-task-resource", "createdBy": "other", "sharedUserIds": ["bootstrap"], "deletedAt": None},
        {"id": "private-task-resource", "createdBy": "other", "sharedUserIds": [], "deletedAt": None},
    ])
    resource_client.portal.call(repo.db.tasks.insert_many, [
        {"id": "mine-created-task", "name": "我创建的任务", "createdBy": "bootstrap", "resourceId": "private-task-resource", "status": "STOPPED", "deletedAt": None},
        {"id": "mine-shared-task", "name": "共享资源任务", "createdBy": "other", "resourceId": "mine-task-resource", "status": "STOPPED", "deletedAt": None},
        {"id": "other-private-task", "name": "私有诱饵任务", "createdBy": "other", "resourceId": "private-task-resource", "status": "STOPPED", "deletedAt": None},
        {"id": "mine-deleted-task", "name": "已删除我的任务", "createdBy": "bootstrap", "resourceId": "private-task-resource", "status": "STOPPED", "deletedAt": "2026-11-02T00:00:00Z"},
    ])

    current = resource_client.get("/api/v1/tasks", params={"mine": "true"})
    assert current.status_code == 200
    assert {item["id"] for item in current.json()["items"]} == {"mine-created-task", "mine-shared-task"}

    archived = resource_client.get("/api/v1/tasks", params={"mine": "true", "includeDeleted": "true", "createdBy": "bootstrap"})
    assert archived.status_code == 200
    assert {item["id"] for item in archived.json()["items"]} == {"mine-created-task", "mine-deleted-task"}


def test_user_bound_service_token_sees_all_tasks_in_shared_resource(resource_client):
    repo = resource_client.app.state.repo
    resource_client.portal.call(repo.db.resources.insert_one, {"id": "shared", "name": "共享资源"})
    resource_client.portal.call(repo.db.tasks.insert_many, [
        {"id": "allowed", "resourceId": "shared", "protocol": "SSH"},
        {"id": "secret", "resourceId": "shared", "protocol": "TELNET_SERIAL"},
    ])
    user = resource_client.post("/api/v1/users", json={
        "username": "resource-reader", "displayName": "资源查询用户", "password": "example-password-123", "scopes": [],
    }).json()
    token = resource_client.post("/api/v1/service-tokens", json={
        "name": "第三方只读", "userId": user["id"],
    }).json()["token"]
    result = resource_client.get("/api/v1/resources", headers={"Authorization": "Bearer " + token}).json()
    resource = result["items"][0]
    assert resource["taskCount"] == 2
    assert [task["id"] for task in resource["tasks"]] == ["allowed", "secret"]
    assert resource["tasksTruncated"] is False


@pytest.mark.parametrize("filters,expected", [
    ({"model": "vx3"}, {"matching", "other-serial"}),
    ({"subSerialNumber": "a154"}, {"matching", "other-model"}),
    ({"model": "vx3", "subSerialNumber": "a154"}, {"matching"}),
    ({"model": "(test)+", "subSerialNumber": "[01]"}, {"literal"}),
    ({"model": "vx3", "subSerialNumber": "a154", "createdBy": "other"}, set()),
    ({"model": "vx3", "subSerialNumber": "a154", "includeDeleted": "true"}, {"matching", "deleted"}),
    ({"model": "vx3", "kind": "SERIAL_SERVER"}, set()),
])
def test_resource_model_serial_fuzzy_filters_are_literal_and_intersect(resource_client, filters, expected):
    """型号、序列号支持不区分大小写的部分匹配；组合条件不扩大所有者与软删除范围。"""
    records = [
        ("matching", "iDS-2CD7T46G2/VX3-IS", "GA1548684", "owner"),
        ("other-serial", "iDS-2CD7T46G2/VX3-IS", "GB0000000", "other"),
        ("other-model", "DS-2CD", "GA1549999", "owner"),
        ("literal", "camera(test)+", "SN[01]", "owner"),
        ("regex-decoy", "cameratesttt", "SN0", "owner"),
        ("empty", "", "", "owner"),
        ("deleted", "iDS-2CD7T46G2/VX3-IS", "GA1540000", "owner"),
    ]
    repo = resource_client.app.state.repo
    resource_client.portal.call(repo.db.resources.insert_many, [
        {"id": identifier, "name": "资源筛选验证", "kind": "HIKVISION_NETWORK", "ip": f"192.0.2.{index}",
         "model": model, "subSerialNumber": serial, "createdBy": owner,
         "deletedAt": "2026-09-14T00:00:00Z" if identifier == "deleted" else None}
        for index, (identifier, model, serial, owner) in enumerate(records, 1)
    ])
    response = resource_client.get("/api/v1/resources", params=filters)
    assert response.status_code == 200
    result = response.json()
    assert {item["id"] for item in result["items"]} == expected
    assert result["total"] == len(expected)
