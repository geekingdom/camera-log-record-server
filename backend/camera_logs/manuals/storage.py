"""手册磁盘对象的登记、落盘与有界回收。

MongoDB 是对象生命周期的权威记录，磁盘只保存以服务端 id 命名的内容。这样即使
请求取消、事务回滚或进程在写入中退出，维护任务也只需处理已登记的有限候选项。
"""

import asyncio
import codecs
import hashlib
import os
from datetime import timedelta
from pathlib import Path

import anyio
from fastapi import HTTPException
from pymongo import ReturnDocument

from camera_logs.common.database import now
from camera_logs.common.models import new_id

MAX_UPLOAD_SIZE = 128 * 1024 * 1024
STAGING_LEASE_SECONDS = 15 * 60
CLEANUP_DELAY = timedelta(hours=24)
CLEANUP_LEASE_SECONDS = 5 * 60


def _root(repo) -> Path:
    """取得配置的手册根目录；所有物理文件名均由服务端生成。"""
    return Path(repo.settings.manual_storage_root).resolve()


def disk_path(repo, relative_path: str) -> Path:
    """二次验证元数据路径仍在手册根目录中，拒绝越界读写或删除。"""
    root = _root(repo)
    candidate = (root / relative_path).resolve()
    if root not in candidate.parents:
        raise HTTPException(500, "手册文件路径异常")
    return candidate


def _relative(identifier: str) -> str:
    return f"objects/{identifier}/content"


def _record(identifier, *, kind, actor_id, filename, mime=None):
    return {
        "id": identifier, "relativePath": _relative(identifier), "kind": kind,
        "filename": filename, "mime": mime, "state": "WRITING", "createdBy": actor_id,
        "createdAt": now(), "writeLeaseUntil": now() + timedelta(seconds=STAGING_LEASE_SECONDS),
    }


async def _register(repo, *, kind, actor_id, filename, mime=None):
    """先登记写入租约，确保取消和进程中断不会留下无法定位的目录。"""
    item = _record(new_id(), kind=kind, actor_id=actor_id, filename=filename, mime=mime)
    await repo.db.manual_files.insert_one(item)
    return item


async def _finish_write(repo, item, *, size, digest):
    """仅仍由本次写入持有的记录可转为可绑定的 STAGED 状态。"""
    result = await repo.db.manual_files.find_one_and_update(
        {"id": item["id"], "state": "WRITING"},
        {"$set": {"state": "STAGED", "size": size, "sha256": digest,
                  "cleanupAfter": now() + CLEANUP_DELAY},
         "$unset": {"writeLeaseUntil": ""}},
        return_document=ReturnDocument.AFTER,
    )
    if result is None:
        raise HTTPException(503, "上传写入租约已失效，请重新上传")
    return result


async def _abandon_write(repo, item):
    """仅 CAS 领取仍在写入的对象后才能清理，未知提交绝不删除已绑定文件。"""
    token = new_id()
    held = await repo.db.manual_files.find_one_and_update(
        {"id": item["id"], "state": "WRITING"},
        {"$set": {"state": "CLEANING", "cleanupLease": token,
                  "cleanupLeaseUntil": now() + timedelta(seconds=CLEANUP_LEASE_SECONDS)}},
        return_document=ReturnDocument.AFTER,
    )
    if held is None:
        return
    try:
        await anyio.to_thread.run_sync(_remove_object, disk_path(repo, held["relativePath"]), held["id"])
        await repo.db.manual_files.delete_one({"id": held["id"], "state": "CLEANING", "cleanupLease": token})
    except OSError:
        await repo.db.manual_files.update_one(
            {"id": held["id"], "state": "CLEANING", "cleanupLease": token},
            {"$set": {"state": "RELEASE_PENDING", "cleanupAfter": now()},
             "$unset": {"cleanupLease": "", "cleanupLeaseUntil": ""}},
        )


