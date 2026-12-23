"""阻塞采集运行的关闭收据与单任务外部隔离确认。"""

from fastapi import HTTPException
from pymongo import ReturnDocument
from pymongo.errors import PyMongoError

from camera_logs.common import audited_mutations
from camera_logs.common.database import now
from camera_logs.common.models import new_id
from camera_logs.common.observability import redact
from camera_logs.common.ownership import owner_filter
from camera_logs.common.security import authorize
from camera_logs.tasks.control import _guard_resources


async def recover_planned_restart_tasks(repo, node_id: str) -> int:
    """原子消费同一关闭 token 下、已证明关闭的计划重启任务。

    deploy-all 重启 Worker 时，旧心跳可能在进程退出与新进程启动之间过期，
    调度器会先把运行任务标为 BLOCKED。只有节点自身已经持久化
    ``shuttingDownAt``、``shutdownCompletedAt``和实例 token、节点仍未重新准入时，才允许把本节点
    的任务视为旧实例已随计划重启结束；未知失联节点仍必须走原有隔离收据流程。
    任务也必须保存同一个 ``plannedRestartToken``。未建连的 PENDING 任务可以直接
    回收；其它状态必须持有与当前 run、代次、节点和会话一致的关闭收据。每项回收
    在独立事务内完成，不能先释放旧锁再发现任务控制意图已经变化。
    """
    node = await repo.db.nodes.find_one({"id": node_id})
    if not node or node.get("accepting") or not node.get("shuttingDownAt") \
            or not node.get("shutdownCompletedAt") or not node.get("shutdownToken"):
        return 0
    token = node["shutdownToken"]
    recovered = 0
    async for task in repo.db.tasks.find({
        "nodeId": node_id, "plannedRestart": True, "desiredState": "RUNNING", "deletedAt": None,
        "plannedRestartToken": token,
        "status": {"$in": ["BLOCKED", "PENDING", "CONNECTING", "COLLECTING", "RECONNECTING"]},
        "resourceDeleted": {"$ne": True},
    }):
        if await _recover_planned_restart_task(repo, task, node_id, token):
            recovered += 1
    return recovered


async def _recover_planned_restart_task(repo, task, node_id: str, token: str) -> bool:
    """在精确 owner、关闭 token 和关闭证据仍有效时收尾一个旧运行。"""
    statuses = ["BLOCKED", "PENDING", "CONNECTING", "COLLECTING", "RECONNECTING"]

    async def commit(session):
        # 新 Worker 已开始心跳或后续退出覆盖 token 时，旧窗口不能再消费任务。
        node = await repo.db.nodes.find_one_and_update({
            "id": node_id, "accepting": False, "shutdownToken": token,
            "shuttingDownAt": {"$exists": True}, "shutdownCompletedAt": {"$exists": True},
        }, {"$inc": {"plannedRestartRecoveryVersion": 1}}, session=session,
        return_document=ReturnDocument.AFTER)
        if node is None:
            return False
        current = await repo.db.tasks.find_one(
            owner_filter(task) | {"plannedRestart": True, "plannedRestartToken": token,
                                  "desiredState": "RUNNING", "deletedAt": None, "resourceDeleted": {"$ne": True},
                                  "status": {"$in": statuses}},
            session=session,
        )
        if current is None:
            return False
        # PENDING 只有尚未写入会话时才证明尚未建连；其它状态须有精确关闭收据。
        if (current["status"] == "PENDING" and current.get("sessionId") is not None) or (
                current["status"] != "PENDING" and not matching_closed_receipt(current)):
            return False
        run_id, timestamp = current.get("runId"), now()
        if not run_id or current.get("generation") is None:
            return False
        foreign = await repo.db.endpoint_locks.find_one(
            {"taskId": current["id"], "runId": {"$ne": run_id}}, session=session,
        )
        if foreign is not None:
            return False
        if current.get("protocol") == "SSH":
            from camera_logs.collection.ssh_admission import release_task_slots
            await release_task_slots(repo, current, session=session)
        await repo.db.endpoint_locks.delete_one(
            {"taskId": current["id"], "runId": run_id}, session=session,
        )
        await repo.db.runs.update_one(
            {"id": run_id, "taskId": current["id"], "endedAt": None},
            {"$set": {"endedAt": timestamp, "endReason": "PLANNED_NODE_RESTART"}}, session=session,
        )
        for old, new in (("SENDING", "UNKNOWN"), ("QUEUED", "CANCELLED")):
            await repo.db.commands.update_many(
                {"taskId": current["id"], "runId": run_id, "status": old},
                {"$set": {"status": new, "completedAt": timestamp}}, session=session,
            )
        changed = await repo.db.tasks.update_one(
            owner_filter(current) | {"plannedRestart": True, "plannedRestartToken": token,
                                     "desiredState": "RUNNING", "status": current["status"]},
            {"$set": {"nodeId": None, "status": "STOPPED", "error": None,
                      "restartRequested": False, "updatedAt": timestamp,
                      "recoveryReason": "PLANNED_NODE_RESTART"},
             "$unset": {"plannedRestart": "", "plannedRestartNodeId": "", "plannedRestartToken": "",
                        "closedReceipt": "", "failoverFenceRetryAt": "", "failoverConsumeRetryAt": ""}},
            session=session,
        )
        if not changed.matched_count:
            # 同一事务中任何控制 CAS 未命中都不能提交已经执行的收尾写入。
            raise RuntimeError("计划重启回收任务归属在事务中变化")
        return True

    return await audited_mutations.mutation_transaction(repo, commit)


