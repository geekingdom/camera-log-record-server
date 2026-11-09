"""平台 coredump 目录、冻结与下载 API；NFS 源文件仅由持有节点安全流式读取。"""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Query, Request, Response
from fastapi import Path as ApiPath

from camera_logs.common.api_errors import UnavailableSourcesError
from camera_logs.common.api_time import parse_api_datetime
from camera_logs.common.audited_mutations import audited_create, audited_mutation
from camera_logs.common.database import now, public
from camera_logs.common.security import actor, authorize
from camera_logs.coredumps.models import CoredumpExportCreate
from camera_logs.coredumps.presence import visible_coredump_query
from camera_logs.logs.api import proxy_file
from camera_logs.logs.download_sessions import issue_download_ticket
from camera_logs.logs.export_coordination import choose_coordinator


def _view(document: dict[str, Any]) -> dict[str, Any]:
    """输出 catalog 事实，显式屏蔽源、NFS 目录、inode 和快照内部路径。"""
    allowed = {"id", "kind", "status", "resourceId", "nodeId", "name", "size", "receivedAt", "firstSeenAt",
               "sourceModifiedAt", "sourceState", "sourceStableAt", "sourceObservedAt", "sourceUnchangedSince",
               "updatedAt", "version", "createdAt", "expiresAt", "startedAt", "completedAt", "filename", "bytes",
               "etag", "error", "allowPartial", "partialExport", "unavailableSources"}
    return {key: value for key, value in public(document).items() if key in allowed}


def _expired(value: datetime | None) -> bool:
    """兼容 Mongo 驱动返回的朴素 UTC 时间，统一按 UTC 判断导出保留期。"""
    if value is None:
        return False
    return value.replace(tzinfo=UTC) <= now() if value.tzinfo is None else value.astimezone(UTC) <= now()


def _direct_source_available(document: dict[str, Any]) -> bool:
    """仅将最近扫描确认稳定且仍存在的源版本作为无需副本的下载候选。"""
    return (
        document.get("sourceState") == "STABLE"
        and document.get("sourcePresent") is True
        and bool(document.get("source"))
    )


def _unavailable_source(document: dict[str, Any]) -> dict[str, Any] | None:
    """预检仅报告目录事实，禁止把 NFS 路径和节点地址带给浏览器。"""
    if _direct_source_available(document) or (document.get("status") == "FROZEN" and document.get("snapshot")):
        return None
    return {"nodeId": document.get("nodeId"), "fileId": document.get("id"),
            "reason": "SOURCE_NOT_STABLE", "message": "Coredump 尚未稳定或当前不可读取。"}


async def _resource(repo, user, identifier: str) -> dict[str, Any]:
    """coredump 仅关联有效海康资源；共享读取遵循现有有效用户模型。"""
    resource = await repo.get("resources", identifier)
    authorize(user, "logs:read")
    if resource.get("kind") != "HIKVISION_NETWORK":
        raise HTTPException(404, "海康设备资源不存在")
    return resource


