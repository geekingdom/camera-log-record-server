"""用真实 Mongo 副本集验证同 NODE_ID 并发领取和重启交接。

只访问回环数据库，创建随机库并在 finally 删除；不启动采集连接，不读真实日志。
覆盖首次竞争、旧版本升级、受控关闭证明消费、过期接管和旧实例续期拒绝。
"""

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.node.instance import acquire_node_instance, renew_node_instance_heartbeat
from camera_logs.node.recovery import recover_planned_restart_tasks
from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient
from verify_cross_worker_download import local_mongo_uri
from verify_planned_restart_recovery import seed_task


async def verify(repo):
    """所有断言经过正式事务，不以 Mock 的串行行为替代竞争证据。"""
    node_id = repo.settings.node_id
    claims = await asyncio.gather(*(acquire_node_instance(repo, f"instance-{i}") for i in range(10)))
    assert sum(claims) == 1, claims
    owner = f"instance-{claims.index(True)}"
    node = await repo.db.nodes.find_one({"id": node_id})
    assert node["workerInstanceId"] == owner and node["heartbeat"]

    # 现存旧版本进程没有实例字段，但心跳新鲜时升级进程仍须拒绝。
    await repo.db.nodes.update_one({"id": node_id}, {
        "$unset": {"workerInstanceId": "", "instanceClaimedAt": ""},
        "$set": {"accepting": True}, "$currentDate": {"heartbeat": True},
    })
    before = await repo.db.nodes.find_one({"id": node_id})
    assert not await acquire_node_instance(repo, "upgrade")
    assert await repo.db.nodes.find_one({"id": node_id}) == before

    # 旧版本留下完整关闭证明后允许交接，且不能让第三个进程重复消费旧 token。
    token = "legacy-finished"
    await repo.db.nodes.update_one({"id": node_id}, {"$set": {
        "accepting": False, "shutdownToken": token, "shuttingDownAt": now(), "shutdownCompletedAt": now(),
    }})
    task = await seed_task(repo, "instance-handoff", token=token)
    assert await acquire_node_instance(repo, "upgrade")
    assert not await acquire_node_instance(repo, "third")
    assert await recover_planned_restart_tasks(repo, node_id) == 1
    current = await repo.db.tasks.find_one({"id": task["id"]})
    assert current["status"] == "STOPPED" and current["nodeId"] is None
    assert await repo.db.endpoint_locks.count_documents({"taskId": task["id"]}) == 0

    # 模拟异常退出：没有完成证明，接班者只能阻断旧连接，不能清除运行和锁。
    task = await seed_task(repo, "instance-stale", token="unconfirmed", receipt=False)
    expired = now() - timedelta(minutes=5)
    await repo.db.nodes.update_one({"id": node_id}, {
        "$set": {"heartbeat": expired, "instanceClaimedAt": expired, "accepting": True},
        "$unset": {"shutdownCompletedAt": "", "shutdownToken": "", "shuttingDownAt": ""},
    })
    assert await acquire_node_instance(repo, "after-crash")
    current = await repo.db.tasks.find_one({"id": task["id"]})
    assert current["status"] == "BLOCKED" and current["runId"] == task["runId"]
    assert "closedReceipt" not in current
    assert await repo.db.endpoint_locks.count_documents({"taskId": task["id"]}) == 1
    node = await repo.db.nodes.find_one({"id": node_id})
    assert not await renew_node_instance_heartbeat(repo, "upgrade")
    assert await repo.db.nodes.find_one({"id": node_id}) == node
    assert await renew_node_instance_heartbeat(repo, "after-crash")
    return {"passed": True, "concurrentFirstClaims": 10, "winners": sum(claims),
            "legacyFreshRejected": True, "plannedRecovery": True, "staleConnectionsBlocked": True,
            "oldInstanceRenewRejected": True}


async def main():
    """使用仅本机临时库，失败也清理本脚本独占的数据。"""
    configured = Settings()
    if not local_mongo_uri(configured.mongo_uri):
        raise ValueError("本验证只允许回环 MongoDB")
    database = f"worker_instance_verify_{uuid4().hex}"
    client = AsyncMongoClient(configured.mongo_uri, serverSelectionTimeoutMS=5000, tz_aware=True,
                              w="majority", journal=True)
    connected = False
    try:
        hello = await client.admin.command("hello")
        assert hello.get("setName"), "需要真实 Mongo 副本集"
        connected = True
        with TemporaryDirectory(prefix="camera-worker-instance-") as root:
            settings = Settings(_env_file=None, mongo_uri=configured.mongo_uri, database_name=database,
                                log_root=Path(root), node_id="guard-node", start_background=False,
                                encryption_key=Fernet.generate_key().decode())
            repo = Repository(client[database], settings)
            await repo.initialize()
            print(json.dumps(await verify(repo), ensure_ascii=False))
    finally:
        try:
            if connected:
                await client.drop_database(database)
        finally:
            await client.close()


if __name__ == "__main__":
    asyncio.run(main())
