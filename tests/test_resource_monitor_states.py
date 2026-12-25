"""设备目录中的健康状态必须来自当前会话和近期实际结果。"""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from camera_logs.common.database import now
from camera_logs.resource_metrics.runtime import sample_once
from camera_logs.resources.monitor_state import resource_monitor_states
from mongomock_motor import AsyncMongoMockClient

pytest_plugins = ("test_resources",)


def _rows():
    """构造同一采集连接持有的两个独立有效租约。"""
    stamp = now()
    resource = {"id": "cam", "name": "测试", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.4",
                "createdBy": "admin", "createdAt": stamp, "updatedAt": stamp, "version": 1,
                "enableResourceMonitor": True, "enableCoredumpMonitor": True,
                "resourceMonitorResult": {"sessionId": "s", "runId": "r", "completedAt": stamp, "status": "PARTIAL"}}
    for prefix in ("resourceMonitorLease", "coredumpLease"):
        resource.update({prefix + "TaskId": "t", prefix + "RunId": "r", prefix + "Generation": 2,
                         prefix + "NodeId": "n", prefix + "Until": stamp + timedelta(seconds=65)})
    task = {"id": "t", "resourceId": "cam", "protocol": "SSH", "desiredState": "RUNNING",
            "status": "COLLECTING", "generation": 2, "nodeId": "n", "runId": "r", "sessionId": "s",
            "coredumpMountSessionId": "s", "coredumpMountRunId": "r", "coredumpCheckedAt": stamp,
            "coredumpMountStatus": "MOUNTED"}
    return resource, task, {"id": "n", "heartbeat": stamp}


def test_current_monitor_results_are_visible_beyond_inline_task_limit(resource_client):
    """列表及详情不能截断实际监控持有者或暴露租约内部采样快照。"""
    db = resource_client.app.state.repo.db
    row, task, node = _rows()
    resource_client.portal.call(db.resources.insert_one, row)
    resource_client.portal.call(db.tasks.insert_many, [dict(task, id="a", sshTarget="SLAVE_1"), task])
    resource_client.portal.call(db.nodes.insert_one, node)
    for path in ("/api/v1/resources", "/api/v1/resources/cam"):
        response = resource_client.get(path, params={"taskLimit": 1})
        assert response.status_code == 200, response.text
        body = response.json()
        item = body["items"][0] if "items" in body else body
        assert item["tasksTruncated"] and item["tasks"][0]["id"] == "a"
        assert item["resourceMonitorState"] == "PARTIAL"
        assert item["coredumpMonitorState"] == "HEALTHY"
        assert item["coredumpMonitorReason"] is None
        assert "resourceMonitorResult" not in item


@pytest.mark.parametrize(("changes", "expected"), [
    ({"sessionId": "next"}, "CHECKING"), ({"generation": 3}, "CHECKING"),
    ({"sshTarget": "SLAVE_1"}, "WAITING"), ({"status": "RECONNECTING"}, "WAITING"),
])
async def test_monitor_evidence_is_session_bound(changes, expected):
    """旧连接、其它代次和不支持监控的连接不得报告正常。"""
    db = AsyncMongoMockClient().db
    row, task, node = _rows()
    await db.nodes.insert_one(node)
    await db.tasks.insert_one(task | changes)
    states = (await resource_monitor_states(db, [row]))["cam"]
    assert {states["resourceMonitorState"], states["coredumpMonitorState"]} == {expected}
    assert states["coredumpMonitorReason"] is None


async def test_sampling_failure_and_recovery_are_independent_of_mount():
    """实际命令失败、恢复、租约失效和过期节点分别影响对应的监控。"""
    db = AsyncMongoMockClient().db
    row, task, node = _rows()
    await db.nodes.insert_one(node)
    await db.resources.insert_one(row)
    await db.tasks.insert_one(task)

    async def states():
        return (await resource_monitor_states(db, [await db.resources.find_one({})]))["cam"]

    async def fail(**kwargs):
        raise TimeoutError

    collector = SimpleNamespace(_closed=asyncio.Event(), session_id="s", ensure_ash_for_monitor=fail)
    runtime = SimpleNamespace(task=task, collector=collector, repo=SimpleNamespace(db=db), stopping=False, retired=False)
    await sample_once(runtime, collector)
    assert await states() == {"resourceMonitorState": "FAILED", "coredumpMonitorState": "HEALTHY",
                              "coredumpMonitorReason": None}
    await db.resources.update_one({}, {"$set": {"resourceMonitorResult.status": "OK",
                                                 "coredumpLeaseUntil": now() - timedelta(seconds=1)}})
    assert await states() == {"resourceMonitorState": "HEALTHY", "coredumpMonitorState": "STALE",
                              "coredumpMonitorReason": None}
    await db.nodes.update_one({}, {"$set": {"heartbeat": now() - timedelta(seconds=16)}})
    stale = await states()
    assert {stale["resourceMonitorState"], stale["coredumpMonitorState"]} == {"STALE"}
    assert stale["coredumpMonitorReason"] is None
    await db.resources.update_one({}, {"$set": {"enableResourceMonitor": False, "enableCoredumpMonitor": False}})
    disabled = await states()
    assert {disabled["resourceMonitorState"], disabled["coredumpMonitorState"]} == {"DISABLED"}
    assert disabled["coredumpMonitorReason"] is None


