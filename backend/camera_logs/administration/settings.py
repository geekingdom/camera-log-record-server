"""提供管理员可修改的平台保留期和节点准入配置。

节点进程写入的心跳保存在 ``nodes``，管理配置单独保存在 ``node_configs``，
避免心跳覆盖人工设置，也避免登记请求伪造在线节点。
"""

from inspect import isawaitable
from ipaddress import ip_address
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, Header, HTTPException, Query, Request
from fastapi import Path as ApiPath
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from camera_logs.administration.node_lifecycle import delete_node
from camera_logs.common.audited_mutations import audited_mutation
from camera_logs.common.config import (
    DEFAULT_CLUSTER_CAPACITY,
    MAX_CLUSTER_CAPACITY,
    MAX_NODE_CAPACITY,
)
from camera_logs.common.database import now
from camera_logs.common.observability import (
    DEFAULT_SERVICE_LOG_RETENTION_DAYS,
    MAX_SERVICE_LOG_RETENTION_DAYS,
    apply_service_log_retention_days,
)
from camera_logs.common.retention_config import RecordRetentionConfig, retention_config
from camera_logs.common.security import actor, authorize
from camera_logs.logs.segment_size import (
    DEFAULT_LOG_SEGMENT_MIB,
    MAX_LOG_SEGMENT_MIB,
    MIN_LOG_SEGMENT_MIB,
    is_valid_log_segment_mib,
    normalize_log_segment_mib,
)
from camera_logs.node.health import fresh
from camera_logs.node.input_admission import (
    DEFAULT_INPUT_RATE_LIMIT_MIB,
    MAX_INPUT_RATE_LIMIT_MIB,
    input_rate_limit,
)
from camera_logs.node.performance import PerformancePolicy
from camera_logs.node.performance_recommendation import performance_recommendation
from camera_logs.node.resource_routing import normalize_resource_networks, routing_config
from camera_logs.node.worker_restart import public_restart_request
from camera_logs.node.write_pressure import (
    DEFAULT_WRITE_LATENCY_LIMIT_MS,
    MAX_WRITE_LATENCY_LIMIT_MS,
    write_latency_limit,
)
from camera_logs.resource_metrics.models import (
    ResourceMonitorConfig,
    default_monitor_config,
    parse_monitor_config,
)

PLATFORM_SETTINGS_ID = "platform"
DEFAULT_RETENTION_DAYS = 7
MAX_RETENTION_DAYS = 3650
DEFAULT_LIVE_LOG_BUFFER_MIB = 10
MIN_LIVE_LOG_BUFFER_MIB = 1
MAX_LIVE_LOG_BUFFER_MIB = 100
class SettingsModel(BaseModel):
    """管理员配置请求模型拒绝额外字段，防止未知参数被静默保存。"""

    model_config = ConfigDict(extra="forbid")


class ResourceExpiryConfig(SettingsModel):
    """定义资源自动到期删除的显式开关和有限保留期。"""

    enabled: bool = Field(default=False, description='是否启用设备资源自动到期软删除；默认 false，关闭时后台不扫描资源。')
    days: int = Field(default=30, ge=1, le=365, strict=True, description='资源自创建时间起保留的天数，整数1至365；超过该期限后由低频维护任务软删除。')