async def record_closed_receipt(repo, task, instance_id: str, session_id: str | None, *, reason: str | None = None) -> None:
    """在传输和日志收尾完成后固化精确 owner 收据，供数据库收尾重试使用。"""
    if not session_id:
        raise RuntimeError("运行关闭后缺少实际会话标识，不能确认收据")
    receipt = {
        "taskId": task["id"], "runId": task["runId"], "generation": task.get("generation"),
        "nodeId": task.get("nodeId"), "sessionId": session_id,
        "instanceId": instance_id, "closedAt": now(),
    }
    if reason:
        receipt["reason"] = reason
    # 自围栏已证明同一运行的物理关闭后，Tick 的普通隔离收尾可能稍后完成。
    # 该收尾不得把完全相同 owner 的 AUTO_FAILOVER_FENCED 收据降级为普通收据。
    if reason is None:
        current = await repo.db.tasks.find_one(owner_filter(task), {"closedReceipt": 1})
        existing = (current or {}).get("closedReceipt") or {}
        if existing.get("reason") == "AUTO_FAILOVER_FENCED" and all(
            existing.get(key) == receipt.get(key)
            for key in ("taskId", "runId", "generation", "nodeId", "sessionId", "instanceId")
        ):
            return
    await repo.db.tasks.update_one(owner_filter(task), {"$set": {"closedReceipt": receipt}})


def matching_closed_receipt(task) -> bool:
    """只信任与当前任务归属完整相同的收据，旧 run 或后继 owner 一律不可复用。"""
    receipt = task.get("closedReceipt") or {}
    keys = ("runId", "generation", "nodeId", "sessionId")
    return all(task.get(key) is not None and receipt.get(key) == task.get(key) for key in keys) \
        and receipt.get("taskId") == task.get("id") and bool(receipt.get("instanceId")) \
        and receipt.get("closedAt") is not None


async def accepted_restart(repo, task, session):
    """仅重放当前控制指针的已接受恢复，不能复用用户停止前的旧请求。"""
    if task.get("desiredState") != "RUNNING" or task.get("status") == "BLOCKED":
        return None
    statuses = ["PENDING"]
    if task.get("status") == "COLLECTING":
        statuses.append("SUCCEEDED")
    return await repo.db.operations.find_one({
        "id": task.get("controlOperationId"), "taskId": task["id"],
        "action": "restart-blocked", "status": {"$in": statuses},
    }, session=session)


