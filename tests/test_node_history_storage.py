"""节点历史与多目录存储压力的回归覆盖。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from camera_logs.common.presentation_time import SHANGHAI
from camera_logs.node.history import (
    HISTORY_CLEANUP_BATCH_SIZE,
    MAX_POINTS,
    RETENTION,
    aggregate_pipeline,
    cleanup_expired,
    snapshot,
)
from camera_logs.node.telemetry import TelemetrySampler

pytest_plugins = ("test_api",)


def test_storage_sampling_deduplicates_same_filesystem_and_keeps_roles(tmp_path, monkeypatch):
    """同盘配置目录只产生一个测量点，下载目录仍独立标记用途。"""
    usage = SimpleNamespace(total=100, used=91, free=9)
    monkeypatch.setattr("camera_logs.node.telemetry.shutil.disk_usage", lambda _: usage)
    sampler = TelemetrySampler(storage_paths={"log": tmp_path, "archiveScratch": tmp_path,
                                              "downloadTemp": tmp_path / "downloads"})
    # 缺失下载目录会在有界采样线程中创建，再按实际文件系统归并。
    storage = sampler._storage()
    known = next(item for item in storage if item["status"] == "OK")
    assert set(known["roles"]) == {"log", "archiveScratch", "downloadTemp"}
    assert known["percent"] == 91


def test_history_snapshot_keeps_offline_and_does_not_forge_measurements():
    """离线状态必须存档，未上报遥测值保持缺失而不是零。"""
    stamp = datetime.now(UTC)
    item = snapshot({"id": "node-a", "heartbeat": stamp.replace(year=2000), "activeTasks": 8,
                     "writeLatencyMs": 99, "diskPercent": 91, "storage": [{"roles": ["downloadOutput"], "percent": 99}], "telemetry": {"cpuPercent": 77, "memoryPercent": 66}}, stamp)
    assert item["storage"] == []
    assert item["online"] is False
    assert item["health"] == "OFFLINE"
    assert item["cpuPercent"] is None and item["diskPercent"] is None and item["activeTasks"] is None


def test_history_snapshot_expiry_is_fixed_to_the_minute_bucket():
    """同一分钟内的重试不能把原本到期的历史桶延长到第八天以后。"""
    stamp = datetime(2026, 11, 9, 1, 2, 59, tzinfo=UTC)
    item = snapshot({"id": "node-a", "heartbeat": stamp}, stamp)
    assert item["bucket"] == datetime(2026, 11, 9, 1, 2, tzinfo=UTC)
    assert item["expiresAt"] == item["bucket"] + RETENTION


def test_history_cleanup_runs_once_per_shanghai_day_with_a_lease(client):
    """物理清理只删到期项；同日第二实例不重复删除，当前七天内桶保持可查。"""
    # 夹具仍保留旧 TTL 索引；用未来基准验证应用层清理，避免 MongoMock 先代替它删除。
    reference = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(days=10)
    repo = client.app.state.repo
    client.portal.call(repo.db.node_runtime_history.insert_many, [
        {"nodeId": "old", "bucket": reference - RETENTION - timedelta(minutes=1), "expiresAt": reference - timedelta(minutes=1)},
        {"nodeId": "current", "bucket": reference - RETENTION + timedelta(minutes=1), "expiresAt": reference + timedelta(minutes=1)},
    ])
    first = client.portal.call(lambda: cleanup_expired(repo, reference=reference))
    second = client.portal.call(lambda: cleanup_expired(repo, reference=reference + timedelta(minutes=1)))
    assert first == {"leased": True, "removed": 1, "completed": True}
    assert second == {"leased": False, "removed": 0, "completed": False}
    assert client.portal.call(repo.db.node_runtime_history.find_one, {"nodeId": "old"}) is None
    assert client.portal.call(repo.db.node_runtime_history.find_one, {"nodeId": "current"}) is not None


def test_history_cleanup_limits_each_lease_to_a_bounded_batch(client):
    """积压不能让一次零点维护变成无界删除，下一分钟会在同日续批。"""
    reference = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(days=10)
    repo = client.app.state.repo
    client.portal.call(repo.db.node_runtime_history.insert_many, [
        {"nodeId": f"old-{index}", "bucket": reference - RETENTION - timedelta(minutes=index + 1),
         "expiresAt": reference - timedelta(minutes=1)}
        for index in range(HISTORY_CLEANUP_BATCH_SIZE + 1)
    ])
    result = client.portal.call(lambda: cleanup_expired(repo, reference=reference))
    assert result == {"leased": True, "removed": HISTORY_CLEANUP_BATCH_SIZE, "completed": False}
    assert client.portal.call(repo.db.node_runtime_history.count_documents, {"expiresAt": {"$lte": reference}}) == 1


def test_history_pipeline_uses_last_state_and_average_measurements():
    pipeline = aggregate_pipeline("node-a", datetime.now(UTC), datetime.now(UTC))
    group = next(stage["$group"] for stage in pipeline if "$group" in stage)
    assert group["online"] == {"$last": "$online"}
    assert group["writeLatencyMs"] == {"$avg": "$writeLatencyMs"}
    assert pipeline[1] == {"$sort": {"bucket": 1}}
    assert pipeline[-1] == {"$limit": MAX_POINTS}


def test_history_pipeline_keeps_one_minute_buckets_so_sparse_rows_are_not_invented():
    """稀疏输入只作为真实点读取，不能被拆成五个一分钟观测。"""
    start = datetime(2026, 11, 1, tzinfo=UTC)
    pipeline = aggregate_pipeline("node-a", start, start + timedelta(days=7))
    projection = next(stage["$project"] for stage in pipeline if "$project" in stage and "bucket" in stage["$project"])

    assert MAX_POINTS == 7 * 24 * 60
    assert projection["bucket"]["$dateTrunc"] == {"date": "$bucket", "unit": "minute", "binSize": 1}


def test_history_api_returns_at_most_real_seven_day_minutes_and_ignores_legacy_interval_request(client, monkeypatch):
    """接口固定一分钟合同、有界读取；额外旧 interval 参数不能改回五分钟聚合。"""
    repo = client.app.state.repo
    stamp = datetime.now(UTC).replace(second=0, microsecond=0)
    client.portal.call(repo.db.nodes.insert_one, {"id": "node-history", "heartbeat": stamp})
    captured = []

    class Cursor:
        def __init__(self, items): self.items = iter(items)
        def __aiter__(self): return self
        async def __anext__(self):
            try: return next(self.items)
            except StopIteration: raise StopAsyncIteration from None

    def point(index):
        return {"bucket": stamp - timedelta(minutes=MAX_POINTS - index), "online": True, "health": "HEALTHY",
                "accepting": True, "activeTasks": 1, "capacity": 2, "writeLatencyMs": 3,
                "cpuPercent": 4, "memoryPercent": 5, "diskPercent": 6, "storage": []}

    collection_type = type(repo.db.node_runtime_history)
    def aggregate(_self, pipeline):
        captured.append(pipeline)
        # 刻意多给一个结果，验证路由不把异常历史读取扩展为无界响应。
        return Cursor([point(index) for index in range(MAX_POINTS + 1)])
    monkeypatch.setattr(collection_type, "aggregate", aggregate)

    response = client.get("/api/v1/nodes/node-history/history?days=7&intervalMinutes=5")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["intervalMinutes"] == 1
    assert len(body["points"]) == MAX_POINTS
    assert body["points"][0]["bucket"] == (stamp - timedelta(minutes=MAX_POINTS - 1)).astimezone(SHANGHAI).isoformat()
    pipeline = captured[0]
    assert pipeline[0]["$match"]["nodeId"] == "node-history"
    assert pipeline[0]["$match"]["bucket"].keys() == {"$gte", "$lt"}


def test_history_api_accepts_only_a_complete_bounded_custom_time_window(client, monkeypatch):
    """缩放后的服务端重取只能读明确的七天内窗口，不能混入默认 days 语义。"""
    repo = client.app.state.repo
    client.portal.call(repo.db.nodes.insert_one, {"id": "node-range", "heartbeat": datetime.now(UTC)})
    start = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(hours=2)
    end = start + timedelta(minutes=30)

    class Cursor:
        def __aiter__(self): return self
        async def __anext__(self): raise StopAsyncIteration

    captured = []
    collection_type = type(repo.db.node_runtime_history)
    def aggregate(_self, pipeline):
        captured.append(pipeline)
        return Cursor()
    monkeypatch.setattr(collection_type, "aggregate", aggregate)

    response = client.get("/api/v1/nodes/node-range/history", params={"start": start.isoformat(), "end": end.isoformat()})

    assert response.status_code == 200, response.text
    bounds = captured[0][0]["$match"]["bucket"]
    assert bounds == {"$gte": start, "$lt": end}
    assert client.get("/api/v1/nodes/node-range/history", params={"start": start.isoformat()}).status_code == 422
    assert client.get("/api/v1/nodes/node-range/history", params={"start": start.isoformat(), "end": end.isoformat(), "days": 1}).status_code == 422
    assert client.get("/api/v1/nodes/node-range/history", params={"start": end.isoformat(), "end": start.isoformat()}).status_code == 422
    assert client.get("/api/v1/nodes/node-range/history", params={"start": start.isoformat(), "end": (start + timedelta(days=8)).isoformat()}).status_code == 422
    stale_end = start - timedelta(days=8)
    assert client.get("/api/v1/nodes/node-range/history", params={"start": stale_end - timedelta(minutes=30), "end": stale_end}).status_code == 422
    shanghai_start = start.astimezone(SHANGHAI)
    shanghai_end = end.astimezone(SHANGHAI)
    response = client.get("/api/v1/nodes/node-range/history", params={"start": shanghai_start.replace(tzinfo=None).isoformat(), "end": shanghai_end.replace(tzinfo=None).isoformat()})
    assert response.status_code == 200
    assert captured[-1][0]["$match"]["bucket"] == {"$gte": start, "$lt": end}
    response = client.get("/api/v1/nodes/node-range/history", params={"start": start.isoformat().replace("+00:00", "Z"), "end": shanghai_end.isoformat()})
    assert response.status_code == 200
    assert captured[-1][0]["$match"]["bucket"] == {"$gte": start, "$lt": end}


def test_history_api_anchors_shortcuts_to_server_time_without_relaxing_custom_window(client, monkeypatch):
    """快捷范围只传长度并由 API 时钟落点，客户端快慢均不影响七天保留边界。"""
    repo = client.app.state.repo
    server_now = datetime(2026, 11, 10, 8, 0, 30, tzinfo=UTC)
    client.portal.call(repo.db.nodes.insert_one, {"id": "node-shortcut", "heartbeat": server_now})

    class Cursor:
        def __aiter__(self): return self
        async def __anext__(self): raise StopAsyncIteration

    captured = []
    collection_type = type(repo.db.node_runtime_history)
    monkeypatch.setattr("camera_logs.node.history_api.now", lambda: server_now)
    monkeypatch.setattr(collection_type, "aggregate", lambda _self, pipeline: captured.append(pipeline) or Cursor())

    response = client.get("/api/v1/nodes/node-shortcut/history", params={"presetMinutes": 7 * 24 * 60})

    assert response.status_code == 200, response.text
    assert captured[-1][0]["$match"]["bucket"] == {
        "$gte": server_now - timedelta(days=7), "$lt": server_now,
    }
    assert client.get("/api/v1/nodes/node-shortcut/history", params={"presetMinutes": 7 * 24 * 60 + 1}).status_code == 422
    assert client.get("/api/v1/nodes/node-shortcut/history", params={"presetMinutes": 60, "days": 1}).status_code == 422
    assert client.get("/api/v1/nodes/node-shortcut/history", params={"presetMinutes": 60, "start": (server_now - timedelta(hours=1)).isoformat(), "end": server_now.isoformat()}).status_code == 422


def test_history_dates_only_marks_days_within_visible_seven_day_window(client, monkeypatch):
    """日历不因低频清理前尚未物理删除的旧桶显示过期日期。"""
    repo = client.app.state.repo
    current = datetime.now(UTC).replace(second=0, microsecond=0)
    client.portal.call(repo.db.nodes.insert_one, {"id": "node-calendar", "heartbeat": current})
    captured = []

    class Cursor:
        def __init__(self): self.items = iter([{"day": current.astimezone(SHANGHAI).date().isoformat()}])
        def __aiter__(self): return self
        async def __anext__(self):
            try: return next(self.items)
            except StopIteration: raise StopAsyncIteration from None

    collection_type = type(repo.db.node_runtime_history)
    def aggregate(_self, pipeline):
        captured.append(pipeline)
        return Cursor()
    monkeypatch.setattr(collection_type, "aggregate", aggregate)
    response = client.get(f"/api/v1/nodes/node-calendar/history-dates?month={current.astimezone(SHANGHAI):%Y-%m}")
    assert response.status_code == 200, response.text
    assert response.json() == {"days": [current.astimezone(SHANGHAI).date().isoformat()]}
    bounds = captured[0][0]["$match"]["bucket"]
    assert bounds["$gte"] >= current - timedelta(days=7)
    assert bounds["$lt"] > bounds["$gte"]


def test_history_does_not_republish_expired_cpu_sample_on_fresh_heartbeat():
    """心跳活跃不代表遥测仍新鲜，过期采样不能在历史中伪装成当前 CPU 值。"""
    stamp = datetime.now(UTC)
    item = snapshot({"id": "node-a", "heartbeat": stamp,
                     "telemetryAgeSeconds": 90, "telemetry": {"sampledAt": stamp, "cpuPercent": 77}}, stamp)
    assert item["online"] is True and item["cpuPercent"] is None


async def test_history_loop_aligns_minute_boundary_without_fabricating_buckets(monkeypatch, caplog):
    """采样靠近分钟末尾时在下一分钟继续，真正错过的分钟保持空缺。"""
    import asyncio

    from camera_logs.node import history

    stamp = datetime(2026, 12, 7, 9, 40, 59, 800000, tzinfo=UTC)
    samples = []

    async def sample(repo, *, reference):
        nonlocal stamp
        samples.append(reference)
        if len(samples) == 3:
            raise asyncio.CancelledError
        stamp += (timedelta(milliseconds=300) if len(samples) == 1 else timedelta(seconds=65))
        return 2, 0

    async def sleep(seconds):
        nonlocal stamp
        stamp += timedelta(seconds=seconds)

    async def cleanup(*args, **kwargs):
        return {"completed": True}

    monkeypatch.setattr(history, "now", lambda: stamp)
    monkeypatch.setattr(history, "sample_once", sample)
    monkeypatch.setattr(history, "cleanup_expired", cleanup)
    monkeypatch.setattr(history.asyncio, "sleep", sleep)
    try:
        await history.history_loop(None)
    except asyncio.CancelledError:
        pass
    assert [value.minute for value in samples] == [40, 41, 42]
    assert samples[1].second == 0 and samples[1].microsecond == 100000
    assert samples[2].second == 5
    assert "跳过分钟" not in caplog.text


async def test_history_write_timeout_retries_actual_snapshot_and_saves_other_node(monkeypatch):
    """数据库单条超时仅有限重试，其他节点写入保持原分钟。"""
    import asyncio

    from camera_logs.node import history

    stamp = datetime(2026, 12, 7, 9, 41, 0, tzinfo=UTC)
    writes = []

    async def nodes(_query):
        for identifier in ("slow", "healthy"):
            yield {"id": identifier}

    async def write(query, update, *, upsert):
        writes.append((query, update, upsert))
        if query["nodeId"] == "slow":
            await asyncio.Event().wait()

    db = SimpleNamespace(nodes=SimpleNamespace(find=nodes), node_runtime_history=SimpleNamespace(update_one=write))
    monkeypatch.setattr(history, "HISTORY_WRITE_SECONDS", .01)
    assert await history.sample_once(SimpleNamespace(db=db), reference=stamp) == (1, 1)
    assert writes[0] == writes[1]
    assert writes[-1][0] == {"nodeId": "healthy", "bucket": stamp}