class PlatformSettingsPatch(SettingsModel):
    """平台保留期更新携带乐观锁版本，避免后写覆盖其他管理员修改。"""

    retentionDays: int = Field(ge=1, le=MAX_RETENTION_DAYS, strict=True, description='采集原始日志及其小时归档的保留天数；活动引用受保护，下载副本按制品独立保留期处理。')
    clusterCapacity: int | None = Field(default=None, ge=1, le=MAX_CLUSTER_CAPACITY, strict=True, description='平台允许同时运行的全部采集任务总上限。')
    liveLogBufferMiB: int | None = Field(default=None, ge=MIN_LIVE_LOG_BUFFER_MIB,
                                          le=MAX_LIVE_LOG_BUFFER_MIB, strict=True,
                                          description="实时日志页面允许保留在浏览器内存中的最大数据量，单位MiB")
    serviceLogRetentionDays: int | None = Field(default=None, ge=1, le=MAX_SERVICE_LOG_RETENTION_DAYS,
                                                 strict=True, description="API 和 Worker 服务运行 JSONL 的保留天数")
    logSegmentMiB: int | None = Field(default=None, ge=MIN_LOG_SEGMENT_MIB, le=MAX_LOG_SEGMENT_MIB,
                                      strict=True,
                                      description="单个原始日志分片最大大小，单位MiB；取值为10至510的5 MiB步长，或512。Worker每秒刷新，刷新成功后新分片生效；已打开分片按原上限收尾；下载作业启动时固定该值。")
    resourceMonitor: ResourceMonitorConfig | None = Field(default=None, description='管理员维护的设备 CPU 与内存采样配置，保存后下一轮采样生效。')
    recordRetention: RecordRetentionConfig | None = Field(default=None, description='审计、运行事件及已结束运行明细的保留天数；0禁用对应维护，活动及不确定引用继续保护。')
    resourceExpiry: ResourceExpiryConfig | None = Field(default=None, description='设备资源按创建时间自动软删除配置；默认关闭，启用后仅标记超期资源并沿用任务停止和连接隔离收尾，不删除原始日志。')
    version: int = Field(ge=1, strict=True, description='当前配置版本号，用于乐观锁并发修改校验。')

    @field_validator("logSegmentMiB")
    @classmethod
    def validate_log_segment_mib(cls, value):
        """允许常规五 MiB 档位及物理分片支持的 512 MiB 上限端点。"""
        if value is not None and not is_valid_log_segment_mib(value):
            raise ValueError("日志分片大小必须为10至510的5 MiB步长，或512 MiB")
        return value


class NodeRegistration(SettingsModel):
    """定义管理员托管的节点配置，未登记 worker 保留原有部署兼容行为。"""

    id: str = Field(min_length=1, max_length=128, description='Worker 的固定节点 ID，须与其 NODE_ID 配置一致。')
    url: str = Field(min_length=1, max_length=2048, description='Worker 节点供平台回调和代理访问的 HTTP(S) 根地址。')
    capacity: int = Field(ge=1, le=MAX_NODE_CAPACITY, strict=True, description='该 Worker 节点允许同时承载的采集任务数量。')
    accepting: bool = Field(default=True, description='节点是否接受调度器分配新的采集任务。')
    inputRateLimitMiB: int = Field(default=DEFAULT_INPUT_RATE_LIMIT_MIB, ge=0, le=MAX_INPUT_RATE_LIMIT_MIB, strict=True,
                                    description="日志输入速率准入上限，单位MiB/s；0禁用，达到上限暂停分配新任务，不停止已有采集")
    writeLatencyLimitMs: int = Field(default=DEFAULT_WRITE_LATENCY_LIMIT_MS, ge=1, le=MAX_WRITE_LATENCY_LIMIT_MS, strict=True,
                                     description="最差会话写入延迟阈值，单位毫秒，整数1至60000，默认200；达到75%预警。最差会话超限时，少数慢会话且写槽和缓冲仍有余量仅告警；执行器/缓冲或多会话整体压力才暂停新任务。旧节点未上报 writeAdmission 时保守按最差会话超限阻断；不主动停止已有采集，Worker 下一心跳周期更新结论。")
    isGeneralNode: bool = Field(default=True, description='是否为可接收全部设备资源的通用节点，默认 true；false 时按资源地址规则准入并优先分配。')
    resourceNetworks: list[str] = Field(default_factory=list, max_length=128, description='非通用节点允许接入的资源 IP 或 CIDR 列表，匹配所属资源地址而非串口连接地址。')
    performance: PerformancePolicy = Field(default_factory=PerformancePolicy,
                                           description="节点采集性能策略；AUTO 使用预算上限自适应，MANUAL 使用明确参数。")

    @field_validator("resourceNetworks")
    @classmethod
    def validate_networks(cls, value):
        """节点允许范围仅匹配资源IP，与平台访问白名单无关。"""
        return normalize_resource_networks(value)

    @model_validator(mode="after")
    def require_dedicated_networks(self):
        """非通用节点必须提供至少一个允许的地址或网段。"""
        if not self.isGeneralNode and not self.resourceNetworks:
            raise ValueError("非通用节点必须配置允许接入的资源IP或网段")
        return self

    @field_validator("id")
    @classmethod
    def normalize_id(cls, value: str) -> str:
        """去除节点标识空白，保证后续 worker 使用的是同一个稳定 ID。"""
        if not value.strip():
            raise ValueError("节点 ID 不能为空")
        return value.strip()

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        """支持容器服务名和内网 HTTP(S) 公布地址，不把客户端白名单用于节点目标。"""
        if any(character.isspace() or ord(character) < 32 for character in value):
            raise ValueError("节点地址不能包含空白或控制字符")
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("节点地址必须是 HTTP 或 HTTPS 地址")
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("节点地址端口必须在 1 到 65535 之间") from exc
        if port is not None and not 1 <= port <= 65535:
            raise ValueError("节点地址端口必须在 1 到 65535 之间")
        if any(character.isspace() for character in parsed.hostname):
            raise ValueError("节点地址主机名不能包含空白字符")
        if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
            raise ValueError("节点地址不得包含用户信息、查询参数、片段或路径")
        try:
            address = ip_address(parsed.hostname)
        except ValueError:
            address = None  # Docker 服务名与 DNS 名由实际部署网络解析。
        if address is not None and address.is_unspecified:
            raise ValueError("节点地址不能使用 0.0.0.0 或 :: 通配监听地址")
        return value.rstrip("/")


