"""安装无需登录的已发布手册阅读路由和管理员事务维护路由。"""

from base64 import b64encode
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Path, Query, Request, Response
from fastapi.responses import RedirectResponse, StreamingResponse
from pymongo import ReturnDocument

from camera_logs.common.audited_mutations import audited_create, audited_mutation
from camera_logs.common.database import now
from camera_logs.common.security import actor, authorize
from camera_logs.manuals.models import (
    ManualAdminDetail,
    ManualDetail,
    ManualEdit,
    ManualInput,
    ManualPage,
    ManualUpload,
)
from camera_logs.manuals.safety import asset_url, decode_asset, not_found
from camera_logs.manuals.storage import (
    ensure_file_size,
    read_bytes,
    release_file,
    stage_bytes,
    stage_stream,
    stream_file,
)
from camera_logs.users.roles import claim_account_manager

User = Annotated[dict, Depends(actor)]
Identifier = Annotated[str, Path(description="手册唯一标识。")]
SUMMARY_PROJECTION = {"_id": 0, "id": 1, "title": 1, "format": 1, "filename": 1, "published": 1, "createdAt": 1, "updatedAt": 1, "version": 1, "source": 1, "size": 1}


def is_public_manual_path(method: str, path: str) -> bool:
    """仅标记公开只读手册路径，供主应用绕过登录前 IP 策略而不放开管理端。"""
    if method.upper() not in {"GET", "HEAD"}:
        return False
    prefix = "/api/v1/manuals"
    if path == prefix:
        return True
    parts = path.removeprefix(prefix + "/").split("/") if path.startswith(prefix + "/") else []
    return len(parts) == 1 or (len(parts) == 2 and parts[1] == "content") or (len(parts) >= 3 and parts[1] == "assets")


def _summary(document):
    return {key: document[key] for key in ("id", "title", "format", "filename", "published", "createdAt", "updatedAt", "version", "source", "size")} | {"contentUrl": f"/api/v1/manuals/{document['id']}/content"}


async def _assets(repo, document, *, include_data):
    result = []
    for item in document.get("assets", []):
        value = {"path": item["path"], "mime": item["mime"], "size": item["size"], "url": asset_url(document["id"], item["path"])}
        if include_data:
            value["data"] = b64encode(await read_bytes(repo, item)).decode("ascii")
        result.append(value)
    return result


async def _detail(repo, document, *, include_data):
    body = None
    if document["source"] == "markdown":
        source_file = await repo.db.manual_files.find_one({"id": document["sourceFileId"], "ownerManualId": document["id"], "state": "BOUND"})
        if source_file is None:
            raise HTTPException(404, "手册文件不存在")
        body = (await read_bytes(repo, source_file)).decode("utf-8")
    result = _summary(document) | {"body": body, "assets": await _assets(repo, document, include_data=include_data), "contentUrl": f"/api/v1/manuals/{document['id']}/content", "size": document["size"], "source": document["source"]}
    if include_data:
        result["uploadId"] = document.get("sourceFileId") if document.get("source") == "upload" else None
    return result


async def _document(repo, payload: ManualInput, identifier: str, actor_id: str):
    """在事务外登记及落盘，事务内只引用已完成的可绑定元数据。"""
    source = "markdown" if payload.body is not None else "upload"
    source_size = len(payload.body.encode("utf-8")) if payload.body is not None else 0
    source_file = None
    if payload.uploadId:
        upload = await repo.db.manual_files.find_one({
            "id": payload.uploadId,
            "kind": "SOURCE",
            "$or": [
                {"state": "STAGED", "createdBy": actor_id},
                {"state": "BOUND", "ownerManualId": identifier},
            ],
        })
        if upload is None:
            raise HTTPException(422, "上传不存在、已过期或已被其他手册绑定")
        if upload["format"] != payload.format:
            raise HTTPException(422, "上传文件格式必须与手册 format 一致")
        source_size = upload["size"]
        source_file = upload
    if payload.body is not None:
        source_file = await stage_bytes(repo, payload.body.encode(), kind="SOURCE", actor_id=actor_id, filename=payload.filename)
    assets = []
    for item in payload.assets:
        stored = await stage_bytes(repo, decode_asset(item.data, item.mime), kind="ASSET", actor_id=actor_id, filename=item.path, mime=item.mime)
        assets.append({"path": item.path, "mime": item.mime, "size": stored["size"], "fileId": stored["id"], "relativePath": stored["relativePath"]})
    return payload.model_dump(exclude={"assets", "uploadId", "body"}) | {
        "id": identifier, "createdBy": actor_id, "createdAt": now(), "updatedAt": now(), "version": 1,
        "source": source, "size": source_size,
        "sourceFileId": source_file["id"], "assets": assets,
    }


