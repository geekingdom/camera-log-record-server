"""小时下载用户可见分卷编号与重组顺序保持一致。"""

import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest
from camera_logs.logs.hour_download import reusable_hour_archive, write_hour_archive
from camera_logs.logs.naming import segment_name_from_source
from camera_logs.logs.order import ordered_files


def _sources(tmp_path: Path, parts: tuple[int, int, int]):
    """构造跨节点 A1、B1、A2 的完整小时包及已冻结选择。"""
    archive = tmp_path / "shared-hour.tar.gz"
    entries = [
        ("a1", "node-a", 1, "2026-12-02T01:00:00+00:00", b"A1"),
        ("b1", "node-b", 1, "2026-12-02T01:01:00+00:00", b"B1"),
        ("a2", "node-a", 2, "2026-12-02T01:02:00+00:00", b"A2"),
    ]
    sources, metadata = [], []
    with tarfile.open(archive, "w:gz") as bundle:
        for (identifier, node_id, segment, received_at, payload), part in zip(entries, parts):
            source_name = f"task-192.0.2.10-unknown-time-part-{part:06d}.log"
            member_name = segment_name_from_source(source_name, received_at, received_at)
            # 模拟历史包的成员名；快速路径只依赖旁路清单，不读取正文。
            info = tarfile.TarInfo(member_name)
            info.size = len(payload)
            bundle.addfile(info, io.BytesIO(payload))
            frozen = {"id": identifier, "status": "READY", "bytes": len(payload)}
            file = {
                "id": identifier,
                "path": str(archive),
                "archiveGroupId": "group",
                "archiveMember": member_name,
                "sha256": hashlib.sha256(payload).hexdigest(),
                "taskId": "task",
                "nodeId": node_id,
                "hour": "2026-12-02T01:00:00+00:00",
                "segmentNumber": segment,
                "firstReceivedAt": received_at,
            }
            sources.append((frozen, file, archive, False))
            metadata.append({
                "logName": member_name,
                "sourceLogName": source_name,
                "firstReceivedAt": received_at,
                "lastReceivedAt": received_at,
                "rawSize": len(payload),
                "sha256": file["sha256"],
            })
    Path(str(archive) + ".metadata.json").write_text(
        json.dumps({"formatVersion": 2, "members": metadata}), encoding="utf-8"
    )
    return archive, sources


def test_reusable_hour_archive_accepts_global_parts_in_ordered_file_order(tmp_path):
    """完整包按 A1、B1、A2 排列为 1、2、3 时仍可直接复用。"""
    archive, sources = _sources(tmp_path, (1, 2, 3))

    assert [file["id"] for file in ordered_files([frozen | file for frozen, file, _path, _temporary in sources])] == [
        "a1", "b1", "a2",
    ]
    assert reusable_hour_archive(sources) == archive


def test_reusable_hour_archive_rebuilds_when_metadata_member_order_differs(tmp_path):
    """旁路清单顺序不是用户下载顺序时不能直接复用原包。"""
    archive, sources = _sources(tmp_path, (1, 2, 3))
    metadata_path = Path(str(archive) + ".metadata.json")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["members"][0], metadata["members"][1] = metadata["members"][1], metadata["members"][0]
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

    assert reusable_hour_archive(sources) is None


@pytest.mark.parametrize("parts", [(1, 1, 2), (1, 3, 2)])
def test_reusable_hour_archive_rebuilds_duplicate_or_out_of_order_parts(tmp_path, parts):
    """跨节点本地号重复或历史包乱序时不复用，重组统一为全局连续编号。"""
    _archive, sources = _sources(tmp_path, parts)

    assert reusable_hour_archive(sources) is None

    output = tmp_path / "rebuilt.tar.gz"
    write_hour_archive(output, sources)
    with tarfile.open(output, "r:gz") as bundle:
        assert [member.name.rsplit("-part-", 1)[1] for member in bundle.getmembers()] == [
            "000001.log", "000002.log", "000003.log",
        ]
        assert b"".join(bundle.extractfile(member).read() for member in bundle.getmembers()) == b"A1B1A2"
