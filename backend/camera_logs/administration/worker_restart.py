"""管理员受控重启请求的事务创建、并发约束与远端受理确认。"""

from datetime import timedelta

import httpx
from fastapi import HTTPException

from camera_logs.common.audited_mutations import audited_create
from camera_logs.common.database import now
from camera_logs.node.worker_restart import public_restart_request


async def request_worker_restart(repo, node_http, actor_id, node_id, key, is_online):
    """同键只创建一次；单节点活动请求由唯一索引裁决，网络未知不伪造完成。"""
    async def prepare(identifier):
        return {"id": identifier, "nodeId": node_id, "status": "PENDING", "active": True,
                "requestedBy": actor_id, "createdAt": now(), "updatedAt": now()}

    async def before_insert(document, session):
        config = await repo.db.node_configs.find_one({"id": node_id, "deletedAt": None}, session=session)
        node = await repo.db.nodes.find_one({"id": node_id}, session=session)
        if config is None:
            raise HTTPException(404, "节点尚未登记")
        if not is_online(node) or not node.get("workerInstanceId") or not node.get("url"):
            raise HTTPException(409, "Worker 离线或尚未持有节点实例，不能请求重启")
        if await repo.db.worker_restart_requests.find_one({"nodeId": node_id, "active": True}, session=session):
            raise HTTPException(409, "该节点已有进行中的重启，请查询原请求状态")
        document.update(targetWorkerInstanceId=node["workerInstanceId"], targetUrl=node["url"])

    document = await audited_create(repo, actor_id, key, "request_worker_restart", {"nodeId": node_id},
                                    "worker_restart_requests", prepare, before_insert=before_insert)
    if document["status"] != "PENDING":
        return public_restart_request(document)
    failure = None
    try:
        response = await node_http.post(
            document["targetUrl"].rstrip("/") + "/internal/worker-restart",
            json={"requestId": document["id"], "targetWorkerInstanceId": document["targetWorkerInstanceId"]},
            headers={"Authorization": "Bearer " + repo.settings.internal_token}, timeout=10,
        )
        if response.status_code != 202:
            failure = "Worker 拒绝重启请求：目标实例已变化、版本不支持或节点不可用"
    except (httpx.HTTPError, RuntimeError, TimeoutError):
        failure = "节点内部请求未确认；请查询本次重启状态"
    if failure:
        # 精确CAS：若 Worker 已受理则保留其真实阶段；否则终止尚未受理的请求，
        # 迟到 internal 消息不能再执行它。网络异常不能覆盖已开始的重启。
        await repo.db.worker_restart_requests.update_one(
            {"id": document["id"], "status": "PENDING"},
            {"$set": {"status": "FAILED", "active": False, "error": failure,
                      "updatedAt": now(), "expiresAt": now() + timedelta(days=90)}},
        )
    current = await repo.db.worker_restart_requests.find_one({"id": document["id"]})
    return public_restart_request(current or document)
