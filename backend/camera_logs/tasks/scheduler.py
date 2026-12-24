"""根据节点容量分配采集任务，使用端点锁阻止重复连接。

心跳超时只能证明节点失联，不能证明旧设备连接已释放。因此进入阻塞状态，
必须确认旧实例停止或完成外部隔离后才能接管；SSH 继续采集保留原运行和预算。
"""
import asyncio
import inspect
import logging
import time
from datetime import UTC, datetime, timedelta

from pymongo import ReturnDocument

from camera_logs.common.database import now
from camera_logs.common.models import new_id
from camera_logs.node.creation_admission import eligible_nodes
from camera_logs.node.failover import (
    FAILOVER_RETURN_OBSERVATION_GAP_SECONDS,
    consume_confirmed_failovers,
    failover_origin_healthy,
    failover_origin_return_ready,
    has_retained_failover_receipt,
    request_reachable_worker_fencing,
)
from camera_logs.node.health import rank_nodes
from camera_logs.resources.health import reconcile_authorized_recoveries
from camera_logs.resources.lifecycle import reconcile_deleted_resources, reconcile_deleted_tasks
from camera_logs.tasks.claim import SchedulerLeaseLost, claim_task, requires_coredump_nfs

logger = logging.getLogger(__name__)
SCHEDULER_BATCH_SIZE = 500
RESOURCE_EXPIRY_INTERVAL_SECONDS = 60
LEASE_REQUEST_SECONDS = 5
MAINTENANCE_SECONDS = 4
RECOVERY_SECONDS = 2


async def reconcile_stopped_tasks(db):
    """批量收尾无归属任务，避免已完成的历史记录逐项占用调度租约。

    写入条件重新检查停止意图，不能覆盖并发启动。仅从待完成的停止操作
    关联任务，过滤异常及仍有节点的任务后限量处理，避免其阻塞后续操作。
    """
    await db.tasks.update_many(
        {"desiredState": "STOPPED", "nodeId": None,
         "status": {"$nin": ["STOPPED", "BLOCKED", "ERROR"]}},
        {"$set": {"status": "STOPPED"}},
    )
    cursor = db.operations.aggregate([
        {"$match": {"desiredState": "STOPPED", "status": "PENDING"}},
        {"$lookup": {"from": "tasks", "localField": "taskId", "foreignField": "id", "as": "task"}},
        {"$unwind": "$task"},
        {"$match": {"task.desiredState": "STOPPED", "task.nodeId": None, "task.status": "STOPPED"}},
        {"$limit": 500},
        {"$project": {"id": 1, "_id": 0}},
    ])
    if inspect.isawaitable(cursor):
        cursor = await cursor
    identifiers = [item["id"] async for item in cursor]
    if identifiers:
        # 启动 API 会先取消相反意图的待完成操作；不能把已取消操作改为成功。
        await db.operations.update_many(
            {"id": {"$in": identifiers}, "desiredState": "STOPPED", "status": "PENDING"},
            {"$set": {"status": "SUCCEEDED", "completedAt": now()}},
        )


async def _bounded_phase(name, action, argument, *, seconds):
    """仅隔离维护阶段自身的超时和异常；上层取消及失权必须继续传播。"""
    try:
        async with asyncio.timeout(seconds):
            await action(argument)
    except (asyncio.CancelledError, SchedulerLeaseLost):
        raise
    except TimeoutError:
        logger.warning("调度维护超时 phase=%s budgetSeconds=%s，保留未完成状态", name, seconds)
    except Exception:
        logger.exception("调度维护失败 phase=%s，下一轮按持久状态重查", name)


