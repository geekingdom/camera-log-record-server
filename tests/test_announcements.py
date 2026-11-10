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
    assert stored["refIds"] == [created["id"]] and "data" not in stored
    assert stored["fileId"]

    # 普通文本里的路径不是 Markdown 图片，不能借此永久占用未绑定上传。
    plain = client.post(
        "/api/v1/announcement-images",
        json={"data": b64encode(png).decode(), "mime": "image/png"},
    ).json()
    create(client, body=f"仅提及 {plain['url']}")
    unbound = client.portal.call(
        client.app.state.repo.db.announcement_images.find_one, {"id": plain["id"]}
    )
    assert unbound["refIds"] == [] and unbound["state"] == "UNBOUND" and "cleanupAfter" in unbound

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


def test_announcement_body_and_image_are_kept_as_disk_references(client, tmp_path, monkeypatch):
    """详情和图片接口保持合同，但 MongoDB 不保留正文或二进制图片。"""
    repo = client.app.state.repo
    monkeypatch.setattr(type(repo.settings), "announcement_storage_root", property(lambda _settings: tmp_path))
    png = b"\x89PNG\r\n\x1a\n" + b"on-disk"
    image = client.post("/api/v1/announcement-images", json={"data": b64encode(png).decode(), "mime": "image/png"}).json()
    created = create(client, body=f"# 磁盘正文\n![图]({image['url']})")
    stored = client.portal.call(repo.db.announcements.find_one, {"id": created["id"]})
    picture = client.portal.call(repo.db.announcement_images.find_one, {"id": image["id"]})
    body_file = client.portal.call(repo.db.announcement_files.find_one, {"id": stored["bodyFile"]["id"]})
    image_file = client.portal.call(repo.db.announcement_files.find_one, {"id": picture["fileId"]})
    assert "body" not in stored and body_file["relativePath"].startswith("bodies/")
    assert "data" not in picture and image_file["relativePath"].startswith("images/")
    assert (tmp_path / body_file["relativePath"]).read_text() == created["body"]
    assert (tmp_path / image_file["relativePath"]).read_bytes() == png
    assert client.get(f"/api/v1/announcements/{created['id']}").json()["body"] == created["body"]
    assert client.get(image["url"]).content == png


def test_legacy_announcement_content_reads_and_migrates_with_compare_and_set(client, tmp_path, monkeypatch):
    """旧 Mongo 正文和图片可读；迁移只有成功引用磁盘对象后才清除旧字段。"""
    from camera_logs.announcements import storage

    repo = client.app.state.repo
    monkeypatch.setattr(type(repo.settings), "announcement_storage_root", property(lambda _settings: tmp_path))
    async def direct_transaction(_repo, callback):
        return await callback(None)

    monkeypatch.setattr(storage, "mutation_transaction", direct_transaction)
    item = create(client, body="旧正文")
    client.portal.call(repo.db.announcements.update_one, {"id": item["id"]}, {"$unset": {"bodyFile": ""}, "$set": {"body": "旧正文"}})
    assert client.get(f"/api/v1/announcements/{item['id']}").json()["body"] == "旧正文"
    moved = client.portal.call(lambda: storage.migrate_legacy_announcements(repo, limit=10))
    assert moved["bodies"] == 1
    stored = client.portal.call(repo.db.announcements.find_one, {"id": item["id"]})
    file_record = client.portal.call(repo.db.announcement_files.find_one, {"id": stored["bodyFile"]["id"]})
    assert "body" not in stored and (tmp_path / file_record["relativePath"]).read_text() == "旧正文"


