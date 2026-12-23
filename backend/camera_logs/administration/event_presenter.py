"""为审计、运行和请求事件批量补齐中文展示字段并脱敏原因。"""

import re
from collections.abc import Iterable

from camera_logs.administration.event_sources import event_source, event_source_documents
from camera_logs.common.database import public
from camera_logs.common.observability import redact, redact_text
from camera_logs.common.request_targets import request_target

ACTION_SUMMARIES = {
    "create_announcement": "创建公告", "edit_announcement": "编辑公告",
    "upload_announcement_image": "上传公告图片",
    "control:RUNNING": "请求启动任务", "control:STOPPED": "请求停止任务",
    "control:PAUSED": "请求暂停任务", "create_task": "创建任务",
    "edit_task": "修改任务", "delete_task": "删除任务",
    "create_resource": "创建设备资源", "edit_resource": "修改设备资源",
    "delete_resource": "删除设备资源", "create_template": "创建命令模板",
    "system_resource_expired_delete": "系统按资源到期策略自动删除设备资源",
    "edit_template": "修改命令模板", "delete_template": "删除命令模板",
    "set_default_template": "设置平台默认命令模板",
    "clear_default_template": "取消平台默认命令模板",
    "create_common_command": "创建常用命令", "update_common_command": "修改常用命令",
    "delete_common_command": "删除常用命令", "batch_enable_common_commands": "批量启用常用命令",
    "batch_disable_common_commands": "批量禁用常用命令", "batch_delete_common_commands": "批量删除常用命令",
    "create_token": "创建服务令牌", "revoke_token": "撤销服务令牌",
    "update_token": "编辑服务账号", "reveal_token": "查看服务账号口令", "rotate_token": "重新生成服务账号口令",
    "reveal_resource_credential": "查看设备资源登录凭据",
    "DOWNLOAD": "创建日志下载作业", "SEARCH": "创建日志检索作业",
    "cancel_download": "取消日志下载作业", "cancel_search": "取消日志检索作业",
    "update_platform_settings": "修改平台设置", "update_ip_policy": "修改来源访问规则",
    "confirm_node_isolation": "确认节点外部隔离",
    "request_worker_restart": "管理员请求重启采集节点",
    "auto_restart_stalled_cleanup": "系统恢复长时间无进展的节点回收",
    "restart_exited_worker": "系统恢复异常退出的采集节点",
    "worker_restart_force_stop": "节点优雅关闭超时，升级终止旧进程",
    "restart_blocked": "请求重新启动等待隔离任务",
    "restart_blocked_receipt": "核实原连接关闭并请求重新启动",
    "confirm_task_isolation": "确认单任务旧实例隔离并请求重新启动",
    "login": "用户登录", "login_failed": "用户登录失败", "logout": "用户退出登录",
    "change_password": "修改账户密码", "create_user": "创建用户", "edit_user": "修改用户",
    "submit_registration": "提交注册申请", "approve_registration": "批准注册申请", "reject_registration": "拒绝注册申请",
    "delete_user": "删除用户", "register_node": "登记节点", "update_node_config": "修改节点配置", "edit_node": "修改节点配置", "delete_node": "删除节点",
    "delete_user_resource": "随用户删除设备资源", "transfer_user_resource": "随用户转移设备资源",
    "transfer_user_task": "随用户转移采集任务",
    "browser_download_authorization": "授权浏览器下载", "download_content": "下载日志内容",
    "live_subscribe": "订阅实时日志", "job_succeeded": "日志作业完成", "job_failed": "日志作业失败",
    "create_coredump_export": "创建核心转储导出",
    "cancel_coredump_export": "取消核心转储导出",
    "coredump_export_succeeded": "核心转储导出完成",
    "coredump_export_failed": "核心转储导出失败",
    "coredump_export_cancelled": "核心转储导出已取消",
    "reroute_export_coordinator": "系统重选导出协调节点", "fail_export_coordinator": "系统终止无协调节点的导出", "expire_export_coordinator": "系统终止已过期的排队导出",
    "download_coredump": "下载核心转储文件",
    "download_coredump_export": "下载核心转储导出产物",
    "list_coredumps": "查询核心转储文件",
    "resource_health_stop:AUTH_FAILED": "设备认证失败，系统停止关联采集",
    "resource_health_stop:OFFLINE": "设备离线，系统停止关联采集",
    "resource_health_stop:ERROR": "设备认证检查异常，系统停止关联采集",
    "resource_health_changed:AUTH_FAILED": "ISAPI 认证失败，采集连接独立判断",
    "resource_health_changed:OFFLINE": "ISAPI 无响应，采集连接独立判断",
    "resource_health_changed:ERROR": "ISAPI 检查异常，采集连接独立判断",
    "authenticate_resource_succeeded": "设备身份认证成功",
    "authenticate_resource_credentials_rejected": "设备身份认证失败：凭据被拒绝",
    "authenticate_resource_device_error": "设备身份认证失败：离线或设备异常",
    "slave-ssh-bootstrap-host-attempt": "借用主机连接引导从机SSH服务，等待确认",
    "slave-ssh-bootstrap-temporary-attempt": "通过临时连接引导从机SSH服务，等待确认",
    "slave-ssh-service-ready": "从机共享SSH服务已就绪",
    "slave-ssh-connected": "已进入指定从机SSH会话",
}
EVENT_SUMMARIES = {
    "CONNECTION_GAP": "采集连接中断", "USER_PAUSED": "任务已暂停",
    "DISK_PRESSURE_CHANGED": "节点磁盘压力变化", "WRITE_PRESSURE_CHANGED": "节点写入压力变化",
    "EXTERNAL_FENCING_CONFIRMED": "确认节点外部隔离", "DEBUG_MODE": "调试模式状态变化",
    "CLOCK_ROLLBACK": "服务器时间回拨",
    "IDLE_TIMEOUT": "采集日志空闲超时", "READ_ERROR": "采集连接读取失败",
    "COREDUMP_MOUNT": "核心转储挂载状态变化",
    "COREDUMP_DISCOVERED": "发现核心转储文件",
    "SLAVE_SSH_BOOTSTRAP": "从机SSH连接与引导状态",
    "TASK_AUTO_MIGRATED": "节点异常后已分配至其他节点，等待重新采集",
}
COREDUMP_MOUNT_SUMMARIES = {
    "MOUNTED": "核心转储 NFS 已挂载",
    "REMOUNTING": "检测到核心转储 NFS 挂载丢失，准备重新挂载",
    "FAILED": "核心转储 NFS 挂载失败",
    "UNMOUNTED": "核心转储 NFS 已卸载",
    "UNMOUNT_SKIPPED": "核心转储 NFS 跳过卸载，结果未确认",
    "UNMOUNT_FAILED": "核心转储 NFS 卸载失败",
}
COREDUMP_MOUNT_OUTCOMES = {
    "MOUNTED": "SUCCEEDED",
    "REMOUNTING": "PENDING",
    "FAILED": "FAILED",
    "UNMOUNTED": "SUCCEEDED",
    "UNMOUNT_SKIPPED": "UNKNOWN",
    "UNMOUNT_FAILED": "FAILED",
}
DEBUG_MODE_SUMMARIES = {
    "ALREADY_ASH": "已确认设备处于 ASH 模式",
    "STARTED": "开始切换设备调试模式",
    "CHALLENGE_RECEIVED": "已收到 PSH 调试挑战，正在切换",
    "ASH_READY": "已切换至 ASH 模式",
    "FAILED": "设备调试模式切换失败",
    "RECOVERED": "设备调试命令通道已恢复",
    "BLOCKED": "设备调试模式未恢复，命令已阻断",
}
DEBUG_MODE_OUTCOMES = {
    "ALREADY_ASH": "SUCCEEDED",
    "STARTED": "PENDING",
    "CHALLENGE_RECEIVED": "PENDING",
    "ASH_READY": "SUCCEEDED",
    "FAILED": "FAILED",
    "RECOVERED": "SUCCEEDED",
    "BLOCKED": "UNKNOWN",
}
_PRESSURE_EVENTS = {"DISK_PRESSURE_CHANGED", "WRITE_PRESSURE_CHANGED"}
_TERMINAL_OUTCOMES = {"PENDING", "SUCCEEDED", "FAILED", "CANCELLED", "UNKNOWN"}
# 数据库派生筛选复用此表，旧审计无需回填也能与列表保持相同结果。
# 管理命令尝试不证明设备已提供SSH服务，只有后续ready事件才可判为成功。
ACTION_OUTCOMES = {
    "login_failed": "FAILED", "coredump_export_failed": "FAILED",
    "coredump_export_cancelled": "CANCELLED",
    "authenticate_resource_credentials_rejected": "FAILED",
    "authenticate_resource_device_error": "FAILED",
    "slave-ssh-bootstrap-host-attempt": "UNKNOWN",
    "slave-ssh-bootstrap-temporary-attempt": "UNKNOWN",
}
_TARGET_COLLECTIONS = {
    "tasks": {"id": 1, "name": 1, "ip": 1}, "resources": {"id": 1, "name": 1, "ip": 1},
    "templates": {"id": 1, "name": 1}, "users": {"id": 1, "username": 1, "displayName": 1},
    "tokens": {"id": 1, "name": 1},
    "nodes": {"id": 1, "name": 1}, "node_configs": {"id": 1, "name": 1},
    "jobs": {"id": 1, "name": 1, "taskId": 1}, "commands": {"id": 1, "taskId": 1, "kind": 1},
    "coredump_files": {"id": 1, "name": 1, "resourceId": 1},
    "coredump_exports": {"id": 1, "filename": 1},
}