class NodeConfigPatch(SettingsModel):
    """节点配置只允许调整准入开关和容量，地址需通过重新登记审核。"""

    version: int = Field(ge=1, strict=True, description='当前配置版本号，用于乐观锁并发修改校验。')
    capacity: int | None = Field(default=None, ge=1, le=MAX_NODE_CAPACITY, strict=True, description='该 Worker 节点允许同时承载的采集任务数量。')
    accepting: bool | None = Field(default=None, description='节点是否接受调度器分配新的采集任务。')
    inputRateLimitMiB: int | None = Field(default=None, ge=0, le=MAX_INPUT_RATE_LIMIT_MIB, strict=True,
                                           description="节点日志输入准入上限MiB/s，0禁用；保存后调度立即读取新配置")
    writeLatencyLimitMs: int | None = Field(default=None, ge=1, le=MAX_WRITE_LATENCY_LIMIT_MS, strict=True,
                                             description="最差会话写入延迟阈值，单位毫秒，整数1至60000，默认200；达到75%预警。最差会话超限时，少数慢会话且写槽和缓冲仍有余量仅告警；执行器/缓冲或多会话整体压力才暂停新任务。旧节点未上报 writeAdmission 时保守按最差会话超限阻断；不主动停止已有采集，Worker 下一心跳周期更新结论。")
    isGeneralNode: bool | None = Field(default=None, description='是否为可接收全部设备资源的通用节点，默认 true；false 时按资源地址规则准入并优先分配。')
    resourceNetworks: list[str] | None = Field(default=None, max_length=128, description='非通用节点允许接入的资源 IP 或 CIDR 列表，匹配所属资源地址而非串口连接地址。')
    performance: PerformancePolicy | None = Field(default=None,
                                                   description="完整替换节点采集性能策略；省略时保留已有策略。")

    @field_validator("resourceNetworks")
    @classmethod
    def validate_networks(cls, value):
        """部分编辑的最终规则需要与数据库已有配置合并后再次检查。"""
        return normalize_resource_networks(value) if value is not None else None


def _reported_at(node: dict | None) -> object | None:
    """把 worker 心跳转换为可序列化的真实报告时间，缺失时明确离线。"""
    return node.get("heartbeat") if node else None


def _is_online(node: dict | None) -> bool:
    """在线状态只根据 worker 心跳计算，登记配置不能使节点显示为在线。"""
    return fresh(_reported_at(node), now(), 30)


def _public_node_config(config: dict, node: dict | None, current=None) -> dict:
    """合并管理员配置与只读心跳事实，不采用 worker 可覆盖字段作为配置值。"""
    result = {
        "id": config["id"],
        "url": config["url"],
        "capacity": config["capacity"],
        "accepting": config["accepting"],
        "version": config["version"],
        "registered": True,
        "inputRateLimitMiB": input_rate_limit(config),
        "writeLatencyLimitMs": write_latency_limit(config),
        "performance": PerformancePolicy.model_validate(config.get("performance") or {}).model_dump(),
        "online": _is_online(node),
        "reportedAt": _reported_at(node),
        "performanceRecommendation": performance_recommendation(node, current),
        "workerRestart": None,
        "drainingTasks": 0,
        **routing_config(config),
    }
    if node:
        result["reportedUrl"] = node.get("url")
        result["urlMismatch"] = node.get("url") != config["url"]
        result["activeTasks"] = node.get("activeTasks", 0)
        result["cleanupTasks"] = node.get("cleanupTasks", 0)
        result["diskPercent"] = node.get("diskPercent")
        result["performanceStatus"] = node.get("performanceStatus")
        result["writeAdmission"] = node.get("writeAdmission")
    return result


