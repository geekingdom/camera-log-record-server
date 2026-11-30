"""节点健康解释与动态分配在同一指标边界上的回归。"""

from datetime import timedelta

import pytest
from camera_logs.common.database import now
from camera_logs.node.health import node_health, rank_nodes, resource_pressure
from camera_logs.tasks.claim import claim_task
from camera_logs.tasks.scheduler import schedule_once
from test_scheduler_batch import _insert_pending_tasks, _repository


def node(identifier, *, cpu=10, memory=20, capacity=100, upload=0):
    return {"id": identifier, "heartbeat": now(), "diskPercent": 20, "writeLatencyMs": 10,
            "capacity": capacity, "accepting": True, "activeTasks": 0,
            "telemetry": {"sampledAt": now(), "scope": "HOST", "cpuPercent": cpu,
                "memoryPercent": memory, "networkUploadBytesPerSecond": upload, "networkDownloadBytesPerSecond": 0}}


def test_health_reports_unknown_stale_offline_and_real_pressure():
    healthy = node("healthy")
    assert node_health(healthy)["status"] == "HEALTHY"
    busy = node("busy", cpu=97)
    assert node_health(busy)["status"] == "CRITICAL" and resource_pressure(busy)
    assert "CPU" in " ".join(node_health(busy)["reasons"])
    healthy["telemetry"]["sampledAt"] = now() - timedelta(seconds=31)
    assert node_health(healthy)["status"] == "UNKNOWN"
    healthy["heartbeat"] = now() - timedelta(seconds=31)
    assert node_health(healthy)["status"] == "OFFLINE"
    assert node_health(node("first", cpu=None))["status"] == "UNKNOWN"


def test_write_admission_health_warning_requires_current_isolated_slow_session_conclusion():
    """正常结论不应制造慢会话告警；配置变更后的旧结论必须按当前阈值复核。"""
    healthy = node("healthy") | {"writeAdmission": {
        "blocked": False, "scope": "NODE", "reason": "WITHIN_LIMIT", "limitMs": 200,
    }}
    assert node_health(healthy)["status"] == "HEALTHY"
    assert not [reason for reason in node_health(healthy)["reasons"] if "少数会话" in reason]

    isolated = node("isolated") | {"writeLatencyMs": 201, "writeAdmission": {
        "blocked": False, "scope": "SESSION", "reason": "ISOLATED_SLOW_SESSIONS", "limitMs": 200,
    }}
    assert "少数会话" in "".join(node_health(isolated)["reasons"])

    stale = isolated | {"id": "stale", "writeLatencyMs": 300, "writeAdmission": {
        "blocked": False, "scope": "SESSION", "reason": "ISOLATED_SLOW_SESSIONS", "limitMs": 500,
    }}
    reasons = node_health(stale)["reasons"]
    assert node_health(stale)["status"] == "CRITICAL"
    assert "少数会话" not in "".join(reasons)
    assert "写入延迟过高" in "".join(reasons)


def test_selection_uses_capacity_ratios_cpu_memory_and_network():
    small, large = node("small", capacity=10), node("large", capacity=100)
    assert rank_nodes([small, large], {"small": 5, "large": 10})[0][1] == "large"
    busy, quiet = node("busy", cpu=85, memory=80), node("quiet")
    assert rank_nodes([busy, quiet], {"busy": 0, "quiet": 1})[0][1] == "quiet"
    assert rank_nodes([node("a", upload=10000000), node("b")], {})[0][1] == "b"
    assert rank_nodes([node("cpu", cpu=95), node("memory", memory=95)], {}) == []
    assert rank_nodes([node("full", capacity=1)], {"full": 1}) == []


def test_selection_keeps_unknown_metrics_conservative():
    """节点排序只按节点负载；资源级 NFS 能力在领取事务中结合资源快照核验。"""
    measured, unknown = node("measured"), node("unknown")
    unknown.pop("telemetry")
    assert rank_nodes([unknown, measured], {})[0][1] == "measured"
    assert rank_nodes([unknown], {})[0][1] == "unknown"
    assert rank_nodes([node("zero", capacity=0)], {}) == []
    measured["telemetry"]["cpuPercent"] = 99
    measured["telemetry"]["sampledAt"] = now() - timedelta(minutes=1)
    assert rank_nodes([measured], {})[0][1] == "measured"


def test_buffer_pressure_affects_admission_and_cost_without_hiding_old_nodes():
    """缓冲拥塞独立参与准入和排序；旧版无性能字段的节点仍按既有规则判断。"""
    congested, clear = node("a"), node("b")
    congested["performanceStatus"] = {
        "buffer": {"reservedBytes": 900, "limitBytes": 1000},
        "admissionBlocked": False,
    }
    assert rank_nodes([congested, clear], {})[0][1] == "b"
    congested["performanceStatus"]["admissionBlocked"] = True
    assert resource_pressure(congested)
    assert rank_nodes([congested, clear], {}) == rank_nodes([clear], {})
    assert node_health(congested)["status"] == "CRITICAL"
    assert "缓冲" in " ".join(node_health(congested)["reasons"])