def event_outcome(item: dict) -> str:
    """按事件本身的语义推导结果，兼容未持久化展示字段的历史记录。"""
    if item.get("outcome") in _TERMINAL_OUTCOMES:
        return item["outcome"]
    if item.get("action") in ACTION_OUTCOMES:
        return ACTION_OUTCOMES[item["action"]]
    if item.get("type") == "COREDUMP_MOUNT" and item.get("status") in COREDUMP_MOUNT_OUTCOMES:
        return COREDUMP_MOUNT_OUTCOMES[item["status"]]
    if item.get("responseComplete") is False:
        return "UNKNOWN"
    if item.get("status") in _TERMINAL_OUTCOMES:
        return item["status"]
    if isinstance(item.get("httpStatus"), int):
        if item["httpStatus"] == 202:
            return "PENDING"
        return "FAILED" if item["httpStatus"] >= 400 else "SUCCEEDED"
    event_type = item.get("type")
    if event_type in {"CONNECTION_GAP", "CLOCK_ROLLBACK", "IDLE_TIMEOUT", "READ_ERROR"}:
        return "UNKNOWN"
    if event_type in _PRESSURE_EVENTS:
        return "SUCCEEDED" if item.get("level") == "NORMAL" else "UNKNOWN"
    if event_type == "DEBUG_MODE":
        if item.get("phase") in DEBUG_MODE_OUTCOMES:
            return DEBUG_MODE_OUTCOMES[item["phase"]]
        return "FAILED" if item.get("debugError") else "SUCCEEDED"
    return "SUCCEEDED"


