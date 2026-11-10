"""验证设备资源到期维护只复用软删除和受控停止路径。"""

import asyncio
import concurrent.futures
from datetime import timedelta

import pytest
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


def test_expiry_cursor_reaches_later_candidate_after_first_batch_has_continuous_version_conflicts(client, monkeypatch):  # noqa: F811
    """最老一百条持续 CAS 失败时，下一轮必须继续处理第一百零一条。"""
    from camera_logs.resources import expiry

    repo, reference = client.app.state.repo, now()
    client.portal.call(repo.db.platform_settings.insert_one, {
        "id": "platform", "resourceExpiry": {"enabled": True, "days": 1},
    })
    client.portal.call(repo.db.resources.insert_many, [
        {"id": f"expiry-conflict-{index:03d}", "createdAt": reference - timedelta(days=2),
         "deletedAt": None, "version": 1, "ip": f"192.0.2.{index}", "kind": "HIKVISION_NETWORK"}
        for index in range(100)
    ] + [{"id": "expiry-ready-after-conflicts", "createdAt": reference - timedelta(days=2),
           "deletedAt": None, "version": 1, "ip": "192.0.2.201", "kind": "HIKVISION_NETWORK"}])

    calls, original = [], expiry._expire_resource

    async def conflict_then_succeed(candidate_repo, candidate):
        calls.append(candidate["id"])
        if candidate["id"].startswith("expiry-conflict-"):
            await candidate_repo.db.resources.update_one(
                {"id": candidate["id"]}, {"$inc": {"version": 1}},
            )
        return await original(candidate_repo, candidate)

    monkeypatch.setattr(expiry, "_expire_resource", conflict_then_succeed)
    assert client.portal.call(lambda: expiry.expire_resources_once(repo, limit=1000)) == 0
    assert len(calls) == 100
    assert client.portal.call(expiry.expire_resources_once, repo) == 1


def test_expiry_non_positive_or_invalid_limit_does_not_scan_candidates(client, monkeypatch):  # noqa: F811
    """调用方的错误 limit 不能解除每轮上限，也不能意外扫描资源。"""
    from camera_logs.resources import expiry

    repo, calls = client.app.state.repo, []

    async def unexpected_scan(_repo, candidate):
        calls.append(candidate)
        return False

    monkeypatch.setattr(expiry, "_expire_resource", unexpected_scan)
    assert client.portal.call(lambda: expiry.expire_resources_once(repo, limit=0)) == 0
    assert client.portal.call(lambda: expiry.expire_resources_once(repo, limit=True)) == 0
    assert calls == []


def test_expiry_retries_one_manual_edit_on_later_scan_with_fresh_version(client, monkeypatch):  # noqa: F811
    """单次人工编辑只使旧版本候选跳过，重新读取版本后仍可在后续扫描删除。"""
    from camera_logs.resources import expiry

    repo, reference = client.app.state.repo, now()
    client.portal.call(repo.db.platform_settings.insert_one, {
        "id": "platform", "resourceExpiry": {"enabled": True, "days": 1},
    })
    client.portal.call(repo.db.resources.insert_one, {
        "id": "expiry-edited-once", "createdAt": reference - timedelta(days=2), "deletedAt": None,
        "version": 1, "ip": "192.0.2.211", "kind": "HIKVISION_NETWORK",
    })
    original, edited = expiry._expire_resource, False

    async def edit_before_first_cas(candidate_repo, candidate):
        nonlocal edited
        if not edited:
            edited = True
            await candidate_repo.db.resources.update_one({"id": candidate["id"]}, {"$inc": {"version": 1}})
        return await original(candidate_repo, candidate)

    monkeypatch.setattr(expiry, "_expire_resource", edit_before_first_cas)
    assert client.portal.call(expiry.expire_resources_once, repo) == 0
    assert client.portal.call(expiry.expire_resources_once, repo) == 0
    assert client.portal.call(expiry.expire_resources_once, repo) == 1
    assert client.portal.call(repo.db.resources.find_one, {"id": "expiry-edited-once"})["deletedAt"] is not None


def test_expiry_isolates_one_candidate_infrastructure_error(client, monkeypatch):  # noqa: F811
    """单项事务基础设施错误不得阻断同批其余资源。"""
    from camera_logs.resources import expiry

    repo, reference = client.app.state.repo, now()
    client.portal.call(repo.db.platform_settings.insert_one, {
        "id": "platform", "resourceExpiry": {"enabled": True, "days": 1},
    })
    for identifier in ("expiry-broken", "expiry-still-runs"):
        client.portal.call(repo.db.resources.insert_one, {
            "id": identifier, "createdAt": reference - timedelta(days=2), "deletedAt": None,
            "version": 1, "ip": "192.0.2.220", "kind": "HIKVISION_NETWORK",
        })
    original = expiry._expire_resource

    async def fail_one(candidate_repo, candidate):
        if candidate["id"] == "expiry-broken":
            raise OSError("temporary database transport failure")
        return await original(candidate_repo, candidate)

    monkeypatch.setattr(expiry, "_expire_resource", fail_one)
    assert client.portal.call(expiry.expire_resources_once, repo) == 1
    assert client.portal.call(repo.db.resources.find_one, {"id": "expiry-broken"})["deletedAt"] is None
    assert client.portal.call(repo.db.resources.find_one, {"id": "expiry-still-runs"})["deletedAt"] is not None


def test_expiry_cancellation_propagates_and_cursor_advances_then_wraps(client, monkeypatch):  # noqa: F811
    """取消不可吞掉，已读候选的游标仍推进，并在尾部下一周期回绕。"""
    from camera_logs.resources import expiry

    repo, reference = client.app.state.repo, now()
    client.portal.call(repo.db.platform_settings.insert_one, {
        "id": "platform", "resourceExpiry": {"enabled": True, "days": 1},
    })
    for index in range(4):
        client.portal.call(repo.db.resources.insert_one, {
            "id": f"expiry-cursor-{index}", "createdAt": reference - timedelta(days=2), "deletedAt": None,
            "version": 1, "ip": f"192.0.2.{230 + index}", "kind": "HIKVISION_NETWORK",
        })
    calls, cancelled = [], False

    async def cancel_third(_repo, candidate):
        nonlocal cancelled
        calls.append(candidate["id"])
        if candidate["id"] == "expiry-cursor-2" and not cancelled:
            cancelled = True
            raise asyncio.CancelledError
        return False

    monkeypatch.setattr(expiry, "_expire_resource", cancel_third)
    with pytest.raises((asyncio.CancelledError, concurrent.futures.CancelledError)):
        client.portal.call(lambda: expiry.expire_resources_once(repo, limit=4))
    assert client.portal.call(lambda: expiry.expire_resources_once(repo, limit=4)) == 0
    assert calls == ["expiry-cursor-0", "expiry-cursor-1", "expiry-cursor-2", "expiry-cursor-3"]
    assert client.portal.call(lambda: expiry.expire_resources_once(repo, limit=4)) == 0
    assert client.portal.call(lambda: expiry.expire_resources_once(repo, limit=4)) == 0
    assert calls[4] == "expiry-cursor-0"