def test_staged_file_cannot_be_collected_before_binding_and_old_body_is_released(client, tmp_path, monkeypatch):
    """维护器只领取登记且过期的状态；绑定与替换均不依赖目录扫描。"""
    from camera_logs.announcements import storage

    repo = client.app.state.repo
    monkeypatch.setattr(type(repo.settings), "announcement_storage_root", property(lambda _settings: tmp_path))

    async def direct_transaction(_repo, callback):
        return await callback(None)

    monkeypatch.setattr(storage, "mutation_transaction", direct_transaction)
    staged = client.portal.call(lambda: storage.stage_body(repo, "待绑定", version=1))
    client.portal.call(lambda: storage.maintain_announcement_storage(repo, limit=10))
    record = client.portal.call(repo.db.announcement_files.find_one, {"id": staged["id"]})
    assert record["state"] == "STAGED" and (tmp_path / record["relativePath"]).exists()
    client.portal.call(lambda: storage.bind_file(repo, staged["id"], owner_type="ANNOUNCEMENT", owner_id="owner", session=None))
    client.portal.call(lambda: storage.maintain_announcement_storage(repo, limit=10))
    assert client.portal.call(repo.db.announcement_files.find_one, {"id": staged["id"]})["state"] == "BOUND"

    item = create(client, body="第一版")
    original = client.portal.call(repo.db.announcements.find_one, {"id": item["id"]})["bodyFile"]["id"]
    changed = client.patch(f"/api/v1/announcements/{item['id']}", json={"title": item["title"], "body": "第二版", "publishAt": None, "version": 1})
    assert changed.status_code == 200, changed.text
    old_file = client.portal.call(repo.db.announcement_files.find_one, {"id": original})
    current = client.portal.call(repo.db.announcements.find_one, {"id": item["id"]})
    assert old_file["state"] == "RELEASE_PENDING" and current["bodyFile"]["id"] != original


def test_expired_staged_file_is_recovered_without_directory_scan(client, tmp_path, monkeypatch):
    """失败或取消留下的 STAGED 对象到期后由其元数据记录定向清理。"""
    from camera_logs.announcements import storage

    repo = client.app.state.repo
    monkeypatch.setattr(type(repo.settings), "announcement_storage_root", property(lambda _settings: tmp_path))
    staged = client.portal.call(lambda: storage.stage_body(repo, "取消", version=1))
    record = client.portal.call(repo.db.announcement_files.find_one, {"id": staged["id"]})
    path = tmp_path / record["relativePath"]
    temporary = path.with_name(f".{record['id']}.tmp")
    path.replace(temporary)
    client.portal.call(repo.db.announcement_files.update_one, {"id": staged["id"]}, {"$set": {"cleanupAfter": now() - timedelta(seconds=1)}})

    async def direct_transaction(_repo, callback):
        return await callback(None)

    monkeypatch.setattr(storage, "mutation_transaction", direct_transaction)
    outcome = client.portal.call(lambda: storage.maintain_announcement_storage(repo, limit=10))
    assert outcome["files"] == 1 and not path.exists() and not temporary.exists()
    assert client.portal.call(repo.db.announcement_files.find_one, {"id": staged["id"]}) is None


def test_legacy_referenced_image_migrates_to_bound_and_is_not_reclaimed(client, tmp_path, monkeypatch):
    """迁移保留已有 refIds，不能把已发布公告的旧图片误标为可清理。"""
    from camera_logs.announcements import storage

    repo = client.app.state.repo
    monkeypatch.setattr(type(repo.settings), "announcement_storage_root", property(lambda _settings: tmp_path))
    legacy_id = "a" * 32
    client.portal.call(repo.db.announcement_images.insert_one, {"id": legacy_id, "data": b"legacy", "mime": "image/png", "size": 6, "refIds": ["published"]})

    async def direct_transaction(_repo, callback):
        return await callback(None)

    monkeypatch.setattr(storage, "mutation_transaction", direct_transaction)
    assert client.portal.call(lambda: storage.migrate_legacy_announcements(repo, limit=10))["images"] == 1
    image = client.portal.call(repo.db.announcement_images.find_one, {"id": legacy_id})
    assert image["state"] == "BOUND" and "cleanupAfter" not in image
    assert client.portal.call(lambda: storage.maintain_announcement_storage(repo, limit=10))["images"] == 0
    assert client.portal.call(repo.db.announcement_images.find_one, {"id": legacy_id}) is not None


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
    assert stored["refIds"] == [] and stored["state"] == "UNBOUND"
    assert stored["cleanupAfter"].replace(tzinfo=now().tzinfo) > now()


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
