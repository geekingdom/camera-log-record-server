# Camera Log Record Server 软件详细设计说明书

本文面向开发、测试与运维人员，描述现有实现的进程边界、接口协议、数据约束与失败后的处理。部署命令和首次使用步骤见 [README](../README.md)。文档以代码基线 `e9d5b8e` 为依据，验证进度与现场待验项见[实现状态总表](implementation-status.md)。

### 阅读导航

| 关注点 | 章节 |
| --- | --- |
| 系统边界 | [1 设计范围](#1-设计范围与约束) · [2 组件职责](#2-总体架构与组件职责) · [3 部署拓扑](#3-部署拓扑与存储所有权) |
| 数据与协议 | [4 数据结构](#4-数据结构与生命周期) · [5 接口协议](#5-对外接口详细设计) · [6 并发控制](#6-并发控制与数据库访问设计) |
| 采集与恢复 | [7 设备会话](#7-任务生命周期与设备会话) · [8 归档和读取](#8-日志写入归档和读取) · [9 节点恢复](#9-节点停用重启与故障接管) |
| 运维与验收 | [10 设备监控](#10-设备监控和-core-文件) · [11 安全与诊断](#11-安全内容与可观测性) · [12 验证与追踪](#12-验证与需求追踪) |

## 1 设计范围与约束

系统主动连接 SSH 主机、SSH 从机、Telnet 设备及 Telnet 串口，接收日志并按节点持久化。控制台和第三方程序通过 HTTP 控制任务，通过 WebSocket 订阅输出。平台可以重新分配任务，但不会自动复制历史日志盘，也无法从缺失的原文恢复完整日志。

| 设计目标 | 实现约束 | 验证重点 |
| --- | --- | --- |
| 顺序和完整性 | 单会话单接收器、顺序写入、保留相同正文 | 跨分包、重复行、跨小时和分片上限 |
| 避免重复采集 | 领取事务、任务锁、Worker 实例校验、旧运行关闭证明 | 领取与停用竞争、迟到回调、网络分区 |
| 保持任务可恢复 | 期望状态独立持久化，维护与分配分开推进 | 重部署后重新领取、人工停止不被覆盖 |
| 限制重复命令 | 先预留预算和执行记录再发送 | 成功、失败、未知提交、跨节点预算连续性 |
| 故障隔离 | 显示、索引与监控有独立的生命周期和资源边界 | 订阅断开、索引故障、监控失败时正常写日志 |

### 1.1 数据归属

| 数据 | 持久化位置 | 恢复依据 |
| --- | --- | --- |
| 带时间前缀的日志 | Worker 日志卷中的原始分片或已验证的小时包 | 原文、旁路索引、归档清单及发布收据 |
| 配置、任务意图、运行、文件目录、作业和审计 | MongoDB 副本集 | 多数确认写、事务、租约及版本条件 |
| 平台账号密码 | 用户记录的加盐 PBKDF2 摘要 | 只校验或重置，见[密码实现](../backend/camera_logs/users/passwords.py) |
| 设备凭据 | MongoDB 中的 Fernet 密文 | 恢复时保留原加密密钥。普通查询剔除密码字段 |
| 手册、公告及配图 | API 数据根下的文件 | MongoDB 元数据与文件引用须和文件一同备份 |
| 检索副本 | 可选 Elasticsearch 及索引进度记录 | 由保留期内可验证的归档重建 |
| Core 文件 | 来源节点管理的 NFS 目录或已冻结副本 | 数据库中的文件标识、稳定性与归属记录 |

内部时刻以 UTC 处理。业务展示使用上海时区，明确的 JSON 时间字段由[展示时间中间件](../backend/camera_logs/common/presentation_time.py)转换。用户提交的无时区日志查询时间按上海时间解释。文件 ID、续传游标和原始正文不参与时区转换。

## 2 总体架构与组件职责

```mermaid
flowchart TB
    C["Vue 控制台"] --> G["反向代理"]
    P["自动化程序"] --> G
    G -->|HTTP 与 WebSocket| API["FastAPI"]
    API --> S["调度器与维护循环"]
    S --> DB[("MongoDB 副本集")]
    API <--> DB
    API -->|内部 HTTP| W["Worker 内部服务"]
    API --> U[("公告和手册")]
    W <--> DB
    W --> R["SessionRuntime"]
    R --> K["Collector"]
    K <-->|SSH 或 Telnet| D["设备"]
    K --> L["顺序写入器"]
    L --> F[("本地分片与小时包")]
    F -.-> E["可选检索索引"]
```

| 模块及入口 | 输入 | 输出及职责边界 |
| --- | --- | --- |
| [控制台](../frontend/src/features/) | 路由、用户操作、HTTP 响应和实时帧 | 页面状态、分页、选择与进度展示。前端操作可见性不能替代服务端鉴权 |
| [API 应用](../backend/camera_logs/main.py) | 配置、公开请求及身份 | 校验密钥，初始化数据库、管理员和节点连接池，装配路由与响应模型。按配置启动后台循环 |
| [任务控制](../backend/camera_logs/tasks/control.py) | 已授权的目标状态 | 提交任务、操作记录和审计。实际建连由 Worker 完成 |
| [Worker 入口](../backend/camera_logs/worker.py) | 节点配置与监督记录 | 父进程监督子进程。[子应用](../backend/camera_logs/node/app.py)负责实例归属、内部服务与后台作业 |
| [采集运行时](../backend/camera_logs/collection/runtime.py) | 已分配任务与当前运行身份 | 管理会话、重连、控制请求、设备监控和关闭 |
| [日志模块](../backend/camera_logs/logs/) | 有序字节、目录与读取请求 | 按小时封存、校验、检索、冻结和导出，数据库不保存逐行日志 |
| [账号与权限](../backend/camera_logs/users/) | 账号、角色、来源与操作对象 | 解析有效身份和权限，业务模块继续检查对象范围 |

### 2.1 控制台数据流

```mermaid
flowchart LR
    R["资源列表"] -->|查看任务| F["以资源 ID 建立查询"]
    N["采集任务导航"] -->|重新进入| Q["初始化查询"]
    F --> T["任务分页列表"]
    Q --> T
    T -->|任务 ID| L["日志工作台"]
    L --> S["实时订阅"]
    L --> H["小时目录与检索"]
    L --> M["命令执行记录"]
```

[资源页面](../frontend/src/features/resources/ResourceWorkspace.vue)使用资源 ID 关联任务。离开任务列表后清除临时搜索条件，避免在资源跳转时叠加上次的名称或 IP 过滤。[任务列表](../frontend/src/features/tasks/TaskList.vue)按记录 ID 关联刷新后的行对象，批量操作保留每个目标的独立结果。两张宽表使用[同一滚动指令](../frontend/src/shared/viewportTableScroll.ts)，只改变横条位置，卸载时释放窗口监听、尺寸观察和动画帧，不重建数据请求。

## 3 部署拓扑与存储所有权

```mermaid
flowchart TB
    subgraph platform[平台主机或平台集群]
      proxy[Nginx / Frontend]
      api[API]
      mongo[(MongoDB 副本集)]
      proxy --> api
      api <--> mongo
    end
    subgraph worker1[采集节点 collector-01]
      supervisor[父进程与监督记录]
      w1[Worker 实例校验]
      log1[(独立 LOG_ROOT)]
      scratch1[可选 scratch / spool / 下载目录]
      supervisor --> w1 --> log1
      w1 --> scratch1
    end
    subgraph worker2[采集节点 collector-02]
      w2[Worker 实例校验]
      log2[(独立 LOG_ROOT)]
    end
    api <--> w1
    api <--> w2
    w1 <--> mongo
    w2 <--> mongo
```

支持 Docker Compose 和 Ubuntu/Debian systemd 原生部署，分别见 [Docker 部署](deployment.md) 与 [原生部署](native-deployment.md)。API 与所有 Worker 必须共享 `MONGO_URI`、`ENCRYPTION_KEY`、`BOOTSTRAP_TOKEN`、`INTERNAL_TOKEN`。每个 Worker 必须拥有不同且稳定的 `NODE_ID`、`NODE_URL` 和物理日志根。

`LOG_ROOT` 是该节点写入和归档的权威根。多个 `NODE_ID` 可挂载同一 NFS 文件系统，却不得使用同一物理子目录、软链接或 bind mount。`ARCHIVE_SCRATCH_ROOT`、`ARCHIVE_SPOOL_ROOT`、`DOWNLOAD_TEMP_ROOT`、`DOWNLOAD_OUTPUT_ROOT` 也按 Worker 隔离。API 无须挂载 Worker 磁盘，跨节点浏览、检索、下载以 `nodeId` 经内部 HTTP 路由。

完整部署主 Worker 从 `.env` 获得配置，独立部署默认使用 `.env.worker`。受控重启由本机父进程继承生效配置，更新镜像或配置应使用对应部署入口。API 通过受控的 `NODE_URL` 访问内部 HTTP 服务并使用 `INTERNAL_TOKEN` 认证。副本集名以实际 URI 为准，单机三成员部署仍有宿主机级的共同故障风险。

## 4 数据结构与生命周期

### 4.1 采集领域 ER 图

图中实体对应主要集合，属性只列识别对象、关联及并发控制所需的字段。关系由应用维护，MongoDB 不自动级联删除。图中只表示主资源关联，串口任务还可能通过 `serialServerResourceId` 关联另一条资源记录。

```mermaid
erDiagram
    resources ||--o{ tasks : "主资源"
    nodes |o--o{ tasks : "当前归属"
    tasks ||--o{ runs : "执行历史"
    tasks ||--o{ operations : "控制意图"
    tasks ||--o| endpoint_locks : "限制并行运行"
    runs ||--o{ files : "分片目录"
    runs ||--o{ commands : "实际发送记录"
    resources {
        string id PK
        string kind
        string ip
        string createdBy
    }
    tasks {
        string id PK
        string resourceId FK
        string nodeId FK
        string desiredState
        string status
        int generation
    }
    runs {
        string id PK
        string taskId FK
        string nodeId
        datetime endedAt
    }
    files {
        string id PK
        string runId FK
        string sessionId
        string nodeId
        string status
    }
```

### 4.2 运行标识字典

| 标识或版本 | 产生点与范围 | 发生变化时应如何处理 |
| --- | --- | --- |
| `task.id`、`version` | 创建时分配稳定 ID，配置版本初始为 1 | 编辑按版本比较后更新，任务改名不改变 ID |
| `runId` | 一次物理运行 | 暂停继续可保留，部署恢复及跨节点接管可创建新运行 |
| `generation` | 任务初始为 0，成功领取递增 | 旧代次回调不能推进新运行 |
| `sessionId` | 一次采集连接 | 重连后替换，监控状态必须与新会话一致。它不是平台用户登录会话 |
| `scheduledBudgetRunId` | 逻辑命令预算周期 | 自动恢复时可跨物理运行复用，人工新周期按重置规则处理 |
| `workerInstanceId` | 进程实例 | 同一 `nodeId` 的不同进程不能互相确认旧连接已关闭 |
| `files.id` 与 `archiveMember` | 原始片段与包内成员 | 同一小时的多条目录记录可共享归档路径，不能以路径代替文件 ID |

### 4.3 控制记录与保留

```mermaid
erDiagram
    users ||--o{ user_sessions : "登录会话"
    users ||--o{ tokens : "服务令牌"
    users ||--o{ resources : "创建"
    resources ||--o{ authentication_records : "认证历史"
    resources ||--o{ coredump_files : "发现转储"
    tasks ||--o{ jobs : "检索与下载"
    nodes ||--o{ node_runtime_history : "分钟采样"
    nodes ||--o{ worker_restart_requests : "受控重启"
```

历史归档与清理要核对活动运行、端点锁、未结算命令、幂等映射和定时预算引用。[运行归档](../backend/camera_logs/common/run_archive_chunks.py)按批处理命令与预算，[过期记录清理](../backend/camera_logs/common/record_purge.py)使用书签推进候选。节点趋势仅查询近七天。API 以分钟边界安排采样，单节点写入可在有限时限内重试同份快照，缺失分钟保留空缺。过期分钟桶按日分批回收。日志原文、导出制品、业务记录与服务日志有各自的保留规则，见[数据库和文件保留](database-retention.md)。

## 5 对外接口详细设计

下表路径均相对 `/api/v1`。HTTP 模型以实际路由和运行时响应合同为准，完整参数见[接口文档](api.md)。控制调用以操作 ID 跟踪，任务 ID 标识长期配置，作业 ID 标识一次检索或导出。三种 ID 不能混用。

| 调用 | 输入与前置条件 | 成功结果及后续动作 | 拒绝或失效处理 |
| --- | --- | --- | --- |
| `GET /admission/availability` | 有效登录身份 | `available`、`reason`，不占用名额 | 预检后节点可能变化，保存仍执行准入校验 |
| `POST /tasks` | `Idempotency-Key` 为 1–128 字符，任务配置含名称、资源、协议、IP 和端口，自动启动还需控制权限 | 201 返回任务。自动启动时携带 `operationId`，继续查操作与任务 | 缺键或配置非法返回 422，资源已删除、无合格节点或同键冲突返回 409 |
| `PATCH /tasks/{task_id}` | 提交当前 `version` 和变更字段 | 返回更新后的公开配置及版本 | 版本冲突时重新读取，禁止以旧表单直接覆盖 |
| `POST /tasks/{task_id}/start` | 可启动任务。重新调度使用 `reschedule=true` | 202 接受控制意图，通过 `GET /operations/{identifier}` 跟进 | 重新调度仅限无主且仍期望运行的等待任务及对应重放，不能绕过隔离 |
| `POST /tasks/{task_id}/commands` | 有命令权限且当前会话满足下发条件 | 202 接受发送请求，通过 `GET /commands/{identifier}` 核对结果 | 断线后先查询命令记录，避免设备重复执行 |
| `POST /downloads` | `taskId` 与 `hourIds` 或成对的 `start`、`end` | 202 返回作业，轮询 `GET /downloads/{identifier}` | 缺片默认不交付部分结果，确认后才允许 `allowPartial=true` |
| `GET /downloads/{identifier}/content` | 制品已完成且有效，可带 `Range` 和 `If-Range` | 200 或 206 返回字节流 | 未完成返回 409，已过期或已清理返回 410 |

HTTP 错误以 `error.code`、`error.message`、`error.requestId` 关联客户端提示和服务端请求记录。允许的明细可出现在 `error.details`。接口输出先过滤内部字段，再由严格响应模型校验。例如归档清理写入的 `recordArchiveRevision` 必须留在数据库中，不能进入任务列表、详情或编辑响应。新增持久字段时应同步检查 [public 投影](../backend/camera_logs/common/database.py)和[响应回归](../tests/test_api.py)。

### 创建任务的事务边界

```mermaid
sequenceDiagram
    participant Client as 调用方
    participant API as 任务接口
    participant DB as MongoDB
    Client->>API: 提交配置和幂等键
    API->>DB: 按主体、键和请求摘要核对记录
    alt 已确认同一请求成功
        DB-->>API: 返回已有任务
    else 首次提交
        API->>API: 固定任务标识、复制命令、绑定资源、加密凭据
        API->>DB: 开始事务并复核幂等记录
        API->>DB: 核验账号、资源、节点与容量
        API->>DB: 写任务、可选启动操作、审计和幂等映射
        DB-->>API: 提交结果
    end
    API-->>Client: 返回公开任务或明确错误
```

[创建事务](../backend/camera_logs/tasks/creation.py)把可能重试的数据库写入与只执行一次的准备步骤分开。主资源和串口服务器按稳定顺序声明写入，避免资源软删除与新建任务各自读取旧快照后同时成功。相同账号在单个 API 进程内的创建提交会排队，等待上限 10 秒。跨进程正确性依赖数据库事务和唯一性约束。响应丢失后使用**相同的幂等键和请求体**核对已提交结果，改用新键可能创建第二个任务。

### 实时订阅协议

`WS /tasks/{task_id}/logs` 的[帧定义](../backend/camera_logs/common/log_frames.py)同时供运行时和接口文档使用。客户端建立连接后先发送订阅帧，服务端据此选择身份与读取起点。

| 方向与类型 | 字段 | 消费规则 |
| --- | --- | --- |
| 客户端首帧 | 可选 `token`、`cursor` | 无令牌使用 Cookie。游标为空时从当前缓冲起点订阅 |
| 服务端 `data` | `runId`、`sessionId`、`fileId`、`offset`、`endOffset`、`size`、`data`、`cursor` | Base64 解码为原始字节，范围为左闭右开。跨帧保留解码器状态，处理成功后保存不透明游标 |
| 服务端 `gap` | `message` | 缓冲已淘汰所需内容，保留缺口提示并按文件与偏移补读 |
| 服务端 `status` | `status` | 暂无数据时更新任务状态，暂停时保持订阅 |
| 正常关闭 | 关闭码 1000 | 任务软删除或物理停止后停止自动重连 |

每轮上游等待最长一秒，返回后复核身份和来源权限。下游断开时取消上游读取。WebSocket 中的文件偏移是字节数，不能用渲染后的字符数推导下一帧起点。

## 6 并发控制与数据库访问设计

### 调度周期和领取算法

[调度循环](../backend/camera_logs/tasks/scheduler.py)在启用后台任务的 API 进程中运行。下列时间来自当前实现，用于说明阻塞边界，不能据此承诺故障恢复时长。

| 阶段 | 实现约束 | 超时、并发或中断时的处理 |
| --- | --- | --- |
| 取得领导权 | 获取操作限 5 秒。更新 `leaders._id=scheduler`，租期 10 秒，每次取得时递增 `fence` | 未取得或未确认时跳过领取。旧进程即使迟到，也必须通过事务中的持有者与代次校验 |
| 启动维护 | 资源删除、任务删除、授权恢复、已停止任务收尾并发执行，各限 4 秒。资源到期扫描最小间隔 60 秒 | 维护慢写不再作为新任务领取的前置条件 |
| 恢复与分配 | 故障转移和阻塞恢复各限 2 秒，随后领取候选。整个周期限 8 秒 | 取消时在 `finally` 中取消并等待维护协程收尾。周期结束后等待 2 秒再尝试 |
| 遍历候选 | 按 `id` 升序每批最多 500 条，以 `schedulerCursor` 续页，到尾后回卷 | 无节点、容量耗尽或个别候选不合格均不构造虚假归属。多批积压需要多个周期 |

[领取事务](../backend/camera_logs/tasks/claim.py)将“选中候选节点”和“取得任务所有权”分成两个步骤。排序使用快照，最终写入必须满足以下条件。

1. 校验调度者、租约到期时间与代次。以写操作核对节点心跳和准入条件，拒绝心跳超过 15 秒、磁盘使用率达到 90%、已隔离、配置冲突或资源压力过大的节点。
2. 重读无归属且仍期望运行的任务。核对主资源与可选串口服务器是否已删除、资源健康策略、来源节点暂时排除条件及首次挂载的 NFS 要求。
3. 核对节点配置、占用、地址路由与写入压力。对已有配置递增 `assignmentRevision`，让并发停用或改路由与本次领取产生写冲突。
4. 按任务查运行锁。暂停恢复仅复用匹配运行的锁，冲突进入 `BLOCKED`。否则创建锁，以原状态作为条件更新任务，递增 `generation`，清理旧会话字段并写入运行记录。条件不再匹配时撤销本次领取。
5. 只有提交后的归属可被 Worker 执行。遇到提交结果不明时，后续周期从数据库重新判断归属，不能在异常处理分支直接创建第二条连接。

### 关键索引与查询目的

[Repository.initialize](../backend/camera_logs/common/database.py)负责初始化。下表只列影响故障恢复和高频请求的键，括号内字段按索引顺序排列。

| 集合与键 | 约束或主要读写路径 |
| --- | --- |
| `idempotency(actor, key)` | 联合唯一。单独的 `expiresAt` 到期索引回收映射，幂等保证受映射保留期限制，任务创建映射写入时设置七天到期 |
| `endpoint_locks(taskId)` | 唯一约束的粒度是任务。设备端点的 SSH 连接名额另行管理，不能把该索引解读为同一 IP 只允许一个任务 |
| `tasks(deletedAt, createdAt 降序, id)` | 默认可见列表使用稳定排序，创建时刻相同时用 ID 区分 |
| `tasks(status, blockedRecoveryNextAt, id)` | 优先扫描已到重试时间的阻塞任务 |
| `tasks` 和 `resources` 的 `(deletionState, id)` | 仅包含待清理记录，分页扫描不会反复遍历所有已完成历史 |
| `tasks(desiredState, nodeId, id)` | 只索引已存在 `resourceHealthRecovery.authorizedAt` 的候选，减少健康恢复扫描 |
| `files(taskId, hour)` | 定位任务的逻辑小时。节点、物理路径、状态与 ID 的组合索引用于核对归档归属 |
| `jobs(nodeId, status, createdAt, id)` | 按节点领取最早排队作业。另有按状态、租约截止时间的本节点与全平台恢复索引 |

改变索引字段、顺序或部分过滤条件时，需要检查既有索引定义与名称，验证升级和重复初始化。真实副本集上的事务竞争和 `explain` 扫描量分别验证正确性与性能，模拟数据库只适合验证控制分支。

### 下载与检索作业的失效规则

[作业租约](../backend/camera_logs/logs/job_lease.py)将一次执行绑定到节点实例和不可复用的执行令牌。领取时从 `QUEUED` 原子转为 `RUNNING`，租期 90 秒，续租间隔 15 秒。续租要求实例、令牌、状态均匹配且旧租约未过期。

```mermaid
sequenceDiagram
    participant W as 执行节点
    participant DB as 作业集合
    participant R as 恢复循环
    W->>DB: 领取作业，写入实例、令牌和期限
    R->>DB: 扫描过期候选并保存原期限
    alt 读取候选后发现记录已变更
        R->>DB: 按旧令牌和旧期限更新，未命中
        R->>R: 放弃旧快照
    else 事务复核后仍过期
        R->>DB: 写入 FAILED 和失败审计，清除执行令牌
        W->>DB: 迟到续租
        DB-->>W: 拒绝续租
    end
```

失去执行证明的作业以 `WORKER_EXECUTION_LOST` 失败，调用方应复查来源和已有制品再决定是否新建作业。这与采集任务保留运行意图、等待自动接管的策略不同。

## 7 任务生命周期与设备会话

### 7.1 状态转换

下图合并了连接初始化与部分收尾步骤。节点表示任务的实际状态，箭头说明触发条件。收到 202 只说明控制意图已受理。

```mermaid
stateDiagram-v2
    [*] --> STOPPED: 创建任务
    STOPPED --> PENDING: 期望运行且领取成功
    PENDING --> CONNECTING: 节点装配运行时
    CONNECTING --> COLLECTING: 初始化成功
    CONNECTING --> RECONNECTING: 可重试错误
    COLLECTING --> RECONNECTING: 断线或无正文超时
    RECONNECTING --> CONNECTING: 关闭旧连接后重试
    COLLECTING --> PAUSED: 暂停收尾完成
    PAUSED --> PENDING: 继续并领取
    COLLECTING --> STOPPING: 停止或排空
    STOPPING --> STOPPED: 收尾完成
    STOPPING --> BLOCKED: 无法确认旧连接关闭
    BLOCKED --> STOPPED: 核实关闭并释放
    CONNECTING --> ERROR: 不可重试故障
```

| 当前条件 | 允许的推进方式 | 必须保留的语义 |
| --- | --- | --- |
| `STOPPED + STOPPED` | 用户发起启动 | 不因节点恢复而自行启动 |
| `STOPPED + RUNNING` 且无主 | 正常调度、重新调度或停止 | 页面显示等待调度。历史部署遗留和新建自动启动都可能出现这一组合 |
| `COLLECTING + RUNNING` | 接收、发送、可选监控 | 只有当前身份可以提交本会话的状态 |
| 暂停完成 | 同一运行恢复，重新建立会话 | SSH 和设备 Telnet 保留运行、预算和锁。串口不支持暂停 |
| `BLOCKED` | 继续收尾、复核关闭证据、记录最新用户意图 | 不能因为用户再次点击启动就释放未确认的旧连接 |
| 资源或任务软删除 | 阻止领取，推进停止和删除收尾 | 保留期内历史读取与正在运行的采集权限分开判断 |

表中组合按 `status + desiredState` 书写。[任务操作计算](../frontend/src/features/tasks/taskActions.ts)决定控制台可用按钮，后端[控制事务](../backend/camera_logs/tasks/control.py)独立核验最新状态，避免页面打开后发生的并发操作被覆盖。

### 7.2 建连与资源回收

[SessionRuntime](../backend/camera_logs/collection/runtime.py)持有当前任务的运行身份。[Collector](../backend/camera_logs/collection/collector.py)管理单次连接上的接收器、命令调度和输出。SSH 可选主机或 `SLAVE_1` 至 `SLAVE_3`。从机先确认目标身份，运行中复用现有连接定期复核。Telnet 设备执行交互式登录，串口协议走串口服务器连接。设备登录凭据、SSH 主机密钥验证与 PSH 配置分别见[设备说明](device-resources.md)、[部署说明](deployment.md)及 [PSH 配置](psh-production.md)。

```mermaid
sequenceDiagram
    participant R as 运行时
    participant C as 采集器
    participant D as 设备
    participant W as 写入器
    R->>C: 创建会话并绑定当前运行
    C->>D: 建连和协议初始化
    D-->>C: 提示符和设备输出
    C->>W: 顺序提交带时间前缀的字节
    C->>D: 依次执行初始化命令
    loop 采集期间
        D-->>C: 设备正文
        C->>W: 追加正文和索引
        C->>D: 发送队列中的下一条命令
    end
    R->>C: 停止接收新命令，取消会话监控
    C->>D: 按退出原因执行必要清理并关闭
    C->>W: 完成剩余写入和封存
    C-->>R: 返回关闭结果或未确认原因
```

协议保活不算设备正文。网络断开或持续十秒无输出可触发重连，重新建连后再次执行初始化命令。原会话必须停止接收和发送，避免两个接收器竞争同一输出。停止、暂停、失败和取消均需主动关闭连接，明确用户停止与网络超时的设备清理命令可以不同。

SSH 名额的回收取决于失败时已有的证据。[连接实现](../backend/camera_logs/collection/connections.py)与[从机引导](../backend/camera_logs/collection/slave_ssh.py)必须原样传递已经分级的 `SshSlotUncertain`。

| 已知事实 | 处理方式 |
| --- | --- |
| `preconnect=true`，尚未建连 | 按原 token 与准入代次协调未完成的占位 |
| `release_confirmed=true`，传输已关闭 | 精确撤销对应名额，允许再次核对数据库释放结果 |
| 物理连接是否关闭未知 | 保持隔离，继续收尾或等待可信证明。不能按重试次数推断安全 |

### 7.3 命令队列与定时预算

命令模板是配置来源。平台只选一个默认模板，前端复制其配置到新建表单。创建任务为各定时命令分配独立标识。常用命令提供提示，用户仍可自行输入。定时命令校验对整段文本做大小写折叠，拒绝包含 `outputOpen`、`outputClose` 的文本，包括分号组合命令。

```mermaid
flowchart TD
    D["定时器到期"] --> A{"运行、会话和意图匹配？"}
    A -->|否| X["不发送"]
    A -->|是| B{"尝试次数低于总数？"}
    B -->|否| X
    B -->|是| T["同一事务中增加次数并写入 SENDING"]
    T -->|提交确认| Q["通过当前会话发送"]
    T -->|结果未知| U["保留执行标识，核对记录"]
    Q -->|已知结果| R["记录发送结果"]
    Q -->|结果未知| U
```

[reserve_scheduled](../backend/camera_logs/commands/reservation.py)在事务外生成执行 ID，事务内声明当前会话，按 `scheduledBudgetRunId:commandId` 累计 `budgets.attempts`。历史任务缺少预算标识时回退到 `runId`。执行记录保留当前物理运行、会话、命令快照及 `attempt`。例如第 37 次已经预留，部署接管后下一次为 38，实际执行记录的运行 ID 可以改变。人工停止后重新启动进入新预算周期。结果未知时不回退次数，不整批重发。会话关闭前已拒绝入队或仍未派发的命令不预留预算。定时协程异常作为运行结果记录，取得连接关闭和日志收尾确认后仍可写入关闭收据并释放原运行。

## 8 日志写入、归档和读取

### 8.1 字节顺序与磁盘边界

```mermaid
flowchart TD
    R["单接收器"] --> P["在原始字节上识别提示符"]
    P --> L["逻辑行首加上海时间"]
    L --> W["按接收顺序追加"]
    W --> B["实时缓冲与续传游标"]
    W --> F["正文分片和旁路索引"]
    F --> S["封存并持久化归档待办"]
    S --> A["后台压缩和成员校验"]
    A --> V["原子发布小时包"]
    V --> M["目录登记与收据确认"]
    M --> H["小时浏览、检索、下载"]
    M -.-> E["异步索引"]
```

[LinePrefixer](../backend/camera_logs/collection/line_prefix.py)按接收时刻添加 `[YYYY-MM-DD HH:MM:SS] `。LF 和 CRLF 结束一个逻辑行，跨网络包的一行只加一次前缀。空行、重复行和换行字节保留。协议识别使用原始设备数据，不受展示前缀干扰。

[HourlyWriter](../backend/camera_logs/logs/storage.py)按设备存储身份、任务安全名与 ID、上海日期及小时分目录。分片名含任务、IP、实际接收时段和局部编号，归档名使用小时范围。分片按字节切分，可能截断一行或多字节字符，读取方按顺序拼接。默认上限 10 MiB，设置仅在新分片打开时生效。写入水位 `bytesWritten` 与同步水位 `bytesDurable` 分开记录。正文和索引周期性同步，突然断电可能损失最后尚未持久化的数据。

同一物理目录按已有索引续编 `part`。跨节点或不同物理目录可能各有局部编号 1。小时目录按逻辑顺序生成 `hourPartNumber` 和 `displayFileName`，保持原始文件 ID、物理路径及 `archiveMember` 不变。

### 8.2 发布协议与断电恢复

封存先持久化待办，再异步压缩。压缩进程校验成员、长度和摘要，同步临时产物后原子替换。目录状态必须有对应的文件证据。小时包内只交付日志成员，索引和元数据供服务内部使用。

| 中断或异常位置 | 重启时可用证据 | 恢复与失败路径 |
| --- | --- | --- |
| 原始分片尚未归档 | 原文、索引与运行归属 | 核对原始索引和可恢复范围，保留不可信材料并记录原因 |
| 已落归档待办，压缩未完成 | 持久清单与源分片 | 维护扫描重新识别待办，按受限队列推进 |
| 包已发布，MongoDB 目录未确认 | 发布版本、元数据与目录收据 | 登记成员后确认对应版本收据。登记超时保留待办 |
| 收据或元数据损坏 | 稳定文件版本与可验证的归档正文 | 限制并发执行深度验证，区分暂时失败与结构损坏。无法证明完整时保留故障状态和现场 |
| 下载已领取，执行节点突然掉电 | 作业执行令牌、实例及期限 | 按第 6 节处理失效作业，不能将临时文件作为成功结果返回 |

[目录对账](../backend/camera_logs/logs/archive_catalog_recovery.py)每轮最多选择 8 个目标，单项登记限时 5 秒，重型恢复并发上限为 1。版本变化后重验，失败按状态退避。恢复状态有内存上限，进程重启后以持久证据重新核实。不要通过删除原文或伪造 `READY` 消除积压。

### 8.3 跨节点小时下载

```mermaid
sequenceDiagram
    participant C as 客户端
    participant A as API
    participant W as 执行节点
    participant S as 来源节点
    C->>A: 选择小时或起止范围
    A->>A: 校验权限并确定范围
    A-->>C: 返回异步作业标识
    W->>W: 领取作业并固定可读版本
    opt 来源位于其他节点
        W->>S: 经内部接口请求来源
        S-->>W: 返回文件数据或具体不可用原因
    end
    alt 完整选择且发布证明匹配
        W->>W: 复用已校验小时包
    else 需要重组
        W->>W: 按逻辑顺序读取成员并生成小时包
    end
    W->>W: 发布制品并记录实际导出范围
    C->>A: 查询完成后请求内容
    A->>W: 读取成品或指定字节范围
    W-->>A: 返回内容流
    A-->>C: 返回下载数据
```

选择范围以 `hourIds` 或成对时间表示，最多 168 小时。时间范围左闭右开，起点向下、终点向上取整，恰好落在整点的终点不扩展。缺片默认中止，只有用户明确接受部分导出才使用剩余来源。全部不可用时不发布空包。

[小时包复用](../backend/camera_logs/logs/hour_download.py)核对完整选择、归档组、成员顺序、分片上限、发布清单及文件版本。多个来源需要合并、选择不完整或版本证明不足时走重组或明确失败。单小时交付 `.tar.gz`，多小时用 [ZIP_STORED](../backend/camera_logs/logs/export_output.py) 封装各小时包。准备阶段包含固定来源、跨盘或跨机传输及校验，不能把作业进度当成浏览器下载字节比例。

### 8.4 检索与性能边界

[检索作业](../backend/camera_logs/logs/jobs.py)固定可读范围并按序扫描，支持跨分卷匹配、渐进结果及取消。索引覆盖不足时回退到原文。冷读 gzip 包内靠后的成员可能需要解压前缀，整包下载的快速路径不能直接用于任意成员随机访问。

[Elasticsearch 索引进程](../backend/camera_logs/indexing/runner.py)按节点读取已发布目录，以本地 SQLite 记录进度。索引失败延后处理，不改变采集状态。清理索引副本前要复核权威文件目录，见[索引保留](../backend/camera_logs/indexing/retention.py)。

容量评估按实际输入计算。若每秒 60 万行、每行原文 256 字节且均需 22 字节前缀，则顺序写入约 166.8 MB/s，每天约 14.41 TB。此算例未计入旁路索引、压缩暂存、备份和下载并发，也不表示已验证的持续吞吐。实际容量需分别测设备输入、落盘延迟、归档积压、磁盘余量与跨节点带宽。

## 9 节点停用、重启与故障接管

### 9.1 触发条件与责任主体

| 事件 | 发起与执行 | 结束条件 |
| --- | --- | --- |
| 管理员停用节点 | 后台保存持久准入开关，Worker 停止接入并收尾 | 旧运行已释放，仍期望运行的任务等待合格节点。重新部署不会自动启用 |
| 控制台重启 | 写入 `worker_restart_requests`，目标节点父监督进程执行 | 旧子进程退出、运行完成恢复、新实例身份和就绪接口匹配 |
| 更新 Worker 镜像 | 部署器核对旧容器身份并分阶段更新 | 完成旧容器退出核验和恢复记录处理，再启动新容器 |
| 心跳中断 | 调度器识别失联归属，核查关闭证据 | 有精确关闭或可信外部隔离证明才可接管。网络分区期间不能仅凭心跳推断进程死亡 |

### 9.2 控制台受控重启

[父进程状态机](../backend/camera_logs/node/worker_supervisor.py)把阶段和目标实例写入本地恢复记录。下图展示正常推进路径，阶段名属于监督进程，不等同于页面展示的请求状态。

```mermaid
stateDiagram-v2
    state "已确认退出" as EXIT_CONFIRMED
    CHILD_RUNNING --> DRAINING: 接收匹配旧实例的请求
    DRAINING --> PREPARING: 确认暂停准入或旧进程已退出
    PREPARING --> STOPPING: 固定运行恢复信息
    STOPPING --> EXIT_CONFIRMED: 精确确认旧进程退出
    EXIT_CONFIRMED --> STARTING: 完成旧实例收尾并启动新进程
    STARTING --> CHILD_RUNNING: 新实例就绪
    DRAINING --> DRAINING: 等待匹配实例的确认
    STOPPING --> STOPPING: 发出信号后仍需核对退出
```

排空时只对匹配的旧实例写入 `restartShuttingDown`，禁止接入并等待 `restartDrainAcknowledgedAt`。重放不会重复清除已收到的确认。等待超过 30 秒时更新重试提示。终止阶段超过 90 秒可升级终止方式，仍需在后续观察中确认退出。进入已确认退出阶段（`EXIT_CONFIRMED`）后，用同一令牌再次固定最终会话和文件快照，覆盖排空期间发生的最后一次重连或轮转。新子进程启动前必须等待父进程持久化对应的 PID 和实例授权。

### 9.3 Docker 更新与中断重放

```mermaid
sequenceDiagram
    participant D as 部署脚本
    participant O as 旧容器
    participant DB as 恢复服务与数据库
    participant N as 新容器
    D->>O: 核对完整容器 ID、启动信息与实例身份
    D->>D: 加部署锁并持久化恢复记录
    D->>DB: begin，关联部署令牌与旧实例
    DB-->>D: 确认监督记录可核验
    D->>O: 停止指定旧容器
    D->>D: inspect 复核已退出及启动身份
    D->>DB: finalize，按停止后的归属执行恢复
    alt 旧实例和恢复证据一致
        DB-->>D: 结束旧运行并处理对应监督记录
        D->>N: 启动新镜像并检查就绪
    else 证据变化或无法核验
        DB-->>D: 返回具体失败原因
        D->>D: 保留记录，停止推进
    end
```

[部署器](../scripts/deploy_component.py)把停止前的实例核验与退出后的任务裁决分离。活跃节点可能同时有大量设备重连，停止前的会话快照不能作为所有任务的最终关闭证明。旧格式的 `prepare/complete` 持久记录有兼容重放路径。中断后使用同一入口、项目名和配置文件重试，不清除部署记录或节点日志。

宿主机断电后的恢复还要检查[进程身份判定](../backend/camera_logs/node/worker_supervisor_process.py)。同一台机器的启动代次、容器身份、PID 命名空间和进程启动信息用于区分原实例、已退出与 PID 复用。单独的 PID、超时、文件锁或数据库归属都不足以证明旧进程退出。无法核验时应保留状态和诊断，避免误终止新实例。

### 9.4 自动接管

[故障转移](../backend/camera_logs/node/failover.py)与[阻塞恢复](../backend/camera_logs/node/blocked_recovery.py)核对旧运行的任务、节点、运行、代次及会话证据。确认关闭后按最新用户意图处理。多节点环境只选择合格的目标节点，单节点无替代者时等待原节点满足恢复条件。管理员停用状态要显式解除。迁移事件可用于对照旧、新节点和运行标识。已有文件仍按原 `nodeId` 路由，原来源失联时必须向调用方说明不可读范围。

## 10 设备监控和 Core 文件

### 10.1 监控装配

[适用性判断](../backend/camera_logs/common/resource_monitoring.py)只接受 SSH 主机和设备 Telnet。旧 SSH 记录缺少 `sshTarget` 时按主机处理。从机和串口不会竞争资源级监控租约。Coredump 与 CPU/内存分别选出负责人，均复用当前会话。仅开启资源配置不会发起独立连接。

```mermaid
sequenceDiagram
    participant R as 会话运行时
    participant M as 可选监控
    participant DB as 资源与任务记录
    participant Q as 现有命令队列
    R->>M: 当前会话开始采集
    par 挂载检查
        M->>DB: 读取已有目标，检查开关与租约
        M->>Q: 查询挂载，必要时执行挂载
        M->>DB: 按运行和会话记录结果
    and 指标采样
        M->>DB: 检查独立采样租约
        M->>Q: 低优先级读取 CPU 和内存
        M->>DB: 记录完整、部分或失败结果
    end
    R->>M: 暂停、断线或替换会话
    M->>M: 取消旧监控，拒绝迟到回调
    M->>DB: 按归属释放或移交租约
```

[装配入口](../backend/camera_logs/collection/runtime_monitors.py)在异步查询前后核验当前采集器。Coredump 开关回调从 `attach_coredump_monitor` 经 `Collector.start_coredump_monitor` 传至[挂载监控](../backend/camera_logs/collection/coredump_monitor.py)。来源或装配失败时默认等待 5 秒后重试，不能引发主采集重连或阻止另一种监控启动。

首次需要挂载且不存在已登记目标时，调度要求节点具有 NFS 能力。A 上挂载后任务切换到 B，B 无本地导出配置时可复核并沿用已登记目标。B 有本地导出配置时，旧租约释放或到期后才可切换为 B 的来源。A 继续负责扫描自己原有的目录。还有合格任务时优先移交，最后一个合格任务退出时通过原连接尽力清理。设备离线时保留清理失败信息。设备 HTTP 异常本身不能证明采集连接已断开。挂载表通过独立起止标记捕获，识别常见 NFS 输出并准确核对来源。配置后最多进行三次只读复核。

### 10.2 状态聚合

[状态聚合器](../backend/camera_logs/resources/monitor_state.py)同时核对租约负责人、节点在线性、任务代次、运行、会话和采样时间。资源目录以实际采集会话的近期观测显示健康。有有效租约的失败归属其负责人，候选失败原因用于对应的准备阶段。

| 结果 | 判定依据 |
| --- | --- |
| `DISABLED` / `WAITING` | 监控未开启，或开启后资源已删除、没有符合条件的采集任务 |
| `CHECKING` | 当前会话还没有匹配的有效结果，或结果早于本次启用时间 |
| `HEALTHY` | 当前挂载状态为 `MOUNTED` 或本轮采样结果为 `OK`，并通过新鲜度检查 |
| `PARTIAL` | 指标采样仅部分成功，保留可用的值 |
| `FAILED` | 当前检查明确失败，或存在可归属的挂载准备失败。只向前端提供经过筛选的原因 |
| `STALE` | 负责人节点离线、租约过期或结果不在最近 120 秒有效窗口。新失败证据可优先于过期租约 |

### 10.3 文件发现与读取

[Core 模块](../backend/camera_logs/coredumps/)从受控目录登记文件，按文件身份和稳定性判断是否可读。稳定且仍存在的源文件可直接按 ID 请求，源不稳定或不可访问时需有可用冻结副本。批量导出固定来源，缺少部分文件时由用户决定是否继续。运行时采集权限、NFS 挂载状态、目录扫描和下载可用性分别核对，挂载成功不保证已经生成转储。

## 11 安全、内容与可观测性

### 11.1 访问控制

```mermaid
flowchart TD
    R["外部请求"] --> T{"请求类型"}
    T -->|公开手册| P["限定已发布版本与合法资源路径"]
    T -->|匿名附件| F["核对文件身份、稳定性与有效期"]
    T -->|受保护业务| A["解析 Cookie 或 Bearer 身份"]
    A --> U["核对账号、有效权限和来源策略"]
    U --> O{"操作权限与对象范围允许？"}
    O -->|否| E["拒绝并返回可追踪错误"]
    O -->|是| B["执行查询或受审计的变更"]
```

[身份解析](../backend/camera_logs/common/security.py)支持 Cookie 会话与 Bearer 凭据。平台当前用户接口要求登录会话，不能拿第三方服务令牌替代浏览器登录。账号区分超级管理员、管理员和普通用户。有效权限受账号状态、权限截止日和来源 IP 策略限制。用户共享资源不授予删除权限，也不能扩大平台授权。接口权限见[账号模型](../backend/camera_logs/users/models.py)。

注册申请按最新状态提示，拒绝原因仅在对应认证条件满足后展示。管理侧批量操作逐项校验目标权限和版本，不能借批量接口绕过账号保护。代理配置必须限制可信转发来源。API 与 Worker 的内部认证令牌不得暴露给浏览器。

**公开附件例外。** `GET /api/v1/downloads/{identifier}/content`、`GET /api/v1/coredumps/{identifier}/content` 和 `GET /api/v1/coredump-exports/{identifier}/content` 允许匿名读取可用内容。目录、创建、取消和管理操作仍执行各自权限检查。应限制链接传播，不能把有效 URL 当成无敏感性的业务编号。

### 11.2 公告与手册

| 对象 | 写入与发布 | 读取与隔离 |
| --- | --- | --- |
| [公告](../backend/camera_logs/announcements/) | 管理员维护草稿、即时或定时发布。Markdown 最多 100 万字符，单图最多 1 MiB | 登录后只核对最新已发布公告与个人知晓记录。最新一条已读时不回退弹出旧公告 |
| [手册](../backend/camera_logs/manuals/) | 在线编辑 Markdown，或上传最大 128 MiB 的 Markdown / HTML 文件，按相对路径登记配图 | 公开目录仅展示已发布手册。HTML 文档受浏览器隔离约束，正文以独立页签展示 |

正文和配图分别落在 `API_DATA_ROOT/announcements/` 与 `API_DATA_ROOT/manuals/`，未显式设置根目录时使用 `LOG_ROOT` 的父目录。MongoDB 持有元数据和文件引用。[Markdown 组件](../frontend/src/features/announcements/AnnouncementContent.vue)转义原始 HTML，净化渲染结果后再以严格模式绘制 Mermaid。图表渲染失败时保留对应代码块。异步结果按正文代次提交，避免旧预览覆盖新输入。

### 11.3 诊断与服务边界

[服务日志](../backend/camera_logs/common/observability.py)记录请求标识、主体、方法、路由、状态、耗时和异常类型。设备正文、请求密码、令牌与认证头不能进入服务日志。排障时先按请求 ID 定位 API 路由，再按任务 ID、运行 ID、会话 ID 及节点实例交叉核对。请求成功、后台操作成功和浏览器完成下载是三个独立结果。

| 故障现象 | 核查证据 | 处置依据 |
| --- | --- | --- |
| 初始化列表返回 500 | 请求记录的响应校验类型、路由、部署版本 | 检查公开投影与模型差异，保留数据库现场 |
| 新旧任务同时等待 | 调度租约、周期失败、候选游标、节点心跳和准入 | 区分无合格节点、API 调度异常、旧运行仍未确认关闭 |
| 任务反复连接 | 协议、认证、目标端口、空闲超时及运行状态 | 区分设备拒绝连接和未被调度，核对资源认证策略 |
| 挂载长期检查中 | 监控装配日志、负责人、会话与检查水位 | 核对 Worker 版本、开关回调、原 NFS 目标和网络 |
| 归档排队但处理中为零 | 物理待办、目录收据、校验失败及恢复状态 | 区分压缩积压与目录待确认，不手工伪造成功 |

## 12 验证与需求追踪

下表是设计约束与可执行验证入口的对应关系。运行环境和执行方法见[验证说明](validation.md)。真实事务、跨机网络、真实设备和持续负载有不同的验收边界。

| 设计约束 | 验证入口 | 应观察到的结果 |
| --- | --- | --- |
| 创建与响应合同 | [正式 API 回归](../tests/test_api.py)、[节点准入](../tests/test_creation_admission.py) | 幂等重放、无节点拒绝、归档后列表及编辑可用 |
| 调度事务 | [副本集验证](../scripts/verify_scheduler_transaction.py) | 竞争失败回滚，维护慢写不阻断领取，租约失效不能提交 |
| 跨节点接管 | [故障转移](../scripts/verify_node_auto_failover.py)、[部署恢复](../tests/test_deployment_recovery.py) | 旧连接先关闭，接管保留运行意图，历史文件按原节点读取 |
| 命令预算 | [真实 Worker 恢复](../scripts/verify_scheduled_budget_worker_recovery.py) | 重部署后尝试次数连续，主动重置与自动恢复区分 |
| 正文顺序与重连 | [行前缀](../tests/test_line_prefix.py)、[传输顺序](../tests/test_transport_order.py)、[Telnet 重连](../tests/test_telnet_runtime_reconnect.py) | 重复正文保留，分包不重复加前缀，建连前旧会话已关闭 |
| 归档与作业 | [目录恢复](../tests/test_archive_catalog_recovery.py)、[小时导出](../tests/test_complete_hour_download.py)、[作业租约](../tests/test_log_job_leases.py) | 对账失败可定位，复用条件严格，迟到执行者不能覆盖终态 |
| 设备监控 | [装配](../tests/test_runtime_monitors.py)、[重连](../tests/test_coredump_reconnect.py) | 实际采集器收到启用回调，新会话不沿用过期结果 |
| 内容与账户 | [公告](../tests/test_announcements.py)、[手册](../tests/test_manuals.py)、[注册审核](../tests/test_registration_review.py) | 发布、可见性、申请状态和角色边界正确 |
| 控制台与实时链路 | [表格滚动](../scripts/browser_table_scroll.mjs)、[隔离浏览器验证](../scripts/verify_isolated_browser_smoke.py) | 桌面及窄屏可操作，真实订阅与小时下载可完成 |