async def schedule_once(repo, lease=None):
    """同一租约下并行推进独立维护，领取不等待删除、到期、授权或停止扫尾。"""
    from camera_logs.resources.expiry import expire_resources_once

    phases = [
        ("deletedResources", reconcile_deleted_resources, repo),
        ("deletedTasks", reconcile_deleted_tasks, repo),
        ("authorizedRecoveries", reconcile_authorized_recoveries, repo),
        ("stoppedTasks", reconcile_stopped_tasks, repo.db),
    ]
    last = getattr(repo, "_resource_expiry_last_checked", float("-inf"))
    if time.monotonic() - last >= RESOURCE_EXPIRY_INTERVAL_SECONDS:
        repo._resource_expiry_last_checked = time.monotonic()
        phases.append(("resourceExpiry", expire_resources_once, repo))

    # 维护只释放归属或通过事务改变意图。领取事务仍复核资源、任务、节点和租约。
    # 不让异常领取留下跨周期运行的后台协程，也不重试提交结果未知的事务。
    workers = [asyncio.create_task(_bounded_phase(name, action, argument, seconds=MAINTENANCE_SECONDS))
               for name, action, argument in phases]
    try:
        await _bounded_phase("failover", _reconcile_failovers, repo, seconds=RECOVERY_SECONDS)
        from camera_logs.node.blocked_recovery import recover_blocked_tasks

        await _bounded_phase("blocked", recover_blocked_tasks, repo, seconds=RECOVERY_SECONDS)
        await _assign_ready_tasks(repo, lease)
        await asyncio.gather(*workers)
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


async def _reconcile_failovers(repo):
    """仅凭精确关闭收据释放旧归属，超时仍持有归属的任务继续计入容量。"""
    db = repo.db
    await consume_confirmed_failovers(repo)
    cutoff = now() - timedelta(seconds=30)
    stale_nodes = [node async for node in db.nodes.find({"heartbeat": {"$lt": cutoff}})]
    await request_reachable_worker_fencing(repo, stale_nodes)
    await consume_confirmed_failovers(repo)
    for node in stale_nodes:
        # 计划重启标记只说明曾请求受控退出；没有精确关闭收据时仍可能是强制终止的旧会话。
        await db.tasks.update_many({"nodeId": node["id"], "status": {"$nin": ["STOPPED", "BLOCKED"]}},
            {"$set": {"status": "BLOCKED", "error": "节点失联，必须确认旧实例停止或隔离后才能接管"}})


