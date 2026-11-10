"""公告按发布时间直接生效，不依赖单进程定时器；已知记录绑定用户与公告。"""

from typing import Annotated

from fastapi import Depends, HTTPException, Query, Request
from fastapi import Path as ApiPath
from fastapi.responses import StreamingResponse
from pymongo import ReturnDocument

from camera_logs.announcements.images import (
    bind_announcement_images,
    create_image,
    decode_image,
    image_public,
)
from camera_logs.announcements.models import (
    Announcement,
    AnnouncementEdit,
    AnnouncementImage,
    AnnouncementImageUpload,
    AnnouncementInput,
    AnnouncementPage,
    LatestAnnouncement,
)
from camera_logs.announcements.storage import (
    bind_file,
    read_body,
    release_file,
    stage_body,
    stage_image,
    stream_file,
    stream_legacy_path,
)
from camera_logs.common.audited_mutations import audited_create, audited_mutation
from camera_logs.common.database import now
from camera_logs.common.models import new_id
from camera_logs.common.presentation_time import utc_instant
from camera_logs.common.security import actor, authorize
from camera_logs.users.roles import claim_account_manager

User = Annotated[dict, Depends(actor)]
Identifier = Annotated[str, ApiPath(description="要查看、编辑或标记已知的公告唯一标识。")]
SUMMARY_PROJECTION = {
    "_id": 0,
    "id": 1,
    "title": 1,
    "publishAt": 1,
    "createdAt": 1,
    "updatedAt": 1,
    "createdBy": 1,
    "version": 1,
}


def visible_query():
    """仅已到发布时间的公告对普通用户可见，空日期和未来日期均不可见。"""
    return {"publishAt": {"$ne": None, "$lte": now()}}


def present_document(document, acknowledged, *, include_body):
    """只输出严格合同字段；列表调用方不能因新增存储字段泄露正文或内部数据。"""
    result = {
        key: document.get(key)
        for key in (
            "id",
            "title",
            "publishAt",
            "createdAt",
            "updatedAt",
            "createdBy",
            "version",
        )
    }
    if include_body:
        result["body"] = document["body"]
    publish_at = result["publishAt"]
    result["state"] = (
        "DRAFT" if publish_at is None else ("PUBLISHED" if utc_instant(publish_at) <= now() else "SCHEDULED")
    )
    result["acknowledged"] = acknowledged
    return result


async def present(repo, document, user):
    """取得单条详情的首次已知状态，供最新弹窗、详情、编辑和确认响应复用。"""
    acknowledged = (
        await repo.db.announcement_reads.find_one(
            {"userId": user["id"], "announcementId": document["id"]},
            {"_id": 1},
        )
        is not None
    )
    hydrated = document | {"body": await read_body(repo, document)}
    return present_document(hydrated, acknowledged, include_body=True)


async def present_summaries(repo, documents, user):
    """当前页的已知记录一次批量读取，避免公告页数增长时产生 N+1 查询。"""
    identifiers = [document["id"] for document in documents]
    if not identifiers:
        return []
    acknowledged = {
        record["announcementId"]
        async for record in repo.db.announcement_reads.find(
            {"userId": user["id"], "announcementId": {"$in": identifiers}},
            {"_id": 0, "announcementId": 1},
        )
    }
    return [
        present_document(document, document["id"] in acknowledged, include_body=False)
        for document in documents
    ]


