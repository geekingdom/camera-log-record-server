"""容器部署的实例围栏与退出后最终快照。

begin 的实例参数必须由宿主机在精确旧容器内查询取得。finalize 只能由部署脚本在
Docker 确认同一容器停止后调用；Mongo 心跳、排空 ACK 和会话消失都不是物理退出证明。
节点仅保存最近一次部署的常量大小记录，不建立持续增长集合。
"""

from __future__ import annotations

import re

from camera_logs.common import audited_mutations
from camera_logs.common.database import now
from camera_logs.node.deployment_recovery import complete_deployment_recovery, prepare_deployment_recovery
from camera_logs.node.deployment_supervisor_journal import prepare_supervisor_journal

_FIELD = "deploymentContainerRecovery"
_UNSAFE = ("incompleteOwner", "missingRun", "runSessionConflict", "ownerChanged",
           "supervisorJournalUnverified", "supervisorJournalOwnerChanged")


def _validate(token, instance):
    """拒绝空身份及非法令牌，避免新协议意外退化为无实例围栏的旧入口。"""
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("部署恢复令牌格式无效")
    if not isinstance(instance, str) or not instance.strip():
        raise ValueError("部署恢复必须指定精确旧 Worker 实例")


def require_safe_snapshot(result):
    """最终快照仍有异常时明确列出计数，绝不通过清理未知 owner 绕过保护。"""
    reasons = [f"{key}={result[key]}" for key in _UNSAFE if result.get(key)]
    if reasons:
        raise RuntimeError("Worker 最终恢复快照存在无法证明的旧运行：" + ", ".join(reasons))


async def begin_container_recovery(repo, token: str, expected_instance: str):
    """持久绑定旧实例和监督日志，撤销准入；活跃会话只作预快照，不要求同时静止。"""
    _validate(token, expected_instance)
    node_id = repo.settings.node_id
    state, journal = prepare_supervisor_journal(repo.settings)
    if state != "prepared" or journal["targetInstanceId"] != expected_instance:
        raise RuntimeError("旧容器 Worker 与 supervisor journal 身份不一致，未停止容器")

    async def bind(session):
        selector = {"id": node_id, "workerInstanceId": expected_instance}
        node = await repo.db.nodes.find_one(selector, session=session)
        if node is None:
            raise RuntimeError("部署目标 Worker 实例已变化，未停止容器")
        previous = node.get(_FIELD) or {}
        if previous and previous.get("state") != "COMPLETED" and previous.get("token") != token:
            raise RuntimeError("节点存在另一未完成部署，请先重放原部署记录")
        if previous.get("token") == token:
            if previous.get("expectedInstance") != expected_instance or previous.get("journal") != journal:
                raise RuntimeError("部署重放的旧实例或 supervisor journal 已变化")
            if previous.get("state") == "COMPLETED":
                return previous
        marker = previous if previous.get("token") == token else {
            "token": token, "expectedInstance": expected_instance, "journal": journal,
            "state": "PREPARING", "createdAt": now(),
        }
        changed = await repo.db.nodes.update_one(selector, {"$set": {
            _FIELD: marker, "restartShuttingDown": True, "accepting": False,
        }}, session=session)
        if not changed.matched_count:
            raise RuntimeError("部署绑定时 Worker 实例已变化")
        return marker

    marker = await audited_mutations.mutation_transaction(repo, bind)
    if marker.get("state") == "COMPLETED":
        return marker["result"]
    # 原始文件在优雅收尾时可能先失去 task 归属，预快照保留这些文件的精确身份。
    # 此时普通会话仍可重连；只有最终退出后的快照才决定是否能释放运行。
    result = await prepare_deployment_recovery(repo, node_id, token=token, expected_instance=expected_instance)
    if result.get("supervisorJournalUnverified") or result.get("supervisorJournalOwnerChanged"):
        require_safe_snapshot(result)
    return result | {"expectedInstance": expected_instance}


async def finalize_container_recovery(repo, token: str, expected_instance: str):
    """外部确认容器退出后复读最终 owner，完成同令牌恢复；失败保留记录供重放。"""
    _validate(token, expected_instance)
    node_id = repo.settings.node_id
    selector = {"id": node_id, "workerInstanceId": expected_instance,
                f"{_FIELD}.token": token, f"{_FIELD}.expectedInstance": expected_instance}
    node = await repo.db.nodes.find_one(selector)
    if node is None:
        raise RuntimeError("未找到绑定精确旧实例的部署记录，禁止生成关闭证明")
    marker = node[_FIELD]
    if marker.get("state") == "COMPLETED":
        return marker["result"]
    state, journal = prepare_supervisor_journal(repo.settings)
    # complete 可能已经退役旧journal、但回应或最终节点写入失败。允许已不存在，
    # 不允许任何其它child/阶段替换原证据；每个后续事务仍带实例CAS。
    if state != "absent" and (state != "prepared" or journal != marker["journal"]):
        raise RuntimeError("旧 Worker supervisor journal 已变化，拒绝恢复后继实例")
    prepared = await prepare_deployment_recovery(
        repo, node_id, token=token, expected_instance=expected_instance, allow_sessionless=True,
    )
    require_safe_snapshot(prepared)
    result = await complete_deployment_recovery(repo, node_id, token, expected_instance=expected_instance)
    if any(result.get(key) for key in ("invalidMarker", "runChanged", "supervisorJournalChanged",
                                        "supervisorJournalUnverified")):
        raise RuntimeError("Worker 恢复证明尚未完成：" + ", ".join(
            f"{key}={value}" for key, value in result.items() if isinstance(value, int) and value))
    changed = await repo.db.nodes.update_one(selector, {"$set": {
        f"{_FIELD}.state": "COMPLETED", f"{_FIELD}.result": result, f"{_FIELD}.completedAt": now(),
        "shutdownToken": expected_instance, "shutdownCompletedAt": now(), "accepting": False,
        "activeTasks": 0, "cleanupTasks": 0,
    }})
    if not changed.matched_count:
        raise RuntimeError("完成部署时节点实例已变化，禁止继续启动")
    return result