async def _bind_upload(repo, upload_id, manual_id, session):
    """同一事务把临时上传和全部分块转为不可过期的手册所有内容。"""
    if not upload_id:
        return
    upload = await repo.db.manual_files.find_one_and_update(
        {"id": upload_id, "$or": [
            {"state": "STAGED", "ownerManualId": {"$exists": False}},
            {"state": "BOUND", "ownerManualId": manual_id},
        ]},
        {"$set": {"ownerManualId": manual_id, "state": "BOUND"},
         "$unset": {"cleanupAfter": ""}},
        return_document=ReturnDocument.AFTER, session=session,
    )
    if upload is None:
        raise HTTPException(422, "上传不存在、已过期或已被其他手册绑定")


async def _release_upload(repo, upload_id, session):
    """替换或删除手册后延迟释放源文件，避免已开始的流读取被截断。"""
    await release_file(repo, upload_id, session=session)


def _upload_format(filename):
    """只接受不含目录的 Markdown/HTML 上传文件名，避免来源类型歧义。"""
    if not filename or filename != filename.strip() or "/" in filename or "\\" in filename or filename in {".", ".."}:
        raise HTTPException(422, "filename 必须是不含目录的文件名")
    suffix = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    formats = {"md": "markdown", "markdown": "markdown", "html": "html", "htm": "html"}
    if suffix not in formats:
        raise HTTPException(422, "上传文件仅支持 .md、.markdown、.html 或 .htm")
    return formats[suffix]




