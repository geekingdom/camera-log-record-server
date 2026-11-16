"""Worker 进程受控重启请求的持久状态与实例围栏。

管理 API 只创建并转发请求；节点内部路由只有精确目标实例才能把请求置为
``ACCEPTED``。监督父进程据此冻结旧运行、停止子进程并等待新实例心跳，任何阶段
都不把 HTTP 受理表示成重启已经完成。
"""

from __future__ import annotations

from typing import Any

from camera_logs.common.database import now

RESTART_PENDING = "PENDING"
RESTART_ACCEPTED = "ACCEPTED"
RESTART_PREPARING = "PREPARING"
RESTART_STOPPING = "STOPPING"
RESTART_STARTING = "STARTING"
RESTART_COMPLETED = "COMPLETED"
RESTART_RETRYING = "RETRYING"
RESTART_FAILED = "FAILED"


def public_restart_request(document: dict[str, Any]) -> dict[str, Any]:
    """投影给管理员的状态，不暴露实例围栏值或恢复令牌。"""
    return {
        "requestId": document["id"],
        "nodeId": document["nodeId"],
        "status": document["status"],
        "error": document.get("error"),
        "updatedAt": document.get("updatedAt"),
    }


async def accept_restart_request(repo, request_id: str, instance_id: str) -> bool:
    """仅精确旧实例可受理请求，CAS 阻止迟到请求重启接班者。"""
    result = await repo.db.worker_restart_requests.update_one(
        {"id": request_id, "nodeId": repo.settings.node_id,
         "targetWorkerInstanceId": instance_id, "status": RESTART_PENDING},
        {"$set": {"status": RESTART_ACCEPTED, "acceptedAt": now(), "updatedAt": now()},
         "$unset": {"error": ""}},
    )
    return bool(result.modified_count)
