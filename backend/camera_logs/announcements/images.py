"""公告图片的 Mongo 存储、签名校验和 Markdown 可信引用处理。"""

import base64
import binascii
import re
from datetime import timedelta

from fastapi import HTTPException

from camera_logs.common.database import now
from camera_logs.common.models import new_id

MAX_IMAGE_BYTES = 1_048_576
MAX_BASE64_CHARS = 4 * ((MAX_IMAGE_BYTES + 2) // 3)
UNBOUND_IMAGE_TTL = timedelta(hours=24)
IMAGE_URL_PREFIX = "/api/v1/announcement-images/"
_IMAGE_REFERENCE = re.compile(
    r"!\[[^\]]*\]\(\s*/api/v1/announcement-images/([0-9a-f]{32})(?![0-9a-f])\s*\)"
)


def decode_image(data: str, mime: str) -> bytes:
    """严格解码受限 Base64，并让声明 MIME 与不可伪造的文件头一致。"""
    try:
        payload = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as error:
        raise HTTPException(422, "图片数据必须是标准 Base64") from error
    if not payload:
        raise HTTPException(422, "图片不能为空")
    if len(payload) > MAX_IMAGE_BYTES:
        raise HTTPException(422, "图片解码后不能超过1048576字节")
    actual = _image_mime(payload)
    if actual is None or actual != mime:
        raise HTTPException(422, "图片 MIME 类型与文件签名不匹配，仅支持 PNG、JPEG、GIF、WebP")
    return payload


def _image_mime(payload: bytes) -> str | None:
    """识别允许的栅格格式；SVG 没有二进制签名，因而不会进入允许列表。"""
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if payload.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if payload.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(payload) >= 12 and payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
        return "image/webp"
    return None


def image_references(markdown: str) -> set[str]:
    """只承认 Markdown 图片语法中的本站固定路径，避免普通文本伪造引用阻止TTL。"""
    return set(_IMAGE_REFERENCE.findall(markdown))


def image_url(identifier: str) -> str:
    """返回 Markdown 可持久化的本站图片固定路径。"""
    return f"{IMAGE_URL_PREFIX}{identifier}"


async def create_image(repo, *, payload: bytes, mime: str, actor_id: str, session):
    """在调用方审计事务中创建未绑定图片；TTL 仅回收没有公告引用的上传。"""
    identifier = new_id()
    document = {
        "id": identifier,
        "data": payload,
        "mime": mime,
        "size": len(payload),
        "createdBy": actor_id,
        "createdAt": now(),
        "refIds": [],
        "expiresAt": now() + UNBOUND_IMAGE_TTL,
    }
    await repo.db.announcement_images.insert_one(document, session=session)
    return document


async def bind_announcement_images(repo, announcement_id: str, body: str, old_body: str, session):
    """以事务内差集维护引用和到期时间，提交冲突由驱动重试而非本地锁解决。"""
    desired, previous = image_references(body), image_references(old_body)
    added, removed = desired - previous, previous - desired
    if added:
        found = await repo.db.announcement_images.count_documents(
            {"id": {"$in": list(added)}}, session=session
        )
        if found != len(added):
            raise HTTPException(422, "公告引用了不存在或已过期的图片")
        await repo.db.announcement_images.update_many(
            {"id": {"$in": list(added)}},
            {"$addToSet": {"refIds": announcement_id}, "$unset": {"expiresAt": ""}},
            session=session,
        )
    if removed:
        identifiers = list(removed)
        await repo.db.announcement_images.update_many(
            {"id": {"$in": identifiers}},
            {"$pull": {"refIds": announcement_id}},
            session=session,
        )
        await repo.db.announcement_images.update_many(
            {"id": {"$in": identifiers}, "refIds": []},
            {"$set": {"expiresAt": now() + UNBOUND_IMAGE_TTL}},
            session=session,
        )


def image_public(document: dict) -> dict:
    """图片上传响应从不暴露原始字节、引用公告或内部过期时间。"""
    return {
        "id": document["id"],
        "url": image_url(document["id"]),
        "mime": document["mime"],
        "size": document["size"],
    }
