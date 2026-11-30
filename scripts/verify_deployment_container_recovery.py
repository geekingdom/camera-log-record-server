"""真实Mongo验证64任务会话抖动下的容器退出后快照、幂等恢复及预算保护。

仅创建随机数据库和临时目录；这里模拟外部已确认物理退出，不将Mongo测试冒充Docker
停机证明。Docker精确身份/停止顺序由部署脚本测试和组件集成检查分别验证。
"""

import asyncio
import json
import os
import tempfile
from pathlib import Path
from uuid import uuid4

from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.node.deployment_container_recovery import (
    begin_container_recovery,
    finalize_container_recovery,
)
from camera_logs.node.worker_supervisor_process import _write_journal
from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient


async def main():
    """在同一副本集事务中持续变换会话，停止抖动后精确完成最终文件和运行证明。"""
    uri = os.getenv("MONGO_URI", "mongodb://127.0.0.1:27019/?replicaSet=rs0")
    name = "container_deploy_verify_" + uuid4().hex
    client = AsyncMongoClient(uri, serverSelectionTimeoutMS=5000, tz_aware=True, w="majority", journal=True)
    with tempfile.TemporaryDirectory(prefix="container-deploy-verify-") as temporary:
        repo = Repository(client[name], Settings(_env_file=None, mongo_uri=uri, database_name=name,
                          node_id="verify", log_root=Path(temporary), encryption_key=Fernet.generate_key().decode()))
        churn = None
        try:
            await repo.initialize()
            await repo.db.nodes.insert_one({"id": "verify", "workerInstanceId": "old"})
            _write_journal(repo.settings, {"phase": "CHILD_RUNNING", "targetInstanceId": "old",
                "child": {"pid": 123, "createTime": 1.0, "host": "old-container", "boot": "boot"}})
            for index in range(64):
                task, run = f"task-{index}", f"run-{index}"
                await repo.db.tasks.insert_one({"id": task, "runId": run, "nodeId": "verify", "generation": 1,
                    "sessionId": "first", "status": "COLLECTING", "desiredState": "PAUSED" if index == 0 else "RUNNING",
                    "scheduledBudgetRunId": f"budget-{index}", "controlClaimVersion": 1})
                await repo.db.runs.insert_one({"id": run, "taskId": task, "nodeId": "verify", "generation": 1})
                await repo.db.endpoint_locks.insert_one({"taskId": task, "runId": run})
                await repo.db.files.insert_one({"id": f"file-{index}", "taskId": task, "runId": run, "nodeId": "verify",
                    "sessionId": "first", "path": str(Path(temporary) / f"{index}.log"), "status": "OPEN"})
            running = True
            async def reconnect():
                """模拟旧Worker在预快照期间继续重连。"""
                sequence = 0
                while running:
                    sequence += 1
                    await repo.db.tasks.update_many({"nodeId": "verify"}, {"$set": {"sessionId": f"session-{sequence}"}})
                    await asyncio.sleep(.02)
            churn = asyncio.create_task(reconnect())
            begun = await begin_container_recovery(repo, "a" * 32, "old")
            running = False
            await churn
            await repo.db.tasks.update_many({"nodeId": "verify"}, {"$set": {"sessionId": "last"}})
            await repo.db.files.insert_one({"id": "late", "taskId": "task-63", "runId": "run-63", "nodeId": "verify",
                "sessionId": "last", "path": str(Path(temporary) / "late.log"), "status": "OPEN"})
            completed = await finalize_container_recovery(repo, "a" * 32, "old")
            assert completed["proved"] == 64 and completed["released"] == 63 and completed["controlChanged"] == 1
            assert await repo.db.endpoint_locks.count_documents({}) == 0
            assert (await repo.db.files.find_one({"id": "late"}))["deploymentClosedProof"]["sessionId"] == "last"
            assert await repo.db.files.count_documents({"deploymentClosedProof.token": "a" * 32}) == 65
            assert await finalize_container_recovery(repo, "a" * 32, "old") == completed
            assert not (await repo.db.runs.find_one({"id": "run-0"})).get("endedAt")
            assert (await repo.db.tasks.find_one({"id": "task-0"}))["scheduledBudgetRunId"] == "budget-0"
            print(json.dumps({"passed": True, "tasks": 64, "files": 65, "preSnapshot": begun.get("prepared"),
                              "released": 63, "pausedBudgetPreserved": True, "idempotent": True}))
        finally:
            if churn and not churn.done():
                churn.cancel()
                await asyncio.gather(churn, return_exceptions=True)
            await client.drop_database(name)
            await client.close()


if __name__ == "__main__":
    asyncio.run(main())
