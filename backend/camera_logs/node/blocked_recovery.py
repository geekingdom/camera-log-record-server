"""已阻塞任务的有界关闭收据消费与持久重试。"""

import logging
from datetime import timedelta

from camera_logs.common.database import now
from camera_logs.common.ownership import owner_filter
from camera_logs.node.recovery import finalize_closed_task

RECOVERY_BATCH_SIZE = 100
RECOVERY_BACKOFF_SECONDS = (10, 20, 30, 40, 50, 60)
logger = logging.getLogger(__name__)


def _retry_delay(attempts: int) -> int:
    """返回第 N 次未确认关闭检查后的等待秒数，六次后固定一分钟。"""
    return RECOVERY_BACKOFF_SECONDS[min(max(attempts, 1), len(RECOVERY_BACKOFF_SECONDS)) - 1]


async def _defer_unconfirmed_task(repo, task) -> bool:
    """CAS 记录下一次收据检查时间，不把失联或空运行时误作连接已关闭。"""
    attempts = min(int(task.get("blockedRecoveryAttempts", 0)) + 1, len(RECOVERY_BACKOFF_SECONDS))
    retry_at = now() + timedelta(seconds=_retry_delay(attempts))
    owner_keys = ("runId", "generation")
    identity = owner_filter(task) if all(key in task for key in owner_keys) else {
        "id": task["id"], "nodeId": task.get("nodeId"), "desiredState": task.get("desiredState"),
    }
    changed = await repo.db.tasks.update_one(
        identity | {"status": "BLOCKED", "controlClaimVersion": task.get("controlClaimVersion")},
        {"$set": {"blockedRecoveryAttempts": attempts, "blockedRecoveryNextAt": retry_at}},
    )
    return bool(changed.matched_count)


def _has_owner_identity(task) -> bool:
    """只有完整旧运行身份才能进入释放事务；历史残缺记录只继续退避观察。"""
    return all(task.get(key) is not None for key in ("id", "runId", "generation", "nodeId", "sessionId"))


async def recover_blocked_tasks(repo, *, limit: int = RECOVERY_BATCH_SIZE) -> int:
    """有界扫描到期 BLOCKED 任务，仅消费当前 owner 的精确物理关闭收据。

    调度器租约保证同一时刻只有一个扫描者；每项仍由收据消费事务重新读取并
    围栏，避免旧扫描快照覆盖用户停止、暂停、删除或后继运行。无收据时只写入
    十秒递增至一分钟后固定一分钟的持久退避，下一次仍会重新核验，绝不由
    心跳或 runtime 缺失释放端点。
    """
    timestamp = now()
    due = {
        "status": "BLOCKED",
        "closedReceipt.reason": {"$ne": "AUTO_FAILOVER_FENCED"},
        "$or": [
            {"blockedRecoveryNextAt": {"$exists": False}},
            {"blockedRecoveryNextAt": None},
            {"blockedRecoveryNextAt": {"$lte": timestamp}},
        ],
    }
    recovered = 0
    cursor = repo.db.tasks.find(due).sort([("blockedRecoveryNextAt", 1), ("id", 1)]).limit(limit)
    async for task in cursor:
        try:
            finished = _has_owner_identity(task) and await finalize_closed_task(repo, task, automatic=True)
        except Exception:
            # 单项事务短暂不可用不能阻止同一调度周期的正常任务领取；后续仍由 CAS
            # 记录退避，任何结果未知都不会被解释为旧连接已关闭。
            logger.exception("BLOCKED 收据消费失败 task=%s", task.get("id"))
            finished = False
        if finished:
            recovered += 1
        else:
            # 收据消费会先递增控制围栏；失败后重新读取，避免旧扫描快照把并发控制
            # 或本次围栏写回覆盖为下一次重试时间。
            try:
                identity = owner_filter(task) if _has_owner_identity(task) else {"id": task["id"]}
                current = await repo.db.tasks.find_one(identity)
                if current is not None:
                    await _defer_unconfirmed_task(repo, current)
            except Exception:
                logger.exception("BLOCKED 收据重试时间写入失败 task=%s", task.get("id"))
    return recovered
