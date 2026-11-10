"""平台使用手册的公开读取、管理员维护和资源安全合同。"""
# ruff: noqa: F811

from base64 import b64encode
from datetime import timedelta
from functools import partial
from hashlib import sha256
from uuid import uuid4

import pytest
from test_api import client  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\nmanual-image"


def manual(client, **overrides):
    """创建手册并返回运行时校验后的管理详情。"""
    payload = {
        "title": "平台使用手册", "format": "markdown", "filename": "guide.md",
        "body": "# 使用说明\n正文", "published": True, "assets": [],
    } | overrides
    response = client.post("/api/v1/admin/manuals", json=payload, headers={"Idempotency-Key": uuid4().hex})
    assert response.status_code == 201, response.text
    return response.json()


def test_public_manual_only_returns_published_summary_and_detail_without_login(client):
    published = manual(client)
    draft = manual(client, title="草稿", published=False)
    client.headers.pop("Authorization")
    listing = client.get("/api/v1/manuals")
    assert listing.status_code == 200, listing.text
    assert [{key: item[key] for key in ("id", "title", "format", "filename", "published", "version")}
            for item in listing.json()["items"]] == [{
                "id": published["id"], "title": "平台使用手册", "format": "markdown",
                "filename": "guide.md", "published": True, "version": 1,
            }]
    assert client.get(f"/api/v1/manuals/{published['id']}").json()["body"] == "# 使用说明\n正文"
    assert client.get(f"/api/v1/manuals/{draft['id']}").status_code == 404


def test_manual_assets_paths_and_html_content_are_safe(client):
    created = manual(client, format="html", filename="guide.html", body="<base href='https://bad/'><img src='img/图 片.png'>", assets=[{
        "path": "img/图 片.png", "mime": "image/png", "data": b64encode(PNG).decode(),
    }])
    client.headers.pop("Authorization")
    content = client.get(f"/api/v1/manuals/{created['id']}/content")
    assert content.status_code == 200
    assert content.headers["content-type"].startswith("text/html")
    assert "sandbox" in content.headers["content-security-policy"]
    # HTML 以 assets 下的虚拟文档 URL 原样返回；CSP base-uri self 阻断外部 base。
    assert content.url.path.endswith("/assets/__document__.html")
    asset = client.get(f"/api/v1/manuals/{created['id']}/assets/img/图%20片.png")
    assert asset.status_code == 200 and asset.content == PNG
    assert asset.headers["x-content-type-options"] == "nosniff"
    client.headers["Authorization"] = "Bearer test-admin-token"
    bad = client.post("/api/v1/admin/manuals", json={
        "title": "非法路径", "format": "markdown", "filename": "x.md", "body": "x", "published": False,
        "assets": [{"path": "../escape.png", "mime": "image/png", "data": b64encode(PNG).decode()}],
    }, headers={"Idempotency-Key": "invalid-asset"})
    assert bad.status_code == 422


def test_manual_write_requires_admin_and_uses_versioned_audit_mutation(client):
    client.headers["Authorization"] = "Bearer test-admin-token"
    created = manual(client, published=False)
    stale = client.put(f"/api/v1/admin/manuals/{created['id']}", json={
        "title": "更新", "format": "markdown", "filename": "guide.md", "body": "原样  ",
        "published": True, "assets": [], "version": 9,
    })
    assert stale.status_code == 409
    updated = client.put(f"/api/v1/admin/manuals/{created['id']}", json={
        "title": " 更新 ", "format": "markdown", "filename": "guide.md", "body": "原样  ",
        "published": True, "assets": [], "version": 1,
    })
    assert updated.status_code == 200 and updated.json()["title"] == "更新"
    assert updated.json()["body"] == "原样  "
    repo = client.app.state.repo
    assert client.portal.call(repo.db.audit.count_documents, {"action": "update_manual", "targetId": created["id"]}) == 1
    assert client.delete(f"/api/v1/admin/manuals/{created['id']}?version=2").status_code == 204
    assert client.portal.call(repo.db.manuals.count_documents, {"id": created["id"]}) == 0


