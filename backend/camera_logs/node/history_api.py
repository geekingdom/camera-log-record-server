"""管理员节点历史查询接口及运行时响应模型。"""

import inspect
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Depends, HTTPException, Query
from fastapi import Path as ApiPath
from pydantic import BaseModel, Field

from camera_logs.common.api_time import parse_api_datetime
from camera_logs.common.database import now
from camera_logs.common.presentation_time import SHANGHAI, utc_instant
from camera_logs.common.security import actor, authorize
from camera_logs.node.history import MAX_POINTS, aggregate_pipeline


class NodeHistoryStoragePoint(BaseModel):
    """历史文件系统快照；不包含节点主机绝对目录。"""
    filesystemId: str | None = Field(default=None, description="实际文件系统稳定标识；同标识目录已经去重。")
    roles: list[str] = Field(description="使用该文件系统的目录角色，如 log、archiveScratch 或 downloadOutput。")
    status: str = Field(description="OK 为可信采样，UNKNOWN 表示线程采样失败。")
    totalBytes: int | None = Field(default=None, description="文件系统总字节数。")
    usedBytes: int | None = Field(default=None, description="文件系统已用字节数。")
    freeBytes: int | None = Field(default=None, description="文件系统可用字节数。")
    percent: float | None = Field(default=None, description="文件系统使用率百分比。")
    error: str | None = Field(default=None, description="UNKNOWN 时安全的异常类型。")


class NodeHistoryPoint(BaseModel):
    """一个聚合时间桶；缺失数值代表没有可信历史样本，绝不表示零。"""
    bucket: datetime = Field(description="聚合桶起点，带上海时区 +08:00 的 ISO 8601 时间。")
    online: bool | None = Field(description="节点在线状态；历史缺口时为 null。")
    health: str | None = Field(description="健康状态阶梯值：HEALTHY、WARNING、CRITICAL、UNKNOWN 或 OFFLINE。")
    accepting: bool | None = Field(description="该桶最后样本的新采集任务准入状态；不改变既有采集。")
    activeTasks: int | None = Field(description="当前已运行采集任务数。")
    capacity: int | None = Field(description="节点采集任务容量。")
    writeLatencyMs: float | None = Field(description="桶内平均写入延迟，单位毫秒。")
    cpuPercent: float | None = Field(description="桶内平均 CPU 使用率，百分比。")
    memoryPercent: float | None = Field(description="桶内平均内存使用率，百分比。")
    diskPercent: float | None = Field(description="采集和归档目录所在文件系统的最高使用率，百分比。")
    storage: list[NodeHistoryStoragePoint] = Field(description="按实际文件系统去重的目录磁盘快照；含 roles、filesystemId、状态和容量，不含节点绝对路径。")


class NodeHistoryResponse(BaseModel):
    """节点近七天运维趋势响应。Python 示例：`requests.get(url + '/api/v1/nodes/node-01/history', headers={'Authorization': 'Bearer TOKEN'}, params={'days': 7})`。"""
    nodeId: str = Field(description="查询的 Worker 稳定节点标识。")
    start: str = Field(description="实际查询窗口起点，带上海时区 +08:00 的 ISO 8601 时间。")
    end: str = Field(description="实际查询窗口终点（不包含），带上海时区 +08:00 的 ISO 8601 时间。")
    intervalMinutes: int = Field(description="聚合间隔分钟；固定为 1，七天窗口最多返回 10080 个真实桶。")
    points: list[NodeHistoryPoint] = Field(description="实际存在的历史桶，缺失桶不补造离线或零值。")


class NodeHistoryDates(BaseModel):
    """节点历史日历仅公开有样本的日期，不传输指标正文。"""

    days: list[str] = Field(description="指定上海自然月内至少有一个最近七天真实节点历史桶的日期，格式 YYYY-MM-DD，按升序去重；无样本返回空列表。")


def _month_bounds(month: str) -> tuple[datetime, datetime]:
    """把上海自然月转换为 UTC 半开区间，日历跨时区不会错标当天。"""
    try:
        start = datetime.strptime(month, "%Y-%m").replace(tzinfo=SHANGHAI)
        end = start.replace(year=start.year + (start.month == 12), month=1 if start.month == 12 else start.month + 1)
    except (OverflowError, ValueError) as error:
        raise HTTPException(422, "month必须是有效的 YYYY-MM 月份") from error
    return start.astimezone(UTC), end.astimezone(UTC)


