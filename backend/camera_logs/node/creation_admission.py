"""新建设备和任务的接入检查，与调度器共用节点准入、路由和压力判定。"""

from datetime import timedelta

from fastapi import HTTPException
from pydantic import Field

from camera_logs.common.database import now
from camera_logs.common.response_models import StrictResponseModel
from camera_logs.node.health import rank_nodes
from camera_logs.node.input_admission import input_rate_limit
from camera_logs.node.resource_routing import routing_config
from camera_logs.node.write_pressure import write_latency_limit


class AdmissionAvailability(StrictResponseModel):
    """当前是否有可接入新任务的采集节点，不预留容量。"""

    available: bool = Field(description="至少一个节点心跳有效、允许接入且集群及该节点均有剩余容量时为真。")
    reason: str = Field(description="禁止新增的中文原因，允许新增时为空字符串。")


async def eligible_nodes(repo, configs, session=None):
    """心跳和持久准入必须同时有效，管理员关闭节点后不等待下一次心跳。"""
    db = repo.db
    query = {"heartbeat": {"$gte": now() - timedelta(seconds=15)}, "diskPercent": {"$lt": 90},
             "accepting": True, "deletedAt": None}
    result = []
    async for node in db.nodes.find(query, session=session):
        config = configs.get(node["id"], {})
        if config.get("deletedAt") or not config.get("accepting", True):
            continue
        result.append(node | routing_config(config) | {
            "capacity": config.get("capacity", node.get("capacity", repo.settings.node_capacity)),
            "inputRateLimitMiB": input_rate_limit(configs.get(node["id"], node)),
            "writeLatencyLimitMs": write_latency_limit(configs.get(node["id"], node)),
        })
    return result


async def availability(repo, *, session=None, targets=()):
    """一次读取集群快照。批量新增逐地址检查路由，无需为每台设备查询数据库。"""
    db = repo.db
    configs = {item["id"]: item async for item in db.node_configs.find({}, session=session)}
    nodes = await eligible_nodes(repo, configs, session)
    unavailable = "没有可接入的采集节点，请检查节点启用状态、心跳、容量和负载"
    if not nodes:
        return AdmissionAvailability(available=False, reason=unavailable)
    occupancy = {}
    async for item in db.tasks.find({"nodeId": {"$ne": None}}, {"nodeId": 1, "_id": 0}, session=session):
        owner = item["nodeId"]
        occupancy[owner] = occupancy.get(owner, 0) + 1
    platform = await db.platform_settings.find_one({"id": "platform"}, session=session)
    if sum(occupancy.values()) >= ((platform or {}).get("clusterCapacity") or repo.settings.cluster_capacity):
        return AdmissionAvailability(available=False, reason="采集任务已达到集群容量上限，请释放或增加容量")
    if not rank_nodes(nodes, occupancy):
        return AdmissionAvailability(available=False, reason=unavailable)
    for target in targets:
        if not rank_nodes(nodes, occupancy, target):
            reason = "没有可接入该资源地址的采集节点，请检查节点路由和容量"
            if target.get("requiresNfs"):
                reason += "及 Coredump NFS 能力"
            return AdmissionAvailability(available=False, reason=reason)
    return AdmissionAvailability(available=True, reason="")


async def require_admission(repo, targets, session=None):
    """仅阻止新建。幂等重放、存量任务恢复、停止与删除不使用此门槛。"""
    result = await availability(repo, session=session, targets=targets)
    if not result.available:
        raise HTTPException(409, result.reason)
