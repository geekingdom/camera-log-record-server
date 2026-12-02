"""小时目录验证：混合状态顺序无关，上海日期边界及跨任务权限保持隔离。"""
# ruff: noqa: F811 - pytest 按名称注入复用的 client fixture。
from itertools import permutations

from camera_logs.logs.hour_catalog import summarize_hours
from test_api import client  # noqa: F401


def test_mixed_fragment_status_is_order_independent():
    files = [{"id": str(i), "hour": "2026-09-08T00:00:00+00:00", "status": state, "bytes": 10}
             for i, state in enumerate(["OPEN", "READY", "DELETING"])]
    for order in permutations(files):
        hour = summarize_hours(order)[0]
        assert hour["status"] == "UNAVAILABLE"
        assert hour["integrity"] == "UNAVAILABLE"
        assert hour["fragmentCount"] == 3 and hour["unavailableCount"] == 1
        assert hour["bytes"] == 30
    assert summarize_hours(files[:2])[0]["integrity"] == "OPEN"
    assert summarize_hours([files[1]])[0]["integrity"] == "UNVERIFIED"
    assert summarize_hours([files[1] | {"sha256": "a" * 64}])[0]["integrity"] == "VERIFIED"


def test_shared_hour_archive_size_counted_once_per_node():
    files = [{"id": str(i), "hour": "2026-09-08T00:00:00+00:00", "status": "READY",
              "bytes": 10, "archiveBytes": 100 + i, "archiveGroupId": "shared", "nodeId": "n1"}
             for i in range(3)]
    hour = summarize_hours(files)[0]
    assert hour["bytes"] == 30
    assert hour["archiveBytes"] == 102
    assert summarize_hours(files + [files[0] | {"nodeId": "n2"}])[0]["archiveBytes"] == 202


def test_recovered_sessions_keep_hour_part_order():
    files = [{"id": str(part), "hour": "2026-09-08T00:00:00+00:00", "status": "READY",
              "nodeId": "node", "taskId": "task", "segmentNumber": part,
              "firstSequence": sequence, "sessionId": session}
             for part, sequence, session in [(1, 1, "old"), (2, 50, "old"), (3, 1, "new")]]
    for order in permutations(files):
        assert [f["id"] for f in summarize_hours(order)[0]["files"]] == ["1", "2", "3"]


def test_node_migration_merge_preserves_local_order_despite_clock_rollback():
    files = [{"id": identifier, "hour": "2026-09-08T00:00:00+00:00", "status": "READY",
              "nodeId": node, "taskId": "task", "segmentNumber": part,
              "firstReceivedAt": f"2026-09-08T00:{minute:02d}:00+00:00"}
             for identifier, node, part, minute in [
                 ("a1", "a", 1, 1), ("b1", "b", 1, 2), ("a2", "a", 2, 3), ("a3", "a", 3, 0)]]
    for order in permutations(files):
        assert [f["id"] for f in summarize_hours(order)[0]["files"]] == ["a1", "b1", "a2", "a3"]


def test_legacy_sessions_merge_with_new_hour_parts_by_received_time():
    files = [{"id": identifier, "hour": "2026-09-08T00:00:00+00:00", "status": "READY",
              "taskId": "task", "nodeId": "node", "sessionId": session,
              "segmentNumber": part, "firstSequence": sequence,
              "firstReceivedAt": f"2026-09-08T00:{minute:02d}:00+00:00"}
             for identifier, session, part, sequence, minute in [
                 ("old1", "old", 0, 100, 1), ("old2", "old", 0, 200, 0),
                 ("other", "other", 0, 1, 2), ("new", "new", 1, 1, 3)]]
    for order in permutations(files):
        assert [f["id"] for f in summarize_hours(order)[0]["files"]] == ["old1", "old2", "other", "new"]


def test_hour_date_filter_uses_shanghai_day_and_keeps_pagination(client):
    task = client.post("/api/v1/tasks", headers={"Idempotency-Key": "hours"}, json={
        "name": "hours", "protocol": "TELNET_SERIAL", "ip": "127.0.0.1", "port": 9090,
        "resourceId": "fixture-device"}).json()
    for i, hour in enumerate(["2026-09-07T15:00:00+00:00", "2026-09-07T16:00:00+00:00", "2026-09-08T15:00:00+00:00", "2026-09-08T16:00:00+00:00"]):
        client.portal.call(client.app.state.repo.db.files.insert_one, {
            "id": str(i), "taskId": task["id"], "hour": hour, "status": "OPEN", "bytes": 10})
    path = f'/api/v1/tasks/{task["id"]}/log-hours'
    result = client.get(path, params={"date": "2026-09-08", "pageSize": 1, "page": 2})
    assert result.status_code == 200
    assert result.json()["total"] == 2
    assert result.json()["items"][0]["hour"] == "2026-09-08T00:00:00+08:00"
    assert result.json()["items"][0]["hourId"] == "2026-09-07T16:00:00+00:00"
    assert client.get(path, params={"date": "bad"}).status_code == 422


