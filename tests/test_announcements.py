"""公告发布可见性、最新弹窗合同、幂等已知及编辑竞争。"""
# ruff: noqa: F811

from base64 import b64encode
from datetime import timedelta
from uuid import uuid4

from camera_logs.common.database import now
from test_api import client  # noqa: F401


def create(client, title="公告", publish_at=None, body="## 标题\n正文"):
    response = client.post(
        "/api/v1/announcements",
        headers={"Idempotency-Key": uuid4().hex},
        json={"title": title, "body": body, "publishAt": publish_at},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_latest_known_does_not_fall_back_to_older_unread(client):
    old = create(client, "历史未读", (now() - timedelta(days=2)).isoformat())
    latest = create(client, "最新公告", (now() - timedelta(minutes=1)).isoformat())
    create(client, "未来公告", (now() + timedelta(days=1)).isoformat())
    create(client, "未发布草稿")
    response = client.get("/api/v1/announcements/latest").json()["item"]
    assert response["id"] == latest["id"] and not response["acknowledged"]
    for _ in range(2):
        assert client.post(f"/api/v1/announcements/{latest['id']}/acknowledge").status_code == 200
    response = client.get("/api/v1/announcements/latest").json()["item"]
    assert response["id"] == latest["id"] and response["acknowledged"]
    history = client.get("/api/v1/announcements").json()
    assert history["total"] == 2
    assert next(item for item in history["items"] if item["id"] == old["id"])["acknowledged"] is False
    assert client.get("/api/v1/announcements?manage=true").json()["total"] == 4


def test_history_uses_summary_without_body_and_bulk_acknowledgement_lookup(client, monkeypatch):
    """历史页只取摘要；当前页公告的已知状态必须一次查询，不能按行访问读取表。"""
    first = create(client, "第一条", (now() - timedelta(minutes=3)).isoformat())
    second = create(client, "第二条", (now() - timedelta(minutes=2)).isoformat())
    repo = client.app.state.repo
    client.portal.call(
        repo.db.announcement_reads.insert_one,
        {
            "userId": "bootstrap",
            "announcementId": first["id"],
            "acknowledgedAt": now(),
        },
    )
    reads = repo.db.announcement_reads
    original_find_one = reads.find_one

    async def reject_per_row_lookup(*args, **kwargs):
        raise AssertionError("历史列表不能逐条查询 announcement_reads")

    monkeypatch.setattr(reads, "find_one", reject_per_row_lookup)
    response = client.get("/api/v1/announcements")
    monkeypatch.setattr(reads, "find_one", original_find_one)
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert {item["id"] for item in items} == {first["id"], second["id"]}
    assert all("body" not in item for item in items)
    assert next(item for item in items if item["id"] == first["id"])["acknowledged"] is True


def test_scheduled_visibility_and_version_conflict(client):
    item = create(client, publish_at=(now() + timedelta(days=1)).isoformat())
    assert client.get("/api/v1/announcements/latest").json()["item"] is None
    assert client.post(f"/api/v1/announcements/{item['id']}/acknowledge").status_code == 404
    update = {
        "title": "发布",
        "body": "正文",
        "publishAt": (now() - timedelta(seconds=1)).isoformat(),
        "version": 1,
    }
    assert client.patch(f"/api/v1/announcements/{item['id']}", json=update).status_code == 200
    assert client.patch(f"/api/v1/announcements/{item['id']}", json=update).status_code == 409
    assert client.get("/api/v1/announcements/latest").json()["item"]["id"] == item["id"]


def test_publication_naive_time_uses_shanghai_wall_clock(client):
    """公告时间与全站 API 一致：省略时区时按上海墙钟时间解释。"""
    response = client.post(
        "/api/v1/announcements",
        headers={"Idempotency-Key": uuid4().hex},
        json={"title": "标题", "body": "正文", "publishAt": "2026-11-10T12:00:00"},
    )
    assert response.status_code == 201, response.text
    assert response.json()["publishAt"] == "2026-11-10T12:00:00+08:00"


def test_publication_body_limit_uses_one_million_characters(client):
    """正文上限按字符而非 UTF-8 字节数计；多字节中文仍可在边界内保存。"""
    accepted = create(client, "百万字符", body="中" * 600_001)
    assert accepted["body"] == "中" * 600_001
    rejected = client.post(
        "/api/v1/announcements",
        headers={"Idempotency-Key": uuid4().hex},
        json={"title": "超长", "body": "a" * 1_000_001, "publishAt": None},
    )
    assert rejected.status_code == 422


def test_announcement_image_upload_validates_signature_size_and_serves_bound_image(client):
    """图片独立存储，Base64 不得挤占公告 Markdown 字符上限。"""
    png = b"\x89PNG\r\n\x1a\n" + b"test-image"
    uploaded = client.post(
        "/api/v1/announcement-images",
        json={
            "data": b64encode(png).decode(),
            "mime": "image/png",
        },
    )
    assert uploaded.status_code == 201, uploaded.text
    image = uploaded.json()
    assert image["mime"] == "image/png" and image["size"] == len(png)
    assert image["url"] == f"/api/v1/announcement-images/{image['id']}"
    preview = client.get(image["url"])
    assert preview.status_code == 200 and preview.content == png
    assert preview.headers["content-type"] == "image/png"
    assert preview.headers["x-content-type-options"] == "nosniff"
    assert preview.headers["cache-control"] == "private, max-age=0"

    created = create(client, body=f"![配图]({image['url']})")
    stored = client.portal.call(client.app.state.repo.db.announcement_images.find_one, {"id": image["id"]})
    assert stored["refIds"] == [created["id"]] and "expiresAt" not in stored

    # 普通文本里的路径不是 Markdown 图片，不能借此永久占用未绑定上传。
    plain = client.post(
        "/api/v1/announcement-images",
        json={"data": b64encode(png).decode(), "mime": "image/png"},
    ).json()
    create(client, body=f"仅提及 {plain['url']}")
    unbound = client.portal.call(
        client.app.state.repo.db.announcement_images.find_one, {"id": plain["id"]}
    )
    assert unbound["refIds"] == [] and "expiresAt" in unbound

    bad_mime = client.post(
        "/api/v1/announcement-images",
        json={
            "data": b64encode(png).decode(),
            "mime": "image/jpeg",
        },
    )
    assert bad_mime.status_code == 422
    boundary = b"\x89PNG\r\n\x1a\n" + b"x" * (1_048_576 - 8)
    accepted = client.post(
        "/api/v1/announcement-images",
        json={"data": b64encode(boundary).decode(), "mime": "image/png"},
    )
    assert accepted.status_code == 201, accepted.text
    assert accepted.json()["size"] == 1_048_576
    assert client.get(accepted.json()["url"]).content == boundary
    too_large = client.post(
        "/api/v1/announcement-images",
        json={
            "data": b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * 1_048_569).decode(),
            "mime": "image/png",
        },
    )
    assert too_large.status_code == 422


