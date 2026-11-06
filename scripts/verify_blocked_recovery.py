"""在随机真实 MongoDB 库验证 BLOCKED 收据自动恢复、并发与索引计划。

只接受回环 Mongo URI。脚本创建随机数据库，验证精确关闭收据的 RUNNING 与
PAUSED 分支、并发消费唯一性及正式到期扫描的 Explain；无论成功或失败都只删除
该随机库，绝不停止或清理 Mongo 容器。
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
from datetime import timedelta
from uuid import uuid4

from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.node.blocked_recovery import recover_blocked_tasks
from camera_logs.node.recovery import finalize_closed_task
from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient
from pymongo.uri_parser import parse_uri


def loopback_uri(value: str) -> str:
    """拒绝非回环数据库，防止验证脚本误连共享或生产环境。"""
    try:
        nodes = parse_uri(value)["nodelist"]
    except ValueError as error:
        raise ValueError("URI必须包含可解析的 MongoDB 节点") from error
    if not nodes or not all(host == "localhost" or ipaddress.ip_address(host).is_loopback for host, _port in nodes):
        raise ValueError("URI主机必须是回环地址")
    return value


def check(condition: bool, message: str) -> None:
    """使用不含 URI 或任务正文的稳定断言消息结束验收。"""
    if not condition:
        raise AssertionError(message)


def has_stage(value: object, stage: str) -> bool:
    """兼容经典与 SBE Explain 计划树查找执行阶段。"""
    if isinstance(value, dict):
        return (value.get("stage") == stage or any(has_stage(child, stage) for child in value.values()))
    return isinstance(value, list) and any(has_stage(child, stage) for child in value)


def exact_receipt(task: dict) -> dict:
    """构造与该旧运行完整一致的物理关闭收据。"""
    return {"taskId": task["id"], "runId": task["runId"], "generation": task["generation"],
            "nodeId": task["nodeId"], "sessionId": task["sessionId"],
            "instanceId": "verify-worker", "closedAt": now()}


async def seed_legacy_task(repo, suffix: str, *, restart=False, generation=1) -> dict:
    """保留原验证的人工 restart-blocked、命令终态和旧 owner 收据夹具。"""
    task_id, run_id, node_id, operation_id = f"legacy-task-{suffix}", f"legacy-run-{suffix}", f"legacy-node-{suffix}", f"legacy-operation-{suffix}"
    task = {
        "id": task_id, "runId": run_id, "nodeId": node_id, "generation": generation,
        "sessionId": f"legacy-session-{suffix}", "status": "BLOCKED", "desiredState": "STOPPED",
        "restartRequested": restart, "controlOperationId": operation_id,
    }
    if restart:
        task["resourceId"] = f"legacy-resource-{suffix}"
        await repo.db.resources.insert_one({"id": task["resourceId"], "deletedAt": None, "healthStatus": "ONLINE"})
    await repo.db.tasks.insert_one(task | {"closedReceipt": exact_receipt(task)})
    await repo.db.runs.insert_one({"id": run_id, "taskId": task_id})
    await repo.db.endpoint_locks.insert_one({"taskId": task_id, "runId": run_id})
    await repo.db.commands.insert_many([
        {"id": f"legacy-sending-{suffix}", "taskId": task_id, "runId": run_id, "status": "SENDING"},
        {"id": f"legacy-queued-{suffix}", "taskId": task_id, "runId": run_id, "status": "QUEUED"},
    ])
    await repo.db.operations.insert_one({"id": operation_id, "taskId": task_id,
                                         "action": "restart-blocked" if restart else "stop",
                                         "desiredState": "RUNNING" if restart else "STOPPED", "status": "PENDING"})
    return task


async def verify_legacy_finalization(repo) -> None:
    """保持原脚本的停止、人工重启及过期 owner 回归，避免自动分支掩盖旧合同。"""
    stopped = await seed_legacy_task(repo, "stop")
    check(await finalize_closed_task(repo, stopped), "原停止收据未被事务消费")
    current = await repo.db.tasks.find_one({"id": stopped["id"]})
    operation = await repo.db.operations.find_one({"id": stopped["controlOperationId"]})
    statuses = {item["status"] async for item in repo.db.commands.find({"taskId": stopped["id"]})}
    check((current["status"], current["desiredState"], current["nodeId"]) == ("STOPPED", "STOPPED", None),
          "原停止任务状态错误")
    check(operation["status"] == "SUCCEEDED" and statuses == {"UNKNOWN", "CANCELLED"}, "原停止命令或操作收尾错误")

    restart = await seed_legacy_task(repo, "restart", restart=True)
    check(await finalize_closed_task(repo, restart), "原人工重启收据未被事务消费")
    current = await repo.db.tasks.find_one({"id": restart["id"]})
    operation = await repo.db.operations.find_one({"id": restart["controlOperationId"]})
    check((current["status"], current["desiredState"], current["nodeId"]) == ("STOPPED", "RUNNING", None),
          "原人工重启未重新排队")
    check(operation["status"] == "PENDING", "原人工重启在领取前错误完成")

    stale = await seed_legacy_task(repo, "stale")
    await repo.db.tasks.update_one({"id": stale["id"]}, {"$set": {"generation": 2}})
    check(not await finalize_closed_task(repo, stale), "原旧代次错误消费后继任务")
    check(await repo.db.endpoint_locks.count_documents({"taskId": stale["id"]}) == 1, "原旧代次删除后继锁")


async def explain_due_scan(db) -> dict[str, int | bool]:
    """对生产相同的到期筛选、排序和上限执行真实 executionStats Explain。"""
    stamp = now()
    records = [
        {"id": f"due-{number:03d}", "status": "BLOCKED", "desiredState": "RUNNING",
         "blockedRecoveryNextAt": stamp - timedelta(seconds=1)}
        for number in range(128)
    ]
    records.append({"id": "future", "status": "BLOCKED", "desiredState": "RUNNING",
                    "blockedRecoveryNextAt": stamp + timedelta(hours=1)})
    await db.tasks.insert_many(records)
    command = {
        "find": "tasks",
        "filter": {"status": "BLOCKED", "closedReceipt.reason": {"$ne": "AUTO_FAILOVER_FENCED"}, "$or": [
            {"blockedRecoveryNextAt": {"$exists": False}}, {"blockedRecoveryNextAt": None},
            {"blockedRecoveryNextAt": {"$lte": stamp}},
        ]},
        "sort": {"blockedRecoveryNextAt": 1, "id": 1}, "limit": 100,
    }
    result = await db.command("explain", command, verbosity="executionStats")
    plan = result["queryPlanner"]["winningPlan"]
    serialized = json.dumps(plan, default=str)
    stats = result["executionStats"]
    check("tasks_blocked_recovery_due" in serialized, "BLOCKED 到期扫描未命中新建索引")
    check(not has_stage(plan, "COLLSCAN"), "BLOCKED 到期扫描退化为全集扫描")
    check(stats["nReturned"] == 100, "BLOCKED 到期扫描未保留有界上限")
    return {"ixscan": has_stage(plan, "IXSCAN"), "collscan": has_stage(plan, "COLLSCAN"),
            "keysExamined": stats["totalKeysExamined"], "docsExamined": stats["totalDocsExamined"],
            "returned": stats["nReturned"]}


async def verify(uri: str) -> dict[str, object]:
    """执行真实索引、事务和并发收据消费验证，并在 finally 中清理随机库。"""
    database_name = f"blocked_recovery_verify_{uuid4().hex}"
    client = AsyncMongoClient(uri, serverSelectionTimeoutMS=5000, tz_aware=True, w="majority", journal=True)
    deleted = False
    try:
        settings = Settings(_env_file=None, mongo_uri=uri, database_name=database_name,
                            encryption_key=Fernet.generate_key().decode(), start_background=False)
        repo = Repository(client[database_name], settings)
        await repo.initialize()
        indexes = await repo.db.tasks.index_information()
        check("tasks_blocked_recovery_due" in indexes, "初始化未创建 BLOCKED 恢复索引")
        await verify_legacy_finalization(repo)
        await repo.db.resources.insert_one({"id": "resource", "deletedAt": None, "healthStatus": "ONLINE"})

        running = {"id": "running", "runId": "run-running", "generation": 1, "nodeId": "old-node",
                   "sessionId": "session-running", "status": "BLOCKED", "desiredState": "RUNNING",
                   "resourceId": "resource"}
        running["closedReceipt"] = exact_receipt(running)
        await repo.db.tasks.insert_one(running)
        await repo.db.runs.insert_one({"id": "run-running", "taskId": "running", "endedAt": None})
        await repo.db.endpoint_locks.insert_one({"taskId": "running", "runId": "run-running"})
        results = await asyncio.gather(recover_blocked_tasks(repo), recover_blocked_tasks(repo))
        current = await repo.db.tasks.find_one({"id": "running"})
        check(sum(results) == 1, "并发收据消费不是唯一成功")
        check((current["status"], current["desiredState"], current["nodeId"]) == ("STOPPED", "RUNNING", None),
              "RUNNING 收据未回到可调度状态")
        check(await repo.db.endpoint_locks.count_documents({"taskId": "running"}) == 0, "RUNNING 收据未释放旧锁")

        stopped = {"id": "stopped", "runId": "run-stopped", "generation": 1, "nodeId": "old-node",
                   "sessionId": "session-stopped", "status": "BLOCKED", "desiredState": "STOPPED"}
        stopped["closedReceipt"] = exact_receipt(stopped)
        await repo.db.tasks.insert_one(stopped)
        await repo.db.runs.insert_one({"id": "run-stopped", "taskId": "stopped", "endedAt": None})
        await repo.db.endpoint_locks.insert_one({"taskId": "stopped", "runId": "run-stopped"})
        await repo.db.commands.insert_many([
            {"id": "sending-stopped", "taskId": "stopped", "runId": "run-stopped", "status": "SENDING"},
            {"id": "queued-stopped", "taskId": "stopped", "runId": "run-stopped", "status": "QUEUED"},
        ])
        check(await recover_blocked_tasks(repo) == 1, "STOPPED 收据未被消费")
        check({entry["status"] async for entry in repo.db.commands.find({"taskId": "stopped"})} == {"UNKNOWN", "CANCELLED"},
              "STOPPED 收据未完成旧命令终态")

        stale = {"id": "stale", "runId": "run-stale", "generation": 1, "nodeId": "old-node",
                 "sessionId": "session-stale", "status": "BLOCKED", "desiredState": "RUNNING",
                 "resourceId": "resource"}
        stale["closedReceipt"] = exact_receipt(stale)
        await repo.db.tasks.insert_one(stale)
        await repo.db.endpoint_locks.insert_one({"taskId": "stale", "runId": "run-stale"})
        await repo.db.tasks.update_one({"id": "stale"}, {"$set": {"generation": 2}})
        check(await recover_blocked_tasks(repo) == 0, "旧代次收据错误消费后继任务")
        check(await repo.db.endpoint_locks.count_documents({"taskId": "stale"}) == 1, "旧代次收据删除后继锁")

        paused = {"id": "paused", "runId": "run-paused", "generation": 1, "nodeId": "old-node",
                  "sessionId": "session-paused", "status": "BLOCKED", "desiredState": "PAUSED",
                  "resourceId": "resource"}
        paused["closedReceipt"] = exact_receipt(paused)
        await repo.db.tasks.insert_one(paused)
        await repo.db.runs.insert_one({"id": "run-paused", "taskId": "paused", "endedAt": None})
        await repo.db.endpoint_locks.insert_one({"taskId": "paused", "runId": "run-paused"})
        await repo.db.budgets.insert_one({"_id": "run-paused:periodic", "attempts": 2})
        check(await recover_blocked_tasks(repo) == 1, "PAUSED 收据未被消费")
        current = await repo.db.tasks.find_one({"id": "paused"})
        check((current["status"], current["desiredState"], current["nodeId"]) == ("PAUSED", "PAUSED", None),
              "PAUSED 收据未保留暂停意图")
        check((await repo.db.runs.find_one({"id": "run-paused"}))["endedAt"] is None, "PAUSED 收据错误结束旧运行")
        check(await repo.db.endpoint_locks.count_documents({"taskId": "paused", "runId": "run-paused"}) == 1,
              "PAUSED 收据错误释放恢复锁")
        check((await repo.db.budgets.find_one({"_id": "run-paused:periodic"}))["attempts"] == 2,
              "PAUSED 收据错误丢失命令预算")

        plan = await explain_due_scan(repo.db)
        return {"passed": True, "index": plan, "concurrentConsumers": 2,
                "runningRestartable": True, "stoppedCommandsFinalized": True,
                "staleOwnerRejected": True, "pausedRunAndLockPreserved": True,
                "temporaryDatabaseDropped": True}
    finally:
        await client.drop_database(database_name)
        deleted = database_name not in await client.list_database_names()
        await client.close()
        check(deleted, "BLOCKED 恢复验证随机数据库未删除")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="验证 BLOCKED 自动恢复的真实 Mongo 事务与查询计划")
    parser.add_argument("--mongo-uri", type=loopback_uri,
                        default=os.environ.get("MONGO_URI", Settings().mongo_uri), help="仅允许回环 MongoDB URI")
    arguments = parser.parse_args()
    print(json.dumps(asyncio.run(verify(arguments.mongo_uri)), ensure_ascii=False, sort_keys=True))
