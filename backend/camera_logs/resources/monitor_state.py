"""按资源页批量核验采集会话和两类设备监控的实际结果。"""

from datetime import UTC, datetime, timedelta

from camera_logs.collection.coredump_lease import _eligible_coredump_task_query
from camera_logs.common.coredump_failure_reason import normalize_coredump_failure_reason
from camera_logs.common.database import now


def _utc(value):
    """Mongo 默认读回无时区 UTC 时间，缺失时间不作为健康证明。"""
    if not isinstance(value, datetime):
        return datetime.min.replace(tzinfo=UTC)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def current_coredump_result(resource, task, stamp):
    """只接受当前运行和会话在最近一次启用后、两分钟内的挂载观测。"""
    checked = _utc(task.get("coredumpCheckedAt"))
    return bool(task.get("runId") and task.get("sessionId")
                and task.get("coredumpMountRunId") == task["runId"]
                and task.get("coredumpMountSessionId") == task["sessionId"]
                and checked >= _utc(resource.get("coredumpEnabledAt"))
                and stamp - timedelta(seconds=120) <= checked <= stamp)


def _state(resource, prefix, tasks, online, stamp, candidates, failures):
    """租约只证明控制权，正常还需本次连接的近期成功结果。"""
    core = prefix == "coredump"
    if not resource.get("enableCoredumpMonitor" if core else "enableResourceMonitor"):
        return "DISABLED", None
    if resource.get("deletedAt") or resource["id"] not in candidates:
        return "WAITING", None
    lease = prefix + "Lease"
    task = tasks.get(resource.get(lease + "TaskId"))
    if not task or task["resourceId"] != resource["id"] or any(
        task.get(key) is None or task[key] != resource.get(lease + key[0].upper() + key[1:])
        for key in ("runId", "generation", "nodeId")
    ):
        # 节点未配置 NFS 或目录准备失败时尚未取得租约。
        return ("FAILED", failures[resource["id"]]) if core and resource["id"] in failures else ("CHECKING", None)
    if task["nodeId"] not in online:
        return "STALE", None
    until = _utc(resource.get(lease + "Until"))
    if until <= stamp:
        # 断线释放后仍保留旧租约字段，重连在领取前失败时应展示本次失败。
        failure = failures.get(resource["id"]) if core else None
        if failure and _utc(failure["coredumpCheckedAt"]) >= until:
            return "FAILED", failure
        return "STALE", None
    if not task.get("sessionId"):
        return "CHECKING", None
    if core:
        if task.get("coredumpMountRunId") != task["runId"] or task.get("coredumpMountSessionId") != task["sessionId"]:
            return "CHECKING", None
        checked = _utc(task.get("coredumpCheckedAt"))
        state = {"MOUNTED": "HEALTHY", "FAILED": "FAILED"}.get(task.get("coredumpMountStatus"), "CHECKING")
    else:
        result = resource.get("resourceMonitorResult") or {}
        if result.get("sessionId") != task["sessionId"] or result.get("runId") != task["runId"]:
            return "CHECKING", None
        checked = _utc(result.get("completedAt"))
        state = {"OK": "HEALTHY", "PARTIAL": "PARTIAL"}.get(result.get("status"), "FAILED")
    if checked < _utc(resource.get(prefix + "EnabledAt")):
        return "CHECKING", None
    if stamp - timedelta(seconds=120) <= checked <= stamp:
        return state, task
    return "STALE", None


def _coredump_failure_reason(state, task):
    """只为当前 FAILED 状态生成白名单原因，未知错误统一收敛避免秘密外泄。"""
    if state != "FAILED" or task is None:
        return None
    return normalize_coredump_failure_reason(task.get("coredumpMountError"))


async def resource_monitor_states(db, documents):
    """独立于内联任务截断，只保留当前页租约持有者，最多两次查询。"""
    ids = [row["id"] for row in documents if row.get("enableCoredumpMonitor") or row.get("enableResourceMonitor")]
    resources = {row["id"]: row for row in documents}
    owners = {row.get(prefix + "LeaseTaskId") for row in documents for prefix in ("coredump", "resourceMonitor")}
    candidates, failure_tasks, tasks, online = set(), {}, {}, set()
    stamp = now()
    if ids:
        query = {**_eligible_coredump_task_query({"$in": ids}), "deletedAt": None}
        fields = ("id", "resourceId", "nodeId", "runId", "generation", "sessionId", "coredumpMountStatus",
                  "coredumpMountError",
                  "coredumpMountRunId", "coredumpMountSessionId", "coredumpCheckedAt")
        async for task in db.tasks.find(query, {key: 1 for key in fields}):
            candidates.add(task["resourceId"])
            if task["id"] in owners:
                tasks[task["id"]] = task
            if (task.get("coredumpMountStatus") == "FAILED"
                    and current_coredump_result(resources[task["resourceId"]], task, stamp)):
                previous = failure_tasks.get(task["resourceId"])
                # 同一资源的多个候选连接可并发报告失败；目录应解释最近一次，
                # 同时不因无租约的目录准备/节点配置失败而丢失真实现象。
                if previous is None or (_utc(task["coredumpCheckedAt"]), task["id"]) > (
                        _utc(previous["coredumpCheckedAt"]), previous["id"]):
                    failure_tasks[task["resourceId"]] = task
        if tasks:
            nodes = {"id": {"$in": list({task.get("nodeId") for task in tasks.values()})},
                     "heartbeat": {"$gte": stamp - timedelta(seconds=15)}}
            online = {node["id"] async for node in db.nodes.find(nodes, {"id": 1})}
    states = {}
    for row in documents:
        coredump_state, coredump_task = _state(row, "coredump", tasks, online, stamp, candidates, failure_tasks)
        states[row["id"]] = {
            "coredumpMonitorState": coredump_state,
            "coredumpMonitorReason": _coredump_failure_reason(
                coredump_state, coredump_task,
            ),
            "resourceMonitorState": _state(row, "resourceMonitor", tasks, online, stamp, candidates, failure_tasks)[0],
        }
    return states
