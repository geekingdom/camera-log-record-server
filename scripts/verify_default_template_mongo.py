"""经生产模板路由在隔离 MongoDB 副本集验证平台默认模板事务。"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import httpx
from camera_logs.commands.templates import DEFAULT_TEMPLATE_ID, install_template_routes
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now, public
from camera_logs.common.security import actor
from cryptography.fernet import Fernet
from fastapi import FastAPI
from pymongo import AsyncMongoClient
from pymongo.errors import DuplicateKeyError


def check(condition: bool, message: str) -> None:
    """以中文断言报告真实副本集验证失败点。"""
    if not condition:
        raise AssertionError(message)


class FailingAudit:
    """仅令审计插入失败，用生产 PUT 验证事务业务写回滚。"""

    def __init__(self, collection):
        self.collection = collection

    async def insert_one(self, *args, **kwargs):
        raise DuplicateKeyError("注入审计失败")

    def __getattr__(self, name):
        return getattr(self.collection, name)


class AuditFailureDatabase:
    """只代理 audit 集合，其他数据库操作保持真实副本集实现。"""

    def __init__(self, database):
        self.database, self.client = database, database.client

    def __getattr__(self, name):
        return FailingAudit(self.database.audit) if name == "audit" else getattr(self.database, name)

    def __getitem__(self, name):
        return FailingAudit(self.database.audit) if name == "audit" else self.database[name]


async def verify(mongo_uri: str) -> dict:
    """通过实际 ASGI 路由验证竞争、读取、编辑、删除和审计回滚。"""
    name = f"default_template_verify_{uuid4().hex}"
    # 验收库使用独立临时密钥，不能依赖开发机 .env 或 CI 的业务密钥配置。
    settings = Settings(
        mongo_uri=mongo_uri, database_name=name, start_background=False,
        encryption_key=Fernet.generate_key().decode(),
    )
    mongo = AsyncMongoClient(
        mongo_uri, serverSelectionTimeoutMS=5000, tz_aware=True, w="majority", journal=True
    )
    try:
        database = mongo[name]
        repo = Repository(database, settings)
        await repo.initialize()
        await repo.initialize()
        app = FastAPI()

        async def listing(collection, query, page, page_size, sort="createdAt"):
            cursor = (
                repo.db[collection].find(query).sort(sort, -1).skip((page - 1) * page_size).limit(page_size)
            )
            return {
                "items": [public(item) async for item in cursor],
                "total": await repo.db[collection].count_documents(query),
                "page": page,
                "pageSize": page_size,
            }

        install_template_routes(app, lambda: repo, listing)
        app.dependency_overrides[actor] = lambda: {"id": "verify-admin", "isAdmin": True, "scopes": ["*"]}
        stamp = now()
        for identifier in ("default-a", "default-b"):
            await database.templates.insert_one(
                {
                    "id": identifier,
                    "name": identifier,
                    "version": 1,
                    "deletedAt": None,
                    "sharedWithAll": False,
                    "sharedWith": [],
                    "initialCommands": [],
                    "scheduledCommands": [],
                    "createdBy": "verify-admin",
                    "createdByName": "验证管理员",
                    "createdAt": stamp,
                    "updatedAt": stamp,
                }
            )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://verify"
        ) as client:
            check(
                (await client.get("/api/v1/command-templates/default")).json()
                == {"template": None, "version": 0},
                "初始 GET 合同错误",
            )
            results = await asyncio.gather(
                *[
                    client.put(
                        "/api/v1/command-templates/default",
                        json={"templateId": identifier, "templateVersion": 1, "version": 0},
                    )
                    for identifier in ("default-a", "default-b")
                ]
            )
            successful, conflicts = (
                [item for item in results if item.status_code == 200],
                [item for item in results if item.status_code == 409],
            )
            check(len(successful) == len(conflicts) == 1, "首次 A/B 并发设置没有一次成功和一次409")
            selected = successful[0].json()
            selected_id = selected["template"]["id"]
            check(
                selected["template"]["sharedWithAll"] and selected["template"]["version"] == 2,
                "生产 PUT 未公开或推进模板版本",
            )
            check(
                (await client.get("/api/v1/command-templates/default")).json() == selected,
                "GET 没有读取最新模板",
            )
            other = "default-b" if selected_id == "default-a" else "default-a"
            selected = (
                await client.put(
                    "/api/v1/command-templates/default",
                    json={"templateId": other, "templateVersion": 1, "version": 1},
                )
            ).json()
            check(selected["version"] == 2, "A 到 B 切换失败")
            check(
                (
                    await client.patch(
                        f"/api/v1/command-templates/{other}",
                        json={"version": 2, "name": other, "sharedWithAll": False},
                    )
                ).status_code
                == 409,
                "默认模板允许取消公开",
            )
            check(
                (
                    await client.patch(
                        f"/api/v1/command-templates/{other}",
                        json={"version": 2, "name": other + "-edited", "sharedWithAll": True},
                    )
                ).status_code
                == 200,
                "默认模板编辑失败",
            )
            # 当前默认 B 的编辑与切换到 A 竞争：两者可按串行顺序成功，但结果必须
            # 始终指向唯一公开模板，不能由迟到编辑覆盖指针。
            current_version = 3
            switch_target = await database.templates.find_one({"id": selected_id})
            concurrent = await asyncio.gather(
                client.patch(
                    f"/api/v1/command-templates/{other}",
                    json={"version": current_version, "name": other + "-concurrent", "sharedWithAll": True},
                ),
                client.put(
                    "/api/v1/command-templates/default",
                    json={
                        "templateId": selected_id,
                        "templateVersion": switch_target["version"],
                        "version": 2,
                    },
                ),
            )
            check(all(item.status_code in {200, 409} for item in concurrent), "默认编辑与切换返回异常状态")
            latest = (await client.get("/api/v1/command-templates/default")).json()
            check(
                latest["template"] is not None and latest["template"]["sharedWithAll"],
                "切换竞争后当前默认未公开",
            )
            check(
                (await database.platform_settings.count_documents({"id": DEFAULT_TEMPLATE_ID})) == 1,
                "竞争后默认指针不唯一",
            )

            # 编辑目标 A 与将 A 设为默认同时使用其模板版本；只能一方提交，另一方
            # 返回 409 后读取最新快照再提交，不能静默丢失任一方的模板改动。
            if latest["template"]["id"] != other:
                moved = await client.put(
                    "/api/v1/command-templates/default",
                    json={
                        "templateId": other,
                        "templateVersion": (await database.templates.find_one({"id": other}))["version"],
                        "version": latest["version"],
                    },
                )
                check(moved.status_code == 200, "准备目标竞争时无法切回 B")
            target = await database.templates.find_one({"id": selected_id})
            pointer = await database.platform_settings.find_one({"id": DEFAULT_TEMPLATE_ID})
            same_target = await asyncio.gather(
                client.patch(
                    f"/api/v1/command-templates/{selected_id}",
                    json={
                        "version": target["version"],
                        "name": selected_id + "-target-edit",
                        "sharedWithAll": True,
                    },
                ),
                client.put(
                    "/api/v1/command-templates/default",
                    json={
                        "templateId": selected_id,
                        "templateVersion": target["version"],
                        "version": pointer["version"],
                    },
                ),
            )
            check(
                len([item for item in same_target if item.status_code == 200]) == 1
                and len([item for item in same_target if item.status_code == 409]) == 1,
                "同一目标编辑与设默认没有严格冲突",
            )
            latest = (await client.get("/api/v1/command-templates/default")).json()
            target = await database.templates.find_one({"id": selected_id})
            if latest["template"] is None or latest["template"]["id"] != selected_id:
                recovered = await client.put(
                    "/api/v1/command-templates/default",
                    json={
                        "templateId": selected_id,
                        "templateVersion": target["version"],
                        "version": latest["version"],
                    },
                )
                check(recovered.status_code == 200, "409 后使用最新快照无法恢复默认设置")
                latest = recovered.json()
            check(
                latest["template"]["sharedWithAll"] and latest["template"]["id"] == selected_id,
                "恢复后当前默认不正确",
            )
            pointer, before = (
                await database.platform_settings.find_one({"id": DEFAULT_TEMPLATE_ID}),
                await database.templates.find_one({"id": "default-a"}),
            )
            repo.db = AuditFailureDatabase(database)
            failed = await client.put(
                "/api/v1/command-templates/default",
                json={
                    "templateId": "default-a",
                    "templateVersion": before["version"],
                    "version": pointer["version"],
                },
            )
            repo.db = database
            check(
                failed.status_code == 409
                and await database.platform_settings.find_one({"id": DEFAULT_TEMPLATE_ID}) == pointer
                and await database.templates.find_one({"id": "default-a"}) == before,
                "审计失败没有回滚生产 PUT",
            )
            deleting_id, deleting_version, deleting_pointer_version = (
                latest["template"]["id"],
                latest["template"]["version"],
                latest["version"],
            )
            check(
                (
                    await client.delete(f"/api/v1/command-templates/{deleting_id}?version={deleting_version}")
                ).status_code
                == 204,
                "删除当前默认模板失败",
            )
            check(
                (await client.get("/api/v1/command-templates/default")).json()
                == {"template": None, "version": deleting_pointer_version + 1},
                "删除默认后没有清空指针",
            )
        plan = await database.command(
            "explain",
            {"find": "platform_settings", "filter": {"id": DEFAULT_TEMPLATE_ID}},
            verbosity="executionStats",
        )
        check("id_1" in json.dumps(plan, default=str), "默认读取没有命中既有唯一 id 索引")
        return {
            "passed": True,
            "productionRoutes": True,
            "concurrentFirstSet": True,
            "rollback": True,
            "switchEditDelete": True,
            "idIndexExplain": True,
        }
    finally:
        try:
            await mongo.drop_database(name)
        finally:
            await mongo.close()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(verify(Settings().mongo_uri)) | {"temporaryDatabaseDropped": True}))
