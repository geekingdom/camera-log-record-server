"""以真实 Mongo 副本集验证公开注册、审批事务、索引与随机库清理。"""

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.main import create_app
from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient
from pymongo.errors import PyMongoError

CSRF = {"X-Requested-With": "XMLHttpRequest"}
BOOTSTRAP = {**CSRF, "Authorization": "Bearer registration-verify-bootstrap"}


def check(value, message):
    """用不含凭据或口令的中文信息中止真实库验证。"""
    if not value:
        raise AssertionError(message)


async def call(client, method, path, expected, **kwargs):
    """调用正式 ASGI 路由并断言稳定的 HTTP 状态。"""
    response = await client.request(method, path, **kwargs)
    check(response.status_code == expected, f"{method} {path} 返回 {response.status_code}，预期 {expected}")
    return response


async def explain_index(database, command, expected_index):
    """以 executionStats 确认默认列表排序命中指定索引而非全集扫描。"""
    result = await database.command({"explain": command, "verbosity": "executionStats"})
    plan = json.dumps(result["queryPlanner"]["winningPlan"], default=str)
    check(expected_index in plan, f"查询未命中 {expected_index}: {plan}")
    check("COLLSCAN" not in plan, f"查询出现 COLLSCAN: {plan}")
    stats = result["executionStats"]
    return {
        "keysExamined": stats["totalKeysExamined"],
        "docsExamined": stats["totalDocsExamined"],
        "returned": stats["nReturned"],
    }


