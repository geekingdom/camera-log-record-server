"""在隔离 MongoDB 7 副本集上验证 Nov 09 管理功能的事务、租约和查询计划。

本脚本不连接工程默认数据库。每次运行都会创建带 UUID 的数据库，并无论成功或
失败均在 finally 中删除它；传入的 Mongo URI 必须指向专门的本地副本集。MongoDB
的 TTL 监控器不是实时调度器，因此这里验证旧 TTL 索引升级、显式低频清理的真实
事务及 executionStats，而不以等待一分钟的物理 TTL 删除替代业务验收。
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import os
import sys
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from cryptography.fernet import Fernet
from pymongo import ASCENDING, AsyncMongoClient
from pymongo.uri_parser import parse_uri

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.node.history import cleanup_expired
from camera_logs.resources.expiry import expire_resources_once


def require(condition: bool, message: str) -> None:
    """将验收断言转换为可直接定位的失败信息。"""
    if not condition:
        raise AssertionError(message)


def loopback_uri(value: str) -> str:
    """拒绝非回环 URI，脚本的随机库删除动作不能误指向共享环境。"""
    try:
        nodes = parse_uri(value)["nodelist"]
    except ValueError as error:
        raise argparse.ArgumentTypeError("URI必须包含可解析的 MongoDB 节点") from error
    if not nodes or not all(host == "localhost" or ipaddress.ip_address(host).is_loopback for host, _port in nodes):
        raise argparse.ArgumentTypeError("MongoDB URI主机必须是回环地址")
    return value


def settings(uri: str, database_name: str, node_id: str) -> Settings:
    """构造不读取 .env 的最小仓储配置，避免脚本意外继承部署数据库。"""
    return Settings(
        _env_file=None,
        mongo_uri=uri,
        database_name=database_name,
        encryption_key=Fernet.generate_key().decode(),
        node_id=node_id,
        start_background=False,
    )


async def explain_find(collection, query: dict, sort: list[tuple[str, int]], *, limit: int | None = None,
                       hint: str | None = None) -> dict:
    """取得真实 Mongo executionStats，不能由 MongoMock 代替索引结论。"""
    command = {"find": collection.name, "filter": query, "sort": dict(sort)}
    if limit is not None:
        command["limit"] = limit
    if hint is not None:
        command["hint"] = hint
    return await collection.database.command(
        "explain", command, verbosity="executionStats"
    )


def winning_index(plan: dict) -> str | None:
    """从可能带 FETCH/SORT 的 winningPlan 中提取实际命中的索引名称。"""
    current = plan
    while isinstance(current, dict):
        if current.get("stage") == "IXSCAN":
            return current.get("indexName")
        current = current.get("inputStage") or current.get("inputStages", [None])[0]
    return None


def has_stage(plan: object, stage: str) -> bool:
    """递归检查胜出计划，游标查询不允许在索引读取后再阻塞排序。"""
    if isinstance(plan, dict):
        return plan.get("stage") == stage or any(has_stage(value, stage) for value in plan.values())
    if isinstance(plan, list):
        return any(has_stage(value, stage) for value in plan)
    return False


def verify_cursor_plan(plan: dict, description: str, *, limit: int = 100) -> dict[str, int]:
    """游标查询必须限量返回；同时间戳续页最多额外检查一页已越过的索引候选。"""
    winning_plan, stats = plan["queryPlanner"]["winningPlan"], plan["executionStats"]
    require(winning_index(winning_plan) == "resources_expiry_active_created",
            f"{description}没有命中候选索引: {winning_plan}")
    require(not has_stage(winning_plan, "SORT"), f"{description}出现阻塞 SORT: {winning_plan}")
    returned, keys, documents = stats["nReturned"], stats["totalKeysExamined"], stats["totalDocsExamined"]
    require(returned <= limit, f"{description}没有应用 limit={limit}: nReturned={returned}")
    require(documents <= returned + limit,
            f"{description}文档扫描越过一页边界: returned={returned} docs={documents}")
    require(keys <= returned + limit,
            f"{description}索引扫描越过一页边界: returned={returned} keys={keys}")
    return {"returned": returned, "keys": keys, "docs": documents}


async def verify_indexes(repository: Repository) -> dict[str, int | str]:
    """升级旧 TTL 后重复初始化，并验证两个维护查询的真实执行计划。"""
    database = repository.db
    await database.node_runtime_history.create_index(
        [("expiresAt", ASCENDING)], expireAfterSeconds=0, name="node_runtime_history_expires_ttl"
    )
    await repository.initialize()
    await repository.initialize()
    history_indexes = await database.node_runtime_history.index_information()
    require("node_runtime_history_expires_ttl" not in history_indexes, "旧节点历史 TTL 索引没有被升级移除")
    require("node_runtime_history_expires_cleanup" in history_indexes, "缺少节点历史显式清理索引")
    resource_indexes = await database.resources.index_information()
    require("resources_expiry_candidates" in resource_indexes, "缺少资源过期候选索引")
    require(resource_indexes.get("resources_expiry_active_created", {}).get("partialFilterExpression") == {"deletedAt": None},
            "缺少兼容 deletedAt 缺失活动资源的到期游标部分索引")

    stamp = datetime.now(UTC)
    await database.resources.insert_many([
        {"id": f"resource-{number:03d}", "ip": f"10.99.0.{number + 1}", "deletedAt": None,
         "createdAt": stamp - timedelta(days=2), "version": 1}
        for number in range(120)
    ] + [{"id": "resource-legacy-missing-deleted-at", "ip": "10.99.1.250",
          "createdAt": stamp - timedelta(days=2), "version": 1}])
    legacy_active = await database.resources.find_one(
        {"id": "resource-legacy-missing-deleted-at", "deletedAt": None},
        hint="resources_expiry_active_created",
    )
    require(legacy_active is not None, "到期部分索引遗漏 deletedAt 缺失的既有活动资源")
    resource_plan = await explain_find(
        database.resources,
        {"deletedAt": None, "createdAt": {"$lte": stamp - timedelta(days=1)}},
        [("createdAt", 1), ("id", 1)],
        hint="resources_expiry_active_created",
    )
    resource_stats = resource_plan["executionStats"]
    require(winning_index(resource_plan["queryPlanner"]["winningPlan"]) == "resources_expiry_active_created",
            f"资源到期扫描没有命中候选索引: {resource_plan['queryPlanner']['winningPlan']}")
    cursor_cutoff = stamp - timedelta(days=1)
    same_created_cursor_plan = await explain_find(
        database.resources,
        {"deletedAt": None, "createdAt": stamp - timedelta(days=2), "id": {"$gt": "resource-050"}},
        [("createdAt", 1), ("id", 1)],
        limit=100,
        hint="resources_expiry_active_created",
    )
    same_cursor_stats = verify_cursor_plan(same_created_cursor_plan, "同创建时间游标续扫")
    cross_created_cursor_plan = await explain_find(
        database.resources,
        {"deletedAt": None, "createdAt": {"$gt": stamp - timedelta(days=3), "$lte": cursor_cutoff}},
        [("createdAt", 1), ("id", 1)],
        limit=100,
        hint="resources_expiry_active_created",
    )
    cross_cursor_stats = verify_cursor_plan(cross_created_cursor_plan, "跨创建时间游标续扫")

    await database.node_runtime_history.insert_many([
        {"nodeId": "node-a", "bucket": stamp - timedelta(minutes=number), "expiresAt": stamp - timedelta(minutes=number)}
        for number in range(120)
    ])
    history_plan = await explain_find(
        database.node_runtime_history, {"expiresAt": {"$lte": stamp}}, [("expiresAt", 1), ("_id", 1)]
    )
    history_stats = history_plan["executionStats"]
    require(winning_index(history_plan["queryPlanner"]["winningPlan"]) == "node_runtime_history_expires_cleanup",
            f"节点历史清理没有命中清理索引: {history_plan['queryPlanner']['winningPlan']}")
    return {
        "resourceKeys": resource_stats["totalKeysExamined"], "resourceDocs": resource_stats["totalDocsExamined"],
        "historyKeys": history_stats["totalKeysExamined"], "historyDocs": history_stats["totalDocsExamined"],
        "sameCursorReturned": same_cursor_stats["returned"], "sameCursorKeys": same_cursor_stats["keys"],
        "sameCursorDocs": same_cursor_stats["docs"], "crossCursorReturned": cross_cursor_stats["returned"],
        "crossCursorKeys": cross_cursor_stats["keys"], "crossCursorDocs": cross_cursor_stats["docs"],
    }


async def verify_resource_expiry(repository: Repository) -> None:
    """验证关闭开关及扫描后关闭时不删除，成功删除同时停止关联任务并写审计。"""
    database = repository.db
    stamp = datetime.now(UTC)
    await database.platform_settings.insert_one({"id": "platform", "resourceExpiry": {"enabled": False, "days": 1}})
    await database.resources.insert_one({"id": "disabled", "ip": "10.99.1.1", "deletedAt": None,
                                         "createdAt": stamp - timedelta(days=2), "version": 1})
    require(await expire_resources_once(repository) == 0, "关闭资源到期删除后仍返回删除数量")
    require((await database.resources.find_one({"id": "disabled"}))["deletedAt"] is None, "关闭时删除了资源")

    await database.platform_settings.update_one({"id": "platform"}, {"$set": {"resourceExpiry": {"enabled": True, "days": 1}}})
    await database.resources.insert_one({"id": "scan-then-close", "ip": "10.99.1.2", "deletedAt": None,
                                         "createdAt": stamp - timedelta(days=2), "version": 1})
    candidate = await database.resources.find_one({"id": "scan-then-close"}, {"id": 1, "version": 1, "createdAt": 1})
    await database.platform_settings.update_one({"id": "platform"}, {"$set": {"resourceExpiry": {"enabled": False, "days": 1}}})
    # 这一调用使用生产事务；候选已经读到但提交前开关关闭，必须重读后拒绝删除。
    from camera_logs.resources.expiry import _expire_resource
    require(not await _expire_resource(repository, candidate), "扫描到提交之间关闭开关后仍删除资源")
    require((await database.resources.find_one({"id": "scan-then-close"}))["deletedAt"] is None, "关闭竞争删除了资源")

    await database.platform_settings.update_one({"id": "platform"}, {"$set": {"resourceExpiry": {"enabled": True, "days": 1}}})
    await database.resources.insert_one({"id": "safe-delete", "ip": "10.99.1.3", "deletedAt": None,
                                         "createdAt": stamp - timedelta(days=2), "version": 1})
    await database.tasks.insert_one({"id": "safe-delete-task", "resourceId": "safe-delete", "deletedAt": None,
                                     "desiredState": "RUNNING", "version": 1})
    safe_candidate = await database.resources.find_one(
        {"id": "safe-delete"}, {"id": 1, "version": 1, "createdAt": 1}
    )
    require(await _expire_resource(repository, safe_candidate), "启用资源到期删除没有提交候选事务")
    resource = await database.resources.find_one({"id": "safe-delete"})
    task = await database.tasks.find_one({"id": "safe-delete-task"})
    require(resource["deletedAt"] is not None and resource["deletionState"] == "PENDING", "资源未安全软删除")
    require(task["deletedAt"] is not None and task["desiredState"] == "STOPPED", "关联任务没有随资源停止")
    require(await database.audit.count_documents({"action": "system_resource_expired_delete", "targetId": "safe-delete"}) == 1,
            "资源删除事务没有提交唯一审计事件")


async def verify_history_cleanup(client: AsyncMongoClient, uri: str, database_name: str) -> dict[str, int]:
    """验证两实例竞争租约时批量上限、续扫和已完成日防重复删除。"""
    first = Repository(client[database_name], settings(uri, database_name, "history-a"))
    second = Repository(client[database_name], settings(uri, database_name, "history-b"))
    database = first.db
    stamp = datetime.now(UTC).replace(second=0, microsecond=0)
    await database.node_runtime_history.insert_many([
        {"nodeId": "cleanup-node", "bucket": stamp - timedelta(days=8, minutes=number),
         "expiresAt": stamp - timedelta(minutes=1), "ordinal": number}
        for number in range(1501)
    ])
    one, two = await asyncio.gather(cleanup_expired(first, reference=stamp), cleanup_expired(second, reference=stamp))
    require(one["removed"] <= 1000 and two["removed"] <= 1000, "并发清理突破每租约 1000 条上限")
    require(one["removed"] + two["removed"] <= 1501, "并发清理重复计数")
    while await database.node_runtime_history.count_documents({"expiresAt": {"$lte": stamp}}):
        result = await cleanup_expired(first, reference=stamp + timedelta(minutes=1))
        require(result["removed"] <= 1000, "续扫突破每租约 1000 条上限")
    maintenance = await database.node_runtime_history_maintenance.find_one({"_id": "node-runtime-history"})
    require(maintenance["completedShanghaiDay"], "到期候选清空后没有记录上海自然日完成标记")
    return {"first": one["removed"], "second": two["removed"]}


async def main(uri: str) -> None:
    """运行所有真实 Mongo 验收并保证专属随机库被删除。"""
    database_name = f"nov09_management_verify_{uuid4().hex}"
    client = AsyncMongoClient(uri, serverSelectionTimeoutMS=5000, tz_aware=True, w="majority", journal=True)
    try:
        hello = await client.admin.command("hello")
        require(hello.get("isWritablePrimary") is True and hello.get("setName"), "URI 不是可写副本集主节点")
        build = await client.admin.command("buildInfo")
        repository = Repository(client[database_name], settings(uri, database_name, "expiry-verifier"))
        index_stats = await verify_indexes(repository)
        await verify_resource_expiry(repository)
        cleanup_stats = await verify_history_cleanup(client, uri, database_name)
        print(f"真实 MongoDB 验收通过（版本 {build.get('version')}）")
        print(f"随机库: {database_name}")
        print(f"资源 Explain: keys={index_stats['resourceKeys']} docs={index_stats['resourceDocs']}")
        print("资源游标 Explain: "
              f"同时间 returned={index_stats['sameCursorReturned']} keys={index_stats['sameCursorKeys']} "
              f"docs={index_stats['sameCursorDocs']}; "
              f"跨时间 returned={index_stats['crossCursorReturned']} keys={index_stats['crossCursorKeys']} "
              f"docs={index_stats['crossCursorDocs']}")
        print(f"节点历史 Explain: keys={index_stats['historyKeys']} docs={index_stats['historyDocs']}")
        print(f"历史清理首轮: first={cleanup_stats['first']} second={cleanup_stats['second']}")
    finally:
        await client.drop_database(database_name)
        await client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="验证 Nov 09 管理功能的隔离真实 MongoDB 验收")
    parser.add_argument("--mongo-uri", required=True, type=loopback_uri,
                        help="专属单节点副本集 URI，必须含 directConnection=true")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.mongo_uri))