def install_coredump_routes(app):
    """安装平台 coredump 路由，下载鉴权、审计和节点代理均沿用日志约束。"""
    User = Annotated[dict, Depends(actor)]
    def repo():
        return app.state.repo

    @app.get("/api/v1/resources/{resource_id}/coredumps")
    async def list_coredumps(resource_id: Annotated[str, ApiPath(description='路径中指定要查询的设备资源标识。')], user: User, page: int = Query(1, ge=1, description='从 1 开始的分页页码。'), pageSize: int = Query(50, ge=1, le=100, description='每页返回的记录数，受接口允许的最大值限制。'),
                             receivedFrom: Annotated[str | None, Query(description='仅返回服务器首次接收时间不早于该时刻的 Coredump 文件；可传2026-10-19T12:00:00，不带时区按北京时间解释。')] = None, receivedTo: Annotated[str | None, Query(description='仅返回服务器首次接收时间不晚于该时刻的 Coredump 文件；不带时区按北京时间解释。')] = None, name: str | None = Query(None, max_length=256, description='按资源名称或 Coredump 文件名的字面子串筛选。')):
        """按资源、首次发现时间和字面文件名分页；源稳定性与下载快照状态分别返回。"""
        await _resource(repo(), user, resource_id)
        # 历史设备会写入同名标志文件；catalog 保留原记录，列表不把它当作可导出的 coredump。
        query: dict[str, Any] = {"$and": [{"resourceId": resource_id}, visible_coredump_query()]}
        if name:
            import re
            query["name"] = {"$regex": re.escape(name), "$options": "i"}
        try:
            start = parse_api_datetime(receivedFrom) if receivedFrom else None
            end = parse_api_datetime(receivedTo) if receivedTo else None
        except ValueError as error:
            raise HTTPException(422, "首次发现时间必须是有效 ISO 8601 日期时间") from error
        if start and end and start > end:
            raise HTTPException(422, "首次发现时间范围无效")
        if start or end:
            query["receivedAt"] = {key: value for key, value in (("$gte", start), ("$lte", end)) if value}
        cursor = repo().db.coredump_files.find(query).sort([("receivedAt", -1), ("id", 1)]).skip((page - 1) * pageSize).limit(pageSize)
        items = [_view(item) async for item in cursor]
        await repo().audit(user["id"], "list_coredumps", resource_id)
        return {"items": items, "total": await repo().db.coredump_files.count_documents(query), "page": page, "pageSize": pageSize}

    @app.post("/api/v1/coredump-exports", status_code=202)
    async def create_export(body: CoredumpExportCreate, request: Request, user: User):
        """事务化入队，Worker 后台冻结当前版本并汇聚跨节点 ZIP。"""
        authorize(user, "logs:download")
        files = [await repo().get("coredump_files", identifier) for identifier in body.fileIds]
        if len({item["id"] for item in files}) != len(files):
            raise HTTPException(422, "coredump 文件不能重复")
        for item in files:
            await _resource(repo(), user, item["resourceId"])
        unavailable = [item for file in files if (item := _unavailable_source(file))]
        if unavailable and not body.allowPartial:
            raise UnavailableSourcesError("部分 Coredump 当前不可用，请停止或明确仅导出可用文件。", unavailable)
        usable = [item for item in files if _unavailable_source(item) is None]
        if not usable:
            raise UnavailableSourcesError("所选 Coredump 均不可用，未创建部分导出。", unavailable)
        if body.allowPartial:
            files = usable
        estimate = sum(int(item.get("size", 0)) for item in files)
        if estimate > int(repo().settings.coredump_export_max_bytes):
            raise HTTPException(413, "coredump 导出超过产物上限")
        coordinator = await choose_coordinator(repo(), (item["nodeId"] for item in files))
        async def prepare(identifier):
            stamp = now()
            return {"id": identifier, "kind": "COREDUMP_EXPORT", "status": "QUEUED", "actor": user["id"],
                    "fileIds": [item["id"] for item in files], "allowPartial": body.allowPartial,
                    "unavailableSources": unavailable or None, "sources": [{"id": item["id"], "nodeId": item["nodeId"],
                        "resourceId": item["resourceId"], "version": item["version"], "source": item["source"]} for item in files],
                    "coordinatorNodeId": coordinator, "estimatedBytes": estimate, "createdAt": stamp,
                    "expiresAt": stamp + timedelta(hours=repo().settings.coredump_retention_hours)}
        return _view(await audited_create(repo(), user["id"], request.headers.get("Idempotency-Key"),
                                          "create_coredump_export", body.model_dump(), "coredump_exports", prepare))

    @app.get("/api/v1/coredump-exports/{identifier}")
    async def export(identifier: Annotated[str, ApiPath(description='路径中指定要查询的 Coredump 导出作业标识。')], user: User):
        authorize(user, "logs:download")
        document = await repo().get("coredump_exports", identifier)
        if document["actor"] != user["id"] and not user.get("isAdmin"):
            raise HTTPException(403, "仅创建者可读取导出")
        return _view(document)

    @app.post("/api/v1/coredump-exports/{identifier}/browser-session")
    async def export_browser_session(identifier: Annotated[str, ApiPath(description='路径中指定要为其签发下载会话的已完成 Coredump 导出作业标识。')], request: Request, response: Response, user: User):
        """签发只作用于该导出内容 URL 的短期浏览器下载 Cookie。"""
        document = await repo().get("coredump_exports", identifier)
        authorize(user, "logs:download")
        if document["actor"] != user["id"] and not user.get("isAdmin"):
            raise HTTPException(403, "仅创建者可下载导出")
        if document.get("status") != "SUCCEEDED" or _expired(document.get("expiresAt")):
            raise HTTPException(409, "coredump 导出尚不可下载")
        token = await issue_download_ticket(repo(), user, identifier, target_type="coredump_export")
        path = f"/api/v1/coredump-exports/{identifier}/content"
        response.set_cookie("download_access", token, httponly=True, samesite="strict", secure=request.url.scheme == "https",
                            path=path, max_age=300)
        return {"url": path, "expiresInSeconds": 300}

    @app.post("/api/v1/coredumps/{identifier}/browser-session")
    async def coredump_browser_session(identifier: Annotated[str, ApiPath(description='路径中指定要为其签发下载会话的稳定或有有效冻结副本的 Coredump 文件标识。')], request: Request, response: Response, user: User):
        """单固定副本同样使用路径受限票据，禁止前端 Blob 中转。"""
        document = await repo().get("coredump_files", identifier)
        await _resource(repo(), user, document["resourceId"])
        authorize(user, "logs:download")
        frozen = document.get("status") == "FROZEN" and document.get("snapshot") and not _expired(document.get("expiresAt"))
        if not (frozen or _direct_source_available(document)):
            raise HTTPException(409, "coredump 文件尚未稳定")
        token = await issue_download_ticket(repo(), user, identifier, target_type="coredump")
        path = f"/api/v1/coredumps/{identifier}/content"
        response.set_cookie("download_access", token, httponly=True, samesite="strict", secure=request.url.scheme == "https",
                            path=path, max_age=300)
        return {"url": path, "expiresInSeconds": 300}

    @app.delete("/api/v1/coredump-exports/{identifier}", status_code=204)
    async def cancel_export(identifier: Annotated[str, ApiPath(description='路径中指定要取消的 Coredump 导出作业标识。')], user: User):
        authorize(user, "logs:download")
        document = await repo().get("coredump_exports", identifier)
        if document["actor"] != user["id"] and not user.get("isAdmin"):
            raise HTTPException(403, "仅创建者可取消导出")
        async def cancel(session):
            await repo().db.coredump_exports.update_one({"id": identifier, "status": {"$in": ["QUEUED", "RUNNING"]}},
                {"$set": {"status": "CANCELLED", "updatedAt": now()}}, session=session)
        await audited_mutation(repo(), user["id"], "cancel_coredump_export", identifier, cancel)

    @app.get("/api/v1/coredump-exports/{identifier}/content", description='公开下载已生成Coredump导出，无需创建者权限、登录、Token、票据或来源IP授权。支持Range与If-Range；未完成或已到期返回409。')
    async def export_content(identifier: Annotated[str, ApiPath(description='路径中指定公开下载内容的已完成且未过期 Coredump 导出作业标识。')], request: Request):
        """公开读取已生成导出，附件访问不受创建者和账号状态限制。"""
        document = await repo().get("coredump_exports", identifier)
        if document.get("status") != "SUCCEEDED" or _expired(document.get("expiresAt")):
            raise HTTPException(409, "coredump 导出尚未完成")
        await repo().audit("anonymous", "download_coredump_export", identifier)
        return await proxy_file(repo(), document["coordinatorNodeId"], f"/internal/coredump-exports/{identifier}/content",
                                request.headers.get("range"), request.headers.get("if-range"))

    @app.get("/api/v1/coredumps/{identifier}/content", description='按文件ID公开下载文件已稳定的Coredump，无需先导出，也无需登录、Token、票据或来源IP授权。兼容有效固定副本，支持Range与If-Range；源文件尚未稳定、变化或不可用时不能下载。')
    async def coredump_content(identifier: Annotated[str, ApiPath(description='路径中指定公开下载内容的稳定源文件或有效冻结副本的 Coredump 文件标识。')], request: Request):
        """代理冻结副本或已稳定源版本，Range/If-Range 交由持有源的节点处理。"""
        document = await repo().get("coredump_files", identifier)
        frozen = document.get("status") == "FROZEN" and document.get("snapshot")
        direct_source = _direct_source_available(document)
        if frozen and _expired(document.get("expiresAt")) and not direct_source:
            raise HTTPException(409, "coredump 固定副本已过期，请重新创建导出")
        if not frozen and not direct_source:
            raise HTTPException(409, "coredump 文件尚未稳定")
        await repo().audit("anonymous", "download_coredump", identifier)
        source = direct_source and (not frozen or _expired(document.get("expiresAt")))
        suffix = "?source=1" if source else ""
        return await proxy_file(repo(), document["nodeId"], f"/internal/coredumps/{identifier}/content{suffix}",
                                request.headers.get("range"), request.headers.get("if-range"))
