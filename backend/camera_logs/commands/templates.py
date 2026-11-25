"""提供命令模板的分页读取、幂等创建、乐观锁更新和删除接口。"""

from typing import Annotated

from fastapi import Depends, HTTPException, Query, Request
from fastapi import Path as ApiPath
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from camera_logs.common.audited_mutations import audited_create, audited_mutation
from camera_logs.common.database import now, public
from camera_logs.common.models import DefaultTemplateUpdate, TemplateCreate, TemplatePatch
from camera_logs.common.security import actor, authorize, authorize_owner

DEFAULT_TEMPLATE_ID = "command-template-default"


def _is_platform_admin(user):
    """兼容管理员身份和受限前的超级管理员作用域，集中避免默认模板保护遗漏。"""
    return bool(user.get("isAdmin") or {"*", "admin"}.intersection(user.get("scopes", [])))


def default_template_response(template, version):
    """将平台默认指针及其可用模板投影为前端创建表单的稳定合同。"""
    return {"template": public_template(template) if template else None, "version": version}


async def _default_pointer(repo, *, session=None):
    """读取固定单例默认指针；未配置时兼容为版本 0 的空默认。"""
    return await repo.db.platform_settings.find_one({"id": DEFAULT_TEMPLATE_ID}, session=session)


async def _default_template(repo, *, session=None):
    """解析指针指向的活动模板，已删除模板只表现为无默认且绝不自动替换。"""
    pointer = await _default_pointer(repo, session=session)
    version = int(pointer.get("version", 0)) if pointer else 0
    identifier = pointer.get("templateId") if pointer else None
    if not identifier:
        return None, version
    template = await repo.db.templates.find_one(
        {"id": identifier, "deletedAt": None}, session=session,
    )
    return template, version


async def _is_default_template(repo, identifier, *, session=None):
    """事务内判断模板是否仍为当前默认，防止陈旧事务绕过公开共享和删除保护。"""
    pointer = await _default_pointer(repo, session=session)
    return bool(pointer and pointer.get("templateId") == identifier)


def public_template(document):
    """输出完整的模板读模型；历史模板缺少共享字段时按未共享兼容。"""
    return public(document) | {
        "sharedWith": document.get("sharedWith", []),
        "sharedWithAll": bool(document.get("sharedWithAll", False)),
    }


def template_read_query(user, include_deleted=False):
    """构造模板可见范围；已删除模板仅管理员或创建者通过显式参数查询。"""
    if user.get("isAdmin") or "*" in user.get("scopes", []):
        return {} if include_deleted else {"deletedAt": None}
    visible = {"$or": [
        {"createdBy": user["id"]},
        {"sharedWith": user["id"]},
        {"sharedWithAll": True},
    ]}
    if include_deleted:
        return {"$or": [
            {"createdBy": user["id"]},
            {"$and": [visible, {"deletedAt": None}]},
        ]}
    return {"$and": [visible, {"deletedAt": None}]}


async def readable_template(repo, user, identifier):
    """读取当前主体可使用的模板；不可见模板按不存在处理，避免泄露其名称和配置。"""
    template = await repo.db.templates.find_one({"id": identifier} | template_read_query(user))
    if template is None:
        raise HTTPException(404, "命令模板不存在或无权使用")
    return template


async def validate_shared_users(repo, identifiers):
    """确认每个共享对象均为有效用户；被禁用或删除的账号不能获得模板读取能力。"""
    if not identifiers:
        return
    users = [user async for user in repo.db.users.find({
        "id": {"$in": identifiers}, "enabled": True, "deletedAt": None,
    })]
    if {user["id"] for user in users} != set(identifiers):
        raise HTTPException(422, "共享用户不存在、已禁用或已删除")


