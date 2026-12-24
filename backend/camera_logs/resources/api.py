"""提供设备资源的认证预览、保存和受限读取接口。"""

import inspect
import re
from datetime import UTC, timedelta
from typing import Annotated

from fastapi import Depends, HTTPException, Query, Request, Response
from fastapi import Path as ApiPath
from pydantic import IPvAnyAddress
from pymongo import ReturnDocument

from camera_logs.common.api_time import parse_api_datetime
from camera_logs.common.audited_mutations import audited_create, audited_mutation
from camera_logs.common.database import now, public
from camera_logs.common.expired_ownership import authorize_expired_owned
from camera_logs.common.security import actor, authorize, authorize_owner
from camera_logs.coredumps.presence import (
    coredump_presence_by_resource_ids,
    visible_coredump_query,
)
from camera_logs.coredumps.resource_identity import reassociate_coredump_history
from camera_logs.node.creation_admission import require_admission
from camera_logs.resources.address_claim import claim_address
from camera_logs.resources.authentication import DeviceOfflineError, authenticate_network_resource
from camera_logs.resources.authentication_records import (
    after_cursor_clause,
    decode_cursor,
    encode_cursor,
    record_authentication,
)
from camera_logs.resources.batch_creation import install_batch_creation_route
from camera_logs.resources.health import apply_manual_result, grant_after_user_authentication
from camera_logs.resources.lifecycle import (
    mark_resource_deletion,
    reconcile_resource_deletion,
    task_resource_query,
)
from camera_logs.resources.listing import page_resources
from camera_logs.resources.models import CoredumpMonitorStatus, ResourceInput, ResourcePatch
from camera_logs.resources.monitor_state import current_coredump_result, resource_monitor_states
from camera_logs.resources.sharing import (
    authorize_resource_operation,
    resource_is_shared,
    validate_share_users,
)
from camera_logs.users.write_gate import claim_active_user_for_resource_write


def _resource_public(document):
    """统一移除连接密文和内部认证时间以外的敏感资源字段。"""
    return public(document)


def _lease_expired(value, timestamp) -> bool:
    """兼容测试替身返回的 naive UTC 时间；正式 Mongo 客户端始终返回带时区时间。"""
    if value is None:
        return True
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value <= timestamp


async def _resource_has_coredumps(repo, identifier: str) -> bool:
    """按 Coredump 列表相同规则确认单个资源是否存在可展示目录条目。"""
    return await repo().db.coredump_files.find_one({"$and": [{"resourceId": identifier}, visible_coredump_query()]}, {"_id": 1}) is not None


async def _resource_view(repo, document, user: dict | None = None, task_limit: int = 100, has_coredumps: bool | None = None,
                         summary_present: bool = False):
    """返回有界任务列表，以及用于展示采集和删除风险的两类独立摘要。"""
    item = _resource_public(document)
    item.update((await resource_monitor_states(repo().db, [document]))[document["id"]])
    item.setdefault("sharedUserIds", [])
    item["hasCoredumps"] = await _resource_has_coredumps(repo, item["id"]) if has_coredumps is None else has_coredumps
    # 资源详情与列表统计统一排除软删除任务；历史任务由 tasks?includeDeleted=true 显式读取。
    task_query = {"$and": [task_resource_query(item["id"]), {"deletedAt": None}]}
    if not summary_present:
        item["taskCount"] = await repo().db.tasks.count_documents(task_query)
        item["activeTaskCount"] = await repo().db.tasks.count_documents({"$and": [task_query, {
            "status": "COLLECTING", "desiredState": "RUNNING",
        }]})
        item["unsettledTaskCount"] = await repo().db.tasks.count_documents({"$and": [task_query, {"$or": [
            {"nodeId": {"$exists": True, "$ne": None}}, {"desiredState": {"$in": ["RUNNING", "PAUSED"]}},
            {"status": "BLOCKED"},
        ]}]})
    fields = {key: 1 for key in ("id", "name", "protocol", "ip", "port", "status", "desiredState",
                                 "resourceId", "serialServerResourceId", "createdBy", "createdByName")}
    item["tasks"] = [public(task) async for task in repo().db.tasks.find(task_query, fields).sort("id", 1).limit(task_limit)]
    item["tasksTruncated"] = item["taskCount"] > len(item["tasks"])
    item["tasksUrl"] = f"/api/v1/tasks?resourceId={item['id']}"
    return item


