"""受控 Worker 部署的旧运行关闭证明与保守调度释放。

部署CLI通过begin/finalize绑定容器实例，分别调用此模块的预快照和最终快照；在Docker
实际确认旧容器停止后执行complete。prepare/complete仍供监督器及旧部署记录重放。关闭证明可供原始日志归档恢复使用，而任务锁仅在
用户仍保持 RUNNING 意图且归属未变化时释放，未知连接、普通失联和用户暂停均不推断为
可重新采集。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from collections import Counter
from typing import Any

from pymongo import AsyncMongoClient

from camera_logs.common import audited_mutations
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.common.models import new_id
from camera_logs.node.deployment_supervisor_journal import (
    prepare_supervisor_journal,
    retire_supervisor_journal,
)

_TOKEN = re.compile(r"[0-9a-f]{32}")
_IDENTITY = ("id", "taskId", "runId", "nodeId", "generation", "sessionId")
_FILE_IDENTITY = ("id", "path", "sessionId")
_SUPERVISOR_MARKER = "deploymentSupervisorJournal"


def _task_identity(task: dict[str, Any], *, allow_sessionless: bool = False) -> dict[str, Any] | None:
    """提取可证明的旧 owner 身份，缺少任何字段时不建立部署恢复前提。"""
    values = {
        "id": task.get("id"), "taskId": task.get("id"), "runId": task.get("runId"),
        "nodeId": task.get("nodeId"), "generation": task.get("generation"),
        "sessionId": task.get("sessionId"),
    }
    required = _IDENTITY[:-1] if allow_sessionless else _IDENTITY
    return values if all(values[key] is not None for key in required) else None


def _owner_filter(identity: dict[str, Any]) -> dict[str, Any]:
    """构造包含会话代次的完整 owner 条件，不能退化为仅 task 或 run 标识。"""
    return {"id": identity["taskId"], "runId": identity["runId"], "nodeId": identity["nodeId"],
            "generation": identity["generation"], "sessionId": identity["sessionId"]}


def _run_owner_filter(identity: dict[str, Any]) -> dict[str, Any]:
    """匹配 run 的持久 owner；会话由部署令牌在关闭证明时一次性固化。"""
    return {"id": identity["runId"], "taskId": identity["taskId"], "nodeId": identity["nodeId"],
            "generation": identity["generation"]}


def _control_filter(task: dict[str, Any]) -> dict[str, Any]:
    """固定本次读取到的控制围栏，避免 prepare 覆盖并发 STOP 或 PAUSE。"""
    return {"controlClaimVersion": task.get("controlClaimVersion"),
            "controlOperationId": task.get("controlOperationId")}


def _sessionless_filter(sessionless: bool) -> dict[str, Any]:
    """无会话恢复接受 null 或缺字段，两者都表示尚未建立持久会话。"""
    return {"sessionId": None} if sessionless else {}


async def _require_instance(repo, node_id, expected_instance, session):
    """事务内实际写节点围栏，与并发实例接管形成写冲突，禁止只读检查后越权恢复。"""
    if expected_instance is None:
        return
    changed = await repo.db.nodes.update_one(
        {"id": node_id, "workerInstanceId": expected_instance},
        {"$inc": {"instanceRecoveryVersion": 1}}, session=session,
    )
    if not changed.matched_count:
        raise RuntimeError("恢复目标 Worker 实例已变化，禁止修改后继运行")


async def prepare_deployment_recovery(repo: Any, node_id: str, *, token: str | None = None,
                                      expected_instance: str | None = None,
                                      allow_sessionless: bool = False) -> dict[str, Any]:
    """冻结目标节点所有精确旧 owner，返回部署脚本后续必须携带的随机令牌。"""
    token = token or new_id()
    if not _TOKEN.fullmatch(token):
        raise ValueError("部署恢复令牌格式无效")
    result: Counter[str] = Counter()
    prepared_at = now().isoformat()
    candidates = [task["id"] async for task in repo.db.tasks.find({"nodeId": node_id}, {"id": 1})]
    for candidate_id in candidates:
        async def commit(session, *, identifier=candidate_id):
            """事务内读取当前 owner/控制围栏，避免扫描快照误拒绝合法会话切换。"""
            await _require_instance(repo, node_id, expected_instance, session)
            task = await repo.db.tasks.find_one({"id": identifier, "nodeId": node_id}, session=session)
            if task is None:
                return "ownerDeparted"
            identity = _task_identity(task, allow_sessionless=allow_sessionless)
            if identity is None:
                if task.get("status") != "PENDING" or task.get("runId") is not None or task.get("sessionId") is not None:
                    return "incompleteOwner"
                released = await repo.db.tasks.update_one(
                    {"id": identifier, "nodeId": node_id, "status": "PENDING", "runId": None,
                     "sessionId": task.get("sessionId")},
                    {"$set": {"nodeId": None, "status": "STOPPED", "updatedAt": now()}}, session=session,
                )
                return "pendingReleased" if released.modified_count else "ownerChanged"
            sessionless = identity["sessionId"] is None
            if sessionless and (expected_instance is None or task.get("status") != "PENDING"):
                return "incompleteOwner"
            marker = identity | {
                "token": token, "preparedAt": prepared_at, "desiredState": task.get("desiredState"),
                **_control_filter(task),
                **({"sessionless": True} if sessionless else {}),
            }
            run = await repo.db.runs.find_one(_run_owner_filter(identity), session=session)
            if run is None:
                return "missingRun"
            if (sessionless and run.get("sessionId") is not None) or (
                    not sessionless and run.get("sessionId") not in {None, identity["sessionId"]}):
                return "runSessionConflict"
            changed = await repo.db.tasks.update_one(
                _owner_filter(identity) | _control_filter(task) | _sessionless_filter(sessionless),
                {"$set": {"deploymentRecovery": marker}}, session=session,
            )
            if not changed.matched_count:
                return "ownerChanged"
            changed = await repo.db.runs.update_one(
                _run_owner_filter(identity) | {"sessionId": run.get("sessionId")} | _sessionless_filter(sessionless),
                {"$set": {"deploymentRecovery": marker}}, session=session,
            )
            if not changed.matched_count:
                raise RuntimeError("部署预备运行归属在事务中变化")
            files = [item async for item in repo.db.files.find({
                "taskId": identity["taskId"], "runId": identity["runId"],
                "nodeId": identity["nodeId"], "status": "OPEN",
            }, session=session)]
            for file in files:
                if any(file.get(key) in (None, "") for key in _FILE_IDENTITY):
                    raise RuntimeError("部署预备原始日志身份不完整")
                file_marker = marker | {
                    "fileId": file["id"], "path": file["path"], "sessionId": file["sessionId"],
                    "createdAt": file.get("createdAt"), "watermark": file.get("bytes"),
                    "firstSequence": file.get("firstSequence"),
                }
                changed = await repo.db.files.update_one(
                    {"id": file["id"], "path": file["path"], "sessionId": file["sessionId"],
                     "status": "OPEN"},
                    {"$set": {"deploymentRecovery": file_marker}}, session=session,
                )
                if not changed.matched_count:
                    raise RuntimeError("部署预备原始日志在事务中变化")
            return "prepared"

        result[await audited_mutations.mutation_transaction(repo, commit)] += 1
    journal_state, journal_marker = prepare_supervisor_journal(repo.settings)
    if journal_state == "prepared":
        marker = {"token": token, **journal_marker}
        changed = await repo.db.nodes.update_one(
            {"id": node_id, "workerInstanceId": journal_marker["targetInstanceId"]},
            {"$set": {_SUPERVISOR_MARKER: marker}},
        )
        result["supervisorJournalPrepared" if changed.matched_count else "supervisorJournalOwnerChanged"] += 1
    elif journal_state == "absent":
        result["supervisorJournalAbsent"] += 1
    else:
        result["supervisorJournalUnverified"] += 1
    return {"token": token, "nodeId": node_id, "candidates": len(candidates), **dict(result)}


async def complete_deployment_recovery(repo: Any, node_id: str, token: str,
                                       *, expected_instance: str | None = None) -> dict[str, Any]:
    """在容器停止已由外部确认后写关闭证明，并仅释放仍可重新调度的原 owner。"""
    if not _TOKEN.fullmatch(token):
        raise ValueError("部署恢复令牌格式无效")
    result: Counter[str] = Counter()
    cursor = repo.db.runs.find({"deploymentRecovery.token": token, "deploymentRecovery.nodeId": node_id})
    markers = [run async for run in cursor]
    for marker in markers:
        outcome = await _complete_run(repo, node_id, token, marker, expected_instance=expected_instance)
        result.update(outcome)
    node = await repo.db.nodes.find_one({"id": node_id, f"{_SUPERVISOR_MARKER}.token": token})
    if node is not None:
        journal_result = retire_supervisor_journal(repo.settings, node[_SUPERVISOR_MARKER])
        result[f"supervisorJournal{journal_result.title()}"] += 1
        if journal_result in {"retired", "absent"}:
            await repo.db.nodes.update_one(
                {"id": node_id, f"{_SUPERVISOR_MARKER}.token": token,
                 f"{_SUPERVISOR_MARKER}.digest": node[_SUPERVISOR_MARKER].get("digest")},
                {"$unset": {_SUPERVISOR_MARKER: ""}},
            )
    return {"token": token, "nodeId": node_id, "preparedRuns": len(markers), **dict(result)}


async def _complete_run(repo: Any, node_id: str, token: str, marker: dict[str, Any],
                        *, expected_instance: str | None = None) -> Counter[str]:
    """原子完成单个 run；证明写入和任务释放分别判断，避免用户控制意图被覆盖。"""
    prepared = marker.get("deploymentRecovery") or {}
    identity = {key: prepared.get(key) for key in _IDENTITY}
    sessionless = prepared.get("sessionless") is True
    required = _IDENTITY[:-1] if sessionless else _IDENTITY
    if (identity.get("nodeId") != node_id or any(identity.get(key) is None for key in required)
            or (sessionless and identity["sessionId"] is not None)):
        return Counter(invalidMarker=1)

    async def commit(session):
        """先固化 immutable proof，再按当前 task 控制状态决定是否允许释放。"""
        await _require_instance(repo, node_id, expected_instance, session)
        current_run = await repo.db.runs.find_one(
            _run_owner_filter(identity) | {"deploymentRecovery.token": token} | _sessionless_filter(sessionless),
            session=session,
        )
        if current_run is None:
            return Counter(runChanged=1)
        task = await repo.db.tasks.find_one(
            _owner_filter(identity) | {"deploymentRecovery.token": token} | _sessionless_filter(sessionless),
            session=session,
        )
        foreign = await repo.db.endpoint_locks.find_one(
            {"taskId": identity["taskId"], "runId": {"$ne": identity["runId"]}}, session=session,
        )
        if task is not None and foreign is not None:
            # 未消费 marker 即中止整笔事务；旧容器已经停止时可由同 token 重试，不留下死 owner。
            raise RuntimeError("部署恢复发现后继运行锁")
        # 优雅退出可能已经清除节点归属。仍指向同一运行的暂停意图必须保留预算；
        # 已迁移的新运行只用于识别竞争，绝不能修改它的任务或端点锁。
        current_task = task or await repo.db.tasks.find_one({"id": identity["taskId"]}, session=session)
        preserve_paused_run = bool(current_task and current_task.get("runId") == identity["runId"]
                                   and current_task.get("desiredState") == "PAUSED")
        control_matches = (
            task is not None and task.get("desiredState") == "RUNNING"
            and task.get("controlClaimVersion") == prepared.get("controlClaimVersion")
            and task.get("controlOperationId") == prepared.get("controlOperationId")
            and task.get("resourceDeleted") is not True
        )
        proof = {
            "token": token, "nodeId": node_id, "taskId": identity["taskId"], "runId": identity["runId"],
            "generation": identity["generation"], "sessionId": identity["sessionId"],
            "confirmedAt": now().isoformat(),
        }
        run_query = _run_owner_filter(identity) | {"deploymentRecovery.token": token}
        if sessionless:
            run_query |= _sessionless_filter(True)
        else:
            run_query["$or"] = [
                {"sessionId": {"$exists": False}}, {"sessionId": None}, {"sessionId": identity["sessionId"]},
            ]
        changed = await repo.db.runs.update_one(
            run_query,
            {"$set": {"sessionId": identity["sessionId"], "deploymentClosedProof": proof,
                      **({} if preserve_paused_run else {"endedAt": now(), "endReason": "CONTROLLED_DEPLOYMENT"})},
             "$unset": {"deploymentRecovery": ""}},
            session=session,
        )
        if not changed.matched_count:
            raise RuntimeError("部署关闭证明在事务中变化")
        files = [item async for item in repo.db.files.find({
            "deploymentRecovery.token": token, "deploymentRecovery.nodeId": node_id,
            "deploymentRecovery.taskId": identity["taskId"], "deploymentRecovery.runId": identity["runId"],
            "deploymentRecovery.generation": identity["generation"], "status": "OPEN",
        }, session=session)]
        for file in files:
            marker = file.get("deploymentRecovery") or {}
            file_proof = proof | {"fileId": marker.get("fileId"), "path": marker.get("path"),
                                  "sessionId": marker.get("sessionId"), "createdAt": marker.get("createdAt"),
                                  "watermark": marker.get("watermark"),
                                  "firstSequence": marker.get("firstSequence")}
            changed = await repo.db.files.update_one(
                {"id": marker.get("fileId"), "path": marker.get("path"), "sessionId": marker.get("sessionId"),
                 "status": "OPEN", "deploymentRecovery.token": token},
                {"$set": {"deploymentClosedProof": file_proof}, "$unset": {"deploymentRecovery": ""}},
                session=session,
            )
            if not changed.matched_count:
                raise RuntimeError("部署关闭原始日志在事务中变化")
        # READY 已由归档发布协议确认完整，不再为原raw伪造新路径的关闭证明。
        # 仅退休同token/旧运行的临时标记，不改变归档路径、状态或文件正文。
        await repo.db.files.update_many({
            "deploymentRecovery.token": token, "deploymentRecovery.nodeId": node_id,
            "deploymentRecovery.taskId": identity["taskId"], "deploymentRecovery.runId": identity["runId"],
            "deploymentRecovery.generation": identity["generation"], "status": "READY",
        }, {"$unset": {"deploymentRecovery": ""}}, session=session)
        outcome = Counter(proved=1)
        if task is None:
            # 旧 Worker 优雅关闭可能先释放 task owner；冻结文件仍是已停止容器留下的
            # 唯一可验证原始日志，必须完成 proof，但不能触碰后继任务或其锁。
            return outcome | Counter(taskChanged=1)
        if not control_matches:
            if task.get("protocol") == "SSH":
                from camera_logs.collection.ssh_admission import release_task_slots
                await release_task_slots(repo, task, session=session)
            # 暂停只保留预算与run，已退出容器中的命令不能继续处于发送中。
            # UNKNOWN 不重发、不退预算，与正常暂停收尾保持一致。
            for old, new in (("SENDING", "UNKNOWN"), ("QUEUED", "CANCELLED")):
                await repo.db.commands.update_many(
                    {"taskId": identity["taskId"], "runId": identity["runId"], "status": old},
                    {"$set": {"status": new, "completedAt": now()}}, session=session,
                )
            changed = await repo.db.tasks.update_one(
                _owner_filter(identity) | {"deploymentRecovery.token": token},
                {"$set": {"nodeId": None, "status": "PAUSED" if task.get("desiredState") == "PAUSED" else "STOPPED",
                          "updatedAt": now()}, "$unset": {"deploymentRecovery": ""}}, session=session,
            )
            if not changed.matched_count:
                raise RuntimeError("部署恢复控制状态在事务中变化")
            await repo.db.endpoint_locks.delete_one(
                {"taskId": identity["taskId"], "runId": identity["runId"]}, session=session,
            )
            return outcome | Counter(controlChanged=1)
        if task.get("protocol") == "SSH":
            from camera_logs.collection.ssh_admission import release_task_slots
            await release_task_slots(repo, task, session=session)
        for old, new in (("SENDING", "UNKNOWN"), ("QUEUED", "CANCELLED")):
            await repo.db.commands.update_many(
                {"taskId": identity["taskId"], "runId": identity["runId"], "status": old},
                {"$set": {"status": new, "completedAt": now()}}, session=session,
            )
        changed = await repo.db.tasks.update_one(
            _owner_filter(identity) | {"deploymentRecovery.token": token, "desiredState": "RUNNING",
                                       "controlClaimVersion": prepared.get("controlClaimVersion"),
                                       "controlOperationId": prepared.get("controlOperationId"),
                                       "resourceDeleted": {"$ne": True}},
            {"$set": {"nodeId": None, "status": "STOPPED", "error": None, "restartRequested": False,
                      "updatedAt": now(), "recoveryReason": "CONTROLLED_DEPLOYMENT"},
             "$unset": {"deploymentRecovery": "", "plannedRestart": "", "plannedRestartNodeId": "",
                        "plannedRestartToken": "", "closedReceipt": "", "admissionDrainNodeId": "",
                        "admissionDrainRequestedAt": "", "admissionDrainConfigVersion": ""}}, session=session,
        )
        if not changed.matched_count:
            # 此前已在本事务调整 SSH 名额和命令状态，CAS 丢失必须整体回滚，不能半收尾。
            raise RuntimeError("部署恢复任务归属在事务中变化")
        await repo.db.endpoint_locks.delete_one(
            {"taskId": identity["taskId"], "runId": identity["runId"]}, session=session,
        )
        return outcome | Counter(released=1)

    return await audited_mutations.mutation_transaction(repo, commit)


async def _main(options) -> None:
    """建立一次性 Mongo 连接，执行指定阶段并以固定 JSON 向部署脚本报告结果。"""
    settings = Settings()
    client = AsyncMongoClient(settings.mongo_uri, serverSelectionTimeoutMS=5000, tz_aware=True,
                              w="majority", journal=True)
    try:
        repo = Repository(client[settings.database_name], settings)
        await repo.initialize()
        if options.phase in {"begin", "finalize"}:
            from camera_logs.node.deployment_container_recovery import (
                begin_container_recovery,
                finalize_container_recovery,
            )
            handler = begin_container_recovery if options.phase == "begin" else finalize_container_recovery
            result = await handler(repo, options.token, options.expected_instance)
        else:
            result = await (prepare_deployment_recovery(repo, settings.node_id) if options.phase == "prepare"
                            else complete_deployment_recovery(repo, settings.node_id, options.token))
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    finally:
        await client.close()


def main() -> None:
    """解析一次性部署恢复命令；complete 必须显式带 prepare 返回的令牌。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "complete", "begin", "finalize"))
    parser.add_argument("--token")
    parser.add_argument("--expected-instance")
    options = parser.parse_args()
    if options.phase != "prepare" and not options.token:
        parser.error("恢复阶段必须提供 --token")
    if options.phase in {"begin", "finalize"} and not options.expected_instance:
        parser.error("容器恢复必须提供 --expected-instance")
    asyncio.run(_main(options))


if __name__ == "__main__":
    main()
