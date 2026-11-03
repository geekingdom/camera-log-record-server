"""管理员节点历史查询接口及运行时响应模型。"""

import inspect
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import Depends, HTTPException, Query
from fastapi import Path as ApiPath
from pydantic import BaseModel, Field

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
    intervalMinutes: int = Field(description="聚合间隔分钟；默认 5，服务端保证最多 2016 点。")
    points: list[NodeHistoryPoint] = Field(description="实际存在的历史桶，缺失桶不补造离线或零值。")


def install_node_history_routes(app) -> None:
    """挂载管理员只读历史接口，限制最长七天和最大返回点数。"""
    User = Annotated[dict, Depends(actor)]

    @app.get("/api/v1/nodes/{node_id}/history", response_model=NodeHistoryResponse,
             description="管理员查询节点近七天运维趋势。days 为 1 至 7；intervalMinutes 默认 5，最小 1，服务端会自动放大以保证最多 2016 个时间桶。缺失历史不补离线或零值。")
    async def node_history(node_id: Annotated[str, ApiPath(description="要查询运维历史的 Worker 稳定节点标识。")], user: User, days: int = Query(7, ge=1, le=7, description="回看天数，最大 7 天。"),
                           intervalMinutes: int = Query(5, ge=1, le=60, description="聚合桶分钟数；默认 5。")):
        authorize(user, "admin")
        repo = app.state.repo
        if await repo.db.nodes.find_one({"id": node_id}) is None:
            raise HTTPException(404, "节点不存在")
        end = now()
        start = end - timedelta(days=days)
        interval = max(intervalMinutes, (days * 24 * 60 + MAX_POINTS - 1) // MAX_POINTS)
        cursor = repo.db.node_runtime_history.aggregate(aggregate_pipeline(node_id, start, end, interval))
        if inspect.isawaitable(cursor):
            cursor = await cursor
        # 查询窗口可能跨越两个不完整聚合桶；仅保留最近的上限个真实桶。
        points = [item async for item in cursor][-MAX_POINTS:]
        for point in points:
            point["bucket"] = utc_instant(point["bucket"]).astimezone(SHANGHAI)
        return {"nodeId": node_id, "start": start.isoformat(), "end": end.isoformat(),
                "intervalMinutes": interval, "points": points}
