"""按资源页批量核验采集会话和两类设备监控的实际结果。"""

from datetime import UTC, datetime, timedelta

from camera_logs.collection.coredump_lease import _eligible_coredump_task_query
from camera_logs.common.database import now


def _utc(value):
    """Mongo 默认读回无时区 UTC 时间，缺失时间不作为健康证明。"""
    if not isinstance(value, datetime):
        return datetime.min.replace(tzinfo=UTC)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _state(resource, prefix, tasks, online, stamp, candidates, failures):
    """租约只证明控制权，正常还需本次连接的近期成功结果。"""
    core = prefix == "coredump"
    if not resource.get("enableCoredumpMonitor" if core else "enableResourceMonitor"):
        return "DISABLED"
    if resource.get("deletedAt") or resource["id"] not in candidates:
        return "WAITING"
    lease = prefix + "Lease"
    task = tasks.get(resource.get(lease + "TaskId"))
    if not task or task["resourceId"] != resource["id"] or any(
        task.get(key) is None or task[key] != resource.get(lease + key[0].upper() + key[1:])
        for key in ("runId", "generation", "nodeId")
    ):
        # 节点未配置 NFS 或目录准备失败时尚未取得租约。
        return "FAILED" if core and resource["id"] in failures else "CHECKING"
    if task["nodeId"] not in online or _utc(resource.get(lease + "Until")) <= stamp:
        return "STALE"
    if not task.get("sessionId"):
        return "CHECKING"
    if core:
        if task.get("coredumpMountRunId") != task["runId"] or task.get("coredumpMountSessionId") != task["sessionId"]:
            return "CHECKING"
        checked = _utc(task.get("coredumpCheckedAt"))
        state = {"MOUNTED": "HEALTHY", "FAILED": "FAILED"}.get(task.get("coredumpMountStatus"), "CHECKING")
    else:
        result = resource.get("resourceMonitorResult") or {}
        if result.get("sessionId") != task["sessionId"] or result.get("runId") != task["runId"]:
            return "CHECKING"
        checked = _utc(result.get("completedAt"))
        state = {"OK": "HEALTHY", "PARTIAL": "PARTIAL"}.get(result.get("status"), "FAILED")
    if checked < _utc(resource.get(prefix + "EnabledAt")):
        return "CHECKING"
    return state if stamp - timedelta(seconds=120) <= checked <= stamp else "STALE"


async def resource_monitor_states(db, documents):
    """独立于内联任务截断，只保留当前页租约持有者，最多两次查询。"""
    ids = [row["id"] for row in documents if row.get("enableCoredumpMonitor") or row.get("enableResourceMonitor")]
    owners = {row.get(prefix + "LeaseTaskId") for row in documents for prefix in ("coredump", "resourceMonitor")}
    candidates, failures, tasks, online = set(), set(), {}, set()
    stamp = now()
    if ids:
        query = {**_eligible_coredump_task_query({"$in": ids}), "deletedAt": None}
        fields = ("id", "resourceId", "nodeId", "runId", "generation", "sessionId", "coredumpMountStatus",
                  "coredumpMountRunId", "coredumpMountSessionId", "coredumpCheckedAt")
        async for task in db.tasks.find(query, {key: 1 for key in fields}):
            candidates.add(task["resourceId"])
            if task["id"] in owners:
                tasks[task["id"]] = task
            if (task.get("coredumpMountStatus") == "FAILED" and task.get("sessionId")
                    and task.get("coredumpMountSessionId") == task["sessionId"]
                    and task.get("coredumpMountRunId") == task.get("runId")
                    and _utc(task.get("coredumpCheckedAt")) >= stamp - timedelta(seconds=120)):
                failures.add(task["resourceId"])
        if tasks:
            nodes = {"id": {"$in": list({task.get("nodeId") for task in tasks.values()})},
                     "heartbeat": {"$gte": stamp - timedelta(seconds=15)}}
            online = {node["id"] async for node in db.nodes.find(nodes, {"id": 1})}
    return {row["id"]: {
        key: _state(row, prefix, tasks, online, stamp, candidates, failures)
        for key, prefix in (("coredumpMonitorState", "coredump"), ("resourceMonitorState", "resourceMonitor"))
    } for row in documents}
