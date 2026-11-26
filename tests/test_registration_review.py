"""独立复核公开注册的授权、用户名重用和秘密不回传边界。"""

import json

import pytest
from test_user_auth import CSRF, change_initial_password, login
from test_user_auth import client as auth_client  # noqa: F401 - 仅在本模块复用认证专用夹具


@pytest.fixture
def client(request):
    """仅为本模块提供无初始会话的客户端，不覆盖全局API夹具。"""
    return request.getfixturevalue("auth_client")


def _registration_payload(username: str) -> dict[str, str]:
    return {
        "displayName": "注册复核用户",
        "username": username,
        "password": "registration-review-password",
        "confirmPassword": "registration-review-password",
    }


def _submit(client, username: str) -> dict:
    response = client.post("/api/v1/auth/registrations", json=_registration_payload(username), headers=CSRF)
    assert response.status_code == 201, response.text
    return response.json()


def _pending(client, identifier: str) -> dict:
    response = client.get("/api/v1/users/registration-requests?status=PENDING")
    assert response.status_code == 200, response.text
    return next(item for item in response.json()["items"] if item["id"] == identifier)


def _approve(client, identifier: str, version: int) -> dict:
    response = client.post(
        f"/api/v1/users/registration-requests/{identifier}/review",
        json={"version": version, "decision": "APPROVE", "scopes": []}, headers=CSRF,
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_public_registration_rejects_cross_site_source_and_never_returns_password_material(client):
    """公开入口仍受来源校验保护，收据、审批视图和审计均不携带口令或哈希。"""
    blocked = client.post(
        "/api/v1/auth/registrations", json=_registration_payload("origin-denied"),
        headers=CSRF | {"Origin": "https://untrusted.example"},
    )
    assert blocked.status_code == 403

    submitted = _submit(client, "secret-free-registration")
    assert set(submitted) == {"id", "status", "createdAt"}
    assert "registration-review-password" not in json.dumps(submitted, default=str)
    change_initial_password(client)
    request = _pending(client, submitted["id"])
    assert "password" not in json.dumps(request, default=str).lower()
    reviewed = _approve(client, submitted["id"], request["version"])
    assert "password" not in json.dumps(reviewed, default=str).lower()

    async def saved_documents():
        registration = await client.app.state.repo.db.registration_requests.find_one({"id": submitted["id"]})
        audit = [item async for item in client.app.state.repo.db.audit.find({"action": "approve_registration"})]
        return registration, audit

    registration, audit = client.portal.call(saved_documents)
    assert registration["passwordHash"] is None
    assert "registration-review-password" not in json.dumps(audit, default=str)
    assert "passwordHash" not in json.dumps(audit, default=str)


def test_approved_registration_reapply_requires_deletion_and_pending_blocks_admin_create(client):
    """活动账户占用用户名；删除后可重提，待审批仍阻断管理员建号。"""
    submitted = _submit(client, "approved-soft-deleted")
    change_initial_password(client)
    _approve(client, submitted["id"], _pending(client, submitted["id"])["version"])
    users = client.get("/api/v1/users")
    account = next(item for item in users.json()["items"] if item["username"] == "approved-soft-deleted")

    active_retry = client.post("/api/v1/auth/registrations", json=_registration_payload("approved-soft-deleted"), headers=CSRF)
    assert active_retry.status_code == 409, active_retry.text
    deleted = client.delete(f"/api/v1/users/{account['id']}?version={account['version']}", headers=CSRF)
    assert deleted.status_code == 204, deleted.text

    retry = client.post("/api/v1/auth/registrations", json=_registration_payload("approved-soft-deleted"), headers=CSRF)
    assert retry.status_code == 201, retry.text
    pending_admin_create = client.post("/api/v1/users", json={
        "username": "approved-soft-deleted", "displayName": "待审批冲突", "password": "pending-conflict-password",
    }, headers=CSRF)
    assert pending_admin_create.status_code == 409, pending_admin_create.text

    retry_pending = _pending(client, retry.json()["id"])
    rejected = client.post(
        f"/api/v1/users/registration-requests/{retry.json()['id']}/review",
        json={"version": retry_pending["version"], "decision": "REJECT", "reason": "改由管理员创建"}, headers=CSRF,
    )
    assert rejected.status_code == 200, rejected.text
    recreated = client.post("/api/v1/users", json={
        "username": "approved-soft-deleted", "displayName": "管理员重建", "password": "admin-recreated-password",
    }, headers=CSRF)
    assert recreated.status_code == 201, recreated.text
    assert recreated.json()["id"] != account["id"]
    assert "passwordHash" not in recreated.text
    assert "admin-recreated-password" not in recreated.text

    async def historical_identity():
        old_account = await client.app.state.repo.db.users.find_one({"id": account["id"]})
        first_request = await client.app.state.repo.db.registration_requests.find_one({"id": submitted["id"]})
        replacement_request = await client.app.state.repo.db.registration_requests.find_one({"id": retry.json()["id"]})
        return old_account, first_request, replacement_request

    old_account, first_request, replacement_request = client.portal.call(historical_identity)
    assert old_account["deletedAt"] is not None
    assert first_request["status"] == "APPROVED"
    assert replacement_request["status"] == "REJECTED"


def test_regular_and_expired_admin_cannot_review_registration(client):
    """审批须同时满足入口有效 admin scope 和事务内实时管理员复核。"""
    submitted = _submit(client, "review-authorization")
    change_initial_password(client)
    regular = client.post("/api/v1/users", json={
        "username": "review-regular", "displayName": "普通用户", "password": "regular-review-password",
    }, headers=CSRF)
    assert regular.status_code == 201, regular.text
    expired = client.post("/api/v1/users", json={
        "username": "review-expired-admin", "displayName": "过期管理员", "password": "expired-review-password",
        "role": "ADMIN", "permissionsExpiresOn": "2000-01-01",
    }, headers=CSRF)
    assert expired.status_code == 201, expired.text
    request = _pending(client, submitted["id"])
    review_url = f"/api/v1/users/registration-requests/{submitted['id']}/review"
    review_body = {"version": request["version"], "decision": "REJECT", "reason": "未经授权测试"}

    assert client.post("/api/v1/auth/logout", headers=CSRF).status_code == 204
    assert login(client, "review-regular", "regular-review-password").status_code == 200
    assert client.post("/api/v1/auth/password", json={
        "currentPassword": "regular-review-password", "newPassword": "regular-review-changed",
    }, headers=CSRF).status_code == 200
    assert client.post(review_url, json=review_body, headers=CSRF).status_code == 403

    assert client.post("/api/v1/auth/logout", headers=CSRF).status_code == 204
    assert login(client, "review-expired-admin", "expired-review-password").status_code == 200
    assert client.post("/api/v1/auth/password", json={
        "currentPassword": "expired-review-password", "newPassword": "expired-review-changed",
    }, headers=CSRF).status_code == 200
    assert client.post(review_url, json=review_body, headers=CSRF).status_code == 403

    async def registration_status():
        document = await client.app.state.repo.db.registration_requests.find_one({"id": submitted["id"]})
        return document["status"]

    assert client.portal.call(registration_status) == "PENDING"