@pytest.mark.parametrize(("error", "expected"), [
    ("设备配置后未确认 NFS 挂载", "设备配置后未确认 NFS 挂载"),
    ("MountNotConfirmed", "设备配置后未确认 NFS 挂载"),
    ("unexpected secret=never-return-this", "设备挂载检查失败"),
])
async def test_failed_coredump_reason_is_current_and_whitelisted(error, expected):
    """列表只展示当前 FAILED 会话的受控现象，不能回传任务异常原文。"""
    db = AsyncMongoMockClient().db
    row, task, node = _rows()
    task.update({"coredumpMountStatus": "FAILED", "coredumpMountError": error})
    await db.nodes.insert_one(node)
    await db.tasks.insert_one(task)

    states = (await resource_monitor_states(db, [row]))["cam"]

    assert states["coredumpMonitorState"] == "FAILED"
    assert states["coredumpMonitorReason"] == expected
    assert "secret" not in states["coredumpMonitorReason"]
    task["coredumpMountSessionId"] = "old-session"
    await db.tasks.replace_one({"id": task["id"]}, task)
    assert (await resource_monitor_states(db, [row]))["cam"]["coredumpMonitorReason"] is None


async def test_unleased_recent_coredump_failures_use_the_latest_safe_reason():
    """目录准备失败尚未取得租约时仍须可见；多个候选以最新检查解释异常。"""
    db = AsyncMongoMockClient().db
    row, task, node = _rows()
    for prefix in ("coredumpLease", "resourceMonitorLease"):
        for suffix in ("TaskId", "RunId", "Generation", "NodeId", "Until"):
            row.pop(prefix + suffix)
    older = task | {"id": "old", "coredumpMountStatus": "FAILED",
                    "coredumpMountError": "CoredumpDirectoryPrepareFailed",
                    "coredumpCheckedAt": now() - timedelta(seconds=10)}
    newer = task | {"id": "new", "coredumpMountStatus": "FAILED",
                    "coredumpMountError": "设备未提供可解析的挂载表",
                    "coredumpCheckedAt": now() - timedelta(seconds=2)}
    await db.nodes.insert_one(node)
    await db.tasks.insert_many([older, newer])

    states = (await resource_monitor_states(db, [row]))["cam"]

    assert states["coredumpMonitorState"] == "FAILED"
    assert states["coredumpMonitorReason"] == "设备未提供可解析的挂载表"


async def test_reenabled_resource_ignores_failure_from_previous_enable_period():
    """未取得租约时，重新启用也不能复用之前的装配失败。"""
    db = AsyncMongoMockClient().db
    row, task, _ = _rows()
    row.pop("coredumpLeaseTaskId")
    row["coredumpEnabledAt"] = now()
    await db.tasks.insert_one(task | {"coredumpMountStatus": "FAILED",
                                     "coredumpCheckedAt": now() - timedelta(seconds=5)})
    result = (await resource_monitor_states(db, [row]))["cam"]
    assert result["coredumpMonitorState"] == "CHECKING"
    assert result["coredumpMonitorReason"] is None


async def test_preparation_error_after_previous_lease_expired_is_visible():
    """重连准备目录失败在续租之前发生，不能被已释放的旧租约遮住。"""
    db = AsyncMongoMockClient().db
    row, task, node = _rows()
    row["coredumpLeaseUntil"] = now() - timedelta(seconds=5)
    await db.nodes.insert_one(node)
    await db.tasks.insert_one(task | {"coredumpMountStatus": "FAILED",
                                     "coredumpMountError": "CoredumpDirectoryPrepareFailed"})
    result = (await resource_monitor_states(db, [row]))["cam"]
    assert result["coredumpMonitorState"] == "FAILED"
    assert result["coredumpMonitorReason"] == "本机核心转储目录准备失败"


async def test_valid_coredump_owner_supplies_failure_reason_even_with_newer_candidate():
    """有效租约持有者的失败原因不会被其它候选任务覆盖。"""
    db = AsyncMongoMockClient().db
    resource, owner, node = _rows()
    candidate = dict(owner, id="other", nodeId="other-node", coredumpMountStatus="FAILED",
                     coredumpMountError="本机核心转储目录准备失败")
    owner.update(coredumpMountStatus="FAILED", coredumpMountError="设备挂载检查超时",
                 coredumpCheckedAt=owner["coredumpCheckedAt"] - timedelta(seconds=3))
    await db.tasks.insert_many([owner, candidate])
    await db.nodes.insert_one(node)

    result = (await resource_monitor_states(db, [resource]))[resource["id"]]
    assert result["coredumpMonitorState"] == "FAILED"
    assert result["coredumpMonitorReason"] == "设备挂载检查超时"
