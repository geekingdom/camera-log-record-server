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
    assert set((await resource_monitor_states(db, [row]))["cam"].values()) == {expected}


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
    assert await states() == {"resourceMonitorState": "FAILED", "coredumpMonitorState": "HEALTHY"}
    await db.resources.update_one({}, {"$set": {"resourceMonitorResult.status": "OK",
                                                 "coredumpLeaseUntil": now() - timedelta(seconds=1)}})
    assert await states() == {"resourceMonitorState": "HEALTHY", "coredumpMonitorState": "STALE"}
    await db.nodes.update_one({}, {"$set": {"heartbeat": now() - timedelta(seconds=16)}})
    assert set((await states()).values()) == {"STALE"}
    await db.resources.update_one({}, {"$set": {"enableResourceMonitor": False, "enableCoredumpMonitor": False}})
    assert set((await states()).values()) == {"DISABLED"}