def test_utf8_upload_hash_and_public_download_match_disk_metadata(client):
    """源文件只落受控目录，公开读取与登记的大小和 SHA-256 完全一致。"""
    payload = "# 中文手册\n保留 UTF-8 原始字节\n".encode()
    uploaded = client.post(
        "/api/v1/admin/manuals/uploads?filename=guide.md", content=payload,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert uploaded.status_code == 201, uploaded.text
    created = manual(client, body=None, uploadId=uploaded.json()["id"])
    client.headers.pop("Authorization")
    content = client.get(f"/api/v1/manuals/{created['id']}/content")
    assert content.status_code == 200 and content.content == payload
    repo = client.app.state.repo
    record = client.portal.call(repo.db.manual_files.find_one, {"id": uploaded.json()["id"]})
    assert (record["size"], record["sha256"], record["state"]) == (len(payload), sha256(payload).hexdigest(), "BOUND")


def test_replaced_assets_are_delayed_then_cas_cleaned_without_touching_bound_files(client):
    """替换和删除只登记旧对象，维护器到期后才删除对应磁盘文件。"""
    from camera_logs.common.database import now
    from camera_logs.manuals.storage import cleanup_manual_files, disk_path

    created = manual(client, assets=[{
        "path": "old.png", "mime": "image/png", "data": b64encode(PNG).decode(),
    }])
    replacement = client.put(f"/api/v1/admin/manuals/{created['id']}", json={
        "title": "替换", "format": "markdown", "filename": "guide.md", "body": "新版",
        "published": True, "version": 1, "assets": [{
            "path": "new.png", "mime": "image/png", "data": b64encode(PNG + b"new").decode(),
        }],
    })
    assert replacement.status_code == 200, replacement.text
    repo = client.app.state.repo
    # URL 不是文件 id；按管理员输入的展示文件名定位元数据，避免把内部 id 暴露进合同。
    old = client.portal.call(repo.db.manual_files.find_one, {"filename": "old.png"})
    assert old["state"] == "RELEASE_PENDING"
    active = client.portal.call(repo.db.manual_files.find_one, {"filename": "new.png"})
    assert active["state"] == "BOUND"
    removed = client.portal.call(partial(cleanup_manual_files, repo, timestamp=now() + timedelta(hours=25)))
    assert removed >= 2
    assert not disk_path(repo, old["relativePath"]).exists()
    assert disk_path(repo, active["relativePath"]).exists()


def test_expired_writing_lease_removes_only_registered_interrupted_upload_temp_file(client):
    """进程中断在 rename 前时，维护器用元数据 id 定向清理其临时文件。"""
    from camera_logs.common.database import now
    from camera_logs.manuals.storage import cleanup_manual_files, disk_path

    repo = client.app.state.repo
    record = {
        "id": "interrupted-upload", "relativePath": "objects/interrupted-upload/content",
        "kind": "SOURCE", "filename": "cut.md", "state": "WRITING", "createdBy": "bootstrap",
        "createdAt": now(), "writeLeaseUntil": now() - timedelta(seconds=1),
    }
    client.portal.call(repo.db.manual_files.insert_one, record)
    target = disk_path(repo, record["relativePath"])
    target.parent.mkdir(parents=True, exist_ok=True)
    target.with_name(".interrupted-upload.upload.tmp").write_bytes(b"partial")
    removed = client.portal.call(partial(cleanup_manual_files, repo, timestamp=now()))
    assert removed == 1
    assert not target.parent.exists()
    assert client.portal.call(repo.db.manual_files.find_one, {"id": record["id"]}) is None


def test_inline_body_lives_only_on_disk_and_admin_detail_reads_it_back(client):
    """在线正文与上传正文相同：Mongo 只保留文件引用，详情从受控磁盘读取。"""
    created = manual(client, body="# 磁盘正文\n不进入 Mongo")
    repo = client.app.state.repo
    stored = client.portal.call(repo.db.manuals.find_one, {"id": created["id"]})
    assert "body" not in stored
    detail = client.get(f"/api/v1/admin/manuals/{created['id']}")
    assert detail.status_code == 200 and detail.json()["body"] == "# 磁盘正文\n不进入 Mongo"


def test_uncertain_finish_does_not_delete_staged_file_that_may_be_bound(client, monkeypatch):
    """Mongo 写入已成功但客户端回执失败时，异常收尾不得删除已越过 WRITING 的文件。"""
    from camera_logs.manuals import storage

    repo = client.app.state.repo
    original = storage._finish_write

    async def committed_then_uncertain(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("模拟 Mongo 回执中断")

    monkeypatch.setattr(storage, "_finish_write", committed_then_uncertain)
    with pytest.raises(RuntimeError, match="回执"):
        client.portal.call(partial(storage.stage_bytes, repo, b"uncertain", kind="SOURCE", actor_id="bootstrap", filename="uncertain.md"))
    staged = client.portal.call(repo.db.manual_files.find_one, {"filename": "uncertain.md"})
    assert staged["state"] == "STAGED"
    assert storage.disk_path(repo, staged["relativePath"]).read_bytes() == b"uncertain"


def test_upload_rejects_invalid_utf8_and_short_bound_file_fails_before_streaming(client):
    """服务端不信任前端 UTF-8 校验，且元数据与磁盘长度不一致不能伪造完整下载。"""
    rejected = client.post(
        "/api/v1/admin/manuals/uploads?filename=invalid.md", content=b"\xff",
        headers={"Content-Type": "application/octet-stream"},
    )
    assert rejected.status_code == 422
    created = manual(client, body="完整正文")
    repo = client.app.state.repo
    stored = client.portal.call(repo.db.manuals.find_one, {"id": created["id"]})
    from camera_logs.manuals.storage import disk_path
    disk_path(repo, (client.portal.call(repo.db.manual_files.find_one, {"id": stored["sourceFileId"]}))["relativePath"]).write_bytes(b"short")
    client.headers.pop("Authorization")
    response = client.get(f"/api/v1/manuals/{created['id']}/content")
    assert response.status_code == 409


def test_create_manual_replays_same_idempotency_key_and_rejects_different_payload(client):
    """创建回执未知时相同键不重复生成手册或磁盘对象，不同请求不能借用旧键。"""
    payload = {"title": "幂等手册", "format": "markdown", "filename": "once.md", "body": "once", "published": False, "assets": []}
    headers = {"Idempotency-Key": "manual-create-once"}
    first = client.post("/api/v1/admin/manuals", json=payload, headers=headers)
    second = client.post("/api/v1/admin/manuals", json=payload, headers=headers)
    assert first.status_code == second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    changed = client.post("/api/v1/admin/manuals", json=payload | {"title": "不同请求"}, headers=headers)
    assert changed.status_code == 409
    repo = client.app.state.repo
    assert client.portal.call(repo.db.manuals.count_documents, {"title": "幂等手册"}) == 1


def test_bound_upload_can_be_reused_by_another_admin_editing_its_same_manual(client):
    """STAGED 仍归上传者，BOUND 则按手册归属而不是历史上传者判断。"""
    uploaded = client.post("/api/v1/admin/manuals/uploads?filename=shared.md", content=b"# shared", headers={"Content-Type": "application/octet-stream"})
    assert uploaded.status_code == 201
    created = manual(client, body=None, uploadId=uploaded.json()["id"])
    repo = client.app.state.repo
    # 模拟上传者与当前管理员不同，编辑仍只允许复用当前手册已经绑定的 sourceFileId。
    client.portal.call(repo.db.manual_files.update_one, {"id": uploaded.json()["id"]}, {"$set": {"createdBy": "other-admin"}})
    updated = client.put(f"/api/v1/admin/manuals/{created['id']}", json={
        "title": "另一管理员编辑", "format": "markdown", "filename": "shared.md",
        "body": None, "uploadId": uploaded.json()["id"], "published": False, "assets": [], "version": 1,
    })
    assert updated.status_code == 200, updated.text
