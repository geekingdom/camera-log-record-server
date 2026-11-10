"""公告摘要和首次已知记录的真实 MongoDB 验收，只操作随机测试库。"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import os
import shutil
import sys
import tempfile
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient
from pymongo.errors import PyMongoError
from pymongo.uri_parser import parse_uri

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

from camera_logs.announcements.images import bind_announcement_images, image_url
from camera_logs.announcements.storage import maintain_announcement_storage, migrate_legacy_announcements
from camera_logs.common.audited_mutations import mutation_transaction
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository


def loopback_uri(value: str) -> str:
    """随机库最终会删除，拒绝非回环地址避免误碰业务库。"""
    nodes = parse_uri(value)["nodelist"]
    if not nodes or not all(
        host == "localhost" or ipaddress.ip_address(host).is_loopback for host, _ in nodes
    ):
        raise argparse.ArgumentTypeError("MongoDB URI主机必须是回环地址")
    return value


def settings(uri: str, database_name: str, storage_root: str) -> Settings:
    """隔离仓储不读取部署环境，禁止复用默认数据库。"""
    return Settings(
        _env_file=None,
        mongo_uri=uri,
        database_name=database_name,
        encryption_key=Fernet.generate_key().decode(),
        start_background=False,
        api_data_root=storage_root,
    )


def winning_index(plan: dict) -> str | None:
    """兼容 MongoDB 版本差异，从真实 explain 计划的任意子层提取 IXSCAN。"""
    if not isinstance(plan, dict):
        return None
    if "IXSCAN" in str(plan.get("stage", "")):
        # MongoDB 8 的 EXPRESS_IXSCAN 不再总是暴露 indexName；这里仍是实际索引访问，
        # 唯一 id 索引由同一随机库的 index_information 和精确查询共同约束。
        return plan.get("indexName") or plan["stage"]
    for value in plan.values():
        if isinstance(value, dict) and (found := winning_index(value)):
            return found
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict) and (found := winning_index(item)):
                    return found
    return None


async def explain(collection, command: dict) -> dict:
    """明确使用 executionStats，MongoMock 不能作为索引证据。"""
    return await collection.database.command("explain", command, verbosity="executionStats")


async def main(uri: str) -> None:
    """验证真实副本集的索引、公告文件迁移、事务绑定和摘要投影。"""
    name = f"announcement_verify_{uuid4().hex}"
    storage_root = tempfile.mkdtemp(prefix=f"{name}_")
    client = AsyncMongoClient(uri, serverSelectionTimeoutMS=5000, tz_aware=True, w="majority", journal=True)
    try:
        hello = await client.admin.command("hello")
        assert hello.get("isWritablePrimary") and hello.get("setName"), "URI必须指向可写副本集主节点"
        repo = Repository(client[name], settings(uri, name, storage_root))
        await repo.initialize()
        stamp = datetime.now(UTC)
        await repo.db.announcements.insert_many(
            [
                {
                    "id": f"announcement-{number:03d}",
                    "title": str(number),
                    "body": "x" * 500_000,
                    "publishAt": stamp - timedelta(minutes=number + 1),
                    "createdAt": stamp - timedelta(minutes=number + 1),
                    "updatedAt": stamp,
                    "createdBy": "admin",
                    "version": 1,
                }
                for number in range(40)
            ]
        )
        migrated = await migrate_legacy_announcements(repo, limit=100)
        assert migrated["bodies"] == 40, "旧公告正文没有完整迁移到磁盘"
        assert await repo.db.announcements.count_documents({"body": {"$exists": True}}) == 0, "迁移后仍保留公告正文"
        identifiers = [f"announcement-{number:03d}" for number in range(20)]
        await repo.db.announcement_reads.insert_many(
            [
                {"userId": "reader", "announcementId": identifier, "acknowledgedAt": stamp}
                for identifier in identifiers[::2]
            ]
        )
        summary = await explain(
            repo.db.announcements,
            {
                "find": "announcements",
                "filter": {"publishAt": {"$lte": stamp}},
                "sort": {"publishAt": -1, "createdAt": -1, "id": -1},
                "projection": {"body": 0},
                "limit": 20,
            },
        )
        reads = await explain(
            repo.db.announcement_reads,
            {
                "find": "announcement_reads",
                "filter": {"userId": "reader", "announcementId": {"$in": identifiers}},
                "projection": {"announcementId": 1},
            },
        )
        assert winning_index(summary["queryPlanner"]["winningPlan"]) == "announcements_publication_order", (
            "摘要排序未命中公告索引"
        )
        assert (
            winning_index(reads["queryPlanner"]["winningPlan"]) == "announcement_reads_user_announcement"
        ), "批量已知读取未命中复合索引"
        await repo.db.announcement_reads.update_one(
            {"userId": "reader", "announcementId": identifiers[0]},
            {"$setOnInsert": {"acknowledgedAt": stamp}},
            upsert=True,
        )
        assert (
            await repo.db.announcement_reads.count_documents(
                {"userId": "reader", "announcementId": identifiers[0]}
            )
            == 1
        ), "首次已知记录不唯一"
        first, second, announcement_id = uuid4().hex, uuid4().hex, uuid4().hex
        await repo.db.announcement_images.insert_many(
            [
                {
                    "id": first,
                    "data": b"one",
                    "mime": "image/png",
                    "size": 3,
                    "refIds": [],
                    "expiresAt": stamp + timedelta(hours=24),
                },
                {
                    "id": second,
                    "data": b"two",
                    "mime": "image/png",
                    "size": 3,
                    "refIds": [announcement_id],
                    "expiresAt": stamp + timedelta(hours=24),
                },
            ]
        )
        migrated = await migrate_legacy_announcements(repo, limit=100)
        assert migrated["images"] == 2, "旧公告图片没有完整迁移到磁盘"
        assert await repo.db.announcement_images.count_documents({"data": {"$exists": True}}) == 0, "迁移后仍保留图片字节"
        legacy_bound = await repo.db.announcement_images.find_one({"id": second})
        assert legacy_bound["state"] == "BOUND" and "cleanupAfter" not in legacy_bound, "已引用旧图片被迁移为可回收状态"
        assert (await maintain_announcement_storage(repo, limit=10))["images"] == 0, "已引用旧图片被维护器错误回收"
        # 两条记录会让优化器合理选择 COLLSCAN；填充独立小元数据使 Explain 能验证实际唯一索引命中。
        await repo.db.announcement_images.insert_many(
            [{"id": f"index-fill-{number:04d}", "mime": "image/png", "size": 1,
              "refIds": [], "state": "UNBOUND", "cleanupAfter": stamp + timedelta(days=1)} for number in range(500)]
        )

        async def create_with_first(session):
            body = f"![first]({image_url(first)})"
            await bind_announcement_images(repo, announcement_id, body, "", session)
            await repo.db.announcements.insert_one(
                {
                    "id": announcement_id,
                    "title": "图片事务",
                    "body": body,
                    "publishAt": stamp,
                    "createdAt": stamp,
                    "updatedAt": stamp,
                    "createdBy": "admin",
                    "version": 1,
                },
                session=session,
            )

        await mutation_transaction(repo, create_with_first)
        bound = await repo.db.announcement_images.find_one({"id": first})
        assert bound["refIds"] == [announcement_id] and bound["state"] == "BOUND", (
            "创建事务未绑定图片或错误保留回收状态"
        )

        async def replace_with_second(session):
            body = f"![second]({image_url(second)})"
            await bind_announcement_images(repo, announcement_id, body, f"![first]({image_url(first)})", session)
            await repo.db.announcements.update_one(
                {"id": announcement_id}, {"$set": {"body": body}}, session=session
            )

        await mutation_transaction(repo, replace_with_second)
        removed = await repo.db.announcement_images.find_one({"id": first})
        rebound = await repo.db.announcement_images.find_one({"id": second})
        assert removed["refIds"] == [] and removed["state"] == "UNBOUND", "最后一个引用移除后未进入回收队列"
        assert rebound["refIds"] == [announcement_id] and rebound["state"] == "BOUND", "替换后新图片未绑定"
        image_lookup = await explain(
            repo.db.announcement_images, {"find": "announcement_images", "filter": {"id": second}}
        )
        image_index = winning_index(image_lookup["queryPlanner"]["winningPlan"])
        assert image_index in {"id_1", "EXPRESS_IXSCAN"}, f"图片读取未命中唯一ID索引: {image_index!r}"
        print(
            f"公告真实 MongoDB 验收通过：summaryKeys={summary['executionStats']['totalKeysExamined']} "
            f"readKeys={reads['executionStats']['totalKeysExamined']} "
            f"imageKeys={image_lookup['executionStats']['totalKeysExamined']}"
        )
    finally:
        # 建连/选主失败时随机库尚未创建；清理错误不能遮蔽原始验收失败原因。
        with suppress(PyMongoError):
            await client.drop_database(name)
        await client.close()
        shutil.rmtree(storage_root, ignore_errors=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="公告真实 MongoDB 摘要与已知记录验收")
    parser.add_argument("--mongo-uri", required=True, type=loopback_uri)
    arguments = parser.parse_args()
    asyncio.run(main(arguments.mongo_uri))
