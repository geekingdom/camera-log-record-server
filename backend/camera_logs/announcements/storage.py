"""公告正文和图片的受控文件状态机，MongoDB 保存路径、状态和引用而非大字段。"""

import hashlib
import os
from datetime import timedelta
from pathlib import Path

import anyio
from fastapi import HTTPException
from pymongo import ReturnDocument
from pymongo.errors import OperationFailure

from camera_logs.common.audited_mutations import mutation_transaction
from camera_logs.common.database import now
from camera_logs.common.models import new_id

UNBOUND_RETENTION = timedelta(hours=24)
WRITE_LEASE = timedelta(minutes=10)
CLEANUP_LEASE = timedelta(minutes=5)


def _root(repo) -> Path:
    """只使用 API 数据卷下的公告目录，绝不借用 Worker 日志目录。"""
    return Path(repo.settings.announcement_storage_root).resolve()


def disk_path(repo, relative_path: str) -> Path:
    """二次校验元数据路径，不允许损坏记录读取或删除公告根之外的文件。"""
    root = _root(repo)
    candidate = (root / relative_path).resolve()
    if root not in candidate.parents:
        raise HTTPException(500, "公告文件路径异常")
    return candidate


def _temporary_path(path: Path, identifier: str) -> Path:
    """临时文件名仅由已登记 file id 推导，崩溃后可被该记录定向清理。"""
    return path.with_name(f".{identifier}.tmp")


