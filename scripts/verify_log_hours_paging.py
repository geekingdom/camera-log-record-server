"""在专用真实 MongoDB 中验证 log-hours 的服务端小时分页不会向 Python 返回全目录。

必须显式提供隔离 Mongo URI 和数据库名。本脚本只创建名称带随机片段的临时
collection，结束时仅删除该 collection；不会使用默认连接串，也不会读取业务任务。
通过条件：聚合结果仅有一份 facet 文档、其中 items 最多 pageSize 个小时分组，且
再读取当前页小时的片段。Mongo 仍需扫描匹配任务的历史片段以计算精确 total，
该扫描不等于将全部目录传输到应用进程。
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import time
from datetime import UTC, datetime, timedelta

from camera_logs.logs.hour_catalog import page_hours
from pymongo import AsyncMongoClient


class RecordingCollection:
    """记录小时键聚合与当前页实体查询，证明应用未读取全目录。"""

    def __init__(self, collection):
        self.collection = collection
        self.aggregate_calls = 0
        self.top_level_results = 0
        self.entity_query = None

    def find(self, query):
        """实体读取必须只包含已经分页的小时键。"""
        assert "$and" in query and query["$and"][1]["hour"]["$in"]
        self.entity_query = query
        return self.collection.find(query)

    def aggregate(self, pipeline):
        self.aggregate_calls += 1
        async def cursor_items():
            cursor = await self.collection.aggregate(pipeline)
            async for item in cursor:
                yield item
        cursor = cursor_items()

        async def iterate():
            async for item in cursor:
                self.top_level_results += 1
                yield item

        return iterate()


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uri", required=True, help="专用 MongoDB 连接串，不得指向生产库。")
    parser.add_argument("--database", required=True, help="专用 MongoDB 数据库名。")
    parser.add_argument("--hours", type=int, default=20_000, help="要生成的不同小时数，默认 20000。")
    parser.add_argument("--fragments", type=int, default=3, help="每小时片段数，默认 3。")
    parser.add_argument("--page", type=int, default=2, help="校验页码，从 1 开始。")
    parser.add_argument("--page-size", type=int, default=100, help="每页小时数。")
    values = parser.parse_args()
    if values.hours < 1 or values.fragments < 1 or values.page < 1 or values.page_size < 1:
        parser.error("hours、fragments、page 和 page-size 必须为正整数")
    return values


async def verify(values: argparse.Namespace) -> None:
    """写入可控大目录，执行真实 aggregate/explain，并在 finally 中清理临时 collection。"""
    client = AsyncMongoClient(values.uri, serverSelectionTimeoutMS=10_000)
    name = f"verify_log_hours_{secrets.token_hex(8)}"
    collection = client[values.database][name]
    task_id = f"verify-task-{secrets.token_hex(8)}"
    try:
        await client.admin.command("ping")
        await collection.create_index([("taskId", 1), ("hour", -1)], name="verify_task_hour")
        start = datetime(2024, 1, 1, tzinfo=UTC)
        batch = []
        for hour_index in range(values.hours):
            hour = (start + timedelta(hours=hour_index)).isoformat()
            for fragment in range(values.fragments):
                batch.append({
                    "id": f"{hour_index}-{fragment}", "taskId": task_id, "nodeId": "verify-node",
                    "hour": hour, "status": "READY", "bytes": 1, "segmentNumber": fragment + 1,
                    "firstSequence": fragment + 1, "sha256": "0" * 64,
                })
            if len(batch) >= 10_000:
                await collection.insert_many(batch)
                batch = []
        if batch:
            await collection.insert_many(batch)

        query = {"taskId": task_id, "status": {"$ne": "DELETED"}}
        recording = RecordingCollection(collection)
        started = time.perf_counter()
        values_page, total = await page_hours(recording, query, page=values.page, page_size=values.page_size)
        elapsed_ms = (time.perf_counter() - started) * 1000
        expected = max(0, min(values.page_size, values.hours - (values.page - 1) * values.page_size))
        assert total == values.hours, (total, values.hours)
        assert len(values_page) == expected, (len(values_page), expected)
        assert recording.aggregate_calls == 1 and recording.top_level_results == 1
        assert all(item["fragmentCount"] == values.fragments for item in values_page)

        pipeline = [
            {"$match": query},
            {"$group": {"_id": "$hour"}},
            {"$sort": {"_id": -1}},
            {"$facet": {"items": [{"$skip": (values.page - 1) * values.page_size}, {"$limit": values.page_size}],
                        "total": [{"$count": "value"}]}},
        ]
        explain = await client[values.database].command(
            {"explain": {"aggregate": name, "pipeline": pipeline, "cursor": {}}, "verbosity": "executionStats"},
        )
        entity_explain = await client[values.database].command({
            "explain": {"find": name, "filter": recording.entity_query}, "verbosity": "executionStats",
        })
        entity_stats = entity_explain["executionStats"]
        assert entity_stats["nReturned"] == expected * values.fragments
        assert entity_stats["totalDocsExamined"] <= expected * values.fragments
        cursor_stats = next((stage["$cursor"]["executionStats"] for stage in explain.get("stages", [])
                             if "$cursor" in stage), explain.get("executionStats", {}))
        print({
            "collection": name,
            "hours": values.hours,
            "fragmentsPerHour": values.fragments,
            "total": total,
            "returnedHours": len(values_page),
            "topLevelAggregateResults": recording.top_level_results,
            "elapsedMs": round(elapsed_ms, 2),
            "hourKeysDocsExamined": cursor_stats.get("totalDocsExamined"),
            "hourKeysKeysExamined": cursor_stats.get("totalKeysExamined"),
            "pageDocsExamined": entity_stats["totalDocsExamined"],
            "pageKeysExamined": entity_stats["totalKeysExamined"],
            "pageEntitiesReturned": entity_stats["nReturned"],
            "result": "PASS: Mongo grouped/sorted/paged; Python received one facet document and one page only.",
        })
    finally:
        await collection.drop()
        await client.close()


if __name__ == "__main__":
    asyncio.run(verify(arguments()))
