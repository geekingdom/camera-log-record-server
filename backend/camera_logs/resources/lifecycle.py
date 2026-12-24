"""协调软删除资源的任务停止、暂停运行回收与可重试完成状态。

删除请求的即时收尾仍会精确处理该资源的任务，以保持 API 的既有语义；后台
维护则把资源和任务拆成两个公平队列。资源队列只补偿旧格式标记并核验完成，
不能在每轮重复遍历同一资源的全部任务而放大写入；任务队列才负责连接和锁回收。
"""

import asyncio
import inspect
import logging

from camera_logs.common.database import now
from camera_logs.resources.address_claim import release_address

logger = logging.getLogger(__name__)

# 后台维护不能因为某个数据库请求或异常适配器永久占住整个删除队列。这个边界
# 只限制单个队列项；取消后下一轮从游标后的对象继续，失败对象在回卷时仍会重试。
DELETION_RECONCILE_ITEM_TIMEOUT_SECONDS = 1.5


def task_resource_query(identifier: str) -> dict:
    """匹配资源作为任务主设备或串口服务器目标的两种关联方式。"""
    return {"$or": [{"resourceId": identifier}, {"serialServerResourceId": identifier}]}


async def mark_resource_deletion(repo, identifier: str, session, timestamp, *, version: int | None = None) -> dict:
    """事务内标记资源及其关联任务删除，并写入由节点执行的停止意图。

    该函数不删除任务、日志或下载制品；事务提交后的连接回收由
    :func:`reconcile_resource_deletion` 统一完成，供资源 API 与用户删除复用。
    """
    query = {"id": identifier, "deletedAt": None}
    if version is not None:
        query["version"] = version
    changed = await repo.db.resources.find_one_and_update(
        query,
        {"$set": {"deletedAt": timestamp, "deletionState": "PENDING", "updatedAt": timestamp},
         "$inc": {"version": 1, "controlClaimVersion": 1}},
        session=session,
    )
    if changed is None:
        raise ValueError("资源版本已变化或已删除")
    await release_address(repo, changed, session)
    linked = [task["id"] async for task in repo.db.tasks.find(
        {"$and": [task_resource_query(identifier), {"deletedAt": None}]}, {"id": 1}, session=session,
    )]
    if linked:
        await repo.db.tasks.update_many(
            {"id": {"$in": linked}, "deletedAt": None},
            {"$set": {"deletedAt": timestamp, "deletionState": "PENDING", "desiredState": "STOPPED",
                      "restartRequested": False, "resourceDeleted": True, "updatedAt": timestamp}},
            session=session,
        )
        await repo.db.operations.update_many(
            {"taskId": {"$in": linked}, "desiredState": {"$ne": "STOPPED"}, "status": "PENDING"},
            {"$set": {"status": "CANCELLED", "completedAt": timestamp}}, session=session,
        )
    return changed


async def _task_deletion_complete(repo, task: dict) -> bool:
    """只在连接归属、停止意图和运行锁均已回收后确认任务删除完成。"""
    if (task.get("nodeId") is not None or task.get("desiredState") != "STOPPED"
            or task.get("status") not in {"STOPPED", "ERROR", "BLOCKED"}):
        return False
    return not await repo.db.endpoint_locks.count_documents({"taskId": task["id"]})


