"""以专属 Mongo 随机库验证节点历史索引、幂等采样、桶内末状态和 Explain。"""

import argparse
import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.main import create_app
from camera_logs.node.history import aggregate_pipeline, sample_once
from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient


async def verify(uri: str) -> None:
    """只创建随机库并在 finally 删除，绝不接触 URI 中已有数据库。"""
    database_name = f"codex_node_history_{uuid4().hex}"
    client = AsyncMongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=3000)
    try:
        settings = Settings(_env_file=None, encryption_key=Fernet.generate_key().decode(), bootstrap_token="verify-node-history", start_background=False,
                            mongo_uri=uri, database_name=database_name)
        repo = Repository(client[database_name], settings)
        await repo.initialize()
        indexes = await repo.db.node_runtime_history.index_information()
        assert "node_runtime_history_expires_ttl" not in indexes
        cleanup = indexes.get("node_runtime_history_expires_cleanup")
        assert cleanup and cleanup["key"] == [("expiresAt", 1), ("_id", 1)]
        assert "expireAfterSeconds" not in cleanup
        assert "node_runtime_history_node_bucket_unique" in indexes
        stamp = datetime.now(UTC).replace(second=0, microsecond=0)
        await repo.db.nodes.insert_one({"id": "node", "heartbeat": stamp, "accepting": True, "capacity": 10,
                                        "activeTasks": 1, "writeLatencyMs": 10, "diskPercent": 10,
                                        "telemetry": {"cpuPercent": 10, "memoryPercent": 20}})
        # 固定两次同一分钟采样的业务时钟，CI 跨分钟时仍精确验证幂等。
        with patch("camera_logs.node.history.now", return_value=stamp):
            await sample_once(repo)
            await sample_once(repo)
        assert await repo.db.node_runtime_history.count_documents({"nodeId": "node"}) == 1
        await repo.db.node_runtime_history.delete_many({"nodeId": "node"})
        base = stamp.replace(minute=stamp.minute // 5 * 5) - timedelta(minutes=5)
        common = {"nodeId": "node", "capacity": 10, "storage": [], "expiresAt": stamp + timedelta(days=7)}
        await repo.db.node_runtime_history.insert_many([
            common | {"bucket": base + timedelta(minutes=1), "online": True, "health": "HEALTHY", "accepting": True,
                      "activeTasks": 1, "writeLatencyMs": 1, "cpuPercent": 1, "memoryPercent": 1, "diskPercent": 1},
            common | {"bucket": base + timedelta(minutes=4), "online": False, "health": "OFFLINE", "accepting": False,
                      "activeTasks": None, "writeLatencyMs": None, "cpuPercent": None, "memoryPercent": None, "diskPercent": None},
        ])
        cursor = await repo.db.node_runtime_history.aggregate(aggregate_pipeline("node", base, base + timedelta(minutes=5)))
        points = [item async for item in cursor]
        # 稀疏输入只返回它们自己的分钟，不用插值伪造中间桶。
        assert [point["bucket"] for point in points] == [base + timedelta(minutes=1), base + timedelta(minutes=4)]
        assert points[-1]["health"] == "OFFLINE" and points[0]["writeLatencyMs"] == 1
        explain = await repo.db.command({
            "explain": {"aggregate": "node_runtime_history", "pipeline": aggregate_pipeline("node", stamp - timedelta(days=1), stamp + timedelta(minutes=1)), "cursor": {}},
            "verbosity": "executionStats",
        })
        assert "node_runtime_history_node_bucket_unique" in str(explain)
        assert "executionStages" in str(explain), explain
        # 正式 HTTP 路由必须使用生产 PyMongo Async，不能用 Motor 掩盖 await 约定差异。
        app = create_app(settings, repo.db)
        async with (app.router.lifespan_context(app),
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://history.test",
                                      headers={"Authorization": "Bearer verify-node-history"}) as http):
            response = await http.get("/api/v1/nodes/node/history")
            assert response.status_code == 200, response.text
            body = response.json()
            assert [point["health"] for point in body["points"]] == ["HEALTHY", "OFFLINE"], body
            assert all(body[key].endswith("+08:00") for key in ("start", "end")), body
            assert body["points"][0]["bucket"].endswith("+08:00"), body
            await repo.db.node_runtime_history.delete_many({"nodeId": "node"})
            # 覆盖七天窗口边界，响应保留全部 10080 个实际分钟桶。
            await repo.db.node_runtime_history.insert_many([
                common | {"bucket": stamp - timedelta(minutes=index), "online": True,
                          "health": "UNKNOWN", "accepting": False, "activeTasks": 0,
                          "writeLatencyMs": None, "cpuPercent": None, "memoryPercent": None, "diskPercent": None}
                for index in range(10080)
            ])
            # 在分钟首秒重现未来 end，再固定在同一分钟末尾验证完整七天。
            # 仅冻结路由业务时钟，真实 HTTP 校验、Mongo 查询和响应模型保持不变。
            with patch("camera_logs.node.history_api.now", return_value=stamp) as clock:
                future = await http.get("/api/v1/nodes/node/history", params={
                    "start": (stamp - timedelta(minutes=1)).isoformat(),
                    "end": (stamp + timedelta(seconds=1)).isoformat(),
                })
                assert future.status_code == 422 and "end 不能晚于服务器当前时间" in future.text
                clock.return_value = stamp + timedelta(seconds=59)
                range_end = stamp + timedelta(seconds=1)
                range_start = stamp - timedelta(minutes=10079)
                response = await http.get("/api/v1/nodes/node/history", params={"start": range_start.isoformat(), "end": range_end.isoformat()})
                assert response.status_code == 200, response.text
                assert len(response.json()["points"]) == 10080
                assert response.json()["intervalMinutes"] == 1
                # 快捷范围只传长度，API 以自身时钟查询完整七天；浏览器时钟与传输延迟不参与边界判定。
                response = await http.get("/api/v1/nodes/node/history", params={"presetMinutes": 10080})
                assert response.status_code == 200, response.text
                assert len(response.json()["points"]) == 10080
                assert response.json()["intervalMinutes"] == 1
            assert (await http.get("/api/v1/nodes/node/history", params={"days": 8})).status_code == 422
            print(json.dumps({"passed": True, "productionAsyncDriver": True,
                              "httpResponseValidated": True, "sevenDayPoints": len(response.json()["points"]),
                              "timezone": "Asia/Shanghai", "historyIndex": "node_runtime_history_node_bucket_unique"}))
    finally:
        await client.drop_database(database_name)
        await client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="节点历史专属 Mongo 验证")
    parser.add_argument("--uri", required=True, help="仅用于随机测试库的 Mongo URI")
    asyncio.run(verify(parser.parse_args().uri))