async def _resource_list_views(repo, documents, task_limit: int):
    """为已分页资源一次读取关联任务，保留每资源排序和数量上限而不产生 N+1 查询。"""
    identifiers = [document["id"] for document in documents]
    task_fields = ("id", "name", "protocol", "ip", "port", "status", "desiredState",
                   "resourceId", "serialServerResourceId", "createdBy", "createdByName")
    tasks = {identifier: [] for identifier in identifiers}
    if identifiers:
        # 一次聚合处理分页资源的两类关联。按任务 ID 去重后再分组切片，双绑定
        # 同一资源不会重复，且数据库不会向 API 传输超过每资源上限的任务正文。
        task_projection = {key: 1 for key in task_fields}
        lookup_pipeline = lambda foreign_field: [
            {"$match": {"$expr": {"$eq": [f"${foreign_field}", "$$resourceId"]}, "deletedAt": None}},
            {"$project": task_projection}, {"$sort": {"id": 1}}, {"$limit": task_limit},
        ]
        # 每个 lookup 在任务集合内完成过滤、投影、排序和截断，避免单个资源把
        # 海量任务正文推入聚合文档。双路径最多合并 2*taskLimit 条，再按 ID 去重。
        pipeline = [
            {"$match": {"id": {"$in": identifiers}}},
            {"$lookup": {"from": "tasks", "let": {"resourceId": "$id"},
                         "pipeline": lookup_pipeline("resourceId"), "as": "_resourceTasks"}},
            {"$lookup": {"from": "tasks", "let": {"resourceId": "$id"},
                         "pipeline": lookup_pipeline("serialServerResourceId"), "as": "_serialTasks"}},
            {"$project": {"id": 1, "_tasks": {"$concatArrays": ["$_resourceTasks", "$_serialTasks"]}}},
            {"$unwind": "$_tasks"},
            {"$match": {"_tasks.deletedAt": None}},
            {"$sort": {"_tasks.id": 1}},
            {"$group": {"_id": {"resource": "$id", "task": "$_tasks.id"}, "task": {"$first": "$_tasks"}}},
            {"$sort": {"_id.task": 1}},
            {"$group": {"_id": "$_id.resource", "tasks": {"$push": "$task"}}},
            {"$project": {"tasks": {"$slice": ["$tasks", task_limit]}}},
        ]
        cursor = repo().db.resources.aggregate(pipeline)
        if inspect.isawaitable(cursor):
            cursor = await cursor
        async for group in cursor:
            tasks[group["_id"]] = [{key: task[key] for key in task_fields if key in task} for task in group["tasks"]]
    states = await resource_monitor_states(repo().db, documents)
    items = []
    for document in documents:
        item = _resource_public(document)
        item.update(states[document["id"]])
        item.setdefault("sharedUserIds", [])
        item["tasks"] = tasks[item["id"]]
        item["tasksTruncated"] = item["taskCount"] > len(item["tasks"])
        item["tasksUrl"] = f"/api/v1/tasks?resourceId={item['id']}"
        items.append(item)
    return items


async def _verified_metadata(body: ResourceInput) -> dict[str, str]:
    """仅网络资源需要实时认证；串口服务器没有可探测的海康设备身份。"""
    if body.kind == "SERIAL_SERVER":
        return {}
    try:
        return await authenticate_network_resource(
            ip=body.ip, username=body.username, password=body.password, auth_type=body.authType,
        )
    except PermissionError as exc:
        raise HTTPException(401, str(exc)) from exc
    except DeviceOfflineError as exc:
        raise HTTPException(503, str(exc)) from exc
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(502, str(exc)) from exc