async def finish_blocked_run(repo, task, session, *, restart, operation_id=None, evidence=None):
    """在调用方事务内收尾已证实关闭的运行；已删除任务只能停止，不能重新启动。"""
    task_id, run_id, timestamp = task["id"], task.get("runId"), now()
    from camera_logs.collection.ssh_admission import release_task_slots

    # 调用方已验证精确关闭收据或管理员物理隔离证明；失联超时本身不会进入此处。
    if task.get("protocol") == "SSH":
        await release_task_slots(repo, task, session=session)
    foreign = await repo.db.endpoint_locks.find_one(
        {"taskId": task_id, "runId": {"$ne": run_id}}, session=session,
    )
    if foreign:
        raise HTTPException(409, "任务存在后继运行锁，不能释放旧运行")
    await repo.db.endpoint_locks.delete_one({"taskId": task_id, "runId": run_id}, session=session)
    await repo.db.runs.update_one({"id": run_id, "taskId": task_id}, {"$set": {"endedAt": timestamp}}, session=session)
    for old, new in (("SENDING", "UNKNOWN"), ("QUEUED", "CANCELLED")):
        await repo.db.commands.update_many({"taskId": task_id, "runId": run_id, "status": old},
            {"$set": {"status": new, "completedAt": timestamp}}, session=session)
    update = {"nodeId": None, "status": "STOPPED", "desiredState": "RUNNING" if restart else "STOPPED",
              "restartRequested": False, "error": None, "updatedAt": timestamp}
    if operation_id:
        update["controlOperationId"] = operation_id
    if evidence is not None:
        update["isolationEvidence"] = str(redact(evidence))
    ownership = owner_filter(task) | {"status": "BLOCKED", "controlOperationId": task.get("controlOperationId")}
    if restart:
        # 恢复路径不得在收尾瞬间穿透任务或资源的删除墓碑。
        ownership.update({"deletedAt": None, "resourceDeleted": {"$ne": True}})
    changed = await repo.db.tasks.update_one(
        ownership,
        {"$set": update,
         "$unset": {"admissionDrainNodeId": "", "admissionDrainRequestedAt": "",
                    "admissionDrainConfigVersion": ""}}, session=session,
    )
    if not changed.matched_count:
        raise HTTPException(409, "任务控制意图或旧运行归属已变化，请重新查询")
    if operation_id:
        await repo.db.operations.update_one({"id": operation_id, "taskId": task_id, "status": "PENDING"}, {
            "$unset": {"phase": ""}, "$set": {"updatedAt": timestamp},
        }, session=session)
    await repo.db.operations.update_many({"taskId": task_id, "desiredState": "STOPPED", "status": "PENDING"}, {
        "$set": {"status": "SUCCEEDED", "completedAt": timestamp}, "$unset": {"phase": ""},
    }, session=session)
    if not restart:
        await repo.db.operations.update_many({"taskId": task_id, "desiredState": "RUNNING", "status": "PENDING"}, {
            "$set": {"status": "CANCELLED", "completedAt": timestamp}, "$unset": {"phase": ""},
        }, session=session)