def test_log_hours_groups_sorts_and_pages_in_mongo_without_catalog_scan(client, monkeypatch):
    """目录分页必须在数据库按小时完成，应用层只接收当前页的片段。"""
    task = client.post("/api/v1/tasks", headers={"Idempotency-Key": "hour-paging"}, json={
        "name": "hour paging", "protocol": "TELNET_SERIAL", "ip": "127.0.0.1", "port": 9090,
        "resourceId": "fixture-device"}).json()
    for index in range(12):
        client.portal.call(client.app.state.repo.db.files.insert_one, {
            "id": f"hour-{index}", "taskId": task["id"],
            "hour": f"2026-09-08T{index:02d}:00:00+00:00", "status": "READY", "bytes": index + 1,
        })

    files, captured = client.app.state.repo.db.files, []
    collection_type = type(files)
    original_aggregate, original_find = collection_type.aggregate, collection_type.find

    def aggregate(self, pipeline, *args, **kwargs):
        if self.name == "files":
            captured.append(pipeline)
        return original_aggregate(self, pipeline, *args, **kwargs)

    def forbidden_find(self, *args, **kwargs):
        if self.name == "files":
            assert args and "$and" in args[0], "必须限定分页后的小时范围"
            assert len(args[0]["$and"][1]["hour"]["$in"]) <= 3
        return original_find(self, *args, **kwargs)

    monkeypatch.setattr(collection_type, "aggregate", aggregate)
    monkeypatch.setattr(collection_type, "find", forbidden_find)
    response = client.get(f'/api/v1/tasks/{task["id"]}/log-hours', params={"page": 2, "pageSize": 3})

    assert response.status_code == 200, response.text
    assert response.json()["total"] == 12
    assert [item["hourId"] for item in response.json()["items"]] == [
        "2026-09-08T08:00:00+00:00", "2026-09-08T07:00:00+00:00", "2026-09-08T06:00:00+00:00",
    ]
    assert captured == [[
        {"$match": {"taskId": task["id"], "status": {"$ne": "DELETED"}}},
        {"$group": {"_id": "$hour"}},
        {"$sort": {"_id": -1}},
        {"$facet": {"items": [{"$skip": 3}, {"$limit": 3}], "total": [{"$count": "value"}]}},
    ]]


def test_log_days_month_uses_shanghai_boundaries_and_only_effective_files(client):
    """按月目录只返回上海自然日，排除删除和没有任何字节的片段。"""
    task = client.post("/api/v1/tasks", headers={"Idempotency-Key": "log-days"}, json={
        "name": "log days", "protocol": "TELNET_SERIAL", "ip": "127.0.0.1", "port": 9090,
        "resourceId": "fixture-device"}).json()
    files = [
        ("last-january", "2026-01-31T15:00:00+00:00", "OPEN", 1),
        ("first-february", "2026-01-31T16:00:00+00:00", "READY", 2),
        ("last-february", "2026-02-28T15:00:00+00:00", "READY", 3),
        ("first-march", "2026-02-28T16:00:00+00:00", "OPEN", 4),
        ("deleted", "2026-02-01T00:00:00+00:00", "DELETED", 5),
        ("deleting", "2026-02-01T00:00:00+00:00", "DELETING", 5),
        ("unavailable", "2026-02-01T00:00:00+00:00", "UNAVAILABLE", 5),
        ("empty-open", "2026-02-01T01:00:00+00:00", "OPEN", 0),
        ("empty-ready", "2026-02-01T02:00:00+00:00", "READY", 0),
        ("same-day", "2026-02-01T03:00:00+00:00", "OPEN", 1),
    ]
    for identifier, hour, status, size in files:
        client.portal.call(client.app.state.repo.db.files.insert_one, {
            "id": identifier, "taskId": task["id"], "hour": hour, "status": status, "bytes": size,
            "path": "/must-not-be-returned"})
    client.portal.call(client.app.state.repo.db.files.insert_one, {
        "id": "other-task", "taskId": "other-task", "hour": "2026-02-02T00:00:00+00:00",
        "status": "READY", "bytes": 5})

    path = f'/api/v1/tasks/{task["id"]}/log-days'
    assert client.get(path, params={"month": "2026-01"}).json() == {"days": ["2026-01-31"]}
    assert client.get(path, params={"month": "2026-02"}).json() == {"days": ["2026-02-01", "2026-02-28"]}
    assert client.get(path, params={"month": "2026-13"}).status_code == 422
    assert client.get(path, params={"month": "0000-01"}).status_code == 422
    assert client.get(path, params={"month": "0001-01"}).status_code == 422
    assert client.get(path, params={"month": "9999-12"}).status_code == 422
    assert client.get(path).status_code == 422
    assert client.get("/api/v1/tasks/missing/log-days", params={"month": "2026-02"}).status_code == 404