async def reconcile_task_deletion(repo, identifier: str, *, resource_deleted: bool = False) -> dict | None:
    """推进单个已软删任务的受控停止，绝不触碰日志目录、归档或下载制品。"""
    task = await repo.db.tasks.find_one({"id": identifier, "deletedAt": {"$ne": None}})
    if task is None:
        return None
    timestamp = now()
    changes = {}
    if task.get("desiredState") != "STOPPED":
        changes["desiredState"] = "STOPPED"
    if task.get("restartRequested") is not False:
        changes["restartRequested"] = False
    if resource_deleted and task.get("resourceDeleted") is not True:
        changes["resourceDeleted"] = True
    # PENDING 的活跃任务会跨多个维护周期等待 Worker 释放 owner。仅首次写入停止
    # 意图，避免每个周期对同一任务重复写 updatedAt 和 oplog。
    if changes:
        changes["updatedAt"] = timestamp
        await repo.db.tasks.update_one({"id": identifier, "deletedAt": {"$ne": None}}, {"$set": changes})
    await repo.db.operations.update_many(
        {"taskId": identifier, "desiredState": {"$ne": "STOPPED"}, "status": "PENDING"},
        {"$set": {"status": "CANCELLED", "completedAt": timestamp}},
    )
    # 已暂停任务没有 owner 时没有 Worker 会再把它改为停止；软删除必须自行结束该运行。
    await repo.db.tasks.update_one(
        {"id": identifier, "deletedAt": {"$ne": None}, "nodeId": None,
         "desiredState": "STOPPED", "status": "PAUSED"},
        {"$set": {"status": "STOPPED", "updatedAt": timestamp}},
    )
    # 未被节点持有的历史运行可以立刻精确释放；活跃连接只能由 owner Worker 关闭。
    stopped = await repo.db.tasks.find_one({
        "id": identifier, "deletedAt": {"$ne": None}, "nodeId": None, "desiredState": "STOPPED",
        "status": {"$in": ["PAUSED", "STOPPED", "ERROR", "BLOCKED"]},
        "runId": {"$exists": True, "$nin": [None, ""]},
    })
    if stopped:
        await repo.db.endpoint_locks.delete_one({"taskId": identifier, "runId": stopped["runId"]})
        await repo.db.runs.update_one(
            {"id": stopped["runId"], "endedAt": {"$exists": False}}, {"$set": {"endedAt": timestamp}}
        )
    current = await repo.db.tasks.find_one({"id": identifier})
    if current and await _task_deletion_complete(repo, current):
        await repo.db.tasks.update_one(
            {"id": identifier, "deletedAt": {"$ne": None}, "deletionState": "PENDING"},
            {"$set": {"deletionState": "DONE", "deletionCompletedAt": timestamp, "updatedAt": timestamp}},
        )
    return await repo.db.tasks.find_one({"id": identifier})


async def reconcile_deleted_tasks(repo, limit: int = 500) -> None:
    """公平、有界地重试已删任务，单项故障或超时均不会饿死后续任务。

    保留既有函数签名供调度器和维护入口调用。游标只保存本进程的短期扫描位置：
    重启后安全地从首项重扫，而正常持续运行会在尾部回卷，兼容历史记录没有游标的
    情况，且不为每项额外增加持久化写入。
    """
    tasks = await _pending_deletion_batch(repo, "_deleted_task_reconcile_cursor", "tasks", limit)
    for task in tasks:
        # 先推进游标，才能在该项超时、取消或抛异常后仍让后续任务获得机会。
        repo._deleted_task_reconcile_cursor = task["id"]
        try:
            async with asyncio.timeout(DELETION_RECONCILE_ITEM_TIMEOUT_SECONDS):
                await reconcile_task_deletion(repo, task["id"])
        except TimeoutError:
            logger.warning("软删除任务停止扫尾超时 task=%s", task["id"])
        except Exception:
            logger.exception("软删除任务停止扫尾失败 task=%s", task["id"])


async def deletion_cleanup_complete(repo, identifier: str) -> bool:
    """确认关联任务均已收尾，不为每个任务额外查询一次运行锁。

    先用一个计数排除仍在运行或尚未由任务队列确认 DONE 的记录，再以 lookup
    批量检查是否残留端点锁。这样一个有大量历史任务的资源不会产生 N+1 次锁查询。
    """
    query = task_resource_query(identifier)
    incomplete = {"$or": [
        {"nodeId": {"$ne": None}},
        {"desiredState": {"$ne": "STOPPED"}},
        {"status": {"$nin": ["STOPPED", "ERROR", "BLOCKED"]}},
        {"deletionState": {"$ne": "DONE"}},
    ]}
    if await repo.db.tasks.count_documents({"$and": [query, incomplete]}, limit=1):
        return False
    locks = repo.db.tasks.aggregate([
        {"$match": query},
        {"$lookup": {"from": "endpoint_locks", "localField": "id", "foreignField": "taskId", "as": "locks"}},
        {"$match": {"locks.0": {"$exists": True}}},
        {"$limit": 1},
        {"$project": {"_id": 1}},
    ])
    # PyMongo Async 的 aggregate 是 awaitable，而 MongoMock Motor 返回可直接迭代的
    # 游标；测试替身不能改变生产驱动的调用约定。
    if inspect.isawaitable(locks):
        locks = await locks
    return not [item async for item in locks]