def install_template_routes(app, repo, listing):
    """安装模板路由，并通过版本字段避免并发编辑覆盖。"""
    User = Annotated[dict, Depends(actor)]

    @app.get("/api/v1/command-templates/default")
    async def get_default_template(user: User):
        """返回新建任务表单可加载的全平台默认模板；读权限不依赖模板分页可见范围。"""
        try:
            authorize(user, "tasks:create")
        except HTTPException:
            authorize(user, "templates:read")
        template, version = await _default_template(repo())
        return default_template_response(template, version)

    @app.put("/api/v1/command-templates/default")
    async def update_default_template(body: DefaultTemplateUpdate, user: User):
        """以默认指针 CAS 原子切换模板，并强制默认模板持续公开给所有任务创建者。"""
        if not _is_platform_admin(user):
            raise HTTPException(403, "仅管理员可以设置平台默认命令模板")

        async def commit(session):
            """模板公开、指针版本和审计在一个事务中提交，失败时整体回滚。"""
            current = await _default_pointer(repo(), session=session)
            current_version = int(current.get("version", 0)) if current else 0
            if current_version != body.version:
                raise HTTPException(409, "默认命令模板已被其他管理员修改，请刷新后重试")
            template = None
            if body.templateId is not None:
                template = await repo().db.templates.find_one_and_update(
                    {"id": body.templateId, "version": body.templateVersion, "deletedAt": None},
                    {"$set": {"sharedWithAll": True, "updatedAt": now()}, "$inc": {"version": 1}},
                    return_document=ReturnDocument.AFTER, session=session,
                )
                if template is None:
                    raise HTTPException(409, "命令模板已变化、删除或版本不匹配，请刷新后重试")
            document = await repo().db.platform_settings.find_one_and_update(
                {"id": DEFAULT_TEMPLATE_ID, "version": body.version} if current else {"id": DEFAULT_TEMPLATE_ID},
                {"$set": {"templateId": body.templateId, "updatedAt": now()},
                 "$setOnInsert": {"id": DEFAULT_TEMPLATE_ID, "createdAt": now()},
                 "$inc": {"version": 1}},
                upsert=current is None, return_document=ReturnDocument.AFTER, session=session,
            )
            if document is None:
                raise HTTPException(409, "默认命令模板已被其他管理员修改，请刷新后重试")
            return default_template_response(template, document["version"])

        try:
            action = "set_default_template" if body.templateId else "clear_default_template"
            target = body.templateId or DEFAULT_TEMPLATE_ID
            return await audited_mutation(repo(), user["id"], action, target, commit)
        except DuplicateKeyError as exc:
            # 两个首次设置事务同时插入固定单例时，输者必须刷新而非得到 500。
            raise HTTPException(409, "默认命令模板已被其他管理员修改，请刷新后重试") from exc

    @app.get("/api/v1/command-templates")
    async def templates(user: User, page: int = Query(1, ge=1, description='从 1 开始的分页页码。'), pageSize: int = Query(100, ge=1, le=100, description='每页返回的记录数，受接口允许的最大值限制。'),
                        createdBy: Annotated[str | None, Query(description='按资源、任务或模板的创建用户标识筛选。')] = None, includeDeleted: Annotated[bool, Query(description='是否包含已软删除的命令模板；默认 false，已创建任务保留独立配置快照。')] = False):
        """分页列出可读取模板；历史项只向管理员或创建者开放。"""
        authorize(user, "templates:read")
        query = template_read_query(user, includeDeleted)
        if createdBy:
            query = {"$and": [query, {"createdBy": createdBy}]}
        result = await listing("templates", query, page, pageSize)
        result["items"] = [public_template(item) for item in result["items"]]
        return result

    @app.post("/api/v1/command-templates", status_code=201)
    async def create_template(body: TemplateCreate, request: Request, user: User):
        """用幂等键创建模板；活动同名模板向当前创建者返回明确冲突。"""
        authorize(user, "templates:write")
        if body.sharedWithAll and not user.get("isAdmin"):
            raise HTTPException(403, "仅管理员可以公开共享模板")
        await validate_shared_users(repo(), body.sharedWith)

        async def prepare(identifier):
            """固定配置和标识后进入数据库事务，创建事实与审计不可分离。"""
            return body.model_dump() | {
                "id": identifier, "version": 1, "createdAt": now(), "updatedAt": now(),
                "createdBy": user["id"],
                "createdByName": user.get("displayName") or user.get("username") or user["id"],
            }

        async def reject_active_name_conflict(_document, session):
            """幂等映射确认后才检查活动同名项，保留同键重试的原有优先级。"""
            conflict = await repo().db.templates.find_one(
                {"createdBy": user["id"], "name": body.name, "deletedAt": None},
                {"_id": 1},
                session=session,
            )
            if conflict is not None:
                raise HTTPException(409, "当前用户已存在同名未删除模板")

        try:
            created = await audited_create(
                repo(), user["id"], request.headers.get("Idempotency-Key"), "create_template",
                body.model_dump(), "templates", prepare, before_insert=reject_active_name_conflict,
            )
        except HTTPException as error:
            # 两个不同幂等键并发越过事务内预检时，部分唯一索引是最终裁决。只在通用
            # DuplicateKey 恢复未确认任何幂等映射后，按当前活动项准确转换该竞争结果。
            if error.status_code == 409 and error.detail == "创建对象已存在或幂等键冲突":
                conflict = await repo().db.templates.find_one(
                    {"createdBy": user["id"], "name": body.name, "deletedAt": None}, {"_id": 1},
                )
                if conflict is not None:
                    raise HTTPException(409, "当前用户已存在同名未删除模板") from error
            raise
        return public_template(created)

    @app.get("/api/v1/command-templates/{identifier}")
    async def get_template(identifier: Annotated[str, ApiPath(description='目标命令模板 ID，可由创建命令模板响应或命令模板列表返回。')], user: User):
        """读取单个模板及其命令快照。"""
        authorize(user, "templates:read")
        return public_template(await readable_template(repo(), user, identifier))

    @app.patch("/api/v1/command-templates/{identifier}")
    async def edit_template(identifier: Annotated[str, ApiPath(description='要编辑的命令模板 ID，可由创建命令模板响应或命令模板列表返回。')], body: TemplatePatch, user: User):
        """以 version 条件原子更新模板，陈旧版本拒绝覆盖新内容。"""
        authorize(user, "templates:write")
        existing = await repo().get("templates", identifier)
        authorize_owner(user, existing)
        if existing.get("deletedAt") is not None:
            raise HTTPException(404, "命令模板不存在或已删除")
        if body.sharedWithAll and not user.get("isAdmin"):
            raise HTTPException(403, "仅管理员可以公开共享模板")
        await validate_shared_users(repo(), body.sharedWith)
        async def commit(session):
            """过期版本抛出异常回滚，不能为未发生的修改记录成功审计。"""
            is_default = await _is_default_template(repo(), identifier, session=session)
            if is_default and not _is_platform_admin(user):
                raise HTTPException(403, "当前平台默认模板只能由管理员修改")
            if is_default and not body.sharedWithAll:
                raise HTTPException(409, "当前平台默认模板必须保持向所有用户公开共享")
            result = await repo().db.templates.find_one_and_update({"id": identifier, "version": body.version, "createdBy": existing.get("createdBy"), "deletedAt": None},
                {"$set": body.model_dump(exclude={"version"}) | {"updatedAt": now()}, "$inc": {"version": 1}},
                return_document=ReturnDocument.AFTER, session=session)
            if not result:
                raise HTTPException(409, "模板版本已变化，请刷新")
            return result

        try:
            result = await audited_mutation(repo(), user["id"], "edit_template", identifier, commit)
        except DuplicateKeyError as exc:
            raise HTTPException(409, "模板名称已存在") from exc
        return public_template(result)

    @app.delete("/api/v1/command-templates/{identifier}", status_code=204)
    async def delete_template(identifier: Annotated[str, ApiPath(description='要删除的命令模板 ID，可由创建命令模板响应或命令模板列表返回。')], user: User, version: int = Query(..., ge=1, description='删除或更新对象时必须提供的当前版本号。')):
        """仅删除指定版本的模板，防止并发编辑后误删。"""
        authorize(user, "templates:write")
        existing = await repo().get("templates", identifier)
        authorize_owner(user, existing)
        if existing.get("deletedAt") is not None:
            raise HTTPException(404, "命令模板不存在或已删除")
        async def commit(session):
            """模板删除与审计一起提交，已复制到任务的命令快照不参与此事务。"""
            pointer = await _default_pointer(repo(), session=session)
            is_default = bool(pointer and pointer.get("templateId") == identifier)
            if is_default and not _is_platform_admin(user):
                raise HTTPException(403, "当前平台默认模板只能由管理员删除")
            result = await repo().db.templates.find_one_and_update(
                {"id": identifier, "version": version, "createdBy": existing.get("createdBy"), "deletedAt": None},
                {"$set": {"deletedAt": now(), "updatedAt": now()}, "$inc": {"version": 1}},
                return_document=ReturnDocument.AFTER,
                session=session,
            )
            if not result:
                raise HTTPException(409, "模板版本已变化，请刷新")
            if is_default:
                cleared = await repo().db.platform_settings.find_one_and_update(
                    {"id": DEFAULT_TEMPLATE_ID, "version": pointer["version"], "templateId": identifier},
                    {"$set": {"templateId": None, "updatedAt": now()}, "$inc": {"version": 1}},
                    return_document=ReturnDocument.AFTER, session=session,
                )
                if cleared is None:
                    raise HTTPException(409, "默认命令模板已被其他管理员修改，请刷新后重试")

        await audited_mutation(repo(), user["id"], "delete_template", identifier, commit)
