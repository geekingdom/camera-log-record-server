"""真实 Mongo 副本集验证重启请求并发互斥、幂等审计与活动请求索引，只用随机本机库。"""

import argparse
import asyncio
import json
import tempfile
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

from camera_logs.administration.worker_restart import request_worker_restart
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from cryptography.fernet import Fernet
from fastapi import HTTPException
from pymongo import AsyncMongoClient
from verify_ssh_slot_recovery import local_mongo_uri


async def verify(uri):
    """多管理员并发只允许一个活动请求，终态后仍以原幂等键返回原请求。"""
    if not local_mongo_uri(uri):
        raise ValueError("只允许回环Mongo副本集")
    database_name = "restart_verify_" + uuid4().hex
    client = AsyncMongoClient(uri, tz_aware=True, w="majority", journal=True, serverSelectionTimeoutMS=5000)
    try:
        with tempfile.TemporaryDirectory(prefix="worker-restart-verify-") as temporary:
            settings = Settings(_env_file=None, mongo_uri=uri, database_name=database_name,
                                encryption_key=Fernet.generate_key().decode(), log_root=temporary)
            repo = Repository(client[database_name], settings)
            await repo.initialize()
            await repo.db.node_configs.insert_one({"id": "node", "deletedAt": None})
            await repo.db.nodes.insert_one({"id": "node", "workerInstanceId": "one", "heartbeat": now(),
                                            "url": "http://127.0.0.1:1", "accepting": False})
            async def accept(_url, **kwargs):
                await repo.db.worker_restart_requests.update_one(
                    {"id": kwargs["json"]["requestId"], "status": "PENDING"}, {"$set": {"status": "ACCEPTED"}},
                )
                return SimpleNamespace(status_code=202)
            transport = SimpleNamespace(post=accept)
            results = await asyncio.gather(*(
                request_worker_restart(repo, transport, f"admin-{i}", "node", f"key-{i}", lambda _: True)
                for i in range(12)
            ), return_exceptions=True)
            successes = [result for result in results if isinstance(result, dict)]
            assert len(successes) == 1, [type(result).__name__ for result in results]
            assert all(isinstance(result, dict) or isinstance(result, HTTPException) and result.status_code == 409
                       for result in results)
            winner = successes[0]
            stored = await repo.db.worker_restart_requests.find_one({"id": winner["requestId"]})
            assert stored["active"] and "expiresAt" not in stored
            assert await repo.db.audit.count_documents({"action": "request_worker_restart"}) == 1
            winner_index = results.index(winner)
            repeated = await request_worker_restart(repo, transport, f"admin-{winner_index}", "node",
                                                     f"key-{winner_index}", lambda _: False)
            assert repeated["requestId"] == winner["requestId"]
            await repo.db.worker_restart_requests.update_one({"id": winner["requestId"]}, {
                "$set": {"status": "COMPLETED", "active": False, "expiresAt": now()+timedelta(days=90)},
            })
            replay = await request_worker_restart(repo, transport, f"admin-{winner_index}", "node",
                                                   f"key-{winner_index}", lambda _: False)
            assert replay["status"] == "COMPLETED"
            new = await request_worker_restart(repo, transport, "admin-new", "node", "new", lambda _: True)
            assert new["requestId"] != winner["requestId"]
            await repo.db.worker_restart_requests.insert_many([
                {"id": f"terminal-{i}", "nodeId": "node", "status": "COMPLETED", "active": False}
                for i in range(500)
            ])
            await repo.initialize()
            plan = await repo.db.command("explain", {"find": "worker_restart_requests", "filter": {
                "nodeId": "node", "active": True}}, verbosity="executionStats")
            stats = plan["executionStats"]
            assert stats["nReturned"] == 1 and stats["totalDocsExamined"] <= 1, stats
            assert "worker_restart_one_active_node_v1" in str(plan)
            return {"passed": True, "concurrentAdmins": 12, "activeWinners": 1,
                    "sameKeyReplay": True, "terminalReplayDoesNotRestart": True,
                    "repeatedInitialization": True, "documentsExamined": stats["totalDocsExamined"]}
    finally:
        await client.drop_database(database_name)
        await client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mongo-uri", default=Settings().mongo_uri)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(verify(args.mongo_uri)), ensure_ascii=False))