async def _finish_paused_blocked_run(repo, task, session):
    """以精确收据完成暂停，保留同一运行预算和端点锁供后续恢复复用。"""
    from camera_logs.collection.ssh_admission import release_task_slots

    timestamp = now()
    foreign = await repo.db.endpoint_locks.find_one(
        {"taskId": task["id"], "runId": {"$ne": task["runId"]}}, session=session,
    )
    if foreign:
        raise HTTPException(409, "任务存在后继运行锁，不能完成旧运行暂停")
    if task.get("protocol") == "SSH":
        await release_task_slots(repo, task, session=session)
    for old, new in (("SENDING", "UNKNOWN"), ("QUEUED", "CANCELLED")):
        await repo.db.commands.update_many(
            {"taskId": task["id"], "runId": task["runId"], "status": old},
            {"$set": {"status": new, "completedAt": timestamp}}, session=session,
        )
    changed = await repo.db.tasks.update_one(
        owner_filter(task) | {"status": "BLOCKED", "desiredState": "PAUSED",
                              "controlOperationId": task.get("controlOperationId"),
                              "deletedAt": None, "resourceDeleted": {"$ne": True}},
        {"$set": {"nodeId": None, "status": "PAUSED", "pausedAt": timestamp,
                  "error": None, "restartRequested": False, "updatedAt": timestamp},
         "$unset": {"blockedRecoveryAttempts": "", "blockedRecoveryNextAt": "", "closedReceipt": "",
                    "admissionDrainNodeId": "", "admissionDrainRequestedAt": "",
                    "admissionDrainConfigVersion": ""}},
        session=session,
    )
    if not changed.matched_count:
        raise HTTPException(409, "任务控制意图或旧运行归属已变化，请重新查询")
    await repo.db.operations.update_many(
        {"taskId": task["id"], "desiredState": "PAUSED", "status": "PENDING"},
        {"$set": {"status": "SUCCEEDED", "completedAt": timestamp}, "$unset": {"phase": ""}},
        session=session,
    )
    await repo.db.events.insert_one(
        {"taskId": task["id"], "runId": task["runId"], "nodeId": task["nodeId"],
         "type": "USER_PAUSED", "createdAt": timestamp}, session=session,
    )


async def _finish_verified_blocked_task(repo, current, session, *, automatic):
    """按事务内最新控制意图收尾已证明关闭的运行，兼容既有人工重启操作。"""
    removed = current.get("deletedAt") is not None or current.get("resourceDeleted") is True
    desired, operation_id = current.get("desiredState"), current.get("controlOperationId")
    # failover 的 AUTO_FAILOVER_FENCED 收据必须由专用消费者保留原节点回退稳定期；
    # Worker 直调普通自动恢复只能在已有人工 restart-blocked 请求时继续。
    receipt = current.get("closedReceipt") or {}
    if automatic and receipt.get("reason") == "AUTO_FAILOVER_FENCED" and not current.get("restartRequested"):
        return False
    if automatic and not removed and desired == "PAUSED":
        await _finish_paused_blocked_run(repo, current, session)
        return True
    restart = False
    has_requested_restart = not removed and bool(current.get("restartRequested"))
    if has_requested_restart:
        operation = await repo.db.operations.find_one({
            "id": operation_id, "taskId": current["id"], "action": "restart-blocked", "status": "PENDING",
        }, session=session)
        restart = operation is not None
        if not restart:
            return False
    elif automatic and not removed and desired == "RUNNING":
        restart = True
    if not automatic and not restart and desired != "STOPPED" and not removed:
        return False
    if automatic and not restart and not removed and desired != "STOPPED":
        return False
    if restart:
        await _guard_resources(repo.db, current, session)
    # 自动 RUNNING 没有人工操作；已存在的 restart-blocked 操作保持 PENDING，直到新运行实际领取。
    await finish_blocked_run(repo, current, session, restart=restart,
                             operation_id=operation_id if has_requested_restart else None)
    await repo.db.tasks.update_one(
        {"id": current["id"], "status": "STOPPED", "nodeId": None},
        {"$unset": {"blockedRecoveryAttempts": "", "blockedRecoveryNextAt": ""}}, session=session,
    )
    return True


