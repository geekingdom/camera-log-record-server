"""多节点同路径归档的本地保留期隔离回归。"""

import json
from datetime import timedelta

from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.logs.maintenance import _ready_group_matches, apply_retention
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


async def test_retention_does_not_group_another_nodes_same_absolute_archive_path(tmp_path):
    """不同节点的同名本地路径不能让 B 的有效目录阻塞 A 的过期归档回收。"""
    database = AsyncMongoMockClient().db
    settings = Settings(log_root=tmp_path, node_id="node-a", retention_days=7,
                        encryption_key=Fernet.generate_key().decode())
    repo = Repository(database, settings)
    path = tmp_path / "archives" / "hour.tar.gz"
    path.parent.mkdir()
    path.write_bytes(b"node-a archive")
    old_hour = (now() - timedelta(days=8)).isoformat()
    await database.files.insert_many([
        {"id": "node-a-expired", "nodeId": "node-a", "status": "READY",
         "hour": old_hour, "path": str(path)},
        {"id": "node-b-active", "nodeId": "node-b", "status": "READY",
         "hour": now().isoformat(), "path": str(path),
         "retainUntil": now() + timedelta(hours=1)},
    ])

    result = await apply_retention(repo)

    assert result == {"removed": 1, "skipped": 0, "failures": 0}
    assert not path.exists()
    assert await database.files.find_one({"id": "node-a-expired"}) is None
    assert (await database.files.find_one({"id": "node-b-active"}))["status"] == "READY"


async def test_ready_group_match_ignores_another_nodes_same_absolute_archive_path(tmp_path):
    """本节点完整的旁路成员不能因另一节点同路径记录而被重复恢复。"""
    database = AsyncMongoMockClient().db
    repo = Repository(database, Settings(log_root=tmp_path, node_id="node-a",
                                         encryption_key=Fernet.generate_key().decode()))
    path = tmp_path / "archives" / "hour.tar.gz"
    path.parent.mkdir()
    path.write_bytes(b"node-a archive")
    path.with_name(path.name + ".metadata.json").write_text(json.dumps({
        "formatVersion": 2, "members": [{"logName": "node-a.log"}],
    }), encoding="utf-8")
    await database.files.insert_many([
        {"id": "node-a-ready", "nodeId": "node-a", "status": "READY", "path": str(path),
         "archiveMember": "node-a.log", "archiveBytes": path.stat().st_size},
        {"id": "node-b-ready", "nodeId": "node-b", "status": "READY", "path": str(path),
         "archiveMember": "node-b.log", "archiveBytes": path.stat().st_size},
    ])

    assert await _ready_group_matches(repo, path)


async def test_retention_does_not_delete_concurrently_added_other_node_deleting_record(tmp_path, monkeypatch):
    """A 删除前 B 新增同路径 DELETING 目录时，A 不得移除或标错 B 的记录。"""
    database = AsyncMongoMockClient().db
    repo = Repository(database, Settings(log_root=tmp_path, node_id="node-a", retention_days=7,
                                         encryption_key=Fernet.generate_key().decode()))
    path = tmp_path / "archives" / "hour.tar.gz"
    path.parent.mkdir()
    path.write_bytes(b"node-a archive")
    await database.files.insert_one({
        "id": "node-a-expired", "nodeId": "node-a", "status": "READY",
        "hour": (now() - timedelta(days=8)).isoformat(), "path": str(path),
    })
    collection_type = type(database.files)
    original_delete_many = collection_type.delete_many
    inserted = False

    async def insert_other_node_before_delete(self, query, *args, **kwargs):
        nonlocal inserted
        if not inserted:
            inserted = True
            await self.insert_one({
                "id": "node-b-concurrent", "nodeId": "node-b", "status": "DELETING", "path": str(path),
            })
        return await original_delete_many(self, query, *args, **kwargs)

    monkeypatch.setattr(collection_type, "delete_many", insert_other_node_before_delete)

    assert (await apply_retention(repo))["removed"] == 1
    concurrent = await database.files.find_one({"id": "node-b-concurrent"})
    assert concurrent is not None and concurrent["status"] == "DELETING"