def install_announcement_routes(app):
    """安装登录用户浏览和管理员维护路由，所有JSON响应均运行时校验。"""

    @app.get("/api/v1/announcements/latest", response_model=LatestAnnouncement)
    async def latest(request: Request, user: User):
        repo = request.app.state.repo
        document = await repo.db.announcements.find_one(
            visible_query(), sort=[("publishAt", -1), ("createdAt", -1), ("id", -1)]
        )
        return {"item": await present(repo, document, user) if document else None}

    @app.get("/api/v1/announcements", response_model=AnnouncementPage)
    async def listing(
        request: Request,
        user: User,
        page: int = Query(1, ge=1, description="公告页码，从1开始。"),
        pageSize: int = Query(20, ge=1, le=100, description="每页公告数量，1至100。"),
        manage: bool = Query(False, description="管理员维护模式，包含草稿和未来定时公告；普通用户不得启用。"),
    ):
        repo = request.app.state.repo
        if manage:
            authorize(user, "admin")
        query = {} if manage else visible_query()
        cursor = repo.db.announcements.find(query, SUMMARY_PROJECTION).sort(
            [("publishAt", -1), ("createdAt", -1), ("id", -1)]
        )
        documents = [item async for item in cursor.skip((page - 1) * pageSize).limit(pageSize)]
        items = await present_summaries(repo, documents, user)
        return {
            "items": items,
            "total": await repo.db.announcements.count_documents(query),
            "page": page,
            "pageSize": pageSize,
        }

    @app.post("/api/v1/announcements", response_model=Announcement, status_code=201)
    async def create(body: AnnouncementInput, request: Request, user: User):
        authorize(user, "admin")
        repo = request.app.state.repo

        async def prepare(identifier):
            body_file = await stage_body(repo, body.body, version=1)
            return body.model_dump(exclude={"body"}) | {
                "id": identifier,
                "createdBy": user["id"],
                "createdAt": now(),
                "updatedAt": now(),
                "version": 1,
                "bodyFile": body_file,
            }

        async def guard(document, session):
            await claim_account_manager(repo, user, session=session)
            await bind_file(repo, document["bodyFile"]["id"], owner_type="ANNOUNCEMENT", owner_id=document["id"], session=session)
            await bind_announcement_images(repo, document["id"], body.body, "", session)

        document = await audited_create(
            repo,
            user["id"],
            request.headers.get("Idempotency-Key"),
            "create_announcement",
            body.model_dump(),
            "announcements",
            prepare,
            before_insert=guard,
        )
        return await present(repo, document, user)

    @app.get("/api/v1/announcements/{identifier}", response_model=Announcement)
    async def detail(identifier: Identifier, request: Request, user: User):
        repo = request.app.state.repo
        query = {"id": identifier}
        if not user.get("isAdmin"):
            query.update(visible_query())
        document = await repo.db.announcements.find_one(query)
        if document is None:
            raise HTTPException(404, "公告不存在或尚未发布")
        return await present(repo, document, user)

    @app.post("/api/v1/announcement-images", response_model=AnnouncementImage, status_code=201)
    async def upload_image(body: AnnouncementImageUpload, request: Request, user: User):
        """上传最多 1MiB 的已签名栅格图片，管理员可在保存公告前预览。"""
        authorize(user, "admin")
        repo = request.app.state.repo
        payload = decode_image(body.data, body.mime)
        identifier = new_id()
        file_record = await stage_image(repo, payload)

        async def commit(session):
            await claim_account_manager(repo, user, session=session)
            await bind_file(repo, file_record["id"], owner_type="IMAGE", owner_id=identifier, session=session)
            return await create_image(
                repo, identifier=identifier, file_id=file_record["id"], payload=payload,
                mime=body.mime, actor_id=user["id"], session=session,
            )

        image = await audited_mutation(
            repo, user["id"], "upload_announcement_image", "announcement-image", commit
        )
        return image_public(image)

    @app.get("/api/v1/announcement-images/{identifier}")
    async def image_content(
        identifier: Annotated[str, ApiPath(description="要读取的公告图片唯一标识。")],
        request: Request,
        user: User,
    ):
        """返回认证后的原始图片；普通用户只能读取被已发布公告实际引用的图片。"""
        repo = request.app.state.repo
        image = await repo.db.announcement_images.find_one({"id": identifier})
        if image is None:
            raise HTTPException(404, "公告图片不存在或不可见")
        if not user.get("isAdmin"):
            visible = await repo.db.announcements.find_one(
                {"id": {"$in": image.get("refIds", [])}} | visible_query(),
                {"_id": 1},
            )
            if visible is None:
                raise HTTPException(404, "公告图片不存在或不可见")
        return StreamingResponse(
            stream_file(repo, image["fileId"], expected_kind="IMAGE") if image.get("fileId") else (stream_legacy_path(repo, image["filePath"]) if image.get("filePath") else iter([image.get("data", b"")])),
            media_type=image["mime"],
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=0",
            },
        )

    @app.patch("/api/v1/announcements/{identifier}", response_model=Announcement)
    async def edit(identifier: Identifier, body: AnnouncementEdit, request: Request, user: User):
        authorize(user, "admin")
        repo = request.app.state.repo
        body_file = await stage_body(repo, body.body, version=body.version + 1)

        async def commit(session):
            await claim_account_manager(repo, user, session=session)
            current = await repo.db.announcements.find_one(
                {"id": identifier, "version": body.version}, session=session
            )
            if current is None:
                raise HTTPException(409, "公告已变化，请刷新后编辑")
            await bind_file(repo, body_file["id"], owner_type="ANNOUNCEMENT", owner_id=identifier, session=session)
            await bind_announcement_images(repo, identifier, body.body, await read_body(repo, current), session)
            result = await repo.db.announcements.find_one_and_update(
                {"id": identifier, "version": body.version},
                {"$set": body.model_dump(exclude={"version", "body"}) | {"updatedAt": now(), "bodyFile": body_file}, "$unset": {"body": ""}, "$inc": {"version": 1}},
                return_document=ReturnDocument.AFTER,
                session=session,
            )
            if result is None:
                raise HTTPException(409, "公告已变化，请刷新后编辑")
            await release_file(repo, current.get("bodyFile", {}).get("id"), session=session)
            return result

        result = await audited_mutation(repo, user["id"], "edit_announcement", identifier, commit)
        return await present(repo, result, user)

    @app.post("/api/v1/announcements/{identifier}/acknowledge", response_model=Announcement)
    async def acknowledge(identifier: Identifier, request: Request, user: User):
        repo = request.app.state.repo
        document = await repo.db.announcements.find_one({"id": identifier} | visible_query())
        if document is None:
            raise HTTPException(404, "公告不存在或尚未发布")
        await repo.db.announcement_reads.update_one(
            {"userId": user["id"], "announcementId": identifier},
            {"$setOnInsert": {"acknowledgedAt": now()}},
            upsert=True,
        )
        return await present(repo, document, user)
