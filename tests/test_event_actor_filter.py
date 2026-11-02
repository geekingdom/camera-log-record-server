"""操作者与来源IP筛选在分页前匹配展示名、用户名和历史身份。"""

from datetime import UTC, datetime, timedelta

import pytest

pytest_plugins = ("test_api",)


@pytest.mark.parametrize("endpoint,collection", [("audit-events", "audit"), ("request-events", "request_events")])
@pytest.mark.parametrize("keyword", ["张三", "zhangsan", "192.0.2.7", "historical-user"])
def test_actor_or_ip_matches_before_pagination(client, endpoint, collection, keyword):
    """删除用户的历史事件仍可按名字找到；分页计数采用完全相同查询。"""
    repo = client.app.state.repo
    stamp = datetime.now(UTC)
    client.portal.call(repo.db.users.insert_one, {
        "id": "historical-user", "username": "zhangsan", "displayName": "张三", "deletedAt": stamp,
    })
    client.portal.call(repo.db[collection].insert_many, [
        {"id": "matching", "actor": "historical-user", "clientIp": "192.0.2.7", "createdAt": stamp,
         "action": "edit_task", "method": "POST", "route": "/api/v1/tasks", "httpStatus": 200},
        {"id": "other", "actor": "someone", "clientIp": "198.51.100.9", "createdAt": stamp + timedelta(seconds=1),
         "action": "edit_task", "method": "POST", "route": "/api/v1/tasks", "httpStatus": 200},
    ])
    response = client.get(f"/api/v1/{endpoint}", params={"actorOrIp": keyword, "pageSize": 1})
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["id"] == "matching"
    cursor = client.get(f"/api/v1/{endpoint}", params={"actorOrIp": keyword, "cursor": "", "includeTotal": "true"})
    assert cursor.status_code == 200, cursor.text
    assert cursor.json()["total"] == 1
    assert [item["id"] for item in cursor.json()["items"]] == ["matching"]


@pytest.mark.parametrize("endpoint,collection", [("audit-events", "audit"), ("request-events", "request_events")])
def test_actor_or_ip_is_literal_and_combines_existing_filters(client, endpoint, collection):
    """正则元字符只能字面匹配，综合来源条件不能覆盖原有结果和请求编号。"""
    repo = client.app.state.repo
    client.portal.call(repo.db[collection].insert_many, [
        {"id": "literal", "actor": "user.*", "clientIp": "192.0.2.7", "createdAt": datetime.now(UTC),
         "action": "edit_task", "requestId": "chosen", "outcome": "FAILED"},
        {"id": "other", "actor": "user-a", "clientIp": "192.0.2.7", "createdAt": datetime.now(UTC),
         "action": "edit_task", "requestId": "other", "outcome": "SUCCEEDED"},
    ])
    response = client.get(f"/api/v1/{endpoint}", params={"actorOrIp": ".*"})
    assert response.status_code == 200, response.text
    assert [item["id"] for item in response.json()["items"]] == ["literal"]
    response = client.get(f"/api/v1/{endpoint}", params={"actorOrIp": "192.0.2.7", "requestId": "chosen"})
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["id"] == "literal"


@pytest.mark.parametrize("endpoint", ["audit-events", "request-events"])
def test_actor_or_ip_blank_and_directory_bound(client, endpoint, monkeypatch):
    """空白不解析目录，过宽名称明确拒绝，避免静默截断历史事件。"""
    from camera_logs.administration import event_actor_filter

    monkeypatch.setattr(event_actor_filter, "ACTOR_MATCH_LIMIT", 1)
    repo = client.app.state.repo
    client.portal.call(repo.db.users.insert_many, [
        {"id": "limit-a", "username": "limit-a", "displayName": "同名甲"},
        {"id": "limit-b", "username": "limit-b", "displayName": "同名乙"},
    ])
    assert client.get(f"/api/v1/{endpoint}", params={"actorOrIp": "  "}).status_code == 200
    response = client.get(f"/api/v1/{endpoint}", params={"actorOrIp": "同名"})
    assert response.status_code == 422
    assert "更完整" in response.text
