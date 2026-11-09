"""注册申请在登录入口的受限状态提示。

仅在当前没有有效账户时检查申请，避免历史申请覆盖正常账号认证。只允许
最新申请的密码哈希验证成功后提示待审批或拒绝状态；无哈希的历史拒绝记录
仅在没有同名软删账户时保留既有兼容提示，避免旧身份与新申请混淆。
"""

from __future__ import annotations

from camera_logs.users.passwords import password_work, verify_password

PENDING_MESSAGE = "账户注册申请待审批，请等待或联系管理员处理！"
REJECTED_MESSAGE = "账户注册申请已被拒绝。您可重新注册或联系管理员。"


def rejected_message(reason: str | None) -> str:
    """组成拒绝提示；审批说明来自管理员受限字段，不含凭据或内部标识。"""
    if reason and reason.strip():
        return f"账户注册申请已被拒绝，原因：{reason.strip()}。您可重新注册或联系管理员。"
    return REJECTED_MESSAGE


async def matching_registration_login_message(repo, username: str, password: str) -> str | None:
    """返回可安全提示的最新申请状态，不能据此认证或签发会话。

    同名申请先按 createdAt、id 倒序取全状态最新一条，避免已批准申请软删后
    回退到旧拒绝记录。调用方已先处理活动账户；软删账户不影响有密码哈希的
    新申请匹配。无哈希的旧拒绝记录仅在不存在同名软删账户时维持兼容提示。
"""
    request = await repo.db.registration_requests.find_one(
        {"username": username},
        sort=[("createdAt", -1), ("id", -1)],
    )
    if request is None or request["status"] not in {"PENDING", "REJECTED"}:
        return None

    password_hash = request.get("passwordHash")
    if password_hash:
        if not await password_work(repo, verify_password, password, password_hash):
            return None
    elif request["status"] == "REJECTED":
        deleted_account = await repo.db.users.find_one({"username": username, "deletedAt": {"$ne": None}})
        if deleted_account is not None:
            return None
    else:
        return None

    if request["status"] == "PENDING":
        return PENDING_MESSAGE
    return rejected_message(request.get("reason"))