async def _assign_ready_tasks(repo, lease):
    """仅从持久化的无归属运行意图领取，保留原有容量、端点锁与事务围栏。"""
    db = repo.db
    # 调度租约内只有本调度者新增归属，节点收尾只会释放归属。一次投影扫描统计
    # 全部占用（包括失联节点），本周期成功领取后递增；并发释放的容量下周期再用。
    # 只读取 nodeId，避免为每个任务的每个候选节点重复 count_documents。
    occupancy = {}
    async for assigned in db.tasks.find({"nodeId": {"$ne": None}}, {"nodeId": 1, "_id": 0}):
        owner = assigned["nodeId"]
        occupancy[owner] = occupancy.get(owner, 0) + 1
    active = sum(occupancy.values())
    platform = await db.platform_settings.find_one({"id": "platform"})
    configured_cluster = platform.get("clusterCapacity") if platform else None
    cluster_capacity = configured_cluster or repo.settings.cluster_capacity
    if active >= cluster_capacity:
        return
    node_configs = {item["id"]: item async for item in db.node_configs.find({})}
    task_query = {"desiredState": "RUNNING", "nodeId": None, "deletedAt": None,
                  "resourceDeleted": {"$ne": True}, "status": {"$in": ["STOPPED", "PENDING", "PAUSED"]}}
    cursor = lease.get("cursor") if lease else getattr(repo, "_scheduler_cursor", None)
    query = task_query | ({"id": {"$gt": cursor}} if cursor else {})
    tasks = [task async for task in db.tasks.find(query).sort("id", 1).limit(SCHEDULER_BATCH_SIZE)]
    if not tasks and cursor:
        # 游标越过当前候选尾部后回卷；每轮仍只读取固定上限，避免历史首批永久饿死后项。
        tasks = [task async for task in db.tasks.find(task_query).sort("id", 1).limit(SCHEDULER_BATCH_SIZE)]
    for task in tasks:
        # 每读取一项立即推进游标。领取、节点查询或外部超时即使中断本轮，后续周期
        # 也只会从这一项之后继续；租约条件写入避免旧调度者覆盖新 owner 的进度。
        if lease:
            saved = await db.leaders.update_one(
                {"_id": "scheduler", "owner": lease["owner"], "fence": lease["fence"],
                 "expires": {"$gt": now()}},
                {"$set": {"schedulerCursor": task["id"]}},
            )
            if not saved.matched_count:
                raise SchedulerLeaseLost("调度租约在保存扫描游标前已失效")
        else:
            repo._scheduler_cursor = task["id"]
        nodes = await eligible_nodes(repo, node_configs)
        resource = await db.resources.find_one({"id": task.get("resourceId")}) if task.get("resourceId") else None
        # 历史删除可能还未向关联任务补标。维护与领取并行时不能依赖补标先完成。
        if task.get("resourceId") and (not resource or resource.get("deletedAt") is not None):
            continue
        routing_task = task | {"resourceIp": resource.get("ip") if resource else task.get("ip"),
                               "requiresNfs": requires_coredump_nfs(task, resource)}
        excluded_node_id = task.get("failoverExcludedNodeId")
        if excluded_node_id:
            # 旧版本已释放的任务没有平台释放时间。首次确认精确收据后由 Mongo 写入
            # 观测起点，绝不能以旧 Worker 的墙上 closedAt 推断心跳先后。
            if not task.get("failoverReleasedAt") and has_retained_failover_receipt(task):
                receipt = task["closedReceipt"]
                task = await db.tasks.find_one_and_update(
                    {
                        "id": task["id"], "nodeId": None, "desiredState": "RUNNING",
                        "failoverExcludedNodeId": excluded_node_id,
                        "$or": [
                            {"failoverReleasedAt": {"$exists": False}},
                            {"failoverReleasedAt": None},
                        ],
                        "runId": task["runId"], "generation": task.get("generation"),
                        "sessionId": task.get("sessionId"), "closedReceipt.reason": "AUTO_FAILOVER_FENCED",
                        "closedReceipt.nodeId": excluded_node_id,
                        "closedReceipt.instanceId": receipt["instanceId"],
                        "closedReceipt.closedAt": receipt["closedAt"],
                    },
                    {"$currentDate": {"failoverReleasedAt": True}},
                    return_document=ReturnDocument.AFTER,
                ) or task
            origin = next((node for node in nodes if node["id"] == excluded_node_id), None)
            origin_candidates = rank_nodes([origin], occupancy, routing_task) if origin else []
            if origin_candidates and failover_origin_healthy(task, origin):
                observed_at = now()
                previous_observation = task.get("failoverOriginalHealthyObservedAt")
                if isinstance(previous_observation, datetime) and previous_observation.tzinfo is None:
                    previous_observation = previous_observation.replace(tzinfo=UTC)
                if (
                    not task.get("failoverOriginalHealthySince")
                    or not previous_observation
                    or previous_observation < observed_at - timedelta(seconds=FAILOVER_RETURN_OBSERVATION_GAP_SECONDS)
                ):
                    changed = await db.tasks.update_one(
                        {"id": task["id"], "nodeId": None, "desiredState": "RUNNING",
                         "failoverExcludedNodeId": excluded_node_id},
                        {"$set": {"failoverOriginalHealthySince": observed_at,
                                  "failoverOriginalHealthyObservedAt": observed_at}},
                    )
                    if changed.matched_count:
                        task = task | {"failoverOriginalHealthySince": observed_at,
                                       "failoverOriginalHealthyObservedAt": observed_at}
                else:
                    await db.tasks.update_one(
                        {"id": task["id"], "nodeId": None, "desiredState": "RUNNING",
                         "failoverExcludedNodeId": excluded_node_id},
                        {"$set": {"failoverOriginalHealthyObservedAt": observed_at}},
                    )
                    task = task | {"failoverOriginalHealthyObservedAt": observed_at}
            elif task.get("failoverOriginalHealthySince") or task.get("failoverOriginalHealthyObservedAt"):
                await db.tasks.update_one(
                    {"id": task["id"], "nodeId": None, "desiredState": "RUNNING",
                     "failoverExcludedNodeId": excluded_node_id},
                    {"$unset": {"failoverOriginalHealthySince": "", "failoverOriginalHealthyObservedAt": ""}},
                )
                task = task | {"failoverOriginalHealthySince": None, "failoverOriginalHealthyObservedAt": None}
            alternatives = [node for node in nodes if node["id"] != excluded_node_id]
            candidates = rank_nodes(alternatives, occupancy, routing_task)
            # 其它合格节点优先；只有它们为空且原节点完成稳定恢复时才允许回退。
            if not candidates and origin_candidates and failover_origin_return_ready(task, origin):
                candidates = origin_candidates
        else:
            candidates = rank_nodes(nodes, occupancy, routing_task)
        if not candidates:
            if task["status"] != "PAUSED":
                # 候选查询期间用户可能已暂停或停止；旧快照只能回写同一排队意图。
                # 已消费精确关闭收据时，不能让收尾清空的错误字段掩盖自动重试中的
                # 故障转移。此处只说明尚未找到合格节点，不把未知连接或候选拒绝
                # 误报成已迁移；实际领取成功仍由 claim_task 清空该提示。
                waiting_update = {"status": "PENDING"}
                if excluded_node_id:
                    waiting_update["error"] = "故障转移已确认旧连接关闭，暂未找到可接收任务的健康节点，将自动重试"
                if all(task.get(key) == value for key, value in waiting_update.items()):
                    continue
                await db.tasks.update_one(
                    {"id": task["id"], "nodeId": None, "desiredState": "RUNNING", "deletedAt": None,
                     "status": task["status"], "runId": task.get("runId"),
                     "generation": task.get("generation"), "resourceDeleted": {"$ne": True}},
                    {"$set": waiting_update},
                )
            continue
        node_id = candidates[0][1]
        # 占用仅在领取事务确认提交后推进；未知提交会中止周期，下周期重读持久归属。
        claimed = await claim_task(repo, task, node_id, lease=lease, occupied=occupancy.get(node_id, 0))
        if claimed:
            occupancy[node_id] = occupancy.get(node_id, 0) + 1
            active += 1
        if active >= cluster_capacity:
            break


