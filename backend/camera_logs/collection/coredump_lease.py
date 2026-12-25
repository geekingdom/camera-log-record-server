"""协调同一设备资源的 Coredump 租约和独立状态记录。

租约属于资源而非采集连接。调用方仍负责判断本会话是否可用、启动设备监控及
停止采集器；本模块只用任务归属 CAS 保护资源级控制权。
"""

from datetime import timedelta

from pymongo import ReturnDocument

from camera_logs.common.database import now
from camera_logs.common.ownership import owner_filter
from camera_logs.common.resource_monitoring import supports_resource_monitoring


async def record_coredump_status(repo, task, collector, status, error, logger):
    """记录挂载事件和任务可见状态；记录失败不应中断日志接收或挂载重试。"""
    session_id = collector.session_id
    stamp = now()
    failure_signature = (session_id, error)
    last_failure = getattr(collector, "last_coredump_failure", None)
    repeated_failure = bool(status == "FAILED" and last_failure and last_failure[0] == failure_signature
                            and stamp - last_failure[1] < timedelta(minutes=5))
    if status != "FAILED":
        collector.last_coredump_failure = None
    mounted_signature = (session_id, status, error)
    if status != "MOUNTED":
        collector.last_coredump_mounted = None
    repeated_mounted = status == "MOUNTED" and mounted_signature == getattr(collector, "last_coredump_mounted", None)
    if not repeated_mounted and not repeated_failure:
        try:
            await repo.db.events.insert_one({"type": "COREDUMP_MOUNT", "taskId": task["id"],
                "runId": task["runId"], "sessionId": session_id,
                "nodeId": repo.settings.node_id, "status": status, "error": error, "createdAt": now()})
        except Exception:  # 可选监控状态不能反向中断日志会话。
            logger.exception("coredump 事件记录失败 task=%s", task["id"])
        else:
            # 只有成功发布才允许抑制同会话的下一次正常挂载确认。
            if status == "MOUNTED":
                collector.last_coredump_mounted = mounted_signature
            elif status == "FAILED":
                collector.last_coredump_failure = (failure_signature, stamp)
    try:
        # 重连沿用运行和代次，旧会话迟到的卸载结果只能保留为事件。
        current = {**owner_filter(task), "sessionId": session_id}
        await repo.db.tasks.update_one(current, {"$set": {
            "coredumpMountStatus": status, "coredumpMountError": error,
            "coredumpMountSessionId": session_id, "coredumpMountRunId": task["runId"], "coredumpCheckedAt": stamp}})
    except Exception:  # 可选监控状态不能反向中断日志会话。
        logger.exception("coredump 任务状态记录失败 task=%s", task["id"])


def _eligible_coredump_task_query(resource_id, *, exclude_task_id=None):
    """返回可复用既有主机采集连接的资源级监控候选，串口和 SSH 从机永不参与。"""
    query = {"resourceId": resource_id, "status": "COLLECTING", "desiredState": "RUNNING",
             "resourceDeleted": {"$ne": True}, "$or": [
                 {"protocol": "TELNET_DEVICE"},
                 {"protocol": "SSH", "$or": [{"sshTarget": {"$exists": False}}, {"sshTarget": "HOST"}]},
             ]}
    if exclude_task_id is not None:
        query["id"] = {"$ne": exclude_task_id}
    return query