async def finalize_closed_task(repo, task, *, automatic=False):
    """消费精确关闭收据；自动模式遵循当前意图并复用有效人工重启操作。"""
    # Worker 固化收据后仍持有未含该字段的 runtime 快照；先只读刷新，不能为了
    # 检查收据递增控制围栏。后续 find_one_and_update 再把完整收据身份纳入 CAS。
    observed = await repo.db.tasks.find_one(owner_filter(task) | {"status": "BLOCKED"})
    if observed is None or not matching_closed_receipt(observed):
        # 缺失、过期或其它 owner 的收据只等待下一次退避检查，不能污染控制围栏。
        return False
    if automatic and (observed.get("closedReceipt") or {}).get("reason") == "AUTO_FAILOVER_FENCED" \
            and not observed.get("restartRequested"):
        # 专用 failover 消费器还需要维护原节点回退稳定期；普通 Worker 路径在声明
        # 控制围栏前拒绝该收据，避免一次无效尝试影响用户后续控制 CAS。
        return False
    receipt = observed["closedReceipt"]
    receipt_identity = {
        f"closedReceipt.{key}": receipt[key]
        for key in ("taskId", "runId", "generation", "nodeId", "sessionId", "instanceId", "closedAt")
    }
    receipt_identity["closedReceipt.reason"] = receipt.get("reason")

    async def commit(session):
        current = await repo.db.tasks.find_one_and_update(
            owner_filter(observed) | {"status": "BLOCKED"} | receipt_identity,
            {"$inc": {"controlClaimVersion": 1}},
            return_document=ReturnDocument.AFTER, session=session,
        )
        if current is None or not matching_closed_receipt(current):
            return False
        return await _finish_verified_blocked_task(repo, current, session, automatic=automatic)

    return await audited_mutations.mutation_transaction(repo, commit)


async def finalize_preconnect_closed_task(repo, task, expected_session_id: str):
    """仅供 Worker 在已证明从未创建 socket 的预建连失败后完成旧运行。

    此分支不写 ``closedReceipt``；调用方必须先完成 SSH 准入未知结果的精确协调，
    且当前任务会话标识仍等于该 Collector 预先分配的值。普通失联、心跳过期和
    未知 runtime 均不得调用。
    """
    async def commit(session):
        current = await repo.db.tasks.find_one_and_update(
            owner_filter(task) | {"status": "BLOCKED", "sessionId": expected_session_id},
            {"$inc": {"controlClaimVersion": 1}},
            return_document=ReturnDocument.AFTER, session=session,
        )
        if current is None:
            return False
        return await _finish_verified_blocked_task(repo, current, session, automatic=True)

    return await audited_mutations.mutation_transaction(repo, commit)


async def confirm_task_isolation(repo, task_id: str, user, evidence: str):
    """管理员确认单个旧运行已隔离，只释放该任务的锁和运行记录。"""
    authorize(user, "admin")
    identifier = new_id()

    async def commit(session):
        task = await repo.db.tasks.find_one_and_update(
            {"id": task_id, "deletedAt": None, "resourceDeleted": {"$ne": True}},
            {"$inc": {"controlClaimVersion": 1}},
            return_document=ReturnDocument.AFTER, session=session,
        )
        if task is None:
            existing = await repo.db.tasks.find_one({"id": task_id}, session=session)
            if existing is None:
                raise HTTPException(404, "任务不存在")
            raise HTTPException(409, "任务已删除，仅可查询已有日志")
        accepted = await accepted_restart(repo, task, session)
        if accepted:
            return accepted
        if task.get("status") != "BLOCKED":
            raise HTTPException(409, "任务不处于阻塞状态")
        await _guard_resources(repo.db, task, session)
        timestamp = now()
        existing = await repo.db.operations.find_one(
            {"taskId": task_id, "action": "restart-blocked", "status": "PENDING"}, session=session,
        )
        operation = existing or {"id": identifier, "taskId": task_id, "desiredState": "RUNNING",
                                 "action": "restart-blocked", "actor": user["id"], "status": "PENDING",
                                 "createdAt": timestamp}
        # 单任务人工隔离后的重启与普通人工重启同为新周期，自动围栏恢复不走此入口。
        await repo.db.tasks.update_one({"id": task_id},
            {"$set": {"scheduledBudgetResetPending": True}}, session=session)
        await finish_blocked_run(repo, task, session, restart=True, operation_id=operation["id"], evidence=evidence)
        operation.pop("phase", None)
        if existing is None:
            await repo.db.operations.insert_one(operation, session=session)
        await repo.audit(user["id"], "confirm_task_isolation", task_id, session=session)
        return operation

    try:
        return await audited_mutations.mutation_transaction(repo, commit)
    except PyMongoError as error:
        raise HTTPException(503, "单任务隔离确认提交结果未知，请查询任务与操作状态") from error