def test_hour_display_parts_are_unique_across_nodes_without_rewriting_source():
    """各节点都从1开始时，对外按小时合并顺序编号，物理成员与目录原编号不变。"""
    files = [{"id": identifier, "taskId": "task", "hour": "2026-12-02T01:00:00+00:00",
              "nodeId": node, "segmentNumber": part, "status": "READY", "bytes": 4,
              "archiveMember": f"设备-192.0.2.1-2026120209{minute:02d}00-2026120209{minute:02d}59-part-{part:06d}.log",
              "firstReceivedAt": f"2026-12-02T01:{minute:02d}:00+00:00"}
             for identifier, node, part, minute in [("a1", "a", 1, 1), ("b1", "b", 1, 2), ("a2", "a", 2, 3)]]
    originals = [file.copy() for file in files]
    for order in permutations(files):
        result = summarize_hours(order)[0]["files"]
        assert [file["id"] for file in result] == ["a1", "b1", "a2"]
        assert [file["hourPartNumber"] for file in result] == [1, 2, 3]
        for number, (file, original) in enumerate(zip(result, originals, strict=True), 1):
            assert file["displayFileName"].endswith(f"-part-{number:06d}.log")
            assert file["archiveMember"] == original["archiveMember"]
            assert file["segmentNumber"] == original["segmentNumber"]
    assert files == originals


def test_hour_display_parts_reset_per_hour_and_open_uses_received_range():
    files = [{"id": str(index), "taskId": "task", "nodeId": "a", "segmentNumber": 9, "status": "OPEN",
              "hour": f"2026-12-02T0{index}:00:00+00:00",
              "rawFileName": "设备-192.0.2.1-20261202090000-20261202100000-part-000009.log",
              "firstReceivedAt": "2026-12-02T01:02:03+00:00", "lastReceivedAt": "2026-12-02T01:04:05+00:00"}
             for index in (1, 2)]
    for hour in summarize_hours(files):
        file = hour["files"][0]
        assert file["hourPartNumber"] == 1
        assert file["displayFileName"] == "设备-192.0.2.1-20261202090203-20261202090405-part-000001.log"


def test_file_lookup_uses_same_hour_number_as_paginated_catalog(client):
    """检索从未加载小时跳转详情时也展示统一号，并保持实际tar成员名不变。"""
    task = client.post("/api/v1/tasks", headers={"Idempotency-Key": "numbered-hours"}, json={
        "name": "numbered", "protocol": "TELNET_SERIAL", "ip": "127.0.0.1", "port": 9090,
        "resourceId": "fixture-device"}).json()
    for number in (1, 2):
        client.portal.call(client.app.state.repo.db.files.insert_one, {
            "id": f"numbered-{number}", "taskId": task["id"], "hour": "2026-12-02T01:00:00+00:00",
            "nodeId": str(number), "status": "READY", "bytes": 10, "segmentNumber": 1,
            "firstReceivedAt": f"2026-12-02T01:0{number}:00+00:00", "archiveMember": "original-part-000001.log",
        })
    catalog = client.get(f'/api/v1/tasks/{task["id"]}/log-hours').json()["items"][0]["files"]
    response = client.get("/api/v1/log-files/numbered-2")
    assert response.status_code == 200, response.text
    assert response.json()["hourPartNumber"] == 2
    assert response.json()["displayFileName"] == catalog[1]["displayFileName"] == "original-part-000002.log"
    assert response.json()["archiveMember"] == "original-part-000001.log"
