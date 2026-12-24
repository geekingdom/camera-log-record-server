"""接口文档的合成请求与响应示例；禁止读取实际账号、设备或运行配置。"""

LOCAL_STAMP = "2026-09-09T18:00:00"
STAMP = "2026-09-09T18:00:00+08:00"
TASK = {"id": "task-example", "resourceId": "resource-example", "name": "大厅日志", "protocol": "SSH", "sshTarget": "HOST",
        "ip": "192.0.2.10", "port": 22, "status": "STOPPED", "desiredState": "STOPPED",
        "createdBy": "user-example", "createdByName": "集成账号", "version": 1}
RESOURCE = {"id": "resource-example", "name": "大厅设备", "kind": "HIKVISION_NETWORK", "ip": "192.0.2.10",
            "model": "DS-2CD", "subSerialNumber": "SN-EXAMPLE", "softwareVersion": "V5.10 build 260612",
            "createdBy": "user-example", "createdByName": "集成账号",
            "taskCount": 1, "activeTaskCount": 0, "unsettledTaskCount": 0, "tasks": [TASK], "tasksTruncated": False,
            "tasksUrl": "/api/v1/tasks?resourceId=resource-example", "version": 1}
USER = {"id": "user-example", "username": "integration-user", "displayName": "集成账号", "isAdmin": False, "role": "USER", "effectiveRole": "USER", "permissionsExpiresOn": None, "permissionsExpired": False,
        "enabled": True, "scopes": ["tasks:read", "logs:read", "logs:download", "templates:read", "templates:write", "service-tokens:read", "commands:send"], "version": 1}
TEMPLATE = {"id": "template-example", "name": "日志模板", "description": "示例", "version": 1,
            "createdBy": "user-example", "createdByName": "集成账号", "sharedWith": ["shared-user-example"],
            "sharedWithAll": False, "initialCommands": [{"command": "ls"}], "scheduledCommands": []}
JOB = {"id": "job-example", "taskId": "task-example", "kind": "DOWNLOAD", "status": "QUEUED", "progress": 0}
COMMAND = {"id": "command-example", "taskId": "task-example", "kind": "MANUAL", "command": "ls", "status": "QUEUED"}
COMMON_COMMAND = {"id": "common-command-example", "command": "ifconfig", "description": "查看网络地址",
                  "enabled": True, "version": 1, "createdAt": STAMP, "updatedAt": STAMP}
NODE = {"id": "collector-01", "url": "http://192.0.2.20:18081", "capacity": 100, "accepting": True,
        "drainingTasks": 0,
        "isGeneralNode": True, "resourceNetworks": [], "writeLatencyLimitMs": 200,
        "performance": {"mode": "AUTO", "bufferMiB": 64, "writeConcurrency": 4, "batchKiB": 256,
                        "flushIntervalMs": 100, "readMiBPerSecond": 50},
        "performanceRecommendation": {"available": True, "reason": "基于新鲜节点资源限制的保守推荐",
            "policy": {"mode": "AUTO", "bufferMiB": 64, "writeConcurrency": 4, "batchKiB": 256,
                       "flushIntervalMs": 100, "readMiBPerSecond": 25},
            "resources": {"effectiveCpu": 4, "memoryLimitBytes": 2147483648,
                          "memoryAvailableBytes": 1073741824, "source": "CGROUP_V2"}, "reportedAt": STAMP},
        "version": 1, "registered": True, "online": True}
VALUES = {"name": "示例名称", "username": "integration-user", "password": "Example-password-123!",
          "currentPassword": "Example-current-123!", "newPassword": "Example-new-password-123!",
          "ip": "192.0.2.10", "port": 22, "resourceId": "resource-example", "taskId": "task-example",
          "nodeId": "collector-01", "url": "http://192.0.2.20:8001", "command": "ls",
          "confirmation": "CONFIRM_NODE_ISOLATED", "evidence": "管理员已通过基础设施关闭旧节点，工单INC-EXAMPLE",
          "scopes": ["tasks:read", "logs:read"], "network": "192.0.2.0/24", "displayName": "集成账号"}


