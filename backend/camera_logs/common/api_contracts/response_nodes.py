"""节点配置、遥测及性能状态的完整公开返回字段释义。"""

from camera_logs.common.api_contracts.response_schema import array, field, obj

BUDGET_FIELDS = {
    "bufferMiB": field("integer", "应用采集缓冲预算，单位 MiB。"),
    "writeConcurrency": field("integer", "实时写入线程并发上限。"),
    "batchKiB": field("integer", "单次日志写入批量上限，单位 KiB。"),
    "flushIntervalMs": field("integer", "批量写入最长等待，单位毫秒。"),
    "readMiBPerSecond": field("integer", "节点逻辑读取预算，单位 MiB/s；后台归档使用80%、索引使用20%，搜索与快照读取使用独立的同值限速器；不是跨进程全盘总带宽上限。"),
}
BUDGET = obj("当前资源约束下的性能预算。", BUDGET_FIELDS, ())
PERFORMANCE_POLICY = obj(
    "管理员性能策略。",
    {
        "mode": field("string", "AUTO 自动调整或 MANUAL 手动预算。"),
        **BUDGET_FIELDS,
    },
    ("mode", *BUDGET_FIELDS),
)
RESOURCE_LIMITS = obj(
    "Worker 实际可用的宿主/容器资源上限。",
    {
        "effectiveCpu": field("number", "配额、亲和性和宿主共同限制的有效 CPU 核数。"),
        "memoryLimitBytes": field("integer", "有效内存上限，单位字节。"),
        "memoryAvailableBytes": field("integer", "当前可用内存，单位字节。"),
        "source": field("string", "资源限制的探测来源。"),
    },
    ("effectiveCpu", "memoryLimitBytes", "memoryAvailableBytes", "source"),
)
MEASUREMENT = obj(
    "有界阶段耗时统计。",
    {
        "samples": field("integer", "当前窗口样本数；0 表示尚无样本。"),
        "sampleWindow": field("integer", "最多保留的样本数量。"),
        "p99Ms": field("number", "样本的第 99 百分位耗时，单位毫秒。"),
    },
    ("samples", "sampleWindow", "p99Ms"),
)
IO_STATUS = obj(
    "实时写入线程池状态。",
    {
        "concurrency": field("integer", "当前有效写入并发上限。"),
        "active": field("integer", "正在执行的写入数。"),
        "waiting": field("integer", "等待写入槽的操作数。"),
        "queue": MEASUREMENT,
        "execution": MEASUREMENT,
        "stages": field("object", "按落盘阶段名称索引的耗时；键为阶段名。", additionalProperties=MEASUREMENT),
    },
    ("concurrency", "active", "waiting", "queue", "execution", "stages"),
)
ARCHIVES = obj(
    "后台归档排队和执行状态。",
    {
        "pendingJobs": field("integer", "所有尚未完成归档数，包含等待和处理中。"),
        "waitingJobs": field("integer", "等待压缩槽的归档数。"),
        "runningJobs": field("integer", "已取得压缩槽的归档数。"),
        "recoveryBlockedJobs": field("integer", "因收据结构或完整性安全错误未进入恢复队列的归档目标数；仍计入 pendingJobs，已从 waitingJobs 的普通等待数扣除；为 0 时省略。"),
        "recoveryError": field("string", "当前受阻目标的安全错误类型或脱敏说明；不包含归档正文、文件路径或凭据；无受阻目标时省略。"),
        "diskPendingJobs": field("integer", "最近磁盘清单扫描的未完成归档数。"),
        "oldestSeconds": field("number", "最老未完成归档自进入队列或最近磁盘 spool 观测起的年龄秒数。"),
        "oldestWaitingSeconds": field("number", "排队项的最长等待秒数。"),
        "oldestRunningSeconds": field("number", "处理中的最长执行秒数。"),
    },
    (),
)
PERFORMANCE_STATUS = obj(
    "Worker 自适应预算及实时压力状态；尚无报告时为 null。",
    {
        "effective": BUDGET,
        "baseline": BUDGET,
        "state": field("string", "NORMAL、THROTTLED、RECOVERING 或 MANUAL。"),
        "reason": field("string", "当前性能状态及预算变化原因。"),
        "changedAt": field("string", "预算或状态最近变化时间。", nullable=True),
        "resources": RESOURCE_LIMITS,
        "admissionBlocked": field("boolean", "资源安全约束是否禁止新任务准入。"),
        "budgetReduced": field("boolean", "有效预算是否低于当前基准。"),
        "pressureActive": field("boolean", "本次采样是否存在压力。"),
        "pressureSamples": field("integer", "连续压力采样次数。"),
        "recoveryStableSeconds": field("integer", "压力解除后连续稳定秒数。"),
        "buffer": obj(
            "应用预留缓冲，不包含协议库和操作系统缓存。",
            {
                "reservedBytes": field("integer", "已预留的采集缓冲字节数。"),
                "limitBytes": field("integer", "缓冲预算字节数。"),
                "oldestPendingMs": field("number", "最早尚未完成写入的等待毫秒数。"),
                "scope": field("string", "固定 APPLICATION_BATCH_RESERVATIONS，说明统计范围。"),
            },
            (),
        ),
        "writeIo": IO_STATUS,
        "archives": ARCHIVES,
        "writeIoLatency": obj(
            "实际写盘耗时，不含批量队列等待。",
            {
                "p99Ms": field("number", "写盘耗时第 99 百分位，毫秒。"),
                "pendingMs": field("number", "正在写盘的最长等待，毫秒。"),
                "samples": field("integer", "窗口内完成的写盘样本数。"),
                "windowSeconds": field("integer", "采样窗口秒数。"),
            },
            (),
        ),
    },
    (),
) | {"nullable": True}
WRITE_ADMISSION = obj("Worker 根据最差会话、会话分布、写槽和缓冲作出的新任务准入结论；旧 Worker 可省略，调用方须保守按最差会话阈值判断。", {
    "blocked": field("boolean", "是否因写入压力拒绝新任务；不停止已建立会话。"),
    "reason": field("string", "准入原因枚举：WITHIN_LIMIT（未超限）；ISOLATED_SLOW_SESSIONS（少数慢会话但仍有余量）；SINGLE_SESSION（唯一会话缓慢）；TOO_MANY_SLOW_SESSIONS（慢会话数量过多）；MULTI_SESSION_PRESSURE（多数会话缓慢或无正常样本）；EXECUTOR_SATURATED（写入执行器已满或有等待）；BUFFER_BACKPRESSURE（缓冲接近上限）；INCOMPLETE_DIAGNOSTICS（诊断不完整）；LEGACY_WORST_LATENCY（旧指标仅按最差会话判断）。"),
    "scope": field("string", "NODE 表示节点整体结论：blocked=true 阻断，WITHIN_LIMIT 时 blocked=false；SESSION 仅表示 ISOLATED_SLOW_SESSIONS 的少数慢会话告警，blocked=false 且不阻断新任务。"),
    "limitMs": field("integer", "Worker 生成该结论所用的当前最差会话延迟阈值，单位毫秒；配置阈值不一致的旧心跳结论不可直接采用。"),
    "slowSessions": field("integer", "超过阈值的活动会话数；仅完整会话诊断且需要会话分布时返回，否则省略；历史心跳显式 null 表示无可信计数，不能按0推断。", nullable=True),
    "normalSessions": field("integer", "有近期成功写入样本且未超阈值的活动会话数；零样本不计正常；仅完整会话诊断且需要会话分布时返回，否则省略；历史心跳显式 null 表示无可信计数，不能按0推断。", nullable=True),
    "activeSessions": field("integer", "参与本轮写入诊断的活动会话数；仅完整会话诊断且需要会话分布时返回，否则省略；历史心跳显式 null 表示无可信计数，不能按0推断。", nullable=True),
}, ("blocked", "reason", "scope", "limitMs")) | {"nullable": True}
TELEMETRY = obj(
    "资源遥测；过期时为无字段对象，未知值不代表零。",
    {
        "sampledAt": field("string", "按数据库心跳校准后的采样时间。", nullable=True),
        "workerSampledAt": field("string", "Worker 原始墙上时钟的采样时间。"),
        "scope": field("string", "HOST 宿主、RUNTIME 容器运行环境或 UNKNOWN。"),
        "status": field("string", "OK 或 UNKNOWN。"),
        "error": field("string", "遥测失败的异常类型，不包含敏感正文。"),
        "resourceLimits": RESOURCE_LIMITS,
        "cpuPercent": field("number", "CPU 使用率百分比；连续样本不足时 null。", nullable=True),
        "memoryUsedBytes": field("integer", "已使用内存字节数。"),
        "memoryTotalBytes": field("integer", "采样范围的总内存字节数。"),
        "memoryPercent": field("number", "内存使用率百分比。"),
        "networkUploadBytesPerSecond": field(
            "number", "外部网卡上传字节每秒；首样本或计数变化时 null。", nullable=True
        ),
        "networkDownloadBytesPerSecond": field(
            "number", "外部网卡下载字节每秒；首样本或计数变化时 null。", nullable=True
        ),
        "networkInterfaces": array("计入网络速率的网卡。", field("string", "网卡名称。")),
        "networkAccounting": field("string", "固定为 EXTERNAL_INTERFACES_EXCLUDING_LOOPBACK_AND_CONTAINER_BRIDGES，排除回环和容器桥接重复流量。"),
        "networkSampleSeconds": field("number", "网络速率两个有效样本之间的秒数。", nullable=True),
        "storage": array("Worker 在有界遥测线程中按实际文件系统去重的工作目录磁盘快照。", obj("遥测文件系统快照。", {
            "filesystemId": field("string", "实际文件系统稳定标识。", nullable=True),
            "roles": array("使用该文件系统的目录角色。", field("string", "目录角色。")),
            "path": field("string", "Worker 本机目录路径，仅节点管理员运行快照可见。"),
            "status": field("string", "OK 或 UNKNOWN。"),
            "totalBytes": field("integer", "总字节数。", nullable=True), "usedBytes": field("integer", "已用字节数。", nullable=True),
            "freeBytes": field("integer", "可用字节数。", nullable=True), "percent": field("number", "使用率百分比。", nullable=True),
            "error": field("string", "UNKNOWN 时安全异常类型。", nullable=True),
        }, ("roles", "status"))),
    },
    (),
)
RECOMMENDATION = obj(
    "只读性能建议；不会自动修改管理员策略。",
    {
        "available": field("boolean", "当前是否能提供可信建议。"),
        "reason": field("string", "推荐依据或不可用原因。"),
        "policy": PERFORMANCE_POLICY | {"nullable": True},
        "resources": RESOURCE_LIMITS | {"nullable": True},
        "reportedAt": field("string", "用于建议的节点心跳时间。", nullable=True),
    },
    ("available", "reason", "policy", "resources", "reportedAt"),
)
NODE_CONFIG_FIELDS = {
    "id": field("string", "Worker 稳定节点标识。"),
    "url": field("string", "管理员登记的节点服务地址；发现项为上报地址。"),
    "capacity": field("integer", "管理员配置或 Worker 上报的最大并发采集运行数，不是当前运行数。"),
    "accepting": field("boolean", "管理员准入开关或发现节点的实际准入状态。"),
    "drainingTasks": field("integer", "因管理员将 accepting 设为 false 而等待本机安全关闭和重新调度的任务数；0 表示当前没有此类迁移等待。"),
    "version": field("integer", "管理配置乐观锁版本；未登记发现项为 0。"),
    "registered": field("boolean", "是否已有管理员登记配置。"),
    "inputRateLimitMiB": field("integer", "输入速率准入阈值，MiB/s；0 表示禁用。"),
    "writeLatencyLimitMs": field("integer", "最差会话写入延迟阈值，毫秒；少数慢会话且写槽/缓冲有余量仅告警，执行器/缓冲或多会话整体压力才阻断。旧节点缺少 writeAdmission 时保守按最差会话超限阻断。"),
    "isGeneralNode": field("boolean", "是否为允许一般资源接入的通用节点。"),
    "resourceNetworks": array("允许节点接入的资源地址或 CIDR 白名单；空数组时仅通用节点规则决定是否可分配。", field("string", "标准化 IP 地址或 CIDR 网段。")),
    "performance": PERFORMANCE_POLICY,
    "online": field("boolean", "以 API 当前时刻判断最近 30 秒内是否收到有效 Worker 心跳。"),
    "reportedAt": field("string", "最近实际心跳时间；无心跳时 null。", nullable=True),
    "performanceRecommendation": RECOMMENDATION,
    "reportedUrl": field("string", "Worker 自报地址；无报告时省略或 null。", nullable=True),
    "urlMismatch": field("boolean", "登记地址与 Worker 上报地址是否不同。"),
    "activeTasks": field("integer", "Worker 正在建连、采集或重连的运行实例数，不含已进入停止或回收的对象。"),
    "cleanupTasks": field("integer", "Worker 等待连接、日志或数据库回收确认的实例数；仍保留容量占用，不表示正在采集，旧节点省略。"),
    "diskPercent": field("number", "日志存储所在磁盘使用率百分比。", nullable=True),
    "performanceStatus": PERFORMANCE_STATUS,
    "writeAdmission": WRITE_ADMISSION,
    "workerRestart": obj("当前未终态 Worker 受控重启请求；为空表示没有待跟踪请求。", {
        "requestId": field("string", "重启请求标识，用于查询精确状态。"),
        "nodeId": field("string", "重启目标节点标识。"),
        "status": field("string", "PENDING、ACCEPTED、PREPARING、STOPPING、STARTING、COMPLETED、RETRYING 或 FAILED；仅 COMPLETED 表示新实例已就绪。"),
        "error": field("string", "最近失败或重试原因；无错误时为 null。", nullable=True),
        "updatedAt": field("string", "该请求状态最近更新时间。", nullable=True),
    }, ("requestId", "nodeId", "status", "error", "updatedAt")) | {"nullable": True},
}
NODE_CONFIG = obj(
    "管理节点配置；缺少心跳的运行字段省略。",
    NODE_CONFIG_FIELDS,
    ("id", "url", "capacity", "accepting", "version", "registered"),
)
WORKER_RESTART = NODE_CONFIG_FIELDS["workerRestart"] | {"nullable": False}
NODE_FIELDS = {
    "id": NODE_CONFIG_FIELDS["id"],
    "name": field("string", "节点展示名称，历史记录可能没有。"),
    "url": field("string", "Worker 实际公布的服务地址。"),
    "capacity": NODE_CONFIG_FIELDS["capacity"],
    "activeTasks": NODE_CONFIG_FIELDS["activeTasks"],
    "cleanupTasks": NODE_CONFIG_FIELDS["cleanupTasks"],
    "claimVersion": field("integer", "调度器成功领取任务时递增的节点领取版本；用于诊断并发认领顺序，旧节点可省略或为 null。", nullable=True),
    "accepting": field("boolean", "结合容量、磁盘、延迟与隔离状态计算的实际准入开关。"),
    "inputRateLimitMiB": NODE_CONFIG_FIELDS["inputRateLimitMiB"],
    "writeLatencyLimitMs": NODE_CONFIG_FIELDS["writeLatencyLimitMs"],
    "diskPercent": NODE_CONFIG_FIELDS["diskPercent"],
    "diskFreeBytes": field("integer", "日志磁盘剩余字节数。"),
    "storage": array("按实际文件系统去重的工作目录磁盘快照；同一文件系统的 roles 合并，采集归档压力与下载压力独立。", obj("一个实际文件系统快照。", {
        "roles": array("使用此文件系统的工作目录角色。", field("string", "log、archiveScratch、archiveSpool、downloadTemp 或 downloadOutput。")),
        "filesystemId": field("string", "Worker 采样到的实际文件系统稳定标识；同标识目录已去重。", nullable=True),
        "path": field("string", "该文件系统的一个已解析工作目录路径。"),
        "status": field("string", "OK 为有效采样，UNKNOWN 表示采样失败。"),
        "totalBytes": field("integer", "文件系统总字节数。", nullable=True),
        "usedBytes": field("integer", "文件系统已用字节数。", nullable=True),
        "freeBytes": field("integer", "文件系统可用字节数。", nullable=True),
        "percent": field("number", "文件系统使用率百分比。", nullable=True),
        "error": field("string", "UNKNOWN 时的安全异常类型。", nullable=True),
    }, ("roles", "path", "status"))),
    "storageAdmission": obj("目录压力的准入范围；只影响对应的新作业，绝不停止既有采集。", {
        "collectingBlocked": field("boolean", "采集、归档盘压力是否拒绝新采集和后台归档准入。"),
        "downloadBlocked": field("boolean", "下载盘压力是否仅拒绝新下载。"),
    }, ("collectingBlocked", "downloadBlocked")),
    "inputBytesPerSecond": field("number", "全部采集实例的输入字节每秒。", nullable=True),
    "heartbeat": field("string", "平台数据库接收到该节点最近心跳的服务器时间。"),
    "workerReportedAt": field("string", "Worker 发送心跳时自身时钟的时间。"),
    "assessedAt": field("string", "API 评估此快照的服务器时间。"),
    "telemetryAgeSeconds": field("number", "心跳发送时遥测样本的单调时钟年龄，秒。", nullable=True),
    "telemetry": TELEMETRY,
    "performanceStatus": PERFORMANCE_STATUS,
    "writeAdmission": WRITE_ADMISSION,
    "configurationMismatch": field("boolean", "Worker 实际上报地址是否与管理员登记地址不一致；未登记节点为 false。"),
    "configuredUrl": field("string", "管理员配置地址；未登记时 null。", nullable=True),
    "capabilities": obj(
        "节点功能能力。", {"coredumpNfs": field("boolean", "是否配置 Coredump NFS 接收能力。")}, ()
    ),
    "isolated": field("boolean", "是否已有管理员确认的外部隔离，确认后调度不会将新运行分配给该节点。"),
    "shuttingDownAt": field("string", "节点开始优雅关闭的时间；恢复心跳后移除，旧 Worker 可省略。"),
    "shutdownToken": field("string", "当前受控关闭实例的随机标识；仅与关闭完成时间共同证明计划重启可安全恢复，旧节点可省略或为 null。", nullable=True),
    "shutdownCompletedAt": field("string", "当前受控关闭已完成全部运行收尾的时间；缺失或 null 不构成恢复旧任务的证明。", nullable=True),
    "plannedRestartRecoveryVersion": field("integer", "计划重启恢复收据的递增版本；每消费一个精确旧运行时增加，旧节点可省略或为 null。", nullable=True),
    "searchIndexCursor": field("string", "本节点归档全文候选索引补建的最后目录标识；维护空轮会清除，旧节点可省略或为 null。", nullable=True),
    "exportCleanupCursor": obj("本节点过期导出清理的稳定续扫书签；空轮复位为 null。", {
        "expiresAt": field("string", "上次处理导出制品的到期时间，用于按到期时间和标识稳定续扫。"),
        "id": field("string", "同一到期时间内上次处理导出作业的稳定标识。"),
    }, ("expiresAt", "id")) | {"nullable": True},
    "deletedAt": field("string", "节点配置删除时间；普通列表排除已删除项。", nullable=True),
    "health": obj(
        "API 评估的健康状态。",
        {
            "status": field("string", "健康结论：HEALTHY 正常，WARNING 接近阈值，CRITICAL 超过关键阈值，UNKNOWN 指标不足，OFFLINE 心跳过期。"),
            "reasons": array("健康判定的中文原因。", field("string", "一项原因。")),
        },
        ("status", "reasons"),
    ),
}
for prefix, label in (("writeLatency", "接收至写入总等待"), ("writeIoLatency", "实际写盘耗时")):
    NODE_FIELDS.update(
        {
            f"{prefix}Ms": field("number", f"{label}的窗口 P99 与尚未结束耗时两者最大值，毫秒。"),
            f"{prefix}Samples": field("integer", f"{label}的窗口样本数。"),
            f"{prefix}PendingMs": field("number", f"{label}的未完成操作最大等待，毫秒。"),
            f"{prefix}WindowSeconds": field("integer", f"{label}的统计窗口秒数。"),
        }
    )
NODE_FIELDS["writeIoLatencyP99Ms"] = field("number", "实际写盘已完成样本第 99 百分位，毫秒。")
NODE = obj("节点运行快照；旧版本 Worker 可缺少新增遥测字段。", NODE_FIELDS, ("id", "health", "assessedAt"))