def _public_discovered_node(node: dict, current=None) -> dict:
    """公开只由 worker 上报的发现项，不生成管理配置或推断人工准入值。"""
    return {
        "id": node["id"],
        "url": node.get("url", ""),
        "reportedUrl": node.get("url"),
        "capacity": node.get("capacity", 0),
        "accepting": node.get("accepting", False),
        "version": 0,
        "registered": False,
        "inputRateLimitMiB": input_rate_limit(node),
        "writeLatencyLimitMs": write_latency_limit(node),
        "performance": PerformancePolicy().model_dump(),
        "online": _is_online(node),
        "reportedAt": _reported_at(node),
        "performanceRecommendation": performance_recommendation(node, current),
        "activeTasks": node.get("activeTasks", 0),
        "cleanupTasks": node.get("cleanupTasks", 0),
        "diskPercent": node.get("diskPercent"),
        "performanceStatus": node.get("performanceStatus"),
        "writeAdmission": node.get("writeAdmission"),
        **routing_config({}),
    }


async def _draining_task_counts(repo, node_ids: list[str]) -> dict[str, int]:
    """一次聚合统计各节点仍持有精确旧归属的安全排空任务数。"""
    if not node_ids:
        return {}
    # PyMongo Async 返回 awaitable cursor，当前 Motor 兼容层则直接返回 cursor；
    # 两者均须只执行一次聚合，不能退化成按节点逐个 count。
    cursor = repo.db.tasks.aggregate([
        {"$match": {"status": "BLOCKED", "nodeId": {"$in": node_ids},
                    "admissionDrainNodeId": {"$in": node_ids},
                    "$expr": {"$eq": ["$nodeId", "$admissionDrainNodeId"]}}},
        {"$group": {"_id": "$admissionDrainNodeId", "count": {"$sum": 1}}},
    ])
    if isawaitable(cursor):
        cursor = await cursor
    return {str(item["_id"]): int(item["count"]) async for item in cursor}