async def reconcile_resource_deletion(repo, identifier: str) -> dict | None:
    """停止已删除资源的关联任务；失败保留 PENDING，下一次请求或调度周期可重试。"""
    resource = await repo.db.resources.find_one({"id": identifier, "deletedAt": {"$ne": None}})
    if resource is None:
        return None
    query = task_resource_query(identifier)
    # 兼容早期资源软删除：这些记录可能已写成 DONE，却没有给关联任务写 deletedAt。
    # 先补齐可见任务的删除标记，再根据实际连接回收结果决定是否重新进入 PENDING。
    visible = [task async for task in repo.db.tasks.find(
        {"$and": [query, {"deletedAt": None}]}, {"id": 1},
    )]
    if visible:
        timestamp = resource.get("deletedAt") or now()
        identifiers = [task["id"] for task in visible]
        await repo.db.tasks.update_many(
            {"id": {"$in": identifiers}, "deletedAt": None},
            {"$set": {"deletedAt": timestamp, "deletionState": "PENDING", "desiredState": "STOPPED",
                      "restartRequested": False, "resourceDeleted": True, "updatedAt": timestamp}},
        )
        await repo.db.operations.update_many(
            {"taskId": {"$in": identifiers}, "desiredState": {"$ne": "STOPPED"}, "status": "PENDING"},
            {"$set": {"status": "CANCELLED", "completedAt": timestamp}},
        )
        await repo.db.resources.update_one(
            {"id": identifier, "deletedAt": {"$ne": None}},
            {"$set": {"deletionState": "PENDING", "updatedAt": timestamp}},
        )
        resource["deletionState"] = "PENDING"
    # 兼容更早的任务软删除：deletedAt 已有值但没有 deletionState 时，旧后台不会
    # 将它纳入任务队列。保留原删除时间，只补足受控收尾所需状态和资源归属标记。
    legacy = [task["id"] async for task in repo.db.tasks.find(
        {"$and": [query, {"deletedAt": {"$ne": None}, "deletionState": {"$in": [None]}}]}, {"id": 1},
    )]
    if legacy:
        timestamp = now()
        await repo.db.tasks.update_many(
            {"id": {"$in": legacy}, "deletedAt": {"$ne": None}, "deletionState": {"$in": [None]}},
            {"$set": {"deletionState": "PENDING", "desiredState": "STOPPED", "restartRequested": False,
                      "resourceDeleted": True, "updatedAt": timestamp}},
        )
        await repo.db.operations.update_many(
            {"taskId": {"$in": legacy}, "desiredState": {"$ne": "STOPPED"}, "status": "PENDING"},
            {"$set": {"status": "CANCELLED", "completedAt": timestamp}},
        )
        await repo.db.resources.update_one(
            {"id": identifier, "deletedAt": {"$ne": None}},
            {"$set": {"deletionState": "PENDING", "updatedAt": timestamp}},
        )
        resource["deletionState"] = "PENDING"
    if resource.get("deletionState") == "DONE":
        return resource
    async for task in repo.db.tasks.find(query):
        # 当前任务已由删除事务或旧记录补偿路径标记；这里只做可重试的连接/锁收尾。
        await reconcile_task_deletion(repo, task["id"], resource_deleted=True)
    if await deletion_cleanup_complete(repo, identifier):
        await repo.db.resources.update_one(
            {"id": identifier, "deletedAt": {"$ne": None}, "deletionState": "PENDING"},
            {"$set": {"deletionState": "DONE", "deletionCompletedAt": now(), "updatedAt": now()}},
        )
    return await repo.db.resources.find_one({"id": identifier})


