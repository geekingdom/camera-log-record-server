"""验证设备资源到期维护只复用软删除和受控停止路径。"""

from datetime import timedelta

from camera_logs.common.database import now
from test_api import client  # noqa: F401


def test_expiry_maintenance_is_disabled_by_default(client):  # noqa: F811
    """未启用配置绝不扫描或修改历史资源。"""
    from camera_logs.resources.expiry import expire_resources_once

    repo = client.app.state.repo
    expired = {"id": "expiry-disabled", "createdAt": now() - timedelta(days=2),
               "deletedAt": None, "version": 1}
    client.portal.call(repo.db.resources.insert_one, expired)

    assert client.portal.call(expire_resources_once, repo) == 0
    stored = client.portal.call(repo.db.resources.find_one, {"id": expired["id"]})
    assert stored["deletedAt"] is None


def test_expiry_maintenance_soft_deletes_old_resource_and_stops_tasks(client):  # noqa: F811
    """到期资源写系统审计、保留日志并把执行中任务交给原有停止收尾。"""
    from camera_logs.resources.expiry import expire_resources_once

    repo = client.app.state.repo
    reference = now()
    client.portal.call(repo.db.platform_settings.insert_one, {
        "id": "platform", "version": 1, "retentionDays": 7,
        "resourceExpiry": {"enabled": True, "days": 1}, "createdAt": reference, "updatedAt": reference,
    })
    client.portal.call(repo.db.resources.insert_one, {
        "id": "expiry-old", "createdAt": reference - timedelta(days=2), "deletedAt": None,
        "version": 1, "ip": "192.0.2.91", "kind": "HIKVISION_NETWORK",
    })
    client.portal.call(repo.db.tasks.insert_one, {
        "id": "expiry-running-task", "resourceId": "expiry-old", "createdAt": reference,
        "deletedAt": None, "desiredState": "RUNNING", "status": "RUNNING", "nodeId": "node-a",
    })

    assert client.portal.call(expire_resources_once, repo) == 1

    resource = client.portal.call(repo.db.resources.find_one, {"id": "expiry-old"})
    task = client.portal.call(repo.db.tasks.find_one, {"id": "expiry-running-task"})
    audit = client.portal.call(repo.db.audit.find_one, {"targetId": "expiry-old", "action": "system_resource_expired_delete"})
    assert resource["deletedAt"] is not None
    assert resource["deletionState"] == "PENDING"
    assert task["deletedAt"] is not None
    assert task["desiredState"] == "STOPPED"
    assert task["nodeId"] == "node-a"
    assert audit["actor"] == "system"


def test_expiry_maintenance_rechecks_configuration_before_each_delete(client, monkeypatch):  # noqa: F811
    """管理员关闭开关后，已读出的后续候选不能被旧维护轮次继续删除。"""
    from camera_logs.resources import expiry

    repo = client.app.state.repo
    reference = now()
    client.portal.call(repo.db.platform_settings.insert_one, {
        "id": "platform", "version": 1, "retentionDays": 7,
        "resourceExpiry": {"enabled": True, "days": 1}, "createdAt": reference, "updatedAt": reference,
    })
    for identifier in ("expiry-first", "expiry-z-after-disabled"):
        client.portal.call(repo.db.resources.insert_one, {
            "id": identifier, "createdAt": reference - timedelta(days=2), "deletedAt": None,
            "version": 1, "ip": "192.0.2.92", "kind": "HIKVISION_NETWORK",
        })

    original = expiry._expire_resource
    calls = 0

    async def disable_after_first(candidate_repo, candidate):
        nonlocal calls
        result = await original(candidate_repo, candidate)
        calls += 1
        if calls == 1:
            await candidate_repo.db.platform_settings.update_one(
                {"id": "platform"}, {"$set": {"resourceExpiry.enabled": False}, "$inc": {"version": 1}},
            )
        return result

    monkeypatch.setattr(expiry, "_expire_resource", disable_after_first)
    assert client.portal.call(expiry.expire_resources_once, repo) == 1
    assert client.portal.call(repo.db.resources.find_one, {"id": "expiry-first"})["deletedAt"] is not None
    assert client.portal.call(repo.db.resources.find_one, {"id": "expiry-z-after-disabled"})["deletedAt"] is None
    assert client.portal.call(repo.db.audit.count_documents, {"action": "system_resource_expired_delete"}) == 1