def test_announcement_image_visibility_and_unbinding_restore_ttl(client):
    """普通用户不能探测草稿图片；移除最后引用后图片才重新进入 24 小时 TTL。"""
    png = b"\x89PNG\r\n\x1a\n" + b"private-image"
    image = client.post(
        "/api/v1/announcement-images",
        json={
            "data": b64encode(png).decode(),
            "mime": "image/png",
        },
    ).json()
    draft = create(client, body=f"![草稿]({image['url']})")
    repo = client.app.state.repo
    # 注入普通用户身份以证明读取授权由已发布公告而不是图片存在决定。
    client.portal.call(
        repo.db.users.insert_one,
        {
            "id": "ordinary",
            "username": "ordinary",
            "enabled": True,
            "deletedAt": None,
            "role": "USER",
            "isAdmin": False,
            "scopes": [],
            "authVersion": 1,
        },
    )
    token = "ordinary-token"
    from hashlib import sha256

    client.portal.call(
        repo.db.tokens.insert_one,
        {
            "id": "ordinary-token",
            "tokenHash": sha256(token.encode()).hexdigest(),
            "userId": "ordinary",
            "revoked": False,
        },
    )
    assert client.get(image["url"], headers={"Authorization": f"Bearer {token}"}).status_code == 404
    version = draft["version"]
    published = client.patch(
        f"/api/v1/announcements/{draft['id']}",
        json={
            "title": draft["title"],
            "body": f"![发布]({image['url']})",
            "publishAt": (now() - timedelta(seconds=1)).isoformat(),
            "version": version,
        },
    )
    assert published.status_code == 200, published.text
    assert client.get(image["url"], headers={"Authorization": f"Bearer {token}"}).status_code == 200
    removed = client.patch(
        f"/api/v1/announcements/{draft['id']}",
        json={
            "title": draft["title"],
            "body": "不再引用图片",
            "publishAt": (now() - timedelta(seconds=1)).isoformat(),
            "version": published.json()["version"],
        },
    )
    assert removed.status_code == 200
    stored = client.portal.call(repo.db.announcement_images.find_one, {"id": image["id"]})
    assert stored["refIds"] == [] and stored["expiresAt"].replace(tzinfo=now().tzinfo) > now()


def test_legacy_task_core_flag_does_not_break_task_listing(client):
    """旧任务上的资源级开关不泄露到严格任务合同，也不破坏登录初始加载。"""
    response = client.post(
        "/api/v1/tasks",
        json={
            "name": "公告回归任务",
            "protocol": "SSH",
            "ip": "127.0.0.1",
            "port": 22,
            "username": "root",
            "password": "secret",
            "resourceId": "fixture-device",
        },
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert response.status_code == 201, response.text
    identifier = response.json()["id"]
    client.portal.call(
        client.app.state.repo.db.tasks.update_one,
        {"id": identifier},
        {"$set": {"enableCoredumpMonitor": False}},
    )
    for path in ["/api/v1/tasks", f"/api/v1/tasks/{identifier}"]:
        result = client.get(path)
        assert result.status_code == 200, result.text
        assert "enableCoredumpMonitor" not in result.text