async def guard_coredump_monitor(repo, task, *, session_active, report_status, mount_target=None,
                                 source_node_id=None):
    """续租已启用且认证有效的资源，并返回当前会话的控制结果。

    ``None`` 表示同资源已有负责人，调用者仅等待重试而不新建 SSH/Telnet 连接。
    租约附带设备侧 NFS 来源，旧会话的收尾据此拒绝卸载后来迁移的不同来源。
    """
    if not supports_resource_monitoring(task) or not session_active():
        return False
    current_task = await repo.db.tasks.find_one({**owner_filter(task), **_eligible_coredump_task_query(task.get("resourceId"))}, {"id": 1})
    if not current_task:
        return False
    resource_id = task.get("resourceId")
    if not resource_id:
        return False
    resource = await repo.db.resources.find_one(
        {"id": resource_id}, {"deletedAt": 1, "enableCoredumpMonitor": 1,
                               "coredumpLeaseTarget": 1},
    )
    # HTTP 健康检查和 SSH/Telnet 日志连接相互独立；有效采集仍可监控设备侧 coredump。
    if not resource or resource.get("deletedAt") is not None or not resource.get("enableCoredumpMonitor", False):
        return False
    timestamp = now()
    owner = {"coredumpLeaseTaskId": task["id"], "coredumpLeaseRunId": task["runId"],
             "coredumpLeaseGeneration": task.get("generation"), "coredumpLeaseNodeId": task.get("nodeId")}
    expired = {"$or": [{"coredumpLeaseUntil": {"$exists": False}},
                         {"coredumpLeaseUntil": {"$lte": timestamp}}]}
    source_matches = {"$or": [{"coredumpLeaseTarget": {"$exists": False}},
                               {"coredumpLeaseTarget": None}, {"coredumpLeaseTarget": mount_target}]}
    # 来源不同只能随无主/过期租约迁移；同一 owner 的会话不能在已尝试挂载后
    # 改写来源，以免清理器把 A 的挂载误认为 B 的挂载。
    # 复用外部来源时，读取至领取之间若发生迁移，必须等下一轮刷新再发送。
    source_claim = {"coredumpLeaseTarget": mount_target} if mount_target else {}
    if mount_target and source_node_id is not None:
        source_claim = {"$or": [source_matches, expired]}
    lease_claim = {"$or": [expired, owner]}
    update = {"coredumpLeaseTaskId": task["id"], "coredumpLeaseRunId": task["runId"],
              "coredumpLeaseGeneration": task.get("generation"), "coredumpLeaseNodeId": task.get("nodeId"),
              "coredumpLeaseUntil": timestamp + timedelta(seconds=70)}
    if mount_target and source_node_id is not None:
        update["coredumpLeaseTarget"] = mount_target
        update["coredumpLeaseSourceNodeId"] = source_node_id
    lease = await repo.db.resources.find_one_and_update(
        {"id": resource_id, "deletedAt": None, "enableCoredumpMonitor": True,
         "$and": [lease_claim, source_claim]},
        {"$set": update},
        return_document=ReturnDocument.AFTER,
    )
    return True if lease is not None else None


async def guard_coredump_cleanup(repo, task, *, session_active, mount_target=None):
    """只在资源已关闭且无接管者时授权卸载，避免退出负责人拆掉共享挂载。"""
    if not supports_resource_monitoring(task) or not session_active():
        return False
    current_task = await repo.db.tasks.find_one(owner_filter(task), {"id": 1})
    if not current_task or not task.get("resourceId"):
        return False
    resource = await repo.db.resources.find_one(
        {"id": task["resourceId"]}, {"enableCoredumpMonitor": 1, "deletedAt": 1},
    )
    if resource is None:
        return False
    timestamp = now()
    lease_owner = {"id": task["resourceId"], "coredumpLeaseTaskId": task["id"],
                   "coredumpLeaseRunId": task["runId"], "coredumpLeaseGeneration": task.get("generation"),
                   "coredumpLeaseNodeId": task.get("nodeId"), "coredumpLeaseUntil": {"$gt": timestamp}}
    if mount_target:
        lease_owner["$or"] = [{"coredumpLeaseTarget": {"$exists": False}}, {"coredumpLeaseTarget": mount_target}]
    # HTTP 失败不能让旧会话卸载仍由有效采集运行接管的共享目录。
    available = resource.get("deletedAt") is None and resource.get("enableCoredumpMonitor", False)
    successor = await repo.db.tasks.find_one(_eligible_coredump_task_query(task["resourceId"], exclude_task_id=task["id"]), {"id": 1})
    if available and successor is not None:
        # 先以 owner CAS 交棒。旧连接不得卸载，等待方会在下一次轻量竞争时续租。
        await repo.db.resources.update_one(lease_owner, {"$set": {"coredumpLeaseUntil": timestamp}})
        return False
    lease = await repo.db.resources.find_one_and_update(
        lease_owner,
        # 已有监控租约通常更长，关闭保护只能延长，不能把它意外缩短。
        {"$max": {"coredumpLeaseUntil": timestamp + timedelta(seconds=20)}},
        return_document=ReturnDocument.AFTER,
    )
    return lease is not None and session_active()


def bound_coredump_cleanup_guard(runtime, collector):
    """将关闭授权固定到实际采集器，重连后旧会话不能影响新的设备会话。"""
    async def guard():
        def session_active():
            return not (runtime.retired or runtime.collector is not collector or collector._closed.is_set())

        if not session_active():
            return False
        return await guard_coredump_cleanup(
            runtime.repo, runtime.task, session_active=session_active,
            mount_target=getattr(collector, "_coredump_target", None),
        )

    return guard


async def release_coredump_lease(repo, task):
    """只缩短仍属于本运行的资源租约，旧会话不得释放后继控制权。"""
    await repo.db.resources.update_one(
        {"id": task.get("resourceId"), "coredumpLeaseTaskId": task["id"],
         "coredumpLeaseRunId": task["runId"], "coredumpLeaseGeneration": task.get("generation"),
         "coredumpLeaseNodeId": task.get("nodeId")},
        {"$set": {"coredumpLeaseUntil": now()}},
    )