def schema_example(schema, schemas, name="", depth=0):
    """按真实输入Schema递归构造示例，使用固定文档地址和虚拟凭据。"""
    if depth > 12:
        return None
    if "$ref" in schema:
        return schema_example(schemas[schema["$ref"].split("/")[-1]], schemas, name, depth + 1)
    if name in {"start", "receivedFrom"}:
        return LOCAL_STAMP
    if name in {"end", "receivedTo"}:
        return "2026-09-09T19:00:00"
    if name in VALUES:
        return VALUES[name]
    if "default" in schema:
        return schema["default"]
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return schema["enum"][0]
    if schema.get("pattern") == r"^\d{4}-\d{2}$":
        return "2026-09"
    if schema.get("pattern") == r"^\d{4}-\d{2}-\d{2}$":
        return "2026-09-09"
    if "anyOf" in schema:
        return schema_example(next(item for item in schema["anyOf"] if item.get("type") != "null"), schemas, name, depth + 1)
    if schema.get("type") == "object":
        return {key: schema_example(value, schemas, key, depth + 1) for key, value in schema.get("properties", {}).items()}
    if schema.get("type") == "array":
        return [schema_example(schema.get("items", {}), schemas, depth=depth + 1)] if schema.get("minItems", 0) else []
    if schema.get("type") == "boolean":
        return False
    if schema.get("type") in ("integer", "number"):
        value = max(1, schema.get("minimum", 1), schema.get("exclusiveMinimum", 0) + 1)
        return int(value) if schema.get("type") == "integer" else value
    if schema.get("format") in ("date-time", "date"):
        return LOCAL_STAMP if schema["format"] == "date-time" else "2026-09-09"
    return "example"


def request_example(schema, schemas):
    """在Schema默认值之上补齐有业务含义的任务、查询及下载示例。"""
    if "anyOf" in schema:
        return request_example(next(item for item in schema["anyOf"] if item.get("type") != "null"), schemas)
    name = schema.get("$ref", "").split("/")[-1]
    if name == "ResourceBatchInput":
        return {"items": [{"kind": "HIKVISION_NETWORK", "ip": "192.0.2.10", "username": "admin",
                           "password": "Example-password-123!", "authType": "DIGEST",
                           "enableCoredumpMonitor": False, "enableResourceMonitor": False}]}
    if name == "BlockedRestart":
        return {"confirmIsolation": False}
    if name == "SearchCreate":
        return {"taskId": "task-example", "start": LOCAL_STAMP, "end": "2026-09-09T19:00:00", "keyword": ""}
    if name == "DownloadCreate":
        return {"taskId": "task-example", "start": "2026-10-19T12:18:41", "end": "2026-10-19T15:10:08", "allowPartial": False}
    if name == "CoredumpExportCreate":
        return {"fileIds": ["coredump-example"]}
    if name == "TaskPatch":
        return {"version": 1, "name": "更新后的任务名称", "sshTarget": "SLAVE_1"}
    if name == "NodeConfigPatch":
        return {"version": 1, "writeLatencyLimitMs": 500,
                "performance": {"mode": "MANUAL", "bufferMiB": 128, "writeConcurrency": 6,
                                "batchKiB": 512, "flushIntervalMs": 80, "readMiBPerSecond": 75}}
    if name == "CommonCommandPatch":
        return {"version": 1, "description": "查看网络地址与接口状态", "enabled": True}
    if name == "RegistrationInput":
        return {"displayName": "集成账号", "username": "integration-user",
                "password": "Example-password-123!", "confirmPassword": "Example-password-123!"}
    if name == "ManualInput":
        return {"title": "平台使用手册", "format": "markdown", "filename": "manual.md",
                "body": "# 平台使用手册\n\n此示例由在线编辑保存。", "published": False, "assets": []}
    if name == "ManualEdit":
        return {"title": "平台使用手册", "format": "markdown", "filename": "manual.md",
                "body": "# 平台使用手册\n\n此示例由在线编辑保存。", "published": False,
                "assets": [], "version": 1}
    return schema_example(schema, schemas)