async def reconcile_deleted_resources(repo, limit: int = 100) -> None:
    """公平、有界地补偿资源删除标记并核验是否可完成。

    这里刻意不调用 :func:`reconcile_resource_deletion`：后者是 API 单项直调，必须
    立即收尾关联任务；后台若也逐项执行会在大量软删后反复全量写任务。关联任务由
    ``reconcile_deleted_tasks`` 独立队列公平推进。
    """
    resources = await _pending_deletion_batch(repo, "_deleted_resource_reconcile_cursor", "resources", limit)
    for resource in resources:
        repo._deleted_resource_reconcile_cursor = resource["id"]
        try:
            async with asyncio.timeout(DELETION_RECONCILE_ITEM_TIMEOUT_SECONDS):
                await _reconcile_deleted_resource_background(repo, resource["id"])
        except TimeoutError:
            logger.warning("软删除资源停止扫尾超时 resource=%s", resource["id"])
        except Exception:
            logger.exception("软删除资源停止扫尾失败 resource=%s", resource["id"])


async def _pending_deletion_batch(repo, cursor_name: str, collection_name: str, limit: int) -> list[dict]:
    """按 ID 游标读取一页待收尾记录，到尾部后回卷以保证失败项可重试。"""
    batch_size = max(0, limit)
    if not batch_size:
        return []
    collection = getattr(repo.db, collection_name)
    base_query = {"deletedAt": {"$ne": None}, "deletionState": "PENDING"}
    cursor = getattr(repo, cursor_name, None)
    query = base_query | ({"id": {"$gt": cursor}} if cursor else {})
    projection = {"_id": 0, "id": 1}
    records = [item async for item in collection.find(query, projection).sort("id", 1).limit(batch_size)]
    if not records and cursor:
        # 已到当前队列尾部。清空游标后在本轮回卷，防止首批长期故障时后项永远得不到机会。
        setattr(repo, cursor_name, None)
        records = [item async for item in collection.find(base_query, projection).sort("id", 1).limit(batch_size)]
    return records


async def _reconcile_deleted_resource_background(repo, identifier: str) -> None:
    """后台资源队列的轻量路径：补旧标记、核验终态，不逐项回收任务。"""
    resource = await repo.db.resources.find_one({"id": identifier, "deletedAt": {"$ne": None}})
    if resource is None:
        return
    query = task_resource_query(identifier)
    timestamp = resource.get("deletedAt") or now()
    # 旧版本可能已经把资源置为删除，却漏掉关联任务。一次 bulk 写补齐后交由任务
    # 队列收尾；不读取 ID 列表，也不在资源维护循环中对每个任务重复写入。
    marked = await repo.db.tasks.update_many(
        {"$and": [query, {"deletedAt": None}]},
        {"$set": {"deletedAt": timestamp, "deletionState": "PENDING", "desiredState": "STOPPED",
                  "restartRequested": False, "resourceDeleted": True, "updatedAt": timestamp}},
    )
    legacy = await repo.db.tasks.update_many(
        {"$and": [query, {"deletedAt": {"$ne": None}, "deletionState": {"$in": [None]}}]},
        {"$set": {"deletionState": "PENDING", "desiredState": "STOPPED", "restartRequested": False,
                  "resourceDeleted": True, "updatedAt": timestamp}},
    )
    # 已在队列中的历史任务也可能漏写 resourceDeleted；仅补这个标记，避免每轮重写
    # PENDING 任务的停止意图和时间戳。
    flagged = await repo.db.tasks.update_many(
        {"$and": [query, {"deletedAt": {"$ne": None}, "resourceDeleted": {"$ne": True}}]},
        {"$set": {"resourceDeleted": True, "updatedAt": timestamp}},
    )
    if marked.modified_count or legacy.modified_count or flagged.modified_count:
        await repo.db.resources.update_one(
            {"id": identifier, "deletedAt": {"$ne": None}},
            {"$set": {"deletionState": "PENDING", "updatedAt": timestamp}},
        )
    if await deletion_cleanup_complete(repo, identifier):
        completed_at = now()
        await repo.db.resources.update_one(
            {"id": identifier, "deletedAt": {"$ne": None}, "deletionState": "PENDING"},
            {"$set": {"deletionState": "DONE", "deletionCompletedAt": completed_at, "updatedAt": completed_at}},
        )
