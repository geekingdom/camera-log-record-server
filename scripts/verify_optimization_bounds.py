"""在隔离真实 MongoDB 中验证 O01、O05、O06 的批次边界与查询上界。

只接受数值回环 URI。调度领取和设备认证使用可观测替身，因此覆盖生产候选
查询、游标、资源租约和列表聚合，不把领取事务或设备网络协议冒充为本脚本证据。
"""

import argparse
import asyncio
import ipaddress
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.resources import api as resources_api
from camera_logs.resources import health
from camera_logs.tasks import scheduler
from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient

SCHEDULER_BATCH_SIZE = 500
HEALTH_BATCH_SIZE = 8
TASK_LIMIT = 10


def loopback_uri(value: str) -> str:
    """拒绝非回环 URI，避免验证脚本误连共享或生产 MongoDB。"""
    parsed = urlsplit(value)
    if parsed.scheme != "mongodb" or not parsed.hostname:
        raise ValueError("URI必须是 mongodb://127.0.0.1 或 mongodb://[::1] 形式")
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError as error:
        raise ValueError("URI主机必须是数值回环地址，不能使用主机名") from error
    if not address.is_loopback:
        raise ValueError("URI主机必须是回环地址")
    return value


def find_ixscan(value):
    """递归读取 Explain 的第一个 IXSCAN 节点。"""
    if isinstance(value, dict):
        if value.get("stage") == "IXSCAN":
            return value
        for child in value.values():
            result = find_ixscan(child)
            if result:
                return result
    if isinstance(value, list):
        for child in value:
            result = find_ixscan(child)
            if result:
                return result
    return None


def lookup_indexes(value):
    """递归汇总 $lookup 执行统计中报告的实际索引。"""
    result = set()
    if isinstance(value, dict):
        result.update(value.get("indexesUsed", []))
        for child in value.values():
            result.update(lookup_indexes(child))
    elif isinstance(value, list):
        for child in value:
            result.update(lookup_indexes(child))
    return result


def settings(uri):
    """通过 Settings 显式承接 URI，避免数据库名和应用环境混淆。"""
    return Settings(mongo_uri=uri, encryption_key=Fernet.generate_key().decode(), cluster_capacity=10_000)


async def scheduler_bounds(db, config):
    """真实 Mongo 扫描 500 个不可调度候选后处理第 501 个，并验证取消进度。"""
    repo, stamp = Repository(db, config), now()
    await db.nodes.insert_one({"id": "verify-node", "heartbeat": stamp, "diskPercent": 1,
                               "accepting": True, "capacity": 10_000, "writeLatencyMs": 0,
                               "inputBytesPerSecond": 0})
    await db.leaders.insert_one({"_id": "scheduler", "owner": "verify-owner", "fence": 1,
                                 "expires": stamp + timedelta(minutes=5)})
    blocked = [{"id": f"blocked-{index:03d}", "ip": "127.0.0.1", "port": 20_000 + index,
                "nodeId": None, "status": "PENDING", "desiredState": "RUNNING"}
               for index in range(SCHEDULER_BATCH_SIZE)]
    ready = {"id": "ready-after-500", "ip": "127.0.0.1", "port": 21_000, "nodeId": None,
             "status": "PENDING", "desiredState": "RUNNING"}
    await db.tasks.insert_many(blocked + [ready])
    original_rank, original_claim = scheduler.rank_nodes, scheduler.claim_task
    claimed = []

    def only_ready(nodes, occupancy, task):
        return original_rank(nodes, occupancy, task) if task["id"] == ready["id"] else []

    async def observe_claim(current_repo, task, node_id, **_kwargs):
        claimed.append(task["id"])
        await current_repo.db.tasks.update_one({"id": task["id"], "nodeId": None},
                                               {"$set": {"nodeId": node_id, "status": "CONNECTING"}})
        return True

    scheduler.rank_nodes, scheduler.claim_task = only_ready, observe_claim
    try:
        await scheduler.schedule_once(repo, lease={"owner": "verify-owner", "fence": 1, "cursor": None})
        first_cursor = (await db.leaders.find_one({"_id": "scheduler"}))["schedulerCursor"]
        if first_cursor != blocked[-1]["id"] or claimed:
            raise AssertionError({"firstCursor": first_cursor, "claimed": claimed})
        await scheduler.schedule_once(repo, lease={"owner": "verify-owner", "fence": 1, "cursor": first_cursor})
        actual_ready = await db.tasks.find_one({"id": ready["id"]})
        if claimed != [ready["id"]] or actual_ready["nodeId"] != "verify-node":
            raise AssertionError({"claimed": claimed, "ready": actual_ready})

        await db.tasks.delete_many({})
        await db.leaders.update_one({"_id": "scheduler"}, {"$unset": {"schedulerCursor": ""}})
        cancelled = [{"id": f"cancel-blocked-{index:03d}", "ip": "127.0.0.1", "port": 22_000 + index,
                      "nodeId": None, "status": "PENDING", "desiredState": "RUNNING"}
                     for index in range(SCHEDULER_BATCH_SIZE)]
        after_cancel = cancelled[0] | {"id": "cancel-ready-after-500", "port": 23_000}
        await db.tasks.insert_many(cancelled + [after_cancel])
        visits = 0

        def cancel_third(nodes, occupancy, task):
            nonlocal visits
            visits += 1
            if visits == 3:
                raise asyncio.CancelledError
            return []

        scheduler.rank_nodes = cancel_third
        try:
            await scheduler.schedule_once(repo, lease={"owner": "verify-owner", "fence": 1, "cursor": None})
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("预期第三条候选触发取消")
        cursor = (await db.leaders.find_one({"_id": "scheduler"}))["schedulerCursor"]
        if cursor != "cancel-blocked-002":
            raise AssertionError({"cursor": cursor, "visits": visits})
        scheduler.rank_nodes = lambda nodes, occupancy, task: (
            original_rank(nodes, occupancy, task) if task["id"] == after_cancel["id"] else [])
        await scheduler.schedule_once(repo, lease={"owner": "verify-owner", "fence": 1, "cursor": cursor})
        if (await db.tasks.find_one({"id": after_cancel["id"]}))["nodeId"] != "verify-node":
            raise AssertionError("取消后的下一周期未处理后续第501候选")
    finally:
        scheduler.rank_nodes, scheduler.claim_task = original_rank, original_claim
    return {"firstBatch": 500, "handledCandidate": 501, "cancelledCursor": "cancel-blocked-002"}