def event_level(item: dict, outcome: str | None = None) -> str:
    """将业务压力等级转换为展示告警级别，避免把 NORMAL 当作日志级别返回。"""
    outcome = outcome or event_outcome(item)
    event_type = item.get("type")
    if event_type in _PRESSURE_EVENTS:
        pressure = item.get("level")
        return "ERROR" if pressure == "CRITICAL" else "WARNING" if pressure != "NORMAL" else "INFO"
    if item.get("level") in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        return item["level"]
    if outcome == "FAILED":
        return "ERROR"
    if outcome in {"UNKNOWN", "CANCELLED"}:
        return "WARNING"
    return "INFO"


def _summary(item: dict) -> str:
    """提供无需读取原始事件内容的中文短摘要。"""
    if item.get("summary"):
        return redact_text(str(item["summary"]))
    if item.get("action"):
        return ACTION_SUMMARIES.get(item["action"], "执行管理操作")
    if item.get("type") == "DEBUG_MODE" and item.get("phase") in DEBUG_MODE_SUMMARIES:
        return DEBUG_MODE_SUMMARIES[item["phase"]]
    if item.get("type") == "COREDUMP_MOUNT" and item.get("status") in COREDUMP_MOUNT_SUMMARIES:
        return COREDUMP_MOUNT_SUMMARIES[item["status"]]
    if item.get("type"):
        return EVENT_SUMMARIES.get(item["type"], "记录运行事件")
    if item.get("route"):
        return f"HTTP 请求：{item.get('method', 'REQUEST')} {item['route']}"
    return "记录平台事件"