def install_node_history_routes(app) -> None:
    """挂载管理员只读历史接口，限制最长七天和最大返回点数。"""
    User = Annotated[dict, Depends(actor)]

    @app.get("/api/v1/nodes/{node_id}/history-dates", response_model=NodeHistoryDates,
             description="管理员查询指定上海自然月内有最近七天节点运维历史的日期，用于日历标记。")
    async def node_history_dates(
        node_id: Annotated[str, ApiPath(description="要查询运维历史日期的 Worker 稳定节点标识。")],
        user: User,
        month: Annotated[str, Query(pattern=r"^\d{4}-\d{2}$", description="上海时区月份，格式 YYYY-MM。")],
    ):
        """只读取可见七天窗口内的日期，TTL 或低频物理清理的残留不能显示为可用历史。"""
        authorize(user, "admin")
        repo = app.state.repo
        if await repo.db.nodes.find_one({"id": node_id}) is None:
            raise HTTPException(404, "节点不存在")
        lower, upper = _month_bounds(month)
        current = utc_instant(now())
        lower = max(lower, current - timedelta(days=7))
        if lower >= upper:
            return {"days": []}
        cursor = repo.db.node_runtime_history.aggregate([
            {"$match": {"nodeId": node_id, "bucket": {"$gte": lower, "$lt": upper}}},
            {"$group": {"_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$bucket", "timezone": "Asia/Shanghai"}}}},
            {"$sort": {"_id": 1}}, {"$project": {"_id": 0, "day": "$_id"}},
        ])
        if inspect.isawaitable(cursor):
            cursor = await cursor
        return {"days": [row["day"] async for row in cursor]}

    @app.get("/api/v1/nodes/{node_id}/history", response_model=NodeHistoryResponse,
             description="管理员查询节点近七天运维趋势。days 或 presetMinutes 由服务器当前时刻锚定；也可传 start、end 查询明确窗口。固定按一分钟真实桶返回，最多 10080 点；缺失分钟保持稀疏，不补离线或零值。")
    async def node_history(
        node_id: Annotated[str, ApiPath(description="要查询运维历史的 Worker 稳定节点标识。")],
        user: User,
        days: int | None = Query(None, ge=1, le=7, description="回看天数，最大 7 天；不与 start、end 同时使用。"),
        presetMinutes: int | None = Query(None, ge=1, le=MAX_POINTS, description="快捷范围分钟数，1 至 10080；由服务器当前时刻计算起止时间，不与 days、start、end 同时使用。"),
        start: Annotated[str | None, Query(description="自定义查询窗口起点，ISO 8601（不带时区按北京时间解释，也兼容显式时区）；必须与 end 同时提供且最长七天。")] = None,
        end: Annotated[str | None, Query(description="自定义查询窗口终点（不包含），ISO 8601（不带时区按北京时间解释，也兼容显式时区）；必须与 start 同时提供且不晚于服务器当前时间。")] = None,
        intervalMinutes: int | None = Query(None, deprecated=True, description="兼容旧客户端的废弃参数；节点趋势固定一分钟聚合，传入值会被忽略。"),
    ):
        authorize(user, "admin")
        repo = app.state.repo
        if await repo.db.nodes.find_one({"id": node_id}) is None:
            raise HTTPException(404, "节点不存在")
        if (start is None) != (end is None):
            raise HTTPException(422, "start 和 end 必须同时提供")
        if start is not None and (days is not None or presetMinutes is not None):
            raise HTTPException(422, "自定义时间窗口不能与 days 或 presetMinutes 同时提供")
        if days is not None and presetMinutes is not None:
            raise HTTPException(422, "days 不能与 presetMinutes 同时提供")
        current = now()
        if presetMinutes is not None:
            # 快捷项不接受浏览器算出的绝对起止时间，避免时钟偏差或请求延迟越过七天边界。
            end = current
            start = end - timedelta(minutes=presetMinutes)
        elif start is None:
            end = current
            start = end - timedelta(days=days or 7)
        else:
            try:
                start, end = parse_api_datetime(start), parse_api_datetime(end)
            except ValueError as error:
                raise HTTPException(422, "start 和 end 必须是有效 ISO 8601 日期时间") from error
            if start >= end:
                raise HTTPException(422, "start 必须早于 end")
            if end > utc_instant(current):
                raise HTTPException(422, "end 不能晚于服务器当前时间")
            if end - start > timedelta(days=7):
                raise HTTPException(422, "自定义时间窗口不能超过七天")
            if start < utc_instant(current) - timedelta(days=7):
                raise HTTPException(422, "自定义时间窗口只能查询最近七天")
        cursor = repo.db.node_runtime_history.aggregate(aggregate_pipeline(node_id, start, end))
        if inspect.isawaitable(cursor):
            cursor = await cursor
        # $match 已限制最长七天；二次限量应对旧库异常重复，避免响应内存无界。
        points = [item async for item in cursor][-MAX_POINTS:]
        for point in points:
            point["bucket"] = utc_instant(point["bucket"]).astimezone(SHANGHAI)
        return {"nodeId": node_id, "start": utc_instant(start).astimezone(SHANGHAI).isoformat(), "end": utc_instant(end).astimezone(SHANGHAI).isoformat(),
                "intervalMinutes": 1, "points": points}