def install_manual_routes(app):
    """安装手册路由；公开端不依赖 actor，管理端在事务内重领管理员资格。"""

    @app.get("/api/v1/manuals", response_model=ManualPage)
    async def public_listing(request: Request, page: int = Query(1, ge=1, description="页码，从1开始。"), pageSize: int = Query(20, ge=1, le=100, description="每页数量，1至100。"), search: str = Query("", max_length=100, description="按标题包含文本筛选已发布手册。")):
        query = {"published": True}
        if search.strip():
            import re
            query["title"] = {"$regex": re.escape(search.strip()), "$options": "i"}
        repo = request.app.state.repo
        cursor = repo.db.manuals.find(query, SUMMARY_PROJECTION).sort([("updatedAt", -1), ("id", -1)]).skip((page - 1) * pageSize).limit(pageSize)
        return {"items": [_summary(item) async for item in cursor], "total": await repo.db.manuals.count_documents(query), "page": page, "pageSize": pageSize}

    @app.get("/api/v1/manuals/{identifier}", response_model=ManualDetail)
    async def public_detail(identifier: Identifier, request: Request):
        document = await request.app.state.repo.db.manuals.find_one({"id": identifier, "published": True})
        if document is None: not_found()
        return await _detail(request.app.state.repo, document, include_data=False)

    @app.get("/api/v1/manuals/{identifier}/content", response_class=Response)
    async def public_content(identifier: Identifier, request: Request):
        document = await request.app.state.repo.db.manuals.find_one({"id": identifier, "published": True})
        if document is None: not_found()
        html = document["format"] == "html"
        if html:
            # 虚拟 HTML 资源的 URL 位于 assets/ 下，浏览器按标准规则解析相对图片路径。
            return RedirectResponse(f"/api/v1/manuals/{identifier}/assets/__document__.html", status_code=307)
        headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
        if document["source"] == "upload":
            upload = await request.app.state.repo.db.manual_files.find_one({"id": document["sourceFileId"], "ownerManualId": identifier, "state": "BOUND"})
            if upload is None: not_found()
            await ensure_file_size(request.app.state.repo, upload)
            headers["Content-Length"] = str(upload["size"])
            return StreamingResponse(stream_file(request.app.state.repo, upload), media_type="text/plain", headers=headers)
        source_file = await request.app.state.repo.db.manual_files.find_one({"id": document["sourceFileId"], "ownerManualId": identifier, "state": "BOUND"})
        if source_file is None: not_found()
        return Response(content=await read_bytes(request.app.state.repo, source_file), media_type="text/plain", headers=headers)

    @app.get("/api/v1/manuals/{identifier}/assets/{path:path}", response_class=Response)
    async def public_asset(identifier: Identifier, path: Annotated[str, Path(description="手册配图相对路径，保留上传目录层级；不允许绝对路径或父目录跳转。")], request: Request):
        document = await request.app.state.repo.db.manuals.find_one({"id": identifier, "published": True})
        if document is None: not_found()
        if path == "__document__.html" and document["format"] == "html":
            headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store", "Content-Security-Policy": "sandbox; default-src 'none'; script-src 'none'; style-src 'unsafe-inline' http: https:; img-src 'self' data: http: https:; object-src 'none'; base-uri 'self'", "Content-Length": str(document["size"])}
            if document["source"] == "upload":
                upload = await request.app.state.repo.db.manual_files.find_one({"id": document["sourceFileId"], "ownerManualId": identifier, "state": "BOUND"})
                if upload is None: not_found()
                await ensure_file_size(request.app.state.repo, upload)
                return StreamingResponse(stream_file(request.app.state.repo, upload), media_type="text/html", headers=headers)
            source_file = await request.app.state.repo.db.manual_files.find_one({"id": document["sourceFileId"], "ownerManualId": identifier, "state": "BOUND"})
            if source_file is None: not_found()
            return Response(content=await read_bytes(request.app.state.repo, source_file), media_type="text/html", headers=headers)
        item = next((entry for entry in document["assets"] if entry["path"] == path), None)
        if item is None: not_found()
        return Response(content=await read_bytes(request.app.state.repo, item), media_type=item["mime"], headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    @app.get("/api/v1/admin/manuals", response_model=ManualPage)
    async def admin_listing(request: Request, user: User, page: int = Query(1, ge=1, description="页码，从1开始。"), pageSize: int = Query(20, ge=1, le=100, description="每页数量，1至100。"), search: str = Query("", max_length=100, description="按标题包含文本筛选全部手册。")):
        authorize(user, "admin")
        query = {}
        if search.strip():
            import re
            query["title"] = {"$regex": re.escape(search.strip()), "$options": "i"}
        repo = request.app.state.repo
        cursor = repo.db.manuals.find(query, SUMMARY_PROJECTION).sort([("updatedAt", -1), ("id", -1)]).skip((page - 1) * pageSize).limit(pageSize)
        return {"items": [_summary(item) async for item in cursor], "total": await repo.db.manuals.count_documents(query), "page": page, "pageSize": pageSize}

    @app.get("/api/v1/admin/manuals/{identifier}", response_model=ManualAdminDetail)
    async def admin_detail(identifier: Identifier, request: Request, user: User):
        authorize(user, "admin")
        document = await request.app.state.repo.db.manuals.find_one({"id": identifier})
        if document is None: raise HTTPException(404, "手册不存在")
        return await _detail(request.app.state.repo, document, include_data=True)

    @app.post("/api/v1/admin/manuals/uploads", response_model=ManualUpload, status_code=201,
              openapi_extra={"requestBody": {"required": True, "content": {"application/octet-stream": {
                  "schema": {"type": "string", "format": "binary", "description": "原始UTF-8 Markdown或HTML文件，不编码为JSON或Base64；最大134217728字节（128MiB）。"}}}}})
    async def upload_manual(request: Request, user: User, filename: str = Query(..., min_length=1, max_length=255, description="原始 Markdown 或 HTML 文件名，仅允许无目录的 .md/.markdown/.html/.htm。")):
        """流式落库128MiB源文件；上传过程不聚合到内存，未绑定块会由共同 TTL 回收。"""
        authorize(user, "admin")
        if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/octet-stream":
            raise HTTPException(415, "上传内容必须为 application/octet-stream")
        format_name, repo = _upload_format(filename), request.app.state.repo
        staged = await stage_stream(repo, request, actor_id=user["id"], filename=filename)
        staged["format"] = format_name
        await repo.db.manual_files.update_one({"id": staged["id"], "state": "STAGED"}, {"$set": {"format": format_name}})
        async def commit(session):
            await claim_account_manager(repo, user, session=session)
            current = await repo.db.manual_files.find_one({"id": staged["id"], "state": "STAGED"}, session=session)
            if current is None:
                raise HTTPException(409, "上传未完成或已被回收，请重新上传")
            return {"id": staged["id"], "filename": filename, "format": format_name, "size": staged["size"]}
        return await audited_mutation(repo, user["id"], "upload_manual", staged["id"], commit)

    @app.post("/api/v1/admin/manuals", response_model=ManualAdminDetail, status_code=201)
    async def create_manual(payload: ManualInput, request: Request, user: User,
                            idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", description="创建手册请求的幂等键，长度1至128；回执未知时使用相同键与完全相同请求重试。")] = None):
        authorize(user, "admin")
        repo = request.app.state.repo

        async def prepare(identifier):
            return await _document(repo, payload, identifier, user["id"])

        async def before_insert(document, session):
            await claim_account_manager(repo, user, session=session)
            if payload.uploadId:
                document["sourceFileId"] = payload.uploadId
                await _bind_upload(repo, payload.uploadId, document["id"], session)
            else:
                await _bind_upload(repo, document["sourceFileId"], document["id"], session)
            for asset in document["assets"]:
                await _bind_upload(repo, asset["fileId"], document["id"], session)

        document = await audited_create(
            repo, user["id"], idempotency_key, "create_manual",
            payload.model_dump(), "manuals", prepare, before_insert=before_insert,
        )
        return await _detail(repo, document, include_data=True)

    @app.put("/api/v1/admin/manuals/{identifier}", response_model=ManualAdminDetail)
    async def update_manual(identifier: Identifier, payload: ManualEdit, request: Request, user: User):
        authorize(user, "admin")
        repo = request.app.state.repo
        replacement = await _document(repo, payload, identifier, user["id"])
        async def commit(session):
            await claim_account_manager(repo, user, session=session)
            current = await repo.db.manuals.find_one({"id": identifier, "version": payload.version}, session=session)
            if current is None: raise HTTPException(409, "手册已变化，请刷新后编辑")
            await _bind_upload(repo, replacement["sourceFileId"], identifier, session)
            for asset in replacement["assets"]:
                await _bind_upload(repo, asset["fileId"], identifier, session)
            if payload.uploadId:
                replacement["sourceFileId"] = payload.uploadId
            update = {"$set": {key: value for key, value in replacement.items() if key not in {"id", "createdAt", "createdBy", "version"}}, "$inc": {"version": 1}}
            if not payload.uploadId:
                update["$unset"] = {"sourceUploadId": ""}
            result = await repo.db.manuals.find_one_and_update({"id": identifier, "version": payload.version}, update, return_document=ReturnDocument.AFTER, session=session)
            if result is None: raise HTTPException(409, "手册已变化，请刷新后编辑")
            if current.get("sourceFileId") and current.get("sourceFileId") != replacement["sourceFileId"]:
                await _release_upload(repo, current["sourceFileId"], session)
            for asset in current.get("assets", []):
                if asset["fileId"] not in {entry["fileId"] for entry in replacement["assets"]}:
                    await _release_upload(repo, asset["fileId"], session)
            return result
        return await _detail(repo, await audited_mutation(repo, user["id"], "update_manual", identifier, commit), include_data=True)

    @app.delete("/api/v1/admin/manuals/{identifier}", status_code=204, response_class=Response)
    async def delete_manual(identifier: Identifier, request: Request, user: User, version: int = Query(..., ge=1, description="读取时取得的手册版本；不匹配返回409。")):
        authorize(user, "admin")
        repo = request.app.state.repo
        async def commit(session):
            await claim_account_manager(repo, user, session=session)
            current = await repo.db.manuals.find_one_and_delete({"id": identifier, "version": version}, session=session)
            if current is None: raise HTTPException(409, "手册不存在或已变化，请刷新后重试")
            await _release_upload(repo, current.get("sourceFileId"), session)
            for asset in current.get("assets", []):
                await _release_upload(repo, asset["fileId"], session)
        await audited_mutation(repo, user["id"], "delete_manual", identifier, commit)
        return Response(status_code=204)