def runtime_event_summary_clause(value: str) -> dict:
    """将用户可见摘要转换为运行事件的兼容筛选条件。

    旧接口的 ``type`` 仍精确匹配内部代码；本条件额外允许按中文摘要字面
    子串筛选，并保留已持久化自定义摘要。查询条件只含 JSON 基础类型，游标可
    以其稳定绑定续页请求。
    """
    needle = value.strip()
    pattern = {"$regex": re.escape(needle), "$options": "i"}
    clauses = [{"summary": pattern}]
    upper = needle.upper()
    matching_types = [event_type for event_type, summary in EVENT_SUMMARIES.items()
                      if needle.casefold() in summary.casefold() or upper in event_type]
    if matching_types:
        clauses.append({"type": {"$in": matching_types}})
    matching_statuses = [status for status, summary in COREDUMP_MOUNT_SUMMARIES.items()
                         if needle.casefold() in summary.casefold()]
    if matching_statuses:
        clauses.append({"type": "COREDUMP_MOUNT", "status": {"$in": matching_statuses}})
    matching_phases = [phase for phase, summary in DEBUG_MODE_SUMMARIES.items()
                       if needle.casefold() in summary.casefold()]
    if matching_phases:
        clauses.append({"type": "DEBUG_MODE", "phase": {"$in": matching_phases}})
    if re.fullmatch(r"[A-Za-z0-9_:-]+", needle):
        clauses.append({"type": needle})
    return {"$or": clauses}


def audit_event_summary_clause(value: str) -> dict:
    """将审计页面的中文事件摘要转换为动作和持久摘要的兼容条件。"""
    needle = value.strip()
    pattern = {"$regex": re.escape(needle), "$options": "i"}
    matching_actions = [action for action, summary in ACTION_SUMMARIES.items()
                        if needle.casefold() in summary.casefold() or needle.casefold() in action.casefold()]
    clauses = [{"summary": pattern}]
    if matching_actions:
        clauses.append({"action": {"$in": matching_actions}})
    if re.fullmatch(r"[A-Za-z0-9_:-]+", needle):
        clauses.append({"action": needle})
    return {"$or": clauses}


def _reason(item: dict) -> str | None:
    """从可诊断字段提取单一安全原因，优先处理明确失败和异常字段。"""
    for field in ("reason", "error", "debugError", "message"):
        value = item.get(field)
        if value:
            return redact_text(str(redact(value)))
    return None


async def _documents_by_id(db, collection: str, identifiers: set[str]) -> dict[str, dict]:
    """仅投影展示所需字段批量读取关联对象，禁止把凭据或散列带入事件页面。"""
    if not identifiers:
        return {}
    return {item["id"]: item async for item in db[collection].find(
        {"id": {"$in": list(identifiers)}}, projection=_TARGET_COLLECTIONS[collection]) if item.get("id")}


