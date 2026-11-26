"""仓储幂等故障回归：重试复用资源身份，处理写入结果不确定及并发预留。"""
import pytest
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from cryptography.fernet import Fernet
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient
from pymongo.errors import DuplicateKeyError


async def test_failed_create_retry_preserves_resource_identity(tmp_path):
    repo = Repository(AsyncMongoMockClient().db, Settings(encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))
    await repo.initialize()
    identifiers = []
    async def build(identifier):
        identifiers.append(identifier)
        if len(identifiers) == 1:
            raise OSError("temporary storage unavailable")
        doc = {"id": identifier}
        await repo.db.tasks.insert_one(doc)
        return doc
    with pytest.raises(HTTPException) as error:
        await repo.idem("user", "key", "create", {}, "tasks", build)
    assert error.value.status_code == 503
    result = await repo.idem("user", "key", "create", {}, "tasks", build)
    assert identifiers == [result["id"], result["id"]]
    assert await repo.db.tasks.count_documents({}) == 1


async def test_initialize_does_not_change_existing_task_state(tmp_path):
    """开发期初始化只创建索引，不应依据历史错误文本修改任务状态。"""
    database = AsyncMongoMockClient().db
    await database.tasks.insert_one(
        {"id": "blocked-task", "nodeId": None, "desiredState": "RUNNING", "status": "BLOCKED",
         "error": "采集端点已被活动任务占用"}
    )
    repo = Repository(database, Settings(encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))

    await repo.initialize()

    task = await repo.get("tasks", "blocked-task")
    assert task["status"] == "BLOCKED"
    assert task["error"] == "采集端点已被活动任务占用"


async def test_initialize_replaces_legacy_template_name_indexes_with_active_owner_name_index(tmp_path):
    """模板索引迁移保留历史软删除项，仅约束同一创建者的活动名称。"""
    database = AsyncMongoMockClient().db
    await database.templates.create_index("name", unique=True)
    await database.templates.insert_one({"id": "legacy-template", "name": "同名", "createdBy": "owner-a"})
    repo = Repository(database, Settings(encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))

    await repo.initialize()

    indexes = await database.templates.index_information()
    assert "name_1" not in indexes
    active_index = indexes["templates_active_owner_name_v1"]
    assert active_index["key"] == [("createdBy", 1), ("name", 1)]
    assert active_index["unique"] is True
    assert active_index["partialFilterExpression"] == {"deletedAt": None}
    await database.templates.insert_one({"id": "other-owner-template", "name": "同名", "createdBy": "owner-b"})
    with pytest.raises(DuplicateKeyError):
        await database.templates.insert_one({"id": "duplicate-owner-template", "name": "同名", "createdBy": "owner-a"})
    await database.templates.update_one({"id": "legacy-template"}, {"$set": {"deletedAt": "deleted"}})
    await database.templates.insert_one({"id": "recreated-template", "name": "同名", "createdBy": "owner-a"})


async def test_initialize_replaces_legacy_owner_name_index_after_creating_active_index(tmp_path):
    """旧无条件 owner/name 索引迁移后，软删除历史不阻止同名重建。"""
    database = AsyncMongoMockClient().db
    await database.templates.create_index([("createdBy", 1), ("name", 1)], unique=True)
    await database.templates.insert_one({"id": "deleted-template", "name": "重建", "createdBy": "owner-a", "deletedAt": "deleted"})
    repo = Repository(database, Settings(encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))

    await repo.initialize()

    indexes = await database.templates.index_information()
    assert "createdBy_1_name_1" not in indexes
    assert indexes["templates_active_owner_name_v1"]["partialFilterExpression"] == {"deletedAt": None}
    await database.templates.insert_one({"id": "recreated-template", "name": "重建", "createdBy": "owner-a"})


async def test_initialize_creates_due_network_health_index(tmp_path):
    """短周期健康扫描只需按资源类别、软删除状态和到期时间读取候选资源。"""
    database = AsyncMongoMockClient().db
    repo = Repository(database, Settings(encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))

    await repo.initialize()

    index = (await database.resources.index_information())["kind_1_deletedAt_1_nextHealthCheckAt_1"]
    assert index["key"] == [("kind", 1), ("deletedAt", 1), ("nextHealthCheckAt", 1)]