def test_archive_backlog_warns_without_disconnecting_collection():
    """归档等待告警不等于采集连接失败，也不自动阻断尚有余量的节点。"""
    delayed = node("archive")
    delayed["performanceStatus"] = {"archives": {"pendingJobs": 3, "oldestSeconds": 301}}
    assert node_health(delayed)["status"] == "WARNING"
    assert not resource_pressure(delayed)
    assert rank_nodes([delayed], {})[0][1] == "archive"


def test_archive_recovery_blocker_is_health_warning_not_budget_advice():
    """收据/完整性阻断必须在心跳健康中明确可见，且不阻止既有采集。"""
    blocked = node("archive-recovery")
    blocked["performanceStatus"] = {"archives": {
        "pendingJobs": 2, "waitingJobs": 0, "recoveryBlockedJobs": 2,
        "recoveryError": "收据完整性校验失败",
    }}

    reasons = node_health(blocked)["reasons"]
    assert node_health(blocked)["status"] == "WARNING"
    assert any("恢复受阻 2 个：收据完整性校验失败" in reason for reason in reasons)
    assert not resource_pressure(blocked)


def test_archive_recovery_blocker_does_not_masquerade_as_budget_waiting():
    """最老目标若均为安全受阻项，不能再建议调高后台读取预算。"""
    blocked = node("archive-recovery-only")
    blocked["performanceStatus"] = {"archives": {
        "pendingJobs": 1, "waitingJobs": 0, "runningJobs": 0, "oldestSeconds": 301,
        "recoveryBlockedJobs": 1, "recoveryError": "收据结构无效",
    }}

    reasons = node_health(blocked)["reasons"]
    assert len(reasons) == 1
    assert "恢复受阻 1 个：收据结构无效" in reasons[0]
    assert "读取预算" not in reasons[0]


def test_archive_recovery_blocker_does_not_attribute_its_age_to_other_waiting_jobs():
    """受阻目标与普通等待混合时，全部 pending 的年龄也不能触发错误预算建议。"""
    blocked = node("archive-recovery-mixed")
    blocked["performanceStatus"] = {"archives": {
        "pendingJobs": 2, "waitingJobs": 1, "runningJobs": 0, "oldestSeconds": 301,
        "recoveryBlockedJobs": 1, "recoveryError": "收据结构无效",
    }}

    reasons = node_health(blocked)["reasons"]
    assert len(reasons) == 1
    assert "恢复受阻 1 个：收据结构无效" in reasons[0]


@pytest.mark.usefixtures("mock_claim_transaction")
async def test_claim_rechecks_pressure_before_creating_run_or_lock(tmp_path):
    repo = await _repository(tmp_path)
    await _insert_pending_tasks(repo, 1)
    await repo.db.nodes.insert_one(node("changed", memory=99))
    task = await repo.get("tasks", "task-0")
    assert await claim_task(repo, task, "changed") is None
    assert await repo.db.endpoint_locks.count_documents({}) == 0
    assert await repo.db.runs.count_documents({}) == 0


@pytest.mark.usefixtures("mock_claim_transaction")
async def test_scheduler_assigns_pending_task_to_lower_cost_node(tmp_path):
    """调度器须按实际领取结果选择低负载节点，而非仅验证 rank_nodes 输出。"""
    repo = await _repository(tmp_path)
    await _insert_pending_tasks(repo, 1)
    await repo.db.nodes.insert_many([node("busy", cpu=85, memory=80), node("quiet", cpu=10, memory=10)])
    await schedule_once(repo)
    assert (await repo.db.tasks.find_one({"id": "task-0"}))["nodeId"] == "quiet"


@pytest.mark.usefixtures("mock_claim_transaction")
async def test_ssh_slave_does_not_require_coredump_nfs_for_schedule_or_claim(tmp_path):
    """SSH 从机不运行资源级 Coredump，调度和领取都不能要求 NFS 节点。"""
    repo = await _repository(tmp_path)
    await _insert_pending_tasks(repo, 1)
    await repo.db.tasks.update_one(
        {"id": "task-0"},
        {"$set": {"resourceId": "resource", "protocol": "SSH", "sshTarget": "SLAVE_1"}},
    )
    await repo.db.resources.insert_one({
        "id": "resource", "ip": "127.0.0.1", "deletedAt": None,
        "healthStatus": "ONLINE", "enableCoredumpMonitor": True,
    })
    await repo.db.nodes.insert_one(node("without-nfs") | {"capabilities": {"coredumpNfs": False}})

    await schedule_once(repo)

    assert (await repo.db.tasks.find_one({"id": "task-0"}))["nodeId"] == "without-nfs"