def page(item):
    return {"items": [item], "total": 1, "page": 1, "pageSize": 20}


def response_example(path, method, status):
    """返回代表性的成功响应字段；空响应和二进制使用明确的协议示例。"""
    if path.startswith("/api/v1/manuals/") and (path.endswith("/content") or "/assets/" in path):
        return "<原始文件二进制流；Markdown为UTF-8正文，HTML使用隔离渲染，图片按校验后的MIME返回>"
    if status == 204:
        return None
    if path == "/api/v1/admission/availability":
        return {"available": True, "reason": ""}
    if path == "/api/v1/dashboard":
        return {
            "generatedAt": STAMP, "date": "2026-09-09", "days": 7,
            "range": {"startDate": "2026-09-03", "endDate": "2026-09-09"},
            "overview": {"resources": 1, "onlineResources": 1, "collectingTasks": 0, "tasks": 1, "nodes": 1},
            "availability": {"logs": True, "nodes": True},
            "daily": [{"date": "2026-09-09", "bytes": 1024, "fileCount": 1}],
            "topResources": [{"resourceId": "resource-example", "name": "大厅设备", "ip": "192.0.2.10", "bytes": 1024, "fileCount": 1}],
            "topResourcesTruncated": False,
            "coredumps": {"resourceCount": 0, "fileCount": 0, "bytes": 0, "items": [], "truncated": False},
            "nodes": [{"id": "collector-01", "name": "采集节点", "healthLevel": "HEALTHY", "reasons": [], "accepting": True, "activeTasks": 0, "capacity": 100, "inputBytesPerSecond": 0, "lastHeartbeat": STAMP}],
            "notes": ["日志统计基于已登记目录的原始分卷 bytes，受目录保留和发布时机影响，不代表实时物理 I/O。"],
        }
    if path == "/api/v1/resources/batch":
        return {"items": [RESOURCE]}
    if path == "/health":
        return {"status": "ok"}
    if path.endswith("/credential"):
        return {"username": "admin", "password": "<设备资源已保存的密码>"}
    if path == "/metrics":
        return "# TYPE camera_tasks gauge\ncamera_tasks 2\n"
    if path.endswith("/authentication-records"):
        return page({"id": "authentication-example", "resourceId": "resource-example", "createdAt": STAMP,
                     "latestAt": STAMP, "occurrenceCount": 12,
                     "source": "PERIODIC", "result": "SUCCESS", "modelBefore": "DS-2CD", "modelAfter": "DS-2CD",
                     "serialBefore": "SN-OLD", "serialAfter": "SN-NEW", "identityChanged": True,
                     "initialAuthentication": False, "message": "认证成功，设备身份已变化"})
    if path.endswith("/coredump-monitor"):
        return {"active": True, "ownerTask": {"id": "task-example", "name": "值守采集"}, "mountStatus": "MOUNTED"}
    if path.endswith("/resource-metric-dates"):
        return {"days": ["2026-10-19", "2026-10-20"]}
    if path.endswith("/resource-metrics"):
        return {"items": [{"sampledAt": STAMP, "status": "PARTIAL", "configVersion": 1,
                           "identity": {"model": "DS-2CD", "subSerialNumber": "SN-EXAMPLE"},
                           "values": [{"id": "mem-available", "name": "MemAvailable", "value": 328424, "unit": "KB"},
                                      {"id": "cpu-idle", "name": "CPU idle", "value": 43.7, "unit": "%"}],
                           "errors": [{"scope": "slab", "code": "METRIC_NOT_FOUND"}]}],
                "nextCursor": None, "owner": {"id": "task-example", "name": "值守采集"},
                "config": {"version": 1, "intervalSeconds": 60, "retentionDays": 90,
                           "items": [{"id": "mem-available", "name": "MemAvailable", "unit": "KB", "enabled": True},
                                     {"id": "cpu-idle", "name": "CPU idle", "unit": "%", "enabled": True}]}}
    if "coredump" in path:
        if path.endswith("/browser-session"):
            return {"url": path.removesuffix("/browser-session") + "/content", "expiresInSeconds": 300}
        if path.endswith("/content"):
            return "<二进制 coredump 或 ZIP STORE；支持 Range: bytes=0-1048575 和 If-Range>"
        if path.endswith("/coredumps"):
            return page({"id": "coredump-example", "resourceId": "resource-example", "nodeId": "collector-01",
                         "name": "core-example", "status": "RECEIVING", "size": 1048576,
                         "receivedAt": STAMP, "firstSeenAt": STAMP, "sourceModifiedAt": STAMP,
                         "sourceState": "OBSERVING", "sourceObservedAt": STAMP,
                         "sourceUnchangedSince": STAMP, "sourceStableAt": None, "version": 1})
        return {"id": "coredump-export-example", "kind": "COREDUMP_EXPORT", "status": "QUEUED",
                "createdAt": STAMP, "expiresAt": "2026-09-10T18:00:00+08:00"}
    if path.endswith("/browser-session"):
        return {"url": "/api/v1/downloads/job-example/content", "expiresInSeconds": 300}
    if path.endswith("/content"):
        if "/downloads/" in path:
            return "<二进制 .tar.gz 或 .zip；支持 Range: bytes=0-1048575>"
        return {"fileId": "file-example", "sessionId": "session-example", "data": "bG9nCg==", "nextOffset": 4}
    if path.endswith("/results"):
        return page({"fileId": "file-example", "offset": 6, "lineStartFileId": "file-example",
                     "lineStartOffset": 0, "text": "[DSP] ERROR device disconnected"}) | {
                         "truncated": False, "status": "SUCCEEDED"}
    if path.endswith("/search-index-status"):
        return {
            "enabled": True, "status": "READY", "totalFiles": 24, "coveredFiles": 24,
            "coverageComplete": True, "latestIndexedHour": STAMP,
            "contiguousCoveredThrough": STAMP, "truncated": False, "fallback": "RAW_SCAN",
        }
    if path.endswith("/downloads"):
        return page(JOB | {"downloadAvailable": True})
    if path.endswith("/log-hours"):
        return page({"hourId": STAMP, "hour": STAMP, "status": "READY", "integrity": "VERIFIED",
                     "files": [{"id": "file-example", "bytes": 1024}], "bytes": 1024, "archiveBytes": 512})
    if path.endswith("/log-days"):
        return {"days": ["2026-09-10", "2026-09-11"]}
    if path.endswith("/log-gap-catalog"):
        return {"items": [{"fileId": "file-example", "sessionId": "session-example", "start": 1024, "end": 65536}],
                "nextCursor": None, "unrecoverable": []}
    if "/log-files/" in path:
        return {"id": "file-example", "taskId": "task-example", "status": "READY", "bytes": 10485760,
                "nodeId": "collector-01", "runId": "run-example", "sessionId": "session-example",
                "archiveName": "设备日志-192.0.2.10-20260911-0800-0900.tar.gz"}
    if path.endswith("/command-executions"):
        return page(COMMAND | {"kind": "SCHEDULED", "commandId": "periodic-example", "command": "ps",
                               "commandSource": "SNAPSHOT", "attempt": 2, "totalExecutions": 5,
                               "intervalSeconds": 60}) | {
            "runId": "run-example", "scheduledCommands": [{"id": "periodic-example", "command": "ps",
                "totalExecutions": 5, "intervalSeconds": 60, "attempts": 2}],
        }
    if path.endswith("/users/permissions"):
        return {"scopes": [{"value": "tasks:read", "label": "查看设备与任务", "fixed": True}]}
    if path.endswith("/users/share-targets"):
        return page({"id": "shared-user-example", "username": "shared-user", "displayName": "可共享用户"})
    if "/common-commands" in path:
        return page(COMMON_COMMAND) if method == "GET" else COMMON_COMMAND
    if "/commands" in path:
        return COMMAND
    if any(path.endswith("/" + action) for action in ("start", "stop", "pause", "resume", "restart")) or "/operations/" in path:
        return {"id": "operation-example", "taskId": "task-example", "status": "PENDING",
                "desiredState": "STOPPED" if path.endswith("/stop") else "PAUSED" if path.endswith("/pause") else "RUNNING"}
    if "/log-searches" in path or "/downloads" in path:
        return JOB | {"kind": "SEARCH" if "/log-searches" in path else "DOWNLOAD"}
    if "/resources" in path:
        if path.endswith("/authenticate"):
            return {key: RESOURCE[key] for key in ("model", "subSerialNumber", "softwareVersion")}
        return page(RESOURCE) if method == "GET" and path.endswith("/resources") else RESOURCE
    if "/command-templates" in path:
        return page(TEMPLATE) if method == "GET" and path.endswith("/command-templates") else TEMPLATE
    if "/tasks" in path:
        return page(TASK) if method == "GET" and path.endswith("/tasks") else TASK
    if "/auth/" in path:
        return {"user": USER}
    if path == "/api/v1/users/creators":
        return page({"id": "user-example", "username": "integration-user", "displayName": "集成账号"})
    if "/users" in path:
        return page(USER) if method == "GET" else USER
    if "/service-tokens" in path:
        if path.endswith("/reveal"):
            return {"token": "<SERVICE_TOKEN>"}
        token = {"id": "token-example", "name": "第三方集成", "userId": "user-example", "version": 1,
                 "revoked": False, "expiresAt": STAMP, "effectiveStatus": "ACTIVE",
                 "user": {"id": "user-example", "username": "integration", "displayName": "集成账号",
                          "enabled": True, "deletedAt": None}}
        if method == "GET":
            return page(token)
        return token if method == "PATCH" else token | {"token": "<SERVICE_TOKEN>"}
    if "/ip-policy" in path:
        return {"version": 1, "enabled": False, "rules": [], "clientIp": "192.0.2.100"}
    if "/display-settings" in path:
        return {"liveLogBufferMiB": 10}
    if "/platform-settings" in path:
        return {"retentionDays": 7, "clusterCapacity": 500, "liveLogBufferMiB": 10, "logSegmentMiB": 10, "recordRetention": {"auditDays": 90, "eventDays": 90, "runDays": 90},
                "version": 1, "updatedAt": STAMP}
    if "/nodes" in path:
        if path.endswith("/history"):
            return {"nodeId": "collector-01", "start": STAMP, "end": STAMP, "intervalMinutes": 1,
                    "points": [{"bucket": STAMP, "online": True, "health": "HEALTHY", "accepting": True,
                                "activeTasks": 1, "capacity": 100, "writeLatencyMs": 12.5, "cpuPercent": 31.2,
                                "memoryPercent": 48.6, "diskPercent": 40.1,
                                "storage": [{"filesystemId": "1", "roles": ["log", "archiveScratch"], "status": "OK", "percent": 40.1}]}]}
        if path.endswith("/confirm-isolation"):
            return {"nodeId": "collector-01", "status": "ISOLATED"}
        return {"items": [NODE]} if method == "GET" else NODE
    if path.endswith("events"):
        return page({"id": "event-example", "createdAt": STAMP, "level": "INFO", "outcome": "SUCCEEDED",
                     "summary": "任务控制请求已受理", "taskId": "task-example", "requestId": "request-example"})
    return {"version": "1.0", "operations": []}