async def present_events(db, items: Iterable[dict]) -> list[dict]:
    """批量解析主体、任务和目标名称，避免分页条目逐行查询造成 N+1。"""
    # 历史集合请求可从路由补齐类型；未保存的实体 ID 不猜测、不回填数据库。
    raw_items = [({**request_target(item["route"], {"task_id": item.get("taskId")}), **item}
                  if item.get("route") and item.get("method") else item) for item in items]
    actor_ids = {str(item["actor"]) for item in raw_items if item.get("actor")}
    target_ids = {str(item["targetId"]) for item in raw_items if item.get("targetId")}
    task_ids = {str(item["taskId"]) for item in raw_items if item.get("taskId")} | target_ids
    users = await _documents_by_id(db, "users", actor_ids | target_ids)
    source_tokens, source_nodes = await event_source_documents(db, raw_items)
    file_ids = target_ids | {str(item["fileId"]) for item in raw_items if item.get("fileId")}
    documents = {name: await _documents_by_id(
        db, name, task_ids if name == "tasks" else file_ids if name == "coredump_files" else target_ids,
    ) for name in _TARGET_COLLECTIONS if name != "users"}
    documents["users"] = users
    linked_task_ids = task_ids | {str(item["taskId"]) for name in ("jobs", "commands")
                                  for item in documents[name].values() if item.get("taskId")}
    if linked_task_ids != task_ids:
        documents["tasks"] = await _documents_by_id(db, "tasks", linked_task_ids)
    resource_ids = ({str(item["resourceId"]) for item in raw_items if item.get("resourceId")} |
                    {str(item["resourceId"]) for item in documents["tasks"].values() if item.get("resourceId")} |
                    {str(item["resourceId"]) for item in documents["coredump_files"].values() if item.get("resourceId")})
    documents["resources"] = await _documents_by_id(db, "resources", resource_ids | target_ids)
    result = []
    for raw in raw_items:
        item = public(redact(raw))
        for forbidden in ("authorization", "headers", "body", "response", "responseBody", "requestBody"):
            item.pop(forbidden, None)
        outcome = event_outcome(item)
        item.update(summary=_summary(item), outcome=outcome, level=event_level(item, outcome))
        reason = _reason(item)
        if reason:
            item["reason"] = reason
        else:
            item.pop("reason", None)
        for diagnostic in ("error", "message", "debugError"):
            item.pop(diagnostic, None)
        if user := users.get(str(item.get("actor"))):
            item["actorName"] = user.get("displayName") or user.get("username") or user["id"]
        task = documents["tasks"].get(str(item.get("taskId") or item.get("targetId")))
        if task:
            item.setdefault("taskId", task["id"])
            item["taskName"] = task.get("name") or task["id"]
            item["deviceIp"] = task.get("ip")
            item.setdefault("resourceId", task.get("resourceId"))
        target_id = str(item.get("targetId") or "")
        if target_id:
            target = next((group[target_id] for group in documents.values() if target_id in group), None)
            target_name = target.get("name") or target.get("filename") if target else None
            if target and target_id in users:
                target_name = target.get("displayName") or target.get("username") or target_id
            item["targetName"] = item.get("targetName") or target_name or target_id
            if target and target_id in documents["resources"]:
                item["resourceId"] = target_id
                item["deviceIp"] = target.get("ip")
            if target and target.get("taskId") and not item.get("taskName"):
                linked_task = documents["tasks"].get(str(target["taskId"]))
                if linked_task:
                    item["taskId"] = linked_task["id"]
                    item["taskName"] = linked_task.get("name") or linked_task["id"]
                    item["deviceIp"] = linked_task.get("ip")
        core_file = documents["coredump_files"].get(str(item.get("fileId")))
        if core_file:
            item["fileName"] = core_file.get("name") or core_file["id"]
            item.setdefault("targetName", item["fileName"])
            item.setdefault("resourceId", core_file.get("resourceId"))
        resource = documents["resources"].get(str(item.get("resourceId")))
        if resource:
            item["resourceName"] = resource.get("name") or resource["id"]
            item["deviceIp"] = resource.get("ip") or item.get("deviceIp")
        item.update(event_source(item, users=users, tokens=source_tokens, nodes=source_nodes, task=task))
        result.append(item)
    return result