async def _platform_settings(repo, *, session=None) -> dict:
    """读取或首次初始化系统默认配置；用户 PATCH 传入事务会话。"""
    # GET 可惰性建立系统默认值；用户变更必须传入 session，使初始化、更新和审计同提交。
    timestamp = now()
    configured_default = int(getattr(repo.settings, "retention_days", DEFAULT_RETENTION_DAYS))
    retention_days = configured_default if 1 <= configured_default <= MAX_RETENTION_DAYS else DEFAULT_RETENTION_DAYS
    configured_cluster = int(getattr(repo.settings, "cluster_capacity", 500))
    cluster_capacity = (configured_cluster if 1 <= configured_cluster <= MAX_CLUSTER_CAPACITY
                        else DEFAULT_CLUSTER_CAPACITY)
    return await repo.db.platform_settings.find_one_and_update(
        {"id": PLATFORM_SETTINGS_ID},
        {"$setOnInsert": {"id": PLATFORM_SETTINGS_ID, "retentionDays": retention_days,
                           "clusterCapacity": cluster_capacity,
                           "liveLogBufferMiB": DEFAULT_LIVE_LOG_BUFFER_MIB,
                           "serviceLogRetentionDays": DEFAULT_SERVICE_LOG_RETENTION_DAYS,
                           "logSegmentMiB": DEFAULT_LOG_SEGMENT_MIB,
                           "resourceMonitor": default_monitor_config(),
                           "recordRetention": retention_config(),
                           "resourceExpiry": ResourceExpiryConfig().model_dump(),
                           "version": 1, "createdAt": timestamp, "updatedAt": timestamp}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
        session=session,
    )


def _public_platform_settings(document: dict, repo) -> dict:
    """投影管理员平台配置，历史记录缺少的新字段只在响应中使用兼容默认值。"""
    result = {key: document.get(key) for key in ("retentionDays", "clusterCapacity", "liveLogBufferMiB",
                                                  "serviceLogRetentionDays", "logSegmentMiB", "resourceMonitor",
                                                  "resourceExpiry", "version", "updatedAt")}
    result["resourceMonitor"] = parse_monitor_config(result.get("resourceMonitor"))
    result["recordRetention"] = retention_config(document.get("recordRetention"))
    result["clusterCapacity"] = result["clusterCapacity"] or repo.settings.cluster_capacity
    result["liveLogBufferMiB"] = result["liveLogBufferMiB"] or DEFAULT_LIVE_LOG_BUFFER_MIB
    result["serviceLogRetentionDays"] = result["serviceLogRetentionDays"] or DEFAULT_SERVICE_LOG_RETENTION_DAYS
    result["logSegmentMiB"] = normalize_log_segment_mib(result["logSegmentMiB"])
    result["resourceExpiry"] = ResourceExpiryConfig.model_validate(result.get("resourceExpiry") or {}).model_dump()
    return result


def install_settings_routes(app):
    """安装平台设置和节点配置路由，全部要求管理员作用域。"""
    User = Annotated[dict, Depends(actor)]

    @app.get("/api/v1/platform-settings")
    async def platform_settings(request: Request, user: User):
        """返回版本化平台设置；首次读取建立可审计的默认配置记录。"""
        authorize(user, "admin")
        document = await _platform_settings(request.app.state.repo)
        return _public_platform_settings(document, request.app.state.repo)

    @app.get("/api/v1/display-settings")
    async def display_settings(request: Request, user: User):
        """向所有已登录用户公开实时页面所需的最小显示限制，不泄露管理员配置。"""
        del user
        document = await _platform_settings(request.app.state.repo)
        return {"liveLogBufferMiB": document.get("liveLogBufferMiB") or DEFAULT_LIVE_LOG_BUFFER_MIB}

    @app.patch("/api/v1/platform-settings")
    async def update_platform_settings(body: PlatformSettingsPatch, request: Request, user: User):
        """原子更新保留期，版本不一致时拒绝覆盖并提示客户端刷新。"""
        authorize(user, "admin")
        repo = request.app.state.repo

        async def commit(session):
            """默认记录、版本更新和审计必须在同一可重试事务中提交。"""
            await _platform_settings(repo, session=session)
            document = await repo.db.platform_settings.find_one_and_update(
                {"id": PLATFORM_SETTINGS_ID, "version": body.version},
                {"$set": {"retentionDays": body.retentionDays, "updatedAt": now(),
                           **({"clusterCapacity": body.clusterCapacity} if body.clusterCapacity is not None else {}),
                           **({"liveLogBufferMiB": body.liveLogBufferMiB}
                              if body.liveLogBufferMiB is not None else {}),
                           **({"serviceLogRetentionDays": body.serviceLogRetentionDays}
                              if body.serviceLogRetentionDays is not None else {}),
                           **({"logSegmentMiB": body.logSegmentMiB}
                              if body.logSegmentMiB is not None else {}),
                           **({"recordRetention": body.recordRetention.model_dump()}
                              if body.recordRetention is not None else {}),
                           **({"resourceExpiry": body.resourceExpiry.model_dump()}
                              if body.resourceExpiry is not None else {}),
                           **({"resourceMonitor": parse_monitor_config(body.resourceMonitor.model_dump())}
                              if body.resourceMonitor is not None else {})},
                 "$inc": {"version": 1}},
                return_document=ReturnDocument.AFTER,
                session=session,
            )
            if not document:
                raise HTTPException(409, "平台配置已被其他管理员修改，请刷新后重试")
            return document

        document = await audited_mutation(
            repo, user["id"], "update_platform_settings", PLATFORM_SETTINGS_ID, commit
        )
        # 管理请求所在的 API 进程在事务提交后立即执行新保留期；其它 Worker 由生命周期刷新协程同步。
        await apply_service_log_retention_days(document.get("serviceLogRetentionDays", DEFAULT_SERVICE_LOG_RETENTION_DAYS))
        return _public_platform_settings(document, repo)

    @app.get("/api/v1/admin/nodes")
    async def node_configs(request: Request, user: User):
        """合并登记配置和实际心跳；发现项必须由管理员显式登记才成为配置。"""
        authorize(user, "admin")
        repo = request.app.state.repo
        configs = [item async for item in repo.db.node_configs.find({}).sort("id", 1)]
        heartbeats = {item["id"]: item async for item in repo.db.nodes.find({})}
        configured = {item["id"]: item for item in configs}
        deleted = {item["id"] for item in configs if item.get("deletedAt")}
        items = [
            _public_node_config(configured[identifier], heartbeats.get(identifier))
            if identifier in configured else _public_discovered_node(heartbeats[identifier])
            for identifier in sorted((configured.keys() | heartbeats.keys()) - deleted)
        ]
        # 页面刷新后仍能找到正在进行的受控重启；一次批量查询避免节点列表 N+1。
        restarts = [item async for item in repo.db.worker_restart_requests.find(
            {"nodeId": {"$in": [item["id"] for item in items]}, "active": True}
        )]
        current_restarts = {}
        for restart in restarts:
            current_restarts.setdefault(restart["nodeId"], public_restart_request(restart))
        for item in items:
            item["workerRestart"] = current_restarts.get(item["id"])
        draining = await _draining_task_counts(repo, [item["id"] for item in items])
        for item in items:
            # 任务仍保留旧归属期间才计数；安全收尾后 nodeId 清空，等待重新调度不再算排空。
            item["drainingTasks"] = draining.get(item["id"], 0)
        return {"items": items}

    @app.post("/api/v1/admin/nodes", status_code=201)
    async def register_node(body: NodeRegistration, request: Request, user: User):
        """登记允许部署的节点，不写 nodes 集合，不能以管理请求伪造 worker 心跳。"""
        authorize(user, "admin")
        repo = request.app.state.repo
        timestamp = now()
        document = body.model_dump() | {"version": 1, "createdAt": timestamp, "updatedAt": timestamp}

        async def commit(session):
            """节点配置插入和登记审计共享事务会话，唯一索引冲突由路由保持原语义。"""
            previous = await repo.db.node_configs.find_one({"id": body.id}, session=session)
            if previous and previous.get("deletedAt"):
                document["version"] = previous["version"] + 1
                await repo.db.node_configs.replace_one({"id": body.id}, document, session=session)
                await repo.db.nodes.update_one({"id": body.id}, {"$unset": {"deletedAt": ""}}, session=session)
            else:
                await repo.db.node_configs.insert_one(document, session=session)
            return document

        try:
            await audited_mutation(repo, user["id"], "register_node", body.id, commit)
        except DuplicateKeyError as exc:
            raise HTTPException(409, "节点 ID 已登记") from exc
        heartbeat = await repo.db.nodes.find_one({"id": body.id})
        return _public_node_config(document, heartbeat)

    @app.patch("/api/v1/admin/nodes/{node_id}")
    async def update_node_config(node_id: Annotated[str, ApiPath(description='节点管理列表返回的 Worker 节点 ID，与该节点 NODE_ID 配置一致。')], body: NodeConfigPatch, request: Request, user: User):
        """通过版本锁修改人工准入设置，不触碰 worker 当前写入的心跳数据。"""
        authorize(user, "admin")
        repo = request.app.state.repo
        changes = body.model_dump(exclude={"version"}, exclude_none=True) | {"updatedAt": now()}

        async def commit(session):
            """版本更新、未命中状态判断和审计均使用同一事务快照。"""
            previous = await repo.db.node_configs.find_one(
                {"id": node_id, "version": body.version, "deletedAt": None}, session=session,
            )
            if previous is not None:
                combined = previous | changes
                if not combined.get("isGeneralNode", True) and not combined.get("resourceNetworks"):
                    raise HTTPException(422, "非通用节点必须配置允许接入的资源IP或网段")
            document = await repo.db.node_configs.find_one_and_update(
                {"id": node_id, "version": body.version, "deletedAt": None},
                {"$set": changes, "$inc": {"version": 1}},
                return_document=ReturnDocument.AFTER,
                session=session,
            )
            if document:
                # 同一事务内先关闭持久准入，再将当前精确归属转为等待本机安全收尾。
                # 调度领取也写 node_configs，故并发领取会重试并看到 accepting=false。
                if previous.get("accepting", True) and document.get("accepting") is False:
                    # Collector 在调用任何连接工厂前，必须以完整 owner CAS 将任务写为
                    # CONNECTING。故事务内仍为 PENDING 的精确归属可证明尚未调用工厂；
                    # 直接交还调度保留运行意图与预算，不能把它标 BLOCKED 后永久等待。
                    pending = [task async for task in repo.db.tasks.find(
                        {"nodeId": node_id, "desiredState": "RUNNING", "deletedAt": None,
                         "resourceDeleted": {"$ne": True}, "status": "PENDING"}, session=session,
                    )]
                    for task in pending:
                        released = await repo.db.tasks.update_one(
                            {"id": task["id"], "runId": task["runId"], "generation": task.get("generation"),
                             "nodeId": node_id, "status": "PENDING", "desiredState": "RUNNING"},
                            {"$set": {"nodeId": None, "status": "STOPPED", "error": None,
                                      "restartRequested": False, "updatedAt": now()}}, session=session,
                        )
                        if not released.matched_count:
                            continue
                        await repo.db.endpoint_locks.delete_one(
                            {"taskId": task["id"], "runId": task["runId"]}, session=session,
                        )
                        await repo.db.runs.update_one(
                            {"id": task["runId"], "taskId": task["id"], "endedAt": None},
                            {"$set": {"endedAt": now(), "endReason": "NODE_ADMISSION_DISABLED"}}, session=session,
                        )
                        for old, new in (("SENDING", "UNKNOWN"), ("QUEUED", "CANCELLED")):
                            await repo.db.commands.update_many(
                                {"taskId": task["id"], "runId": task["runId"], "status": old},
                                {"$set": {"status": new, "completedAt": now()}}, session=session,
                            )
                    await repo.db.tasks.update_many(
                        {"nodeId": node_id, "desiredState": "RUNNING", "deletedAt": None,
                         "resourceDeleted": {"$ne": True},
                         "status": {"$in": ["CONNECTING", "COLLECTING", "RECONNECTING"]}},
                        {"$set": {"status": "BLOCKED",
                                  "error": "节点已停用，等待本机安全关闭后迁移",
                                  "admissionDrainNodeId": node_id,
                                  "admissionDrainRequestedAt": now(),
                                  "admissionDrainConfigVersion": document["version"]}},
                        session=session,
                    )
                return document
            if await repo.db.node_configs.find_one({"id": node_id, "deletedAt": None}, session=session):
                raise HTTPException(409, "节点配置已被其他管理员修改，请刷新后重试")
            raise HTTPException(404, "节点尚未登记")

        document = await audited_mutation(repo, user["id"], "update_node_config", node_id, commit)
        heartbeat = await repo.db.nodes.find_one({"id": node_id})
        response = _public_node_config(document, heartbeat)
        response["drainingTasks"] = (await _draining_task_counts(repo, [node_id])).get(node_id, 0)
        return response

    @app.delete("/api/v1/admin/nodes/{node_id}", status_code=204)
    async def remove_node(node_id: Annotated[str, ApiPath(description='节点管理列表返回的 Worker 节点 ID，与该节点 NODE_ID 配置一致。')], request: Request, user: User, version: int = Query(ge=0, description='删除或更新对象时必须提供的当前版本号。')):
        """管理员删除空闲节点登记及发现项；保留节点地址和全部历史日志。"""
        authorize(user, "admin")
        await delete_node(request.app.state.repo, user["id"], node_id, version)

    @app.post("/api/v1/admin/nodes/{node_id}/worker-restarts", status_code=202)
    async def restart_node_worker(node_id: Annotated[str, ApiPath(description="需要受控重启 Worker 的节点 ID。")],
                                  request: Request, user: User,
                                  idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", description="同一管理员重试同一重启请求时必须复用的、最长128字符的幂等键。")] = None):
        """请求重启精确 Worker 实例；202 仅表示受理，完成状态须另行查询。"""
        authorize(user, "admin")
        from camera_logs.administration.worker_restart import request_worker_restart
        return await request_worker_restart(request.app.state.repo, request.app.state.node_http,
                                            user["id"], node_id, idempotency_key, _is_online)

    @app.get("/api/v1/admin/nodes/{node_id}/worker-restarts/{request_id}")
    async def node_worker_restart_status(node_id: Annotated[str, ApiPath(description="节点管理列表中的 Worker 节点 ID。")],
                                         request_id: Annotated[str, ApiPath(description="提交重启请求返回的请求 ID。")],
                                         request: Request, user: User):
        """查询受控重启状态；COMPLETED 表示新实例围栏和内部就绪校验均已通过。"""
        authorize(user, "admin")
        document = await request.app.state.repo.db.worker_restart_requests.find_one({"id": request_id, "nodeId": node_id})
        if document is None:
            raise HTTPException(404, "重启请求不存在")
        return public_restart_request(document)