async def main():
    """执行真实副本集竞争、事务回滚、索引与生命周期清理验证。"""
    uri = os.environ["MONGO_URI"]
    database_name = f"verify_registration_{uuid4().hex}"
    mongo = AsyncMongoClient(uri)
    with TemporaryDirectory(prefix="camera-registration-") as temporary:
        settings = Settings(
            _env_file=None,
            mongo_uri=uri,
            database_name=database_name,
            bootstrap_token="registration-verify-bootstrap",
            encryption_key=Fernet.generate_key().decode(),
            admin_password="",
            log_root=Path(temporary),
            start_background=False,
        )
        database = mongo[database_name]

        async def initialize_application():
            """在统一清理范围内预置旧索引并模拟八实例滚动升级。"""
            # 模拟已部署环境已存在的旧调试索引；启动和重复初始化必须保留它，并能
            # 增加全状态最新查询索引，而不是用相同名称强行改键。
            await database.registration_requests.create_index(
                [("username", 1), ("status", 1), ("createdAt", -1), ("id", -1)],
                name="registration_requests_login_lookup",
            )
            # 模拟已经部署的旧定义：批准历史错误地一直占用用户名。正式升级必须
            # 精确替换它，且第二次初始化不能产生 IndexOptionsConflict。
            await database.registration_requests.create_index(
                "username", unique=True, name="registration_requests_active_username",
                partialFilterExpression={"status": {"$in": ["PENDING", "APPROVED"]}},
            )
            # 在正式 ASGI 生命周期前用八个独立仓储并发完成索引升级，模拟多个
            # API/Worker 实例同时观察旧索引的滚动发布场景。
            await asyncio.gather(*(Repository(database, settings).initialize() for _ in range(8)))
            return create_app(settings, database)

        try:
            app = await initialize_application()
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            # 三个不同 ASGI 客户端地址将后续公开申请与首轮八次竞争的限流桶隔离。
            registration_race_transport = httpx.ASGITransport(
                app=app, raise_app_exceptions=False, client=("198.51.100.10", 18010),
            )
            review_race_transport = httpx.ASGITransport(
                app=app, raise_app_exceptions=False, client=("198.51.100.11", 18011),
            )
            approval_rollback_transport = httpx.ASGITransport(
                app=app, raise_app_exceptions=False, client=("198.51.100.12", 18012),
            )
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(transport=transport, base_url="http://verify") as client,
                httpx.AsyncClient(transport=transport, base_url="http://verify") as user_client,
                httpx.AsyncClient(transport=registration_race_transport, base_url="http://verify") as registration_race_client,
                httpx.AsyncClient(transport=review_race_transport, base_url="http://verify") as review_race_client,
                httpx.AsyncClient(transport=approval_rollback_transport, base_url="http://verify") as approval_rollback_client,
            ):
                database = app.state.repo.db
                await app.state.repo.initialize()
                login_indexes = await database.registration_requests.index_information()
                check(login_indexes["registration_requests_login_lookup"]["key"] == [
                    ("username", 1), ("status", 1), ("createdAt", -1), ("id", -1),
                ], "重复初始化改变了既有登录调试索引")
                check(login_indexes["registration_requests_latest_login"]["key"] == [
                    ("username", 1), ("createdAt", -1), ("id", -1),
                ], "未创建全状态最新登录查询索引")
                check("registration_requests_active_username" not in login_indexes,
                      "旧批准占位索引没有在新命名索引建立后被移除")
                active_request_index = login_indexes["registration_requests_pending_username_v1"]
                check(active_request_index.get("partialFilterExpression") == {"status": "PENDING"},
                      "活动注册申请索引没有从旧批准占位定义升级为仅待审批")
                payload = {
                    "displayName": "并发申请",
                    "username": "race.registration",
                    "password": "verify-password",
                    "confirmPassword": "verify-password",
                }

                # 八个同时提交必须只有一个事务取得用户名围栏。
                submitted = await asyncio.gather(*(
                    client.post("/api/v1/auth/registrations", json=payload, headers=CSRF)
                    for _ in range(8)
                ))
                statuses = [response.status_code for response in submitted]
                check(statuses.count(201) == 1 and statuses.count(409) == 7, f"并发提交状态异常: {statuses}")

                # 管理员建号与公开申请共享同一 claim，不能绕过待审批申请。
                direct = await client.post("/api/v1/users", headers=BOOTSTRAP, json={
                    "displayName": "管理员竞争", "username": payload["username"],
                    "password": "verify-password", "scopes": [],
                })
                check(direct.status_code == 409, f"管理员直接建号未被阻止: {direct.status_code}")

                pending = await call(
                    client, "GET", "/api/v1/users/registration-requests?status=PENDING", 200,
                    headers=BOOTSTRAP,
                )
                request = next((item for item in pending.json()["items"] if item["username"] == payload["username"]), None)
                check(request is not None, "管理员列表未返回待审批注册申请")
                approved = await call(
                    client, "POST", f"/api/v1/users/registration-requests/{request['id']}/review", 200,
                    headers=BOOTSTRAP, json={"version": request["version"], "decision": "APPROVE"},
                )
                repeated = await client.post(
                    f"/api/v1/users/registration-requests/{request['id']}/review", headers=BOOTSTRAP,
                    json={"version": request["version"], "decision": "APPROVE"},
                )
                check(repeated.status_code == 409, f"重复审批未冲突: {repeated.status_code}")

                # 管理员/系统令牌客户端与用户 cookie 客户端分离，避免权限头遮蔽会话失效。
                login = await call(user_client, "POST", "/api/v1/auth/login", 200, headers=CSRF, json={
                    "username": payload["username"], "password": payload["password"],
                })
                check(login.json()["user"]["mustChangePassword"] is False, "审批账号仍要求首登改密")

                # 已批准账户的删除保留旧用户和审批审计，但必须释放用户名。新申请
                # 重新审批得到新用户 ID 和仅由本次审批授予的权限，不能继承旧身份。
                first_account = await database.users.find_one({"username": payload["username"], "deletedAt": None})
                check(first_account is not None, "首次批准后找不到活动账户")
                await call(
                    client, "DELETE", f"/api/v1/users/{first_account['id']}?version={first_account['version']}", 204,
                    headers=BOOTSTRAP,
                )
                deleted_session = await user_client.get("/api/v1/auth/me")
                check(deleted_session.status_code == 401, "删除账户后旧 cookie 仍可读取当前身份")
                replacement = await call(client, "POST", "/api/v1/auth/registrations", 201, headers=CSRF, json={
                    "displayName": "删除后重提", "username": payload["username"],
                    "password": "replacement-password", "confirmPassword": "replacement-password",
                })
                replacement_request = await database.registration_requests.find_one({"id": replacement.json()["id"]})
                check(replacement_request and replacement_request["status"] == "PENDING", "删除后新申请未保持待审批")
                pending_login = await user_client.post("/api/v1/auth/login", headers=CSRF, json={
                    "username": payload["username"], "password": "replacement-password",
                })
                check(pending_login.status_code == 401, "待审批新申请错误地允许登录")
                check(pending_login.json()["error"]["message"] == "账户注册申请待审批，请等待或联系管理员处理！",
                      "待审批登录没有采用最新申请状态提示")
                await call(
                    client, "POST", f"/api/v1/users/registration-requests/{replacement_request['id']}/review", 200,
                    headers=BOOTSTRAP, json={"version": replacement_request["version"], "decision": "APPROVE", "scopes": ["tasks:write"]},
                )
                replacement_account = await database.users.find_one({"username": payload["username"], "deletedAt": None})
                check(replacement_account and replacement_account["id"] != first_account["id"],
                      "删除后同名审批复用了旧用户身份")
                check(replacement_account["scopes"] == ["tasks:write"], "删除后同名审批继承了旧权限")
                old_account = await database.users.find_one({"id": first_account["id"]})
                check(old_account and old_account.get("deletedAt") is not None, "旧账户历史被错误覆盖")
                replacement_login = await call(user_client, "POST", "/api/v1/auth/login", 200, headers=CSRF, json={
                    "username": payload["username"], "password": "replacement-password",
                })
                check(replacement_login.json()["user"]["id"] == replacement_account["id"],
                      "新密码登录没有返回新审批账户身份")
                old_password = await user_client.post("/api/v1/auth/login", headers=CSRF, json={
                    "username": payload["username"], "password": payload["password"],
                })
                check(old_password.status_code == 401, "删除前密码仍可登录新账户")

                # 审计写入属于同一事务；故障必须映射为 503 且不残留申请或用户名 claim。
                rollback_username = "rollback.registration"
                original_audit = app.state.repo.audit

                async def fail_audit(*_args, **_kwargs):
                    raise PyMongoError("injected registration audit failure")

                app.state.repo.audit = fail_audit
                try:
                    failed = await client.post("/api/v1/auth/registrations", headers=CSRF, json={
                        "displayName": "回滚申请", "username": rollback_username,
                        "password": "verify-password", "confirmPassword": "verify-password",
                    })
                finally:
                    app.state.repo.audit = original_audit
                check(failed.status_code == 503, f"审计失败未映射为 503: {failed.status_code}")
                check(await database.registration_requests.count_documents({"username": rollback_username}) == 0,
                      "审计失败后残留注册申请")
                check(await database.username_claims.count_documents({"_id": rollback_username}) == 0,
                      "审计失败后残留用户名 claim")

                # 公开申请和管理员直接建号并发争夺同名 claim，只允许一个成功。
                create_race_username = "create.race.registration"
                create_race_registration, create_race_account = await asyncio.gather(
                    registration_race_client.post("/api/v1/auth/registrations", headers=CSRF, json={
                        "displayName": "注册建号竞争", "username": create_race_username,
                        "password": "verify-password", "confirmPassword": "verify-password",
                    }),
                    client.post("/api/v1/users", headers=BOOTSTRAP, json={
                        "displayName": "管理员建号竞争", "username": create_race_username,
                        "password": "verify-password", "scopes": [],
                    }),
                )
                create_race_statuses = [create_race_registration.status_code, create_race_account.status_code]
                check(create_race_statuses.count(201) == 1 and create_race_statuses.count(409) == 1,
                      f"注册与管理员建号竞争状态异常: {create_race_statuses}")

                # 两个审批请求同时携带同一版本，CAS 只能创建一个账户并写入一次批准审计。
                review_race_submission = await call(
                    review_race_client, "POST", "/api/v1/auth/registrations", 201, headers=CSRF, json={
                        "displayName": "审批竞争", "username": "review.race.registration",
                        "password": "verify-password", "confirmPassword": "verify-password",
                    },
                )
                review_race_id = review_race_submission.json()["id"]
                review_race_request = await database.registration_requests.find_one({"id": review_race_id})
                check(review_race_request is not None, "审批竞争申请未写入数据库")
                review_race_responses = await asyncio.gather(*(
                    client.post(
                        f"/api/v1/users/registration-requests/{review_race_id}/review", headers=BOOTSTRAP,
                        json={"version": review_race_request["version"], "decision": "APPROVE"},
                    )
                    for _ in range(2)
                ))
                review_race_statuses = [response.status_code for response in review_race_responses]
                check(review_race_statuses.count(200) == 1 and review_race_statuses.count(409) == 1,
                      f"并发审批状态异常: {review_race_statuses}")
                check(await database.users.count_documents({
                    "username": "review.race.registration", "deletedAt": None,
                }) == 1, "并发审批创建的活动账户数量不是一")
                check(await database.audit.count_documents({
                    "action": "approve_registration", "targetId": review_race_id,
                }) == 1, "并发审批的批准审计数量不是一")

                # 批准阶段审计失败也须回滚账户和审批状态，保留待审批口令哈希及 registration claim。
                approval_rollback_submission = await call(
                    approval_rollback_client, "POST", "/api/v1/auth/registrations", 201, headers=CSRF, json={
                        "displayName": "审批回滚", "username": "approval.rollback.registration",
                        "password": "verify-password", "confirmPassword": "verify-password",
                    },
                )
                approval_rollback_id = approval_rollback_submission.json()["id"]
                before_failed_approval = await database.registration_requests.find_one({"id": approval_rollback_id})
                check(before_failed_approval and before_failed_approval.get("passwordHash"), "审批回滚申请未保留密码哈希")
                original_audit = app.state.repo.audit
                app.state.repo.audit = fail_audit
                try:
                    failed_approval = await client.post(
                        f"/api/v1/users/registration-requests/{approval_rollback_id}/review", headers=BOOTSTRAP,
                        json={"version": before_failed_approval["version"], "decision": "APPROVE"},
                    )
                finally:
                    app.state.repo.audit = original_audit
                check(failed_approval.status_code == 503, f"批准审计失败未映射为 503: {failed_approval.status_code}")
                after_failed_approval = await database.registration_requests.find_one({"id": approval_rollback_id})
                check(after_failed_approval and after_failed_approval["status"] == "PENDING", "批准审计失败后申请不再是 PENDING")
                check(after_failed_approval.get("passwordHash") == before_failed_approval["passwordHash"],
                      "批准审计失败后密码哈希未保留")
                check(await database.users.count_documents({"username": "approval.rollback.registration"}) == 0,
                      "批准审计失败后残留账户")
                check(await database.username_claims.count_documents({
                    "_id": "approval.rollback.registration", "ownerId": approval_rollback_id, "kind": "REGISTRATION",
                }) == 1, "批准审计失败后 registration claim 未保留")
                check(await database.audit.count_documents({
                    "action": "approve_registration", "targetId": approval_rollback_id,
                }) == 0, "批准审计失败后残留批准审计")

                # 额外记录使 explain 的默认分页计划具备实际排序和 limit 工作负载。
                timestamp = now()
                await database.registration_requests.insert_many([{
                    "id": f"verify-pending-{number:02d}", "status": "PENDING",
                    "displayName": f"索引申请 {number}", "username": f"index.pending.{number:02d}",
                    "passwordHash": None, "version": 1, "createdAt": timestamp,
                    "updatedAt": timestamp, "reviewedAt": None, "reviewedBy": None,
                    "reason": None, "permissionsExpiresOn": None, "scopes": [],
                } for number in range(32)])
                pending_stats = await explain_index(database, {
                    "find": "registration_requests", "filter": {"status": "PENDING"},
                    "sort": {"createdAt": -1, "id": -1}, "limit": 20,
                }, "registration_requests_status_created")
                all_stats = await explain_index(database, {
                    "find": "registration_requests", "filter": {},
                    "sort": {"createdAt": -1, "id": -1}, "limit": 20,
                }, "registration_requests_created")
                latest_login_username = "latest-login-index"
                await database.registration_requests.insert_many([{
                    "id": f"verify-latest-login-{number:02d}", "status": "REJECTED",
                    "displayName": f"最新登录索引 {number}", "username": latest_login_username,
                    "passwordHash": "unused", "version": 1, "createdAt": timestamp,
                    "updatedAt": timestamp, "reviewedAt": timestamp, "reviewedBy": "verify",
                    "reason": "索引验证", "permissionsExpiresOn": None, "scopes": [],
                } for number in range(32)])
                latest_login_stats = await explain_index(database, {
                    "find": "registration_requests", "filter": {"username": latest_login_username},
                    "sort": {"createdAt": -1, "id": -1}, "limit": 1,
                }, "registration_requests_latest_login")
                pending_username_stats = await explain_index(database, {
                    "find": "registration_requests", "filter": {"username": "index.pending.00", "status": "PENDING"},
                    "limit": 1,
                }, "registration_requests_pending_username_v1")
                check(approved.json()["status"] == "APPROVED", "首次审批未返回 APPROVED")
                print(json.dumps({
                    "passed": True,
                    "concurrentRegistration": {"created": statuses.count(201), "conflicts": statuses.count(409)},
                    "directCreate": direct.status_code,
                    "duplicateReview": repeated.status_code,
                    "loginMustChangePassword": login.json()["user"]["mustChangePassword"],
                    "auditRollback": failed.status_code,
                    "createRace": create_race_statuses,
                    "reviewRace": review_race_statuses,
                    "approvalAuditRollback": failed_approval.status_code,
                    "reapprovedAfterDeletion": replacement_account["id"] != first_account["id"],
                    "deletedSessionRejected": deleted_session.status_code,
                    "pendingLoginRejected": pending_login.status_code,
                    "replacementLoginNewIdentity": replacement_login.json()["user"]["id"] == replacement_account["id"],
                    "oldPasswordRejected": old_password.status_code,
                    "pendingExplain": pending_stats,
                    "allExplain": all_stats,
                    "latestLoginExplain": latest_login_stats,
                    "pendingUsernameExplain": pending_username_stats,
                }, ensure_ascii=False))
        finally:
            await mongo.drop_database(database_name)
            check(database_name not in await mongo.list_database_names(), "随机验证数据库未删除")
            await mongo.close()


if __name__ == "__main__":
    asyncio.run(main())
