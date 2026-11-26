"""公开注册申请、管理员审批及跨集合用户名围栏。"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Query, Request
from fastapi import Path as ApiPath
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from camera_logs.common.api_time import parse_api_datetime
from camera_logs.common.audited_mutations import audited_mutation
from camera_logs.common.database import now
from camera_logs.common.models import new_id
from camera_logs.common.response_models import StrictResponseModel
from camera_logs.common.security import actor, authorize
from camera_logs.users.models import PERMISSIONS, PermissionExpiry
from camera_logs.users.passwords import hash_password, password_work
from camera_logs.users.roles import claim_account_manager
from camera_logs.users.sessions import check_origin

CurrentUser = Annotated[dict, Depends(actor)]


class RegistrationInput(BaseModel):
    """公开注册只接收待审批身份和口令，拒绝客户端提交角色或权限。"""

    model_config = ConfigDict(extra="forbid")
    displayName: str = Field(min_length=1, max_length=128, description="申请人的展示名称；去除首尾空白后不能为空。")
    username: str = Field(pattern=r"^[a-zA-Z0-9_.-]{3,64}$", description="申请登录用户名；沿用现有账号长度和字符规则并按小写去重。")
    password: str = Field(min_length=8, max_length=128, description="申请登录密码；仅保存不可逆哈希，审批前不可登录。")
    confirmPassword: str = Field(min_length=8, max_length=128, description="重复输入的申请密码；必须与 password 完全一致。", json_schema_extra={"example": "Example-password-123!"})

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        return value.lower()

    @field_validator("displayName")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("显示名称不能为空")
        return value

    @model_validator(mode="after")
    def verify_password(self):
        if self.password != self.confirmPassword:
            raise ValueError("两次输入的密码不一致")
        return self


class RegistrationCreated(StrictResponseModel):
    id: str = Field(description="注册申请唯一标识，仅用于提交结果提示。")
    status: Literal["PENDING"] = Field(description="新申请固定为 PENDING，尚不能登录。")
    createdAt: datetime = Field(description="服务器接收申请的上海时区时间。")


class RegistrationRequest(StrictResponseModel):
    id: str = Field(description="注册申请唯一标识。")
    status: Literal["PENDING", "APPROVED", "REJECTED"] = Field(description="审批状态：待审批、已批准或已拒绝。")
    displayName: str = Field(description="申请人的展示名称。")
    username: str = Field(description="规范化后的登录用户名。")
    createdAt: datetime = Field(description="服务器收到申请的上海时区时间。")
    updatedAt: datetime = Field(description="申请最近状态变更的上海时区时间。")
    version: int = Field(description="审批乐观锁版本号。")
    reviewedAt: datetime | None = Field(description="最终审批时间；待审批为 null。")
    reviewedBy: str | None = Field(description="审批管理员用户 ID；待审批为 null。")
    reason: str | None = Field(description="管理员拒绝或审批说明；未填写为 null。")
    permissionsExpiresOn: str | None = Field(description="批准后额外权限截止日，YYYY-MM-DD；null 表示长期有效。")
    scopes: list[str] = Field(description="批准授予的附加权限；固定基础权限由服务端补全，包含手工命令发送和模板写入等既有基础功能。")


class RegistrationPage(StrictResponseModel):
    items: list[RegistrationRequest] = Field(description="当前页公开注册申请。")
    page: int = Field(description="从 1 开始的分页页码。")
    pageSize: int = Field(description="本页最大记录数。")
    total: int = Field(description="符合当前筛选条件的申请总数。")


class RegistrationReview(PermissionExpiry):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1, description="待审批申请当前版本；不匹配时拒绝覆盖。")
    decision: Literal["APPROVE", "REJECT"] = Field(description="审批决定：APPROVE 创建普通用户，REJECT 释放用户名供重新申请。")
    scopes: list[str] = Field(default_factory=list, max_length=32, description="批准时授予的附加权限；省略或空数组只保留固定基础权限。")
    reason: str | None = Field(default=None, max_length=512, description="审批说明；可为空。管理员审批接口可见；拒绝后最新申请的正确密码登录会显示该原因，无哈希旧拒绝记录仅在没有同名软删账户时兼容显示。")

    @field_validator("scopes")
    @classmethod
    def valid_scopes(cls, values):
        if set(values) - PERMISSIONS.keys():
            raise ValueError("权限包含不支持的项目")
        return list(dict.fromkeys(values))


def public_registration(document: dict) -> dict:
    """审批视图白名单输出，密码哈希、内部 claim 与审计数据永不离开服务端。"""
    return {key: document.get(key) for key in (
        "id", "status", "displayName", "username", "createdAt", "updatedAt", "version",
        "reviewedAt", "reviewedBy", "reason", "permissionsExpiresOn", "scopes",
    )}


async def claim_username(repo, username: str, owner_id: str, kind: str, *, session=None) -> None:
    """以唯一 username_claims 文档串行化申请、审批和管理员创建，阻止跨集合写偏差。"""
    try:
        await repo.db.username_claims.insert_one({"_id": username, "ownerId": owner_id, "kind": kind,
                                                  "claimedAt": now()}, session=session)
    except DuplicateKeyError:
        raise HTTPException(409, "用户名已存在或正在审批") from None


async def release_username_claim(repo, username: str, owner_id: str, *, session=None) -> None:
    """只释放本对象持有的 claim，拒绝或软删不能删除并发新账户的围栏。"""
    await repo.db.username_claims.delete_one({"_id": username, "ownerId": owner_id}, session=session)


async def _registration_budget(repo, request: Request) -> None:
    """公开入口按来源地址限速，计数 TTL 自动清理且不保存密码或正文。"""
    address = request.client.host if request.client else "unknown"
    bucket = int(now().timestamp()) // 300
    digest = hashlib.sha256(address.encode()).hexdigest()
    record = await repo.db.registration_limits.find_one_and_update(
        {"_id": f"{bucket}:{digest}"}, {"$inc": {"attempts": 1}, "$setOnInsert": {"expiresAt": now() + timedelta(minutes=10)}},
        upsert=True, return_document=ReturnDocument.AFTER,
    )
    if record["attempts"] > 10:
        raise HTTPException(429, "注册申请过于频繁，请稍后再试")


def install_registration_routes(app) -> None:
    """安装公开申请与受保护审批接口；实际响应模型同时生成 API 文档。"""
    def repo():
        return app.state.repo

    @app.post("/api/v1/auth/registrations", status_code=201, response_model=RegistrationCreated)
    async def create_registration(body: RegistrationInput, request: Request):
        check_origin(request, write=True)
        await _registration_budget(repo(), request)
        identifier, timestamp = new_id(), now()
        password_hash = await password_work(repo(), hash_password, body.password)
        document = {"id": identifier, "status": "PENDING", "displayName": body.displayName,
                    "username": body.username, "passwordHash": password_hash, "version": 1,
                    "createdAt": timestamp, "updatedAt": timestamp, "reviewedAt": None, "reviewedBy": None,
                    "reason": None, "permissionsExpiresOn": None, "scopes": []}

        async def commit(session):
            existing = await repo().db.users.find_one({"username": body.username, "deletedAt": None}, session=session)
            if existing is not None:
                raise HTTPException(409, "用户名已存在未删除的账户，请使用其他用户名")
            # 批准记录只承担审计职责，当前用户名是否可申请由活动账户和待审批
            # 申请共同决定。账户被软删除后，同名新申请必须有自己的密码、权限和 ID。
            existing_request = await repo().db.registration_requests.find_one(
                {"username": body.username, "status": "PENDING"}, session=session,
            )
            if existing_request is not None:
                raise HTTPException(409, "用户名已有待审批注册申请，请勿重复提交")
            await claim_username(repo(), body.username, identifier, "REGISTRATION", session=session)
            await repo().db.registration_requests.insert_one(document, session=session)
            return document

        created = await audited_mutation(repo(), "anonymous", "submit_registration", identifier, commit)
        return {"id": created["id"], "status": "PENDING", "createdAt": created["createdAt"]}

    @app.get("/api/v1/users/registration-requests", response_model=RegistrationPage)
    async def registration_requests(user: CurrentUser, page: int = Query(1, ge=1, description="从 1 开始的分页页码。"),
                                    pageSize: int = Query(20, ge=1, le=100, description="每页最多返回的申请数。"),
                                    status: Literal["PENDING", "APPROVED", "REJECTED"] | None = Query(None, description="按审批状态筛选。"),
                                    search: str = Query("", max_length=128, description="按用户名或展示名称模糊筛选。"),
                                    username: str = Query("", max_length=64, description="按用户名模糊筛选。"),
                                    displayName: str = Query("", max_length=128, description="按展示名称模糊筛选。"),
                                    start: str | None = Query(None, description="创建时间闭区间起点；ISO8601 无时区时按北京时间解释，省略不限。"),
                                    end: str | None = Query(None, description="创建时间闭区间终点；ISO8601 无时区时按北京时间解释，省略不限。")):
        authorize(user, "admin")
        query: dict = {}
        if status:
            query["status"] = status
        try:
            parsed_start = parse_api_datetime(start) if start else None
            parsed_end = parse_api_datetime(end) if end else None
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        if parsed_start and parsed_end and parsed_start > parsed_end:
            raise HTTPException(422, "创建时间起点不能晚于终点")
        if parsed_start or parsed_end:
            query["createdAt"] = {**({"$gte": parsed_start} if parsed_start else {}),
                                  **({"$lte": parsed_end} if parsed_end else {})}
        filters = []
        for field, value in (("username", username), ("displayName", displayName)):
            if value.strip():
                filters.append({field: {"$regex": re.escape(value.strip()), "$options": "i"}})
        if search.strip():
            filters.append({"$or": [{field: {"$regex": re.escape(search.strip()), "$options": "i"}}
                                      for field in ("username", "displayName")]})
        if filters:
            query["$and"] = filters
        items = repo().db.registration_requests.find(query).sort([("createdAt", -1), ("id", -1)]).skip((page - 1) * pageSize).limit(pageSize)
        return {"items": [public_registration(item) async for item in items], "page": page, "pageSize": pageSize,
                "total": await repo().db.registration_requests.count_documents(query)}

    @app.post("/api/v1/users/registration-requests/{identifier}/review", response_model=RegistrationRequest)
    async def review_registration(identifier: Annotated[str, ApiPath(description="要审批的注册申请 ID，由公开提交响应或申请列表返回。")],
                                  body: RegistrationReview, user: CurrentUser):
        authorize(user, "admin")
        async def commit(session):
            await claim_account_manager(repo(), user, session=session)
            request_document = await repo().db.registration_requests.find_one({"id": identifier}, session=session)
            if request_document is None or request_document["status"] != "PENDING" or request_document["version"] != body.version:
                raise HTTPException(409, "申请已被审批或版本已变化")
            timestamp = now()
            update = {"status": "APPROVED" if body.decision == "APPROVE" else "REJECTED", "updatedAt": timestamp,
                      "reviewedAt": timestamp, "reviewedBy": user["id"], "reason": body.reason,
                      "permissionsExpiresOn": body.permissionsExpiresOn if body.decision == "APPROVE" else None,
                      "scopes": body.scopes if body.decision == "APPROVE" else []}
            # 已拒绝申请不再可认证，但保留不可逆哈希，以便登录入口仅在正确
            # 密码匹配时提示拒绝原因；批准后已转交给账户，仍清除申请副本。
            if body.decision == "APPROVE":
                update["passwordHash"] = None
            if body.decision == "APPROVE":
                account = {"id": new_id(), "username": request_document["username"], "displayName": request_document["displayName"],
                           "passwordHash": request_document["passwordHash"], "role": "USER", "isAdmin": False, "builtin": False,
                           "scopes": body.scopes, "permissionsExpiresOn": body.permissionsExpiresOn, "enabled": True,
                           "mustChangePassword": False, "version": 1, "authVersion": 1, "createdAt": timestamp, "updatedAt": timestamp}
                await repo().db.users.insert_one(account, session=session)
                await repo().db.username_claims.update_one({"_id": request_document["username"], "ownerId": identifier},
                                                           {"$set": {"ownerId": account["id"], "kind": "ACCOUNT", "claimedAt": timestamp}}, session=session)
            else:
                await release_username_claim(repo(), request_document["username"], identifier, session=session)
            changed = await repo().db.registration_requests.find_one_and_update(
                {"id": identifier, "status": "PENDING", "version": body.version}, {"$set": update, "$inc": {"version": 1}},
                return_document=ReturnDocument.AFTER, session=session)
            if changed is None:
                raise HTTPException(409, "申请已被审批或版本已变化")
            return changed
        action = "approve_registration" if body.decision == "APPROVE" else "reject_registration"
        return public_registration(await audited_mutation(repo(), user["id"], action, identifier, commit))
