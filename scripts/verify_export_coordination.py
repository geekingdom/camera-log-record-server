"""真实 Mongo 副本集验证未领取导出的协调 CAS 和有界索引查询，结束删除随机库。"""

import asyncio
import os
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.logs.export_coordination import maintain_queued_exports
from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient


def _contains_ixscan(value):
    """递归检查 explain 计划，兼容单节点副本集的不同 Mongo 计划包装层。"""
    if isinstance(value, dict):
        return value.get("stage") == "IXSCAN" or any(_contains_ixscan(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_ixscan(item) for item in value)
    return False


async def verify(uri: str) -> None:
    """验证 CAS、旧索引兼容与每页最多100条的队列扫描，结束后删除随机库。"""
    database_name = f"export_coordination_verify_{uuid4().hex}"
    root = Path(tempfile.mkdtemp(prefix="camera-export-coordination-"))
    client = AsyncMongoClient(uri, serverSelectionTimeoutMS=3000, tz_aware=True, w="majority", journal=True)
    try:
        database = client[database_name]
        settings = Settings(_env_file=None, mongo_uri=uri, database_name=database_name,
                            encryption_key=Fernet.generate_key().decode(), log_root=root, start_background=False)
        repo = Repository(database, settings)
        await database.jobs.create_index([("status", 1), ("createdAt", 1), ("id", 1)], name="jobs_queued_export_coordination")
        await database.coredump_exports.create_index([("status", 1), ("createdAt", 1), ("id", 1)], name="coredump_exports_queued_coordination")
        await repo.initialize()
        await repo.initialize()
        await database.nodes.insert_many([
            {"id": "offline", "heartbeat": now() - timedelta(seconds=31), "storageAdmission": {"downloadBlocked": False}},
            {"id": "healthy", "heartbeat": now(), "storageAdmission": {"downloadBlocked": False}},
        ])
        await database.jobs.insert_one({"id": "queued", "kind": "DOWNLOAD", "status": "QUEUED", "nodeId": "offline",
                                        "actor": "verifier", "createdAt": now(), "executionExpiresAt": now() + timedelta(hours=1)})
        results = await asyncio.gather(maintain_queued_exports(repo), maintain_queued_exports(repo))
        document = await database.jobs.find_one({"id": "queued"})
        assert sum(results) == 1 and document["status"] == "QUEUED" and document["nodeId"] == "healthy"
        assert await database.audit.count_documents({"action": "reroute_export_coordinator", "targetId": "queued"}) == 1
        for collection, coordinator, prefix, index in (
            (database.jobs, "nodeId", "job", "jobs_queued_export_cursor"),
            (database.coredump_exports, "coordinatorNodeId", "core", "coredump_exports_queued_cursor"),
        ):
            await collection.insert_many([
                {"id": f"{prefix}-claimed-{number:04}", "status": "QUEUED", coordinator: "offline",
                 "workerInstanceId": None if number % 2 else "worker", "executionToken": "token"}
                for number in range(1000)
            ])
            await collection.insert_one({"id": f"{prefix}-pending", "status": "QUEUED", coordinator: "offline"})
            plan = await database.command("explain", {"find": collection.name, "filter": {"status": "QUEUED"},
                                          "sort": {"id": 1}, "limit": 100, "hint": index}, verbosity="executionStats")
            stats = plan["executionStats"]
            assert _contains_ixscan(plan) and stats["totalKeysExamined"] <= 100 and stats["totalDocsExamined"] <= 100, plan
        for _ in range(22):
            await maintain_queued_exports(repo)
        assert (await database.jobs.find_one({"id": "job-pending"}))["nodeId"] == "healthy"
        assert (await database.coredump_exports.find_one({"id": "core-pending"}))["coordinatorNodeId"] == "healthy"
        assert await database.audit.count_documents({"action": "reroute_export_coordinator", "targetId": "job-pending"}) == 1
        assert await database.audit.count_documents({"action": "reroute_export_coordinator", "targetId": "core-pending"}) == 1
        print("真实Mongo导出协调验证通过：并发迁移=1，旧索引兼容，两集合均以100条页面跨越1000项已领取队列后迁移候选")
    finally:
        await client.drop_database(database_name)
        await client.close()
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(verify(os.environ.get("MONGO_URI", "mongodb://127.0.0.1:27119/?replicaSet=nov09rs&directConnection=true")))