def install_resource_routes(app, repo, listing):
    """注册资源路由，复用统一令牌鉴权、分页和审计约定。"""
    User = Annotated[dict, Depends(actor)]

    async def authenticated_preview_metadata(body: ResourceInput, user: dict, target: str) -> dict[str, str]:
        """执行网络设备认证并记录失败类别，成功事件须待调用方批准身份后写入。"""
        try:
            return await _verified_metadata(body)
        except HTTPException as exc:
            action = "authenticate_resource_credentials_rejected" if exc.status_code == 401 else \
                "authenticate_resource_device_error"
            await repo().audit(user["id"], action, target)
            raise

    async def record_manual_authentication(resource: dict, user: dict, *, result: str,
                                           before: dict, after: dict, message: str | None = None) -> None:
        """将手动认证历史和操作审计作为一个提交单元保存。

        设备 HTTP 请求已经在事务外完成。这里仅提交确定的认证结果；认证历史的头
        记录、明细和审计事件必须共用会话，避免审计失败时留下不可追溯的认证结果。
        """
        action = "authenticate_resource_succeeded" if result == "SUCCESS" else (
            "authenticate_resource_credentials_rejected" if result == "AUTH_FAILED"
            else "authenticate_resource_device_error"
        )

        async def commit(session):
            await record_authentication(
                repo(), resource, source="MANUAL", result=result, before=before, after=after,
                message=message, session=session,
            )

        await audited_mutation(repo(), user["id"], action, resource["id"], commit)

    # 静态批量路径必须先于 ``/{identifier}`` 注册，避免被动态资源详情路由解释为 ID。
    install_batch_creation_route(app, repo)

    @app.get("/api/v1/resources")
    async def resources(user: User, page: int = Query(1, ge=1, description='从 1 开始的分页页码。'), pageSize: int = Query(20, ge=1, le=100, description='每页返回的记录数，受接口允许的最大值限制。'),
                        kind: Annotated[str | None, Query(description='按设备类型精确筛选：HIKVISION_NETWORK（海康网络设备）或 SERIAL_SERVER（串口服务器）。')] = None, search: str | None = Query(None, max_length=256, description='按资源名称、地址、型号、序列号或软件版本进行综合检索。'),
                        createdBy: str | None = Query(None, max_length=128, description='按资源创建用户标识精确筛选；与 mine 同时传递时取交集。'),
                        mine: Annotated[bool, Query(description='是否仅返回当前认证用户创建或已被显式共享给该用户的资源；服务端只使用当前身份，不能指定其他用户。')] = False,
                        includeDeleted: Annotated[bool, Query(description='是否包含已软删除的设备资源；默认 false，true 同时包含正常和已删除资源。')] = False, taskLimit: int = Query(100, ge=1, le=500, description='资源列表中每个资源内嵌任务摘要的最大返回数量。'),
                        name: str | None = Query(None, max_length=128, description='按资源名称或 Coredump 文件名的字面子串筛选。'), ip: Annotated[IPvAnyAddress | None, Query(description='按设备资源或节点的精确网络地址筛选。')] = None,
                        model: str | None = Query(None, max_length=256, description='按海康设备型号的字面子串筛选资源。'),
                        subSerialNumber: str | None = Query(None, max_length=256, description='按设备短序列号的字面子串筛选资源。'),
                        softwareVersion: str | None = Query(None, max_length=256, description='按设备软件版本的字面子串筛选资源。'), hasCoredumps: Annotated[bool | None, Query(description='是否存在已登记且未确认缺失的 Coredump 源文件或有效冻结副本；true存在，false不存在，省略不过滤，附属标志文件不计入。')] = None,
                        sortBy: str | None = Query(None, max_length=32, description='列表排序字段，须与sortOrder同时指定；在全部筛选结果排序后分页，相同值以稳定ID排序。省略恢复创建时间倒序。'), sortOrder: str | None = Query(None, max_length=4, description='排序方向：asc升序或desc降序；与sortBy同时指定。')):
        """资源发现：search跨名称/IP/型号/序列号/软件版本搜索；独立字段取交集，IP精确匹配。

        返回授权范围内任务摘要，默认最多100条；tasksTruncated为true时使用tasksUrl分页读取。
        createdBy 是创建用户 ID 的精确筛选，用于创建用户目录筛选；mine 由服务端当前身份
        同时匹配创建者和 sharedUserIds，不能用客户端传入的创建者标识模拟共享可见范围。
        除IP外均按不区分大小写的字面子串匹配，不解释正则表达式。
        """
        authorize(user, "tasks:read")
        conditions = [] if includeDeleted else [{"deletedAt": None}]
        if kind:
            conditions.append({"kind": kind})
        if createdBy:
            conditions.append({"createdBy": createdBy})
        if mine:
            conditions.append({"$or": [{"createdBy": user["id"]}, {"sharedUserIds": user["id"]}]})
        if search:
            conditions.append({"$or": [{field: {"$regex": re.escape(search), "$options": "i"}}
                                for field in ("name", "ip", "model", "subSerialNumber", "softwareVersion")]})
        for field, value in (("name", name), ("model", model), ("subSerialNumber", subSerialNumber),
                             ("softwareVersion", softwareVersion)):
            if value:
                conditions.append({field: {"$regex": re.escape(value), "$options": "i"}})
        if ip is not None:
            conditions.append({"ip": str(ip)})
        query = {} if not conditions else conditions[0] if len(conditions) == 1 else {"$and": conditions}
        result = await page_resources(repo().db, query, page, pageSize, has_coredumps=hasCoredumps,
                                      sort_by=sortBy, sort_order=sortOrder)
        if hasCoredumps is None:
            present = await coredump_presence_by_resource_ids(repo().db, [item["id"] for item in result["items"]])
            for item in result["items"]:
                item["hasCoredumps"] = item["id"] in present
        result["items"] = await _resource_list_views(repo, result["items"], taskLimit)
        return result

    @app.get("/api/v1/resources/{identifier}")
    async def get_resource(identifier: Annotated[str, ApiPath(description='路径中指定要读取详情的设备资源标识。')], user: User, taskLimit: int = Query(100, ge=1, le=500, description='资源列表中每个资源内嵌任务摘要的最大返回数量。')):
        """所有有效用户共享资源详情，写权限单独按创建者判断。"""
        authorize(user, "tasks:read")
        return await _resource_view(repo, await repo().get("resources", identifier), user, taskLimit)

    @app.get("/api/v1/resources/{identifier}/authentication-records")
    async def authentication_records(identifier: Annotated[str, ApiPath(description='路径中指定要读取认证历史的设备资源标识。')], user: User, page: int = Query(1, ge=1, description='从 1 开始的分页页码。'),
                                     pageSize: int = Query(20, ge=1, le=100, description='每页返回的记录数，受接口允许的最大值限制。'), result: Annotated[str | None, Query(description='按海康设备认证结果筛选认证历史。')] = None,
                                     start: Annotated[str | None, Query(description='查询范围开始时间，ISO 8601（不带时区按北京时间解释，也兼容显式时区） 且包含该时刻。')] = None, end: Annotated[str | None, Query(description='查询范围结束时间，ISO 8601（不带时区按北京时间解释，也兼容显式时区） 且不包含该时刻。')] = None,
                                     identityChanged: Annotated[bool | None, Query(description='仅返回身份信息是否发生变化的认证记录。')] = None, cursor: str | None = Query(None, max_length=1024, description='上页返回的稳定分页游标；管理事件传空字符串开启首屏游标查询，续页使用nextCursor并保持原筛选条件。不能与大于1的page同用。')):
        """分页读取认证历史；游标路径避免长期记录翻深页时扫描并丢弃前页结果。"""
        authorize(user, "tasks:read")
        await repo().get("resources", identifier)
        cursor_supplied = cursor is not None
        if cursor_supplied and page != 1:
            raise HTTPException(422, "使用认证记录游标时 page 必须为 1")
        query = {"resourceId": identifier}
        if result:
            if result not in {"SUCCESS", "AUTH_FAILED", "OFFLINE", "ERROR"}:
                raise HTTPException(422, "认证结果筛选无效")
            query["result"] = result
        if identityChanged is not None:
            query["identityChanged"] = identityChanged
        retention_days = int(getattr(repo().settings, "authentication_record_retention_days", 90))
        if retention_days > 0:
            visible_after = now() - timedelta(days=retention_days)
            # TTL 监控器异步删除。接口先排除已过期记录，旧记录未写 expiresAt 时按
            # createdAt 回退，避免清理窗口内向用户短暂展示超过保留期的认证历史。
            query = {"$and": [query, {"$or": [
                {"expiresAt": {"$gte": now()}},
                {"expiresAt": {"$exists": False}, "createdAt": {"$gte": visible_after}},
                {"expiresAt": None, "createdAt": {"$gte": visible_after}},
            ]}]}
        if start or end:
            if not start or not end:
                raise HTTPException(422, "开始和结束时间必须同时提供")
            try:
                lower, upper = parse_api_datetime(start), parse_api_datetime(end)
            except ValueError as error:
                raise HTTPException(422, "时间必须使用 ISO 8601") from error
            if upper <= lower:
                raise HTTPException(422, "时间范围结束必须晚于开始")
            # 聚合记录覆盖 [createdAt, latestAt] 区间；区间与查询范围相交即返回。
            # 历史未迁移记录没有 latestAt，按单次 createdAt 作为结束时间回退。
            query = {"$and": [query, {"createdAt": {"$lt": upper}}, {"$or": [
                {"latestAt": {"$gte": lower}},
                {"latestAt": {"$exists": False}, "createdAt": {"$gte": lower}},
                {"latestAt": None, "createdAt": {"$gte": lower}},
            ]}]}
        if cursor:
            created_at, last_id = decode_cursor(cursor, identifier)
            query = {"$and": [query, after_cursor_clause(created_at, last_id)]}
        database_cursor = repo().db.authentication_records.find(
            query, {"_id": 0, "historyFirstRevision": 0, "historyLatestRevision": 0}
        ).sort(
            [("createdAt", -1), ("id", -1)]
        )
        if cursor_supplied:
            # 多取一条仅用于判断是否还有下一页，游标请求不执行全量 count_documents。
            records = [item async for item in database_cursor.limit(pageSize + 1)]
            has_more = len(records) > pageSize
            records = records[:pageSize]
            return {"items": [public(item) for item in records], "total": None, "page": 1,
                    "pageSize": pageSize, "hasMore": has_more,
                    "nextCursor": encode_cursor(records[-1]) if has_more else None}
        total = await repo().db.authentication_records.count_documents(query)
        records = [public(item) async for item in database_cursor.skip((page - 1) * pageSize).limit(pageSize)]
        return {"items": records, "total": total, "page": page, "pageSize": pageSize,
                "nextCursor": encode_cursor(records[-1]) if len(records) == pageSize else None}

    @app.get("/api/v1/resources/{identifier}/coredump-monitor", response_model=CoredumpMonitorStatus)
    async def coredump_monitor_status(identifier: Annotated[str, ApiPath(description='路径中指定要查询 Coredump 监控归属的设备资源标识。')], user: User):
        """返回当前有效的资源级 Coredump owner，不把任务配置变成永久资源占用。"""
        authorize(user, "tasks:read")
        resource = await repo().get("resources", identifier)
        timestamp = now()
        inactive = {"active": False, "ownerTask": None, "mountStatus": None}
        if (resource.get("kind") != "HIKVISION_NETWORK" or not resource.get("enableCoredumpMonitor", False)
                or resource.get("deletedAt") is not None
                or _lease_expired(resource.get("coredumpLeaseUntil"), timestamp)):
            return inactive
        owner = await repo().db.tasks.find_one({
            "id": resource.get("coredumpLeaseTaskId"), "resourceId": identifier,
            "runId": resource.get("coredumpLeaseRunId"), "generation": resource.get("coredumpLeaseGeneration"),
            "nodeId": resource.get("coredumpLeaseNodeId"), "$or": [
                {"protocol": "TELNET_DEVICE"},
                {"protocol": "SSH", "$or": [{"sshTarget": {"$exists": False}}, {"sshTarget": "HOST"}]},
            ],
            "desiredState": "RUNNING", "status": "COLLECTING", "resourceDeleted": {"$ne": True},
            "deletedAt": None,
        }, {"id": 1, "name": 1, "runId": 1, "sessionId": 1, "coredumpMountStatus": 1,
            "coredumpMountRunId": 1, "coredumpMountSessionId": 1, "coredumpCheckedAt": 1})
        if owner is None:
            return inactive
        node = await repo().db.nodes.find_one({
            "id": resource.get("coredumpLeaseNodeId"), "heartbeat": {"$gte": timestamp - timedelta(seconds=15)},
        }, {"id": 1})
        if node is None:
            return inactive
        return {"active": True, "ownerTask": {"id": owner["id"], "name": owner.get("name", "")},
                "mountStatus": owner.get("coredumpMountStatus")
                if current_coredump_result(resource, owner, timestamp) else None}

    @app.post("/api/v1/resources/authenticate")
    async def authenticate_resource(body: ResourceInput, user: User):
        """返回网络设备认证预览，结果只来自本次服务端设备请求。"""
        authorize(user, "resources:create")
        if body.kind == "SERIAL_SERVER":
            return {}
        metadata = await authenticated_preview_metadata(body, user, f"ip:{body.ip}")
        await repo().audit(user["id"], "authenticate_resource_succeeded", f"ip:{body.ip}")
        return metadata

    @app.post("/api/v1/resources", status_code=201)
    async def create_resource(body: ResourceInput, request: Request, user: User):
        """重新认证网络设备后保存密文凭据，客户端不能提交设备元数据。"""
        authorize(user, "resources:create")
        async def prepare(identifier):
            """认证和加密只执行在事务外，Mongo 驱动重试不会重新请求设备。"""
            if await repo().db.resources.find_one({"ip": body.ip, "deletedAt": None}):
                raise HTTPException(409, "该网络地址已存在设备资源，请使用已有资源")
            await require_admission(repo(), [{"resourceIp": body.ip}])
            metadata = await _verified_metadata(body)
            document = {"id": identifier, "name": body.name, "description": body.description, "kind": body.kind, "ip": body.ip,
                        "version": 1, "createdAt": now(), "updatedAt": now(),
                        "sharedUserIds": list(dict.fromkeys(body.sharedUserIds)),
                        "createdBy": user["id"], "createdByName": user.get("displayName") or user.get("username") or user["id"],
                        "enableCoredumpMonitor": body.enableCoredumpMonitor,
                        "enableResourceMonitor": body.enableResourceMonitor}
            if body.kind == "HIKVISION_NETWORK":
                document.update(username=body.username, authType=body.authType,
                                passwordEncrypted=repo().encrypt(body.password), authenticatedAt=now(),
                                healthStatus="ONLINE", healthCheckedAt=now(), healthFailureCount=0,
                                nextHealthCheckAt=now() + timedelta(seconds=60), **metadata)
            return document

        async def reserve(document, session):
            await require_admission(repo(), [{"resourceIp": document["ip"]}], session)
            await claim_active_user_for_resource_write(repo().db, user["id"], session)
            await validate_share_users(repo(), document.get("sharedUserIds", []), session=session)
            await claim_address(repo(), document, session)
            if document["kind"] == "HIKVISION_NETWORK":
                await record_authentication(repo(), document, source="CREATE", result="SUCCESS", after=document,
                                            completed_at=document["authenticatedAt"], session=session)
                await reassociate_coredump_history(repo(), document, session=session)

        result = await audited_create(repo(), user["id"], request.headers.get("Idempotency-Key"), "create_resource",
                                      body.model_dump(), "resources", prepare, before_insert=reserve)
        return await _resource_view(repo, result, user)

    @app.post("/api/v1/resources/{identifier}/authenticate", description='空请求体仅使用服务端已保存的密文凭据认证，并刷新资源健康状态；ISAPI异常不停止仍有日志输出的SSH或Telnet设备任务，Worker确认连接断开或持续无输出后才系统停止；Telnet串口不受认证状态影响。未领取的网络任务仍要求认证成功。但不推进周期认证失败计数。该操作要求 resources:write、tasks:control 以及资源所有者、管理员或指定共享用户资格；共享不提升平台权限。携带完整 ResourceInput 时仅用于编辑器凭据预览，不改变保存资源的健康状态或任务，因此不要求 tasks:control。')
    async def authenticate_existing_resource(identifier: Annotated[str, ApiPath(description='路径中指定要使用已保存凭据认证的设备资源标识。')], user: User, body: ResourceInput | None = None):
        """认证已有资源；空请求体只使用服务端已保存的密文凭据。"""
        authorize(user, "resources:write")
        old = await repo().get("resources", identifier)
        authorize_resource_operation(user, old)
        if old.get("deletedAt"):
            raise HTTPException(409, "资源地址、类型已变化或资源已删除")
        saved_credentials = body is None
        if saved_credentials:
            # 空请求体的结果会停止或授权恢复关联任务，必须具备任务控制权限。
            authorize(user, "tasks:control")

            async def authorize_tasks(session):
                """事务内再次拒绝非管理员影响认证期间新增的他人关联任务。"""
                current = await repo().db.resources.find_one({"id": identifier}, session=session)
                authorize_resource_operation(user, current or {})
                if user.get("isAdmin") or "*" in user["scopes"] or resource_is_shared(user, current or {}):
                    return
                foreign = {"$and": [task_resource_query(identifier), {"createdBy": {"$ne": user["id"]}}]}
                if await repo().db.tasks.find_one(foreign, session=session):
                    raise HTTPException(403, "资源关联其他用户创建的任务，仅管理员可立即认证")

        if body is None:
            if old["kind"] == "SERIAL_SERVER":
                return {}
            body = ResourceInput(
                name=old["name"], description=old.get("description"), kind=old["kind"], ip=old["ip"], username=old["username"],
                password=repo().decrypt(old.get("passwordEncrypted", "")), authType=old["authType"],
                enableCoredumpMonitor=old.get("enableCoredumpMonitor", False),
                enableResourceMonitor=old.get("enableResourceMonitor", False),
            )
        if body.ip != old["ip"] or body.kind != old["kind"]:
            raise HTTPException(409, "资源地址、类型已变化或资源已删除")
        if old["kind"] == "SERIAL_SERVER":
            return {}
        try:
            metadata = await _verified_metadata(body)
        except HTTPException as error:
            result = "AUTH_FAILED" if error.status_code == 401 else "OFFLINE" if error.status_code == 503 else "ERROR"
            if saved_credentials:
                await apply_manual_result(repo(), old | {"manualHealthResult": True},
                                          status=result, metadata={}, actor=user["id"], authorize_tasks=authorize_tasks)
            else:
                await record_manual_authentication(old, user, result=result, before=old, after=old, message=result)
            raise
        if saved_credentials:
            await apply_manual_result(repo(), old | {"manualHealthResult": True},
                                      status="SUCCESS", metadata=metadata, actor=user["id"], authorize_tasks=authorize_tasks)
        else:
            await record_manual_authentication(old, user, result="SUCCESS", before=old, after=old | metadata)
        return metadata

    @app.post("/api/v1/resources/{identifier}/credential", description='读取资源登录凭据供任务创建表单使用。仅具有resources:write权限的资源所有者、管理员或指定共享用户可调用；禁止缓存并记录查看审计。普通资源查询不返回密码；其他有任务创建权限的用户可在服务端复用凭据，无需获得明文。')
    async def reveal_resource_credential(identifier: Annotated[str, ApiPath(description='路径中指定要读取登录凭据的海康网络设备资源标识。')], user: User, response: Response):
        """按资源所有权一次性返回连接凭据，普通资源读取接口始终保持脱敏。"""
        authorize(user, "resources:write")
        resource = await repo().get("resources", identifier)
        authorize_resource_operation(user, resource)
        if resource.get("deletedAt") is not None:
            raise HTTPException(409, "资源已删除，不能读取连接凭据")
        if resource.get("kind") != "HIKVISION_NETWORK":
            raise HTTPException(422, "串口服务器没有设备登录凭据")
        await repo().audit(user["id"], "reveal_resource_credential", identifier)
        response.headers["Cache-Control"] = "no-store"
        return {"username": resource["username"], "password": repo().decrypt(resource.get("passwordEncrypted", ""))}

    @app.patch("/api/v1/resources/{identifier}")
    async def edit_resource(identifier: Annotated[str, ApiPath(description='路径中指定要按版本更新的设备资源标识。')], body: ResourcePatch, user: User):
        """以版本条件更新名称、HTTP 凭据和认证身份，资源 IP 与类型不可修改。"""
        old = await repo().get("resources", identifier)
        authorize_expired_owned(user, "resources:write", old)
        authorize_resource_operation(user, old)
        if old.get("deletedAt") is not None:
            raise HTTPException(409, "资源已删除，不能编辑")
        if old.get("version") != body.version:
            raise HTTPException(409, "资源版本已变化，请刷新")
        if body.ip != old["ip"] or body.kind != old["kind"]:
            raise HTTPException(422, "资源 IP 和类型不可编辑；请新建资源")
        password = body.password or repo().decrypt(old.get("passwordEncrypted", ""))
        try:
            description = body.description if "description" in body.model_fields_set else old.get("description")
            checked = ResourceInput(name=body.name, description=description, kind=body.kind, ip=body.ip, username=body.username,
                                    password=password, authType=body.authType,
                                    enableCoredumpMonitor=body.enableCoredumpMonitor,
                                    enableResourceMonitor=body.enableResourceMonitor)
        except ValueError as exc:
            raise HTTPException(422, "资源配置无效") from exc
        try:
            metadata = await _verified_metadata(checked)
        except HTTPException as error:
            result = "AUTH_FAILED" if error.status_code == 401 else "OFFLINE" if error.status_code == 503 else "ERROR"
            await record_authentication(repo(), old, source="EDIT", result=result, before=old, after=old,
                                        message=result)
            raise
        update = {"name": checked.name, "description": checked.description, "updatedAt": now(),
                  "enableCoredumpMonitor": checked.enableCoredumpMonitor,
                  "enableResourceMonitor": checked.enableResourceMonitor}
        if checked.enableCoredumpMonitor and not old.get("enableCoredumpMonitor"):
            update["coredumpEnabledAt"] = update["updatedAt"]
        if checked.enableResourceMonitor and not old.get("enableResourceMonitor"):
            update["resourceMonitorEnabledAt"] = update["updatedAt"]
        if body.sharedUserIds is not None:
            update["sharedUserIds"] = list(dict.fromkeys(body.sharedUserIds))
        if checked.kind == "HIKVISION_NETWORK":
            update.update(username=checked.username, authType=checked.authType,
                          passwordEncrypted=repo().encrypt(password), authenticatedAt=now(),
                          healthStatus="ONLINE", healthCheckedAt=now(), healthFailureCount=0,
                          nextHealthCheckAt=now() + timedelta(seconds=60), **metadata)
        async def commit(session):
            """版本 CAS 与审计共享会话；凭据和设备元信息已在事务外准备。"""
            current = await repo().db.resources.find_one({"id": identifier}, session=session)
            authorize_expired_owned(user, "resources:write", current or {})
            authorize_resource_operation(user, current or {})
            await validate_share_users(repo(), update.get("sharedUserIds", []), session=session)
            changed = await repo().db.resources.find_one_and_update(
                {"id": identifier, "version": body.version, "deletedAt": None},
                {"$set": update, "$inc": {"version": 1, **({"healthRevision": 1} if checked.kind == "HIKVISION_NETWORK" else {})},
                 # 编辑凭据已通过本次设备认证；清掉旧401锁存，和周期/手动认证保持一致。
                 **({"$unset": {"authRejectedAt": ""}} if checked.kind == "HIKVISION_NETWORK" else {})},
                return_document=ReturnDocument.AFTER,
                session=session,
            )
            if not changed:
                raise HTTPException(409, "资源版本已变化或已删除，请刷新")
            if checked.kind == "HIKVISION_NETWORK":
                await grant_after_user_authentication(
                    repo(), changed, session,
                    identity_changed=(changed.get("model"), changed.get("subSerialNumber"))
                    != (old.get("model"), old.get("subSerialNumber")),
                )
                await reassociate_coredump_history(repo(), changed, session=session)
                await record_authentication(repo(), changed, source="EDIT", result="SUCCESS", before=old,
                                            after=changed, session=session)
            return changed

        changed = await audited_mutation(repo(), user["id"], "edit_resource", identifier, commit)
        return await _resource_view(repo, changed, user)

    @app.delete("/api/v1/resources/{identifier}", status_code=202)
    async def delete_resource(identifier: Annotated[str, ApiPath(description='路径中指定要软删除并回收关联任务的设备资源标识。')], user: User, version: int = Query(ge=1, description='删除或更新对象时必须提供的当前版本号。')):
        """软删除资源并请求所有关联任务受控停止，保留任务、文件和历史目录。"""
        old = await repo().get("resources", identifier)
        authorize_expired_owned(user, "resources:write", old)
        authorize_expired_owned(user, "tasks:control", old)
        authorize_owner(user, old)
        if old.get("deletedAt") is not None:
            result = await reconcile_resource_deletion(repo(), identifier)
            return await _resource_view(repo, result or old, user)
        deleted_at = now()

        async def commit(session):
            """资源、关联任务和审计必须同一事务可见；连接收尾仍交给持有节点。"""
            current = await repo().db.resources.find_one({"id": identifier}, session=session)
            authorize_expired_owned(user, "resources:write", current or {})
            authorize_expired_owned(user, "tasks:control", current or {})
            authorize_owner(user, current or {})
            if not user.get("isAdmin") and "*" not in user["scopes"]:
                foreign = {"$and": [task_resource_query(identifier), {"createdBy": {"$ne": user["id"]}}]}
                if await repo().db.tasks.find_one(foreign, session=session):
                    raise HTTPException(403, "资源关联其他用户创建的任务，仅管理员可删除")
            try:
                changed = await mark_resource_deletion(repo(), identifier, session, deleted_at, version=version)
            except ValueError:
                raise HTTPException(409, "资源版本已变化，请刷新")
            return changed

        changed = await audited_mutation(repo(), user["id"], "delete_resource", identifier, commit)
        completed = await reconcile_resource_deletion(repo(), identifier)
        return await _resource_view(repo, completed or changed, user)
