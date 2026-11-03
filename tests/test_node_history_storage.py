"""节点历史与多目录存储压力的回归覆盖。"""

from datetime import UTC, datetime
from types import SimpleNamespace

from camera_logs.node.history import aggregate_pipeline, snapshot
from camera_logs.node.telemetry import TelemetrySampler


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


def test_history_pipeline_uses_last_state_and_average_measurements():
    pipeline = aggregate_pipeline("node-a", datetime.now(UTC), datetime.now(UTC), 5)
    group = next(stage["$group"] for stage in pipeline if "$group" in stage)
    assert group["online"] == {"$last": "$online"}
    assert group["writeLatencyMs"] == {"$avg": "$writeLatencyMs"}
    assert pipeline[1] == {"$sort": {"bucket": 1}}


def test_history_does_not_republish_expired_cpu_sample_on_fresh_heartbeat():
    """心跳活跃不代表遥测仍新鲜，过期采样不能在历史中伪装成当前 CPU 值。"""
    stamp = datetime.now(UTC)
    item = snapshot({"id": "node-a", "heartbeat": stamp,
                     "telemetryAgeSeconds": 90, "telemetry": {"sampledAt": stamp, "cpuPercent": 77}}, stamp)
    assert item["online"] is True and item["cpuPercent"] is None