async def test_initialize_keeps_legacy_registration_login_index_and_adds_latest_lookup(tmp_path):
    """登录状态只按用户名取最新审批记录，迁移不改变既有调试索引。"""
    database = AsyncMongoMockClient().db
    repo = Repository(database, Settings(encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))

    await repo.initialize()
    await repo.initialize()

    indexes = await database.registration_requests.index_information()
    assert indexes["registration_requests_login_lookup"]["key"] == [
        ("username", 1), ("status", 1), ("createdAt", -1), ("id", -1),
    ]
    assert indexes["registration_requests_latest_login"]["key"] == [
        ("username", 1), ("createdAt", -1), ("id", -1),
    ]


async def test_initialize_migrates_approved_registration_username_index_to_pending_only(tmp_path):
    """已批准申请是审计历史，不能继续占用已软删账户的用户名。"""
    database = AsyncMongoMockClient().db
    await database.registration_requests.create_index(
        "username", unique=True, name="registration_requests_active_username",
        partialFilterExpression={"status": {"$in": ["PENDING", "APPROVED"]}},
    )
    repo = Repository(database, Settings(encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))

    await repo.initialize()
    await repo.initialize()

    indexes = await database.registration_requests.index_information()
    assert "registration_requests_active_username" not in indexes
    index = indexes["registration_requests_pending_username_v1"]
    assert index["key"] == [("username", 1)]
    assert index["unique"] is True
    assert index["partialFilterExpression"] == {"status": "PENDING"}


async def test_resource_mine_list_indexes_cover_owner_and_shared_branches(tmp_path):
    """默认排序的本人资源分页分别覆盖创建者和多键共享用户分支。"""
    database = AsyncMongoMockClient().db
    repo = Repository(database, Settings(encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))

    await repo.initialize()

    indexes = await database.resources.index_information()
    assert indexes["resources_visible_created"]["key"] == [
        ("createdAt", -1), ("id", 1),
    ]
    assert indexes["resources_visible_created"]["partialFilterExpression"] == {"deletedAt": None}
    assert indexes["resources_created"]["key"] == [
        ("createdAt", -1), ("id", 1),
    ]
    assert indexes["resources_creator_visible_created"]["key"] == [
        ("createdBy", 1), ("createdAt", -1), ("id", 1),
    ]
    assert indexes["resources_creator_visible_created"]["partialFilterExpression"] == {"deletedAt": None}
    assert indexes["resources_shared_visible_created"]["key"] == [
        ("sharedUserIds", 1), ("createdAt", -1), ("id", 1),
    ]
    assert indexes["resources_shared_visible_created"]["partialFilterExpression"] == {"deletedAt": None}
    assert indexes["resources_creator_created"]["key"] == [
        ("createdBy", 1), ("createdAt", -1), ("id", 1),
    ]
    assert indexes["resources_shared_created"]["key"] == [
        ("sharedUserIds", 1), ("createdAt", -1), ("id", 1),
    ]


async def test_resource_summary_and_pending_operation_indexes_exclude_history(tmp_path):
    """资源页摘要和软删取消只索引当前任务与待结算操作，历史增长不放大热索引。"""
    database = AsyncMongoMockClient().db
    repo = Repository(database, Settings(encryption_key=Fernet.generate_key().decode(), log_root=tmp_path))

    await repo.initialize()

    task_indexes = await database.tasks.index_information()
    assert task_indexes["tasks_resource_visible_summary"]["key"] == [("resourceId", 1)]
    assert task_indexes["tasks_resource_visible_summary"]["partialFilterExpression"] == {"deletedAt": None}
    assert task_indexes["tasks_serial_resource_visible_summary"]["key"] == [("serialServerResourceId", 1)]
    assert task_indexes["tasks_serial_resource_visible_summary"]["partialFilterExpression"] == {"deletedAt": None}
    operation_index = (await database.operations.index_information())["operations_task_pending_intent"]
    assert operation_index["key"] == [("taskId", 1), ("status", 1), ("desiredState", 1)]
    assert operation_index["partialFilterExpression"] == {"status": "PENDING"}