async def stage_bytes(repo, payload: bytes, *, kind: str, actor_id: str, filename: str, mime: str | None = None):
    """登记后原子写入小型正文或图片，成功时返回可在事务中绑定的元数据。"""
    item = await _register(repo, kind=kind, actor_id=actor_id, filename=filename, mime=mime)
    target = disk_path(repo, item["relativePath"])
    temporary = target.with_name(f".{item['id']}.tmp")
    try:
        def write():
            target.parent.mkdir(parents=True, exist_ok=True)
            with temporary.open("wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        await anyio.to_thread.run_sync(write)
        return await _finish_write(repo, item, size=len(payload), digest=hashlib.sha256(payload).hexdigest())
    except BaseException:
        await anyio.to_thread.run_sync(lambda: temporary.unlink(missing_ok=True))
        await _abandon_write(repo, item)
        raise


async def stage_stream(repo, request, *, actor_id: str, filename: str):
    """登记后流式落盘最大128MiB上传，任何异常都会留下可定向回收的记录。"""
    item = await _register(repo, kind="SOURCE", actor_id=actor_id, filename=filename)
    target = disk_path(repo, item["relativePath"])
    temporary = target.with_name(f".{item['id']}.upload.tmp")
    stream = None
    digest, size = hashlib.sha256(), 0
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    try:
        await anyio.to_thread.run_sync(lambda: target.parent.mkdir(parents=True, exist_ok=True))
        stream = await anyio.to_thread.run_sync(lambda: temporary.open("wb"))
        async for piece in request.stream():
            size += len(piece)
            if size > MAX_UPLOAD_SIZE:
                raise HTTPException(413, "上传文件不能超过134217728字节")
            try:
                decoder.decode(piece)
            except UnicodeDecodeError as error:
                raise HTTPException(422, "上传文件必须是有效 UTF-8 文本") from error
            digest.update(piece)
            await anyio.to_thread.run_sync(stream.write, piece)
            # 长连接上传每收到一个分块续租，维护器不会把仍在写入的对象误领走。
            renewed = await repo.db.manual_files.update_one(
                {"id": item["id"], "state": "WRITING"},
                {"$set": {"writeLeaseUntil": now() + timedelta(seconds=STAGING_LEASE_SECONDS)}},
            )
            if not renewed.matched_count:
                raise HTTPException(503, "上传写入租约已失效，请重新上传")
        if not size:
            raise HTTPException(422, "上传文件不能为空")
        try:
            decoder.decode(b"", final=True)
        except UnicodeDecodeError as error:
            raise HTTPException(422, "上传文件必须是有效 UTF-8 文本") from error
        await anyio.to_thread.run_sync(stream.flush)
        await anyio.to_thread.run_sync(os.fsync, stream.fileno())
        await anyio.to_thread.run_sync(stream.close)
        stream = None
        await anyio.to_thread.run_sync(os.replace, temporary, target)
        return await _finish_write(repo, item, size=size, digest=digest.hexdigest())
    except BaseException:
        if stream is not None:
            await anyio.to_thread.run_sync(stream.close)
        await anyio.to_thread.run_sync(lambda: temporary.unlink(missing_ok=True))
        await _abandon_write(repo, item)
        raise


async def release_file(repo, file_id, *, session=None):
    """事务中只标记延迟删除，绝不在不可回滚事务内触碰物理文件。"""
    if file_id:
        await repo.db.manual_files.update_one(
            {"id": file_id, "state": "BOUND"},
            {"$unset": {"ownerManualId": ""},
             "$set": {"state": "RELEASE_PENDING", "cleanupAfter": now() + CLEANUP_DELAY}},
            session=session,
        )


def _remove_object(path: Path, identifier: str):
    """删除单个已领取对象及其同 id 临时文件，不递归触碰其它手册。"""
    path.unlink(missing_ok=True)
    path.with_name(f".{identifier}.tmp").unlink(missing_ok=True)
    path.with_name(f".{identifier}.upload.tmp").unlink(missing_ok=True)
    if path.parent.exists():
        path.parent.rmdir()


async def cleanup_manual_files(repo, *, timestamp=None, limit=100):
    """CAS 领取到期对象并定向删除；失败保留记录，绝不递归扫描存储目录。"""
    stamp = timestamp or now()
    query = {"$or": [
        {"state": {"$in": ["STAGED", "RELEASE_PENDING"]}, "cleanupAfter": {"$lte": stamp}},
        {"state": "WRITING", "writeLeaseUntil": {"$lte": stamp}},
        {"state": "CLEANING", "cleanupLeaseUntil": {"$lte": stamp}},
    ]}
    removed = 0
    candidates = repo.db.manual_files.find(query, {"id": 1}).sort([("cleanupAfter", 1), ("id", 1)]).limit(limit)
    async for candidate in candidates:
        token = new_id()
        held = await repo.db.manual_files.find_one_and_update(
            {"id": candidate["id"], "$or": query["$or"]},
            {"$set": {"state": "CLEANING", "cleanupLease": token,
                      "cleanupLeaseUntil": stamp + timedelta(seconds=CLEANUP_LEASE_SECONDS)}},
            return_document=ReturnDocument.AFTER,
        )
        if held is None:
            continue
        try:
            path = disk_path(repo, held["relativePath"])
            await anyio.to_thread.run_sync(_remove_object, path, held["id"])
            result = await repo.db.manual_files.delete_one({"id": held["id"], "state": "CLEANING", "cleanupLease": token})
            removed += result.deleted_count
        except asyncio.CancelledError:
            raise
        except OSError:
            await repo.db.manual_files.update_one(
                {"id": held["id"], "state": "CLEANING", "cleanupLease": token},
                {"$set": {"state": "RELEASE_PENDING", "cleanupAfter": now() + timedelta(minutes=5)},
                 "$unset": {"cleanupLease": "", "cleanupLeaseUntil": ""}},
            )
    return removed


async def manual_maintenance_loop(repo):
    """低频有界回收循环；单轮故障隔离，取消立即交还应用生命周期。"""
    while True:
        try:
            await cleanup_manual_files(repo)
        except asyncio.CancelledError:
            raise
        except Exception:
            import logging
            logging.getLogger(__name__).exception("手册文件回收失败，将在下一轮重试")
        await asyncio.sleep(60)


async def read_bytes(repo, file_record: dict) -> bytes:
    """读取受控对象；不存在时不泄露宿主文件系统细节。"""
    try:
        data = await anyio.to_thread.run_sync(disk_path(repo, file_record["relativePath"]).read_bytes)
        if len(data) != file_record["size"]:
            raise HTTPException(409, "手册文件大小与元数据不一致")
        return data
    except OSError as error:
        raise HTTPException(404, "手册文件不存在") from error


async def ensure_file_size(repo, file_record: dict):
    """在发送响应头前检查磁盘对象存在且字节数未短缺或膨胀。"""
    try:
        actual = await anyio.to_thread.run_sync(lambda: disk_path(repo, file_record["relativePath"]).stat().st_size)
    except OSError as error:
        raise HTTPException(404, "手册文件不存在") from error
    if actual != file_record["size"]:
        raise HTTPException(409, "手册文件大小与元数据不一致")


async def stream_file(repo, file_record: dict):
    """分块输出已绑定文件，响应关闭时一定释放文件句柄。"""
    path = disk_path(repo, file_record["relativePath"])
    try:
        stream = await anyio.to_thread.run_sync(path.open, "rb")
    except OSError as error:
        raise HTTPException(404, "手册文件不存在") from error
    try:
        while data := await anyio.to_thread.run_sync(stream.read, 64 * 1024):
            yield data
    finally:
        await anyio.to_thread.run_sync(stream.close)