async def scheduler_loop(repo):
    """通过 MongoDB 原子租约选出调度者，限制周期耗时并记录异常。"""
    owner = new_id()
    while True:
        try:
            # 取租约也可能卡在 Mongo 应答；未确认取得租约时绝不能进入领取阶段。
            async with asyncio.timeout(LEASE_REQUEST_SECONDS):
                await repo.db.leaders.update_one(
                    {"_id": "scheduler"}, {"$setOnInsert": {"owner": "", "expires": now() - timedelta(seconds=1)}}, upsert=True,
                )
                lock = await repo.db.leaders.find_one_and_update(
                    {"_id": "scheduler", "$or": [{"owner": owner}, {"expires": {"$lt": now()}}]},
                    {"$set": {"owner": owner, "expires": now() + timedelta(seconds=10)},
                     "$inc": {"fence": 1}}, return_document=ReturnDocument.AFTER,
                )
            if lock:
                await asyncio.wait_for(schedule_once(repo, lease={
                    "owner": owner, "fence": lock["fence"], "cursor": lock.get("schedulerCursor"),
                }), timeout=8)
        except asyncio.CancelledError:
            raise
        except SchedulerLeaseLost:
            logger.warning("调度租约已失效，结束本周期领取")
        except Exception:
            logger.exception("调度周期失败")
        await asyncio.sleep(2)
