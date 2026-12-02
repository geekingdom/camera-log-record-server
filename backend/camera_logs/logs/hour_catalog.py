"""按逻辑小时汇总片段，区分已校验归档与源端日志完整性。"""

import inspect

from camera_logs.logs.naming import hour_display_filename
from camera_logs.logs.order import ordered_files
from camera_logs.logs.public import public_log_file


def summarize_hours(files):
    """聚合状态按固定优先级归并，不受 MongoDB 同小时文档返回顺序影响。"""
    groups = {}
    archive_sizes = {}
    for file in files:
        hour = file["hour"]
        entry = groups.setdefault(hour, {"hourId": hour, "hour": hour, "bytes": 0, "archiveBytes": 0, "files": []})
        entry["bytes"] += file.get("bytes", 0)
        archive_key = (hour, file.get("nodeId"), file.get("archiveGroupId") or file["id"])
        archive_sizes[archive_key] = max(archive_sizes.get(archive_key, 0), file.get("archiveBytes", 0))
        entry["files"].append(public_log_file(file))
    for entry in groups.values():
        entry["archiveBytes"] = sum(size for key, size in archive_sizes.items() if key[0] == entry["hour"])
        fragments = entry["files"] = ordered_files(entry["files"])
        # 本地segmentNumber只在节点物理目录内唯一，展示编号在完整逻辑小时合并后生成。
        # 仅派生响应字段，真实文件ID/归档成员名继续用于检索和读取。
        for number, fragment in enumerate(fragments, 1):
            fragment["hourPartNumber"] = number
            fragment["displayFileName"] = hour_display_filename(fragment, number)
        states = {f["status"] for f in fragments}
        entry["fragmentCount"] = len(fragments)
        entry["readyCount"] = sum(f["status"] == "READY" for f in fragments)
        entry["openCount"] = sum(f["status"] == "OPEN" for f in fragments)
        entry["unavailableCount"] = len(fragments) - entry["readyCount"] - entry["openCount"]
        entry["status"] = "UNAVAILABLE" if entry["unavailableCount"] else "OPEN" if "OPEN" in states else "READY"
        entry["integrity"] = (
            "UNAVAILABLE" if entry["unavailableCount"] else "OPEN" if entry["openCount"] else
            "VERIFIED" if all(f.get("sha256") for f in fragments) else "UNVERIFIED"
        )
    return sorted(groups.values(), key=lambda entry: entry["hour"], reverse=True)


async def page_hours(collection, query, *, page: int, page_size: int):
    """由 Mongo 按小时分组、排序和分页，仅将当前页片段交给公开汇总逻辑。

    同一小时的分卷必须完整返回以维持目录的状态、归档去重和顺序合同；但不能
    因此把所有小时的目录记录拉回应用进程。先只聚合小时键与总数，再按当前页小时键读取实体，避免 Mongo 的全目录
    $push 内存和单个 facet 文档 16MiB 上限。后续读取沿用目录实时变化语义。
    """
    offset = (page - 1) * page_size
    pipeline = [
        {"$match": query},
        {"$group": {"_id": "$hour"}},
        {"$sort": {"_id": -1}},
        {"$facet": {
            "items": [{"$skip": offset}, {"$limit": page_size}],
            "total": [{"$count": "value"}],
        }},
    ]
    cursor = collection.aggregate(pipeline)
    if inspect.isawaitable(cursor):
        cursor = await cursor
    result = [item async for item in cursor]
    page_data = result[0] if result else {"items": [], "total": []}
    hours = [entry["_id"] for entry in page_data["items"]]
    files = [file async for file in collection.find({"$and": [query, {"hour": {"$in": hours}}]})] if hours else []
    total = page_data["total"][0]["value"] if page_data["total"] else 0
    return summarize_hours(files), total