async def health_bounds(db, config):
    """真实资源到期查询、游标和租约每轮不超过 8 个，直至 501 个均推进。"""
    count, repo = 501, Repository(db, config)
    await db.resources.insert_many([
        {"id": f"health-{index:03d}", "kind": "HIKVISION_NETWORK", "deletedAt": None,
         "nextHealthCheckAt": now() - timedelta(seconds=1), "healthRevision": 0,
         "ip": "127.0.0.1", "username": "verify", "authType": "digest"}
        for index in range(count)
    ])
    original_check, batches = health.check_resource, []
    current = []

    async def observed_check(current_repo, snapshot):
        current.append(snapshot["id"])
        await current_repo.db.resources.update_one({"id": snapshot["id"]}, {"$set": {
            "nextHealthCheckAt": now() + timedelta(hours=1)}, "$unset": {
            "healthLeaseUntil": "", "healthLeaseStartedAt": "", "healthLeaseToken": ""}})

    health.check_resource = observed_check
    try:
        for _ in range((count + HEALTH_BATCH_SIZE - 1) // HEALTH_BATCH_SIZE):
            current = []
            await health.health_once(repo)
            batches.append(current)
    finally:
        health.check_resource = original_check
    flattened = [identifier for batch in batches for identifier in batch]
    marker = await db.leaders.find_one({"_id": "resource-health-cursor"})
    if (any(len(batch) > HEALTH_BATCH_SIZE for batch in batches) or len(flattened) != count
            or len(set(flattened)) != count or marker.get("cursor") != "health-500"):
        raise AssertionError({"sizes": [len(batch) for batch in batches], "unique": len(set(flattened)), "marker": marker})
    return {"dueResources": count, "rounds": len(batches), "maxBatch": max(map(len, batches)),
            "lastBatch": len(batches[-1]), "cursor": marker["cursor"]}


class RecordingResources:
    """保持真实 aggregate 行为，并记录资源列表是否退化为多次关联查询。"""

    def __init__(self, collection):
        self.collection, self.calls, self.pipeline = collection, 0, None

    def aggregate(self, pipeline, *args, **kwargs):
        self.calls += 1
        self.pipeline = pipeline
        return self.collection.aggregate(pipeline, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.collection, name)


class RecordingTasks:
    """记录列表路径是否意外退化为对每个资源单独 tasks.find。"""

    def __init__(self, collection):
        self.collection, self.find_calls = collection, 0

    def find(self, *args, **kwargs):
        self.find_calls += 1
        return self.collection.find(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.collection, name)


async def resource_list_bounds(db):
    """真实运行生产列表聚合，证明 24MB 正文不进入结果且双绑定在库内去重。"""
    ids = [f"resource-{index}" for index in range(3)]
    documents = [{"id": identifier, "name": identifier, "kind": "HIKVISION_NETWORK", "ip": "127.0.0.1",
                  "taskCount": 80, "deletedAt": None} for identifier in ids]
    await db.resources.insert_many(documents)
    await db.resources.create_index("id", unique=True)
    await db.tasks.create_index([("resourceId", 1), ("deletedAt", 1), ("id", 1)], name="resource_task_lookup")
    await db.tasks.create_index([("serialServerResourceId", 1), ("deletedAt", 1), ("id", 1)],
                                name="serial_task_lookup")
    body, tasks = "x" * 100_000, []
    for resource_id in ids:
        for index in range(80):
            task = {"id": f"{resource_id}-task-{index:03d}", "name": "large-body", "protocol": "SSH",
                    "ip": "127.0.0.1", "port": 30_000 + index, "status": "PENDING",
                    "desiredState": "RUNNING", "resourceId": resource_id, "deletedAt": None, "body": body}
            if index < 15:
                task["serialServerResourceId"] = resource_id
            elif index < 30:
                task.pop("resourceId")
                task["serialServerResourceId"] = resource_id
            tasks.append(task)
    await db.tasks.insert_many(tasks)
    raw_size = sum(len(task["body"]) for task in tasks)
    if raw_size <= 16 * 1024 * 1024:
        raise AssertionError(raw_size)
    recording = RecordingResources(db.resources)
    task_recording = RecordingTasks(db.tasks)
    proxy = SimpleNamespace(resources=recording, tasks=task_recording)
    views = await resources_api._resource_list_views(lambda: SimpleNamespace(db=proxy), documents, TASK_LIMIT)
    if recording.calls != 1 or task_recording.find_calls or any(len(item["tasks"]) > TASK_LIMIT for item in views):
        raise AssertionError({"aggregateCalls": recording.calls, "taskFindCalls": task_recording.find_calls,
                              "sizes": [len(item["tasks"]) for item in views]})
    for view in views:
        task_ids = [task["id"] for task in view["tasks"]]
        if len(task_ids) != len(set(task_ids)) or not view["tasksTruncated"] or any("body" in task for task in view["tasks"]):
            raise AssertionError({"resource": view["id"], "taskIds": task_ids})
    explain = await db.command("explain", {"aggregate": "resources", "pipeline": recording.pipeline, "cursor": {}},
                               verbosity="executionStats")
    root, indexes = find_ixscan(explain), lookup_indexes(explain)
    expected = {"resource_task_lookup", "serial_task_lookup"}
    if root is None or root.get("indexName") != "id_1" or not expected <= indexes:
        raise AssertionError({"root": root, "lookupIndexes": sorted(indexes)})
    return {"rawTaskBodyBytes": raw_size, "resources": len(views), "perResourceLimit": TASK_LIMIT,
            "aggregateCalls": recording.calls, "taskFindCalls": task_recording.find_calls,
            "lookupIndexes": sorted(indexes)}


async def verify(uri):
    """建立随机验证库并始终清理，即使断言或数据库命令失败也不遗留数据。"""
    client = AsyncMongoClient(loopback_uri(uri), serverSelectionTimeoutMS=5_000, tz_aware=True)
    database_name = f"verify_optimization_bounds_{uuid4().hex}"
    try:
        await client.admin.command("ping")
        database, config = client[database_name], settings(uri)
        return {"scheduler": await scheduler_bounds(database, config),
                "health": await health_bounds(database, config),
                "resourceList": await resource_list_bounds(database)}
    finally:
        await client.drop_database(database_name)
        await client.close()


def main():
    """从 Settings.MONGO_URI 或 --mongo-uri 读取回环 URI 并打印实际验证摘要。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mongo-uri", default=Settings().mongo_uri,
                        help="覆盖 Settings.MONGO_URI 的数值回环 Mongo URI")
    result = asyncio.run(verify(parser.parse_args().mongo_uri))
    print(result)
    print("验证通过：真实 Mongo 的候选、游标、租约和聚合边界已覆盖；领取事务和设备网络协议不在本脚本范围。")


if __name__ == "__main__":
    main()
