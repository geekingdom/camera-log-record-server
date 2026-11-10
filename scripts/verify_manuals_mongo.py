"""在随机本机 Mongo 副本集库执行手册真实事务、文件和索引验证。

脚本只接受回环 Mongo URI，并在 finally 删除随机库和本轮临时 API_DATA_ROOT；会实际
传输一次 128MiB 和一次 128MiB+1 字节请求，运行前需确认本机磁盘与内存空间充足。
"""

import argparse
import hashlib
import json
import shutil
import tempfile
from base64 import b64encode
from datetime import timedelta
from functools import partial
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.main import create_app
from camera_logs.manuals.storage import cleanup_manual_files
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pymongo import AsyncMongoClient

LIMIT = 128 * 1024 * 1024
PNG = b"\x89PNG\r\n\x1a\nmanual-mongo-check"


def check(condition, message):
    """将每一项真实环境断言转换成可定位的失败信息。"""
    if not condition:
        raise AssertionError(message)


def loopback_uri(value):
    """拒绝非回环地址，避免随机库脚本误连业务 MongoDB。"""
    parsed = urlparse(value)
    hosts = parsed.netloc.rsplit("@", 1)[-1].split(",")
    allowed = {"127.0.0.1", "localhost", "[::1]"}
    if parsed.scheme != "mongodb" or not hosts or any(host.rsplit(":", 1)[0] not in allowed for host in hosts):
        raise ValueError("--mongo-uri 仅允许 mongodb://127.0.0.1、localhost 或 [::1] 回环地址")
    return value


def has_index(plan, name):
    """兼容 Mongo 7/8 经典与 SBE 计划树判断索引名称。"""
    if isinstance(plan, dict):
        return plan.get("indexName") == name or any(has_index(item, name) for item in plan.values())
    return isinstance(plan, list) and any(has_index(item, name) for item in plan)


async def verify(uri, database_name, root):
    """初始化两次索引，并以实际 FastAPI 路由验证上传、发布、CAS 与回收。"""
    client = AsyncMongoClient(uri, serverSelectionTimeoutMS=5000, tz_aware=True, w="majority", journal=True)
    database = client[database_name]
    try:
        settings = Settings(mongo_uri=uri, database_name=database_name, api_data_root=root,
                            bootstrap_token="manual-verify-token", encryption_key=Fernet.generate_key().decode(),
                            start_background=False)
        repository = Repository(database, settings)
        await repository.initialize()
        await repository.initialize()
        # TestClient 使用独立事件循环；应用自行在该循环创建 AsyncMongoClient，不能把
        # 当前 asyncio.run 中创建的客户端跨循环注入。
        await client.close()
        app = create_app(settings)
        with TestClient(app) as http:
            http.headers["Authorization"] = "Bearer manual-verify-token"
            runtime_repo = http.app.state.repo
            exact = b"x" * LIMIT
            accepted = http.post("/api/v1/admin/manuals/uploads?filename=exact.md", content=exact,
                                 headers={"Content-Type": "application/octet-stream"})
            check(accepted.status_code == 201, f"128MiB 上传失败: {accepted.text}")
            too_large = http.post("/api/v1/admin/manuals/uploads?filename=too-large.md", content=b"x" * (LIMIT + 1),
                                  headers={"Content-Type": "application/octet-stream"})
            check(too_large.status_code == 413, "128MiB+1 上传没有拒绝")
            record = http.portal.call(runtime_repo.db.manual_files.find_one, {"id": accepted.json()["id"]})
            check((record["size"], record["sha256"]) == (LIMIT, hashlib.sha256(exact).hexdigest()), "原文件元数据大小或SHA不一致")
            body = {"title": "真实Mongo手册", "format": "markdown", "filename": "exact.md",
                    "uploadId": accepted.json()["id"], "published": True,
                    "assets": [{"path": "images/check.png", "mime": "image/png", "data": b64encode(PNG).decode()}]}
            created = http.post("/api/v1/admin/manuals", json=body, headers={"Idempotency-Key": "manuals-verify-main"})
            check(created.status_code == 201, f"创建手册失败: {created.text}")
            manual = created.json()
            http.headers.pop("Authorization")
            downloaded = http.get(manual["contentUrl"])
            check(downloaded.status_code == 200 and hashlib.sha256(downloaded.content).hexdigest() == record["sha256"], "匿名下载哈希不一致")
            check(http.get(f"/api/v1/manuals/{manual['id']}/assets/images/check.png").content == PNG, "目录配图读取失败")
            http.headers["Authorization"] = "Bearer manual-verify-token"
            draft = http.post("/api/v1/admin/manuals", json=body | {"title": "草稿", "published": False, "uploadId": None, "body": "草稿正文", "filename": "draft.md", "assets": []}, headers={"Idempotency-Key": "manuals-verify-draft"})
            check(draft.status_code == 201, "草稿创建失败")
            http.headers.pop("Authorization")
            check(http.get(f"/api/v1/manuals/{draft.json()['id']}").status_code == 404, "草稿被匿名读取")
            http.headers["Authorization"] = "Bearer manual-verify-token"
            conflict = http.put(f"/api/v1/admin/manuals/{manual['id']}", json=body | {"version": 99})
            check(conflict.status_code == 409, "过期CAS没有返回409")
            deleted = http.delete(f"/api/v1/admin/manuals/{manual['id']}?version=1")
            check(deleted.status_code == 204, "删除手册失败")
            plan = http.portal.call(partial(runtime_repo.db.command, "explain", {"find": "manual_files", "filter": {"state": "RELEASE_PENDING", "cleanupAfter": {"$lte": now() + timedelta(hours=25)}}, "sort": {"cleanupAfter": 1, "id": 1}}, verbosity="executionStats"))
            check(has_index(plan, "manual_files_cleanup_candidates"), "手册回收查询未命中候选索引")
            check(http.portal.call(partial(cleanup_manual_files, runtime_repo, timestamp=now() + timedelta(hours=25))) >= 2, "到期文件没有被回收")
        return {"passed": True, "database": database_name, "exactUploadBytes": LIMIT, "rejectedBytes": LIMIT + 1}
    finally:
        cleanup_client = AsyncMongoClient(uri, serverSelectionTimeoutMS=5000, tz_aware=True)
        await cleanup_client.drop_database(database_name)
        await cleanup_client.close()


def main():
    """创建专属随机库和临时目录，结束时无条件清理二者。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mongo-uri", required=True, type=loopback_uri)
    options = parser.parse_args()
    directory = Path(tempfile.mkdtemp(prefix="camera-manuals-mongo-"))
    database = f"manuals_verify_{uuid4().hex}"
    try:
        result = __import__("asyncio").run(verify(options.mongo_uri, database, directory))
        print(json.dumps(result | {"temporaryDatabaseDropped": True, "temporaryDirectoryRemoved": True}, ensure_ascii=False))
    finally:
        shutil.rmtree(directory, ignore_errors=True)


if __name__ == "__main__":
    main()
