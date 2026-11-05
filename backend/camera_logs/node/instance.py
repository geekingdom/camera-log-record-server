"""节点 Worker 实例围栏。

同一 ``NODE_ID`` 只能有一个正在执行副作用的 Worker。实例标识仅保存在
``nodes`` 生命周期文档中，不进入公开节点视图或历史采样；异常接管前先保守
阻断旧实例可能仍持有物理连接的任务，绝不把过期心跳直接解释为可重连。
"""

from datetime import UTC, timedelta

from pymongo.errors import DuplicateKeyError

from camera_logs.common import audited_mutations

INSTANCE_HEARTBEAT_TIMEOUT_SECONDS = 15
INSTANCE_STARTUP_TIMEOUT_SECONDS = 60
_CONNECTED_STATUSES = ["PENDING", "CONNECTING", "COLLECTING", "RECONNECTING", "PAUSING"]


class NodeInstanceLost(RuntimeError):
    """本进程已不再拥有节点实例围栏，调用方必须停止本地副作用。"""


async def _database_now(repo, session):
    """在事务内取得 Mongo 服务器时间，避免 Worker 本机时钟影响接管判定。"""
    result = await repo.db.command(
        {"aggregate": 1, "pipeline": [{"$documents": [{}]}, {"$project": {"value": "$$NOW", "_id": 0}}],
         "cursor": {}}, session=session,
    )
    return result["cursor"]["firstBatch"][0]["value"]


def _utc(value):
    """Mongo BSON 的无时区 UTC 值统一为 aware UTC，避免驱动配置差异误判过期。"""
    if value is not None and value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value


async def acquire_node_instance(repo, instance_id):
    """原子领取节点实例；受控退出直接接管，失联接管先阻断旧任务。"""
    node_id = repo.settings.node_id

    async def commit(session):
        current_time = _utc(await _database_now(repo, session))
        node = await repo.db.nodes.find_one({"id": node_id}, session=session)
        if node is None:
            await repo.db.nodes.insert_one(
                {"id": node_id, "workerInstanceId": instance_id, "accepting": False,
                 "heartbeat": current_time, "instanceClaimedAt": current_time}, session=session
            )
            return True
        owner = node.get("workerInstanceId")
        if owner == instance_id:
            return True
        # 受控关闭的完成收据属于原实例；接班者保留它给 planned-restart
        # recovery 消费，但不能凭同一旧 token 被第三个实例再次抢占。
        controlled = (
            not node.get("accepting", True)
            and node.get("shutdownCompletedAt") is not None
            and node.get("shutdownToken") is not None
            and (node.get("shutdownToken") == owner or owner is None)
        )
        heartbeat = _utc(node.get("heartbeat"))
        claimed_at = _utc(node.get("instanceClaimedAt"))
        cutoff = current_time - timedelta(seconds=INSTANCE_HEARTBEAT_TIMEOUT_SECONDS)
        startup_cutoff = current_time - timedelta(seconds=INSTANCE_STARTUP_TIMEOUT_SECONDS)
        fresh_startup = claimed_at is not None and claimed_at >= startup_cutoff
        stale = (heartbeat is None or heartbeat < cutoff) and not fresh_startup
        # 无实例字段的旧 Worker 只要仍新鲜，就不能由升级进程并行接管。
        if not controlled and not stale:
            return False
        # 无论旧版本是否有实例字段，异常超时接管都先留下隔离状态，不能把
        # 可能仍在接收的连接交给新 Worker 自动恢复。
        if stale and not controlled:
            await repo.db.tasks.update_many(
                {"nodeId": node_id, "status": {"$in": _CONNECTED_STATUSES}},
                {"$set": {"status": "BLOCKED", "error": "节点实例心跳过期，必须确认旧连接已停止或隔离", "updatedAt": current_time}},
                session=session,
            )
        result = await repo.db.nodes.update_one(
            {"id": node_id, "workerInstanceId": owner},
            {"$set": {"workerInstanceId": instance_id, "instanceClaimedAt": current_time, "accepting": False},
             "$currentDate": {"heartbeat": True}},
            session=session,
        )
        return bool(result.matched_count)

    try:
        return await audited_mutations.mutation_transaction(repo, commit)
    except DuplicateKeyError:
        # 两个首启事务同时观察到不存在时，唯一 id 索引裁决赢家。重读只能确认
        # 结果，不能把竞争失败者升级为接管者。
        node = await repo.db.nodes.find_one({"id": node_id}, {"workerInstanceId": 1}) or {}
        return node.get("workerInstanceId") == instance_id


async def owns_node_instance(repo, instance_id):
    """只读确认本进程仍是节点唯一执行者，失权时不尝试写回心跳。"""
    node = await repo.db.nodes.find_one(
        {"id": repo.settings.node_id, "workerInstanceId": instance_id}, {"_id": 1}
    )
    return node is not None


async def renew_node_instance_heartbeat(repo, instance_id):
    """启动恢复期间以实例 CAS 续期，防止耗时恢复窗口被第二进程抢占。"""
    changed = await repo.db.nodes.update_one(
        {"id": repo.settings.node_id, "workerInstanceId": instance_id},
        {"$currentDate": {"heartbeat": True}},
    )
    return bool(changed.matched_count)