def _atomic_write(path: Path, temporary: Path, payload: bytes) -> None:
    """fsync 后原子替换，写入中断只会留下登记对象的临时文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with temporary.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


async def stage_file(repo, payload: bytes, *, kind: str, version: int | None = None) -> dict:
    """先登记 WRITING 租约再写盘，成功才转 STAGED，维护器不会猜测目录中的对象归属。"""
    identifier = new_id()
    suffix = ".md" if kind == "BODY" else ""
    relative_path = f"{'bodies' if kind == 'BODY' else 'images'}/{identifier}{suffix}"
    record = {"id": identifier, "kind": kind, "relativePath": relative_path, "size": len(payload),
              "sha256": hashlib.sha256(payload).hexdigest(), "version": version, "state": "WRITING",
              "createdAt": now(), "writeLeaseUntil": now() + WRITE_LEASE}
    await repo.db.announcement_files.insert_one(record)
    try:
        target = disk_path(repo, relative_path)
        await anyio.to_thread.run_sync(_atomic_write, target, _temporary_path(target, identifier), payload)
    except BaseException:
        await repo.db.announcement_files.update_one({"id": identifier, "state": "WRITING"}, {"$set": {"state": "RELEASE_PENDING", "cleanupAfter": now()}, "$unset": {"writeLeaseUntil": ""}})
        raise
    result = await repo.db.announcement_files.find_one_and_update(
        {"id": identifier, "state": "WRITING"},
        {"$set": {"state": "STAGED", "cleanupAfter": now() + UNBOUND_RETENTION}, "$unset": {"writeLeaseUntil": ""}},
        return_document=ReturnDocument.AFTER,
    )
    if result is None:
        raise HTTPException(503, "公告文件登记状态未知，请重试")
    return result


async def stage_body(repo, body: str, *, version: int | None = None) -> dict:
    """暂存不可变 Markdown，并只返回可嵌入公告元数据的文件引用。"""
    record = await stage_file(repo, body.encode("utf-8"), kind="BODY", version=version)
    return {key: record[key] for key in ("id", "relativePath", "size", "sha256", "version")}


async def stage_image(repo, payload: bytes) -> dict:
    """暂存不可变图片；图片审计事务才会将它绑定到图片元数据。"""
    return await stage_file(repo, payload, kind="IMAGE")


async def bind_file(repo, file_id: str, *, owner_type: str, owner_id: str, session) -> dict:
    """事务内只允许 STAGED 或同一所有者的 BOUND 对象进入引用，CLEANING 永不能复活。"""
    record = await repo.db.announcement_files.find_one_and_update(
        {"id": file_id, "$or": [{"state": "STAGED"}, {"state": "BOUND", "ownerType": owner_type, "ownerId": owner_id}]},
        {"$set": {"state": "BOUND", "ownerType": owner_type, "ownerId": owner_id}, "$unset": {"cleanupAfter": "", "cleanupLeaseUntil": "", "cleanupToken": ""}},
        session=session, return_document=ReturnDocument.AFTER,
    )
    if record is None:
        raise HTTPException(422, "公告文件不存在、已过期或正在清理")
    return record


async def release_file(repo, file_id: str | None, *, session) -> None:
    """替换后的对象延迟24小时释放，已打开的流可自然结束且失败可由状态机恢复。"""
    if file_id:
        await repo.db.announcement_files.update_one(
            {"id": file_id, "state": "BOUND"},
            {"$set": {"state": "RELEASE_PENDING", "cleanupAfter": now() + UNBOUND_RETENTION}, "$unset": {"ownerType": "", "ownerId": ""}}, session=session,
        )


async def read_file(repo, file_id: str, *, expected_kind: str) -> bytes:
    """只读取已绑定、类型匹配的登记对象；历史 Mongo 大字段由调用方单独兼容。"""
    record = await repo.db.announcement_files.find_one({"id": file_id, "kind": expected_kind, "state": "BOUND"})
    if record is None:
        raise HTTPException(404, "公告文件不存在")
    try:
        return await anyio.to_thread.run_sync(disk_path(repo, record["relativePath"]).read_bytes)
    except OSError as error:
        raise HTTPException(404, "公告文件不存在") from error


async def stream_file(repo, file_id: str, *, expected_kind: str):
    """登记记录仍为 BOUND 才打开文件，读流期间替换或释放不会截断已打开句柄。"""
    record = await repo.db.announcement_files.find_one({"id": file_id, "kind": expected_kind, "state": "BOUND"})
    if record is None:
        raise HTTPException(404, "公告文件不存在或不可见")
    try:
        stream = await anyio.to_thread.run_sync(disk_path(repo, record["relativePath"]).open, "rb")
    except OSError as error:
        raise HTTPException(404, "公告文件不存在或不可见") from error
    try:
        while chunk := await anyio.to_thread.run_sync(stream.read, 64 * 1024):
            yield chunk
    finally:
        await anyio.to_thread.run_sync(stream.close)


async def stream_legacy_path(repo, relative_path: str):
    """仅迁移窗口兼容上一版 filePath，后续维护不会对未登记路径做删除推断。"""
    try:
        stream = await anyio.to_thread.run_sync(disk_path(repo, relative_path).open, "rb")
    except OSError as error:
        raise HTTPException(404, "公告文件不存在或不可见") from error
    try:
        while chunk := await anyio.to_thread.run_sync(stream.read, 64 * 1024):
            yield chunk
    finally:
        await anyio.to_thread.run_sync(stream.close)


async def read_body(repo, document: dict) -> str:
    """已迁移正文经 fileId 读取；旧 body 只在迁移窗口兼容返回。"""
    reference = document.get("bodyFile")
    if not reference or not reference.get("id"):
        if reference and reference.get("path"):
            try:
                return (await anyio.to_thread.run_sync(disk_path(repo, reference["path"]).read_bytes)).decode("utf-8")
            except (OSError, UnicodeDecodeError) as error:
                raise HTTPException(404, "公告正文文件不存在") from error
        return document.get("body", "")
    try:
        return (await read_file(repo, reference["id"], expected_kind="BODY")).decode("utf-8")
    except UnicodeDecodeError as error:
        raise HTTPException(404, "公告正文文件损坏") from error


async def install_announcement_storage_indexes(database) -> None:
    """索引升级移除旧 TTL，公告文件必须经状态机而非元数据自动过期回收。"""
    indexes = await database.announcement_images.index_information()
    legacy_ttl = indexes.get("expiresAt_1")
    if legacy_ttl and legacy_ttl.get("key") == [("expiresAt", 1)] and legacy_ttl.get("expireAfterSeconds") == 0:
        try:
            await database.announcement_images.drop_index("expiresAt_1")
        except OperationFailure as error:
            if error.code != 27:
                raise
    await database.announcement_images.create_index([("state", 1), ("cleanupAfter", 1), ("id", 1)], name="announcement_images_cleanup_candidates")
    await database.announcement_files.create_index("id", unique=True, name="announcement_files_id_unique")
    await database.announcement_files.create_index([("state", 1), ("cleanupAfter", 1), ("id", 1)], name="announcement_files_cleanup_candidates")
    await database.announcement_files.create_index([("state", 1), ("writeLeaseUntil", 1), ("id", 1)], name="announcement_files_writing_lease")
    await database.announcement_files.create_index([("state", 1), ("cleanupLeaseUntil", 1), ("id", 1)], name="announcement_files_cleanup_lease")


async def migrate_legacy_announcements(repo, *, limit: int = 100) -> dict[str, int]:
    """有界迁移旧正文/图片，只有同一事务绑定文件和更新元数据成功后才清除大字段。"""
    if not 1 <= limit <= 1_000:
        raise ValueError("limit 必须在1至1000之间")
    result = {"bodies": 0, "images": 0}
    cursor = repo.db.announcements.find({"bodyFile": {"$exists": False}, "body": {"$type": "string"}}, {"id": 1, "body": 1, "version": 1}).limit(limit)
    async for document in cursor:
        reference = await stage_body(repo, document["body"], version=document.get("version"))

        async def commit(session, document=document, reference=reference):
            await bind_file(repo, reference["id"], owner_type="ANNOUNCEMENT", owner_id=document["id"], session=session)
            changed = await repo.db.announcements.update_one({"id": document["id"], "bodyFile": {"$exists": False}, "body": document["body"]}, {"$set": {"bodyFile": reference}, "$unset": {"body": ""}}, session=session)
            if changed.modified_count:
                await repo.audit("storage-migration", "migrate_announcement_body", document["id"], session=session)
            else:
                await release_file(repo, reference["id"], session=session)
            return changed.modified_count

        result["bodies"] += await mutation_transaction(repo, commit)
    cursor = repo.db.announcement_images.find({"fileId": {"$exists": False}, "data": {"$exists": True}}, {"id": 1, "data": 1, "refIds": 1}).limit(limit)
    async for image in cursor:
        file_record = await stage_image(repo, bytes(image["data"]))

        async def commit(session, image=image, file_record=file_record):
            await bind_file(repo, file_record["id"], owner_type="IMAGE", owner_id=image["id"], session=session)
            state = "BOUND" if image.get("refIds") else "UNBOUND"
            update = {"$set": {"fileId": file_record["id"], "state": state}, "$unset": {"data": "", "filePath": "", "expiresAt": ""}}
            if state == "UNBOUND":
                update["$set"]["cleanupAfter"] = now() + UNBOUND_RETENTION
            changed = await repo.db.announcement_images.update_one({"id": image["id"], "fileId": {"$exists": False}, "data": image["data"]}, update, session=session)
            if changed.modified_count:
                await repo.audit("storage-migration", "migrate_announcement_image", image["id"], session=session)
            else:
                await release_file(repo, file_record["id"], session=session)
            return changed.modified_count

        result["images"] += await mutation_transaction(repo, commit)
    return result


async def _recover_candidates(collection, query: dict, update: dict, *, limit: int) -> int:
    """按索引候选逐条 CAS 恢复失主状态，避免无界 update_many 扫描。"""
    recovered = 0
    cursor = collection.find(query, {"id": 1}).sort([("id", 1)]).limit(limit)
    async for candidate in cursor:
        result = await collection.update_one(query | {"id": candidate["id"]}, update)
        recovered += result.modified_count
    return recovered


def _remove_record_files(repo, record: dict) -> None:
    """只删除该登记记录的最终对象和可推导临时对象，绝不枚举目录。"""
    target = disk_path(repo, record["relativePath"])
    target.unlink(missing_ok=True)
    _temporary_path(target, record["id"]).unlink(missing_ok=True)


async def maintain_announcement_storage(repo, *, limit: int = 100) -> dict[str, int]:
    """有界恢复写租约和回收；只以登记记录为目标，绝不扫描公告目录。"""
    if not 1 <= limit <= 1_000:
        raise ValueError("limit 必须在1至1000之间")
    stamp = now()
    recovered = 0
    recovered += await _recover_candidates(repo.db.announcement_files, {"state": "WRITING", "writeLeaseUntil": {"$lte": stamp}}, {"$set": {"state": "RELEASE_PENDING", "cleanupAfter": stamp}, "$unset": {"writeLeaseUntil": ""}}, limit=limit)
    recovered += await _recover_candidates(repo.db.announcement_files, {"state": "STAGED", "cleanupAfter": {"$lte": stamp}}, {"$set": {"state": "RELEASE_PENDING", "cleanupAfter": stamp}}, limit=limit)
    recovered += await _recover_candidates(repo.db.announcement_files, {"state": "CLEANING", "cleanupLeaseUntil": {"$lte": stamp}}, {"$set": {"state": "RELEASE_PENDING", "cleanupAfter": stamp}, "$unset": {"cleanupLeaseUntil": "", "cleanupToken": ""}}, limit=limit)
    recovered += await _recover_candidates(repo.db.announcement_images, {"state": "CLEANING", "cleanupLeaseUntil": {"$lte": stamp}}, {"$set": {"state": "UNBOUND", "cleanupAfter": stamp}, "$unset": {"cleanupLeaseUntil": "", "cleanupToken": ""}}, limit=limit)
    images = 0
    for _ in range(limit):
        token = new_id()
        image = await repo.db.announcement_images.find_one_and_update(
            {"state": "UNBOUND", "cleanupAfter": {"$lte": now()}},
            {"$set": {"state": "CLEANING", "cleanupToken": token, "cleanupLeaseUntil": now() + CLEANUP_LEASE}},
            sort=[("cleanupAfter", 1), ("id", 1)], return_document=ReturnDocument.AFTER,
        )
        if image is None:
            break

        async def release_image(session, image=image, token=token):
            deleted = await repo.db.announcement_images.delete_one({"id": image["id"], "state": "CLEANING", "cleanupToken": token}, session=session)
            if deleted.deleted_count:
                await release_file(repo, image.get("fileId"), session=session)
            return deleted.deleted_count

        images += await mutation_transaction(repo, release_image)
    removed = 0
    for _ in range(limit):
        token = new_id()
        record = await repo.db.announcement_files.find_one_and_update({"state": "RELEASE_PENDING", "cleanupAfter": {"$lte": now()}}, {"$set": {"state": "CLEANING", "cleanupToken": token, "cleanupLeaseUntil": now() + CLEANUP_LEASE}}, sort=[("cleanupAfter", 1), ("id", 1)], return_document=ReturnDocument.AFTER)
        if record is None:
            break
        try:
            await anyio.to_thread.run_sync(_remove_record_files, repo, record)
        except OSError:
            continue
        result = await repo.db.announcement_files.delete_one({"id": record["id"], "state": "CLEANING", "cleanupToken": token})
        removed += result.deleted_count
    return {"images": images, "files": removed, "recovered": recovered}
