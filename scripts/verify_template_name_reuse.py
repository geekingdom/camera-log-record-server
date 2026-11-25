"""以随机真实 Mongo 副本集库验证模板软删除后的同名重建和索引迁移。"""

import argparse
import asyncio
import json
from tempfile import TemporaryDirectory
from uuid import uuid4

from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient
from pymongo.errors import DuplicateKeyError
from verify_ssh_slot_recovery import local_mongo_uri


def check(condition, message):
    """失败时保留可定位的合同说明，不输出连接凭据或业务库内容。"""
    if not condition:
        raise AssertionError(message)


async def duplicate_is_rejected(collection, document):
    """确认部分唯一索引仍拒绝同一创建者的活动同名模板。"""
    try:
        await collection.insert_one(document)
    except DuplicateKeyError:
        return
    raise AssertionError("活动同名模板未被 templates_active_owner_name_v1 拒绝")


async def verify(uri):
    """迁移旧索引、并发重复初始化并检查软删除历史不会阻塞新的活动模板。"""
    check(local_mongo_uri(uri), "验证脚本只允许连接回环 MongoDB 副本集")
    configured = Settings()
    database_name = f"template_name_reuse_verify_{uuid4().hex}"
    check(database_name != configured.database_name, "验证脚本不能使用配置中的业务数据库")
    client = AsyncMongoClient(uri, serverSelectionTimeoutMS=5000, tz_aware=True, w="majority", journal=True)
    logs = TemporaryDirectory(prefix="template-name-reuse-verify-")
    try:
        await client.admin.command("ping")
        settings = configured.model_copy(update={
            "mongo_uri": uri,
            "database_name": database_name,
            "encryption_key": Fernet.generate_key().decode(),
            "log_root": logs.name,
        })
        database = client[database_name]
        # 两种已知旧索引都必须被精确迁移；历史文档本身不重写、不删除。
        await database.templates.create_index("name", unique=True, name="name_1")
        await database.templates.create_index(
            [("createdBy", 1), ("name", 1)], unique=True, name="createdBy_1_name_1",
        )
        await database.templates.insert_one({
            "id": "historical-a", "createdBy": "owner-a", "name": "可重建", "deletedAt": now(),
        })
        repository = Repository(database, settings)
        await asyncio.gather(*(repository.initialize() for _ in range(8)))
        indexes = await database.templates.index_information()
        check("name_1" not in indexes and "createdBy_1_name_1" not in indexes,
              "已知旧模板名称唯一索引未被移除")
        active_index = indexes.get("templates_active_owner_name_v1")
        check(active_index is not None, "缺少活动模板名称部分唯一索引")
        check(active_index.get("key") == [("createdBy", 1), ("name", 1)], "活动模板索引字段不匹配")
        check(active_index.get("unique") is True, "活动模板索引必须唯一")
        check(active_index.get("partialFilterExpression") == {"deletedAt": None},
              "活动模板索引必须同时覆盖 deletedAt 为 null 和缺失的历史兼容语义")

        # 缺失 deletedAt 表示活动模板，故同 owner/name 仍应被拒绝；软删后可重建。
        await database.templates.insert_one({"id": "active-missing", "createdBy": "owner-a", "name": "可重建"})
        await duplicate_is_rejected(database.templates, {
            "id": "active-duplicate", "createdBy": "owner-a", "name": "可重建",
        })
        await database.templates.insert_one({"id": "other-owner", "createdBy": "owner-b", "name": "可重建"})
        await database.templates.update_one({"id": "active-missing"}, {"$set": {"deletedAt": now()}})
        await database.templates.insert_one({"id": "recreated-a", "createdBy": "owner-a", "name": "可重建"})

        explain = await database.command(
            "explain",
            {"find": "templates", "filter": {"createdBy": "owner-a", "name": "可重建", "deletedAt": None}},
            verbosity="executionStats",
        )
        plan = json.dumps(explain["queryPlanner"]["winningPlan"], default=str)
        stats = explain["executionStats"]
        check("templates_active_owner_name_v1" in plan, "活动模板同名查询未命中部分唯一索引")
        check(stats["nReturned"] == 1 and stats["totalDocsExamined"] <= 1,
              f"活动模板同名查询扫描超出一份文档：{stats}")
        return {
            "passed": True,
            "realMongoReplicaSet": True,
            "concurrentInitializations": 8,
            "legacyIndexesMigrated": True,
            "missingDeletedAtIsActive": True,
            "softDeletedNameReused": True,
            "otherOwnerAllowed": True,
            "explain": {
                "keysExamined": stats["totalKeysExamined"],
                "documentsExamined": stats["totalDocsExamined"],
            },
        }
    finally:
        try:
            await client.drop_database(database_name)
        finally:
            await client.close()
            logs.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mongo-uri", default=Settings().mongo_uri)
    arguments = parser.parse_args()
    print(json.dumps(asyncio.run(verify(arguments.mongo_uri)), ensure_ascii=False))
