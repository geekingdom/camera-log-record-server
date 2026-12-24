# Camera Log Record Server

面向海康网络设备和串口服务器的集中日志采集平台。测试人员可以在浏览器里建立采集任务、查看实时输出、下发命令、检索历史日志和下载小时归档。自动化程序通过 HTTP API 和 WebSocket 使用同一套任务与日志服务。

**第一次使用**　[部署平台](#部署平台) → [采集第一份日志](#采集第一份日志) → [查找和下载日志](#查找和下载日志)

**维护与开发**　[节点维护与恢复](#节点维护与恢复) · [设备监控](#设备监控) · [账号与内容](#账号与内容) · [自动化接入](#自动化接入) · [本地开发](#本地开发) · [排障](#排障) · [架构与设计](docs/architecture.md)

## 平台如何工作

浏览器只需访问平台入口。API 负责权限、任务调度和跨节点读取，采集节点（Worker）主动连接设备。设备无需运行浏览器插件或 WebSocket 服务。

```mermaid
flowchart TB
    UI["测试人员 · Vue 控制台"] --> GW["Nginx"]
    T["自动化程序"] --> GW
    GW -->|HTTP / WebSocket| API["FastAPI 与调度器"]
    API <-->|任务与目录| DB[("MongoDB 副本集")]
    API <-->|内部接口| W["一个或多个 Worker"]
    W -->|心跳与运行状态| DB
    W <-->|SSH / Telnet| D["设备或串口服务器"]
    W --> F[("节点日志与小时归档")]
    W -.-> E["可选 Elasticsearch 索引"]
```

选型时最重要的区别是**任务可以换节点，历史文件仍在原节点**。例如上午的日志由 A 采集，下午切换到 B。查询同一天的目录时可以同时看到两段记录，下载上午的文件仍需要访问 A 上的来源或已有可用制品。MongoDB 副本集保护元数据，日志文件需要单独备份。

### 看懂资源、任务和运行记录

下面的 ER 图只展示业务归属。排查一次断线时，先通过任务 ID 找到对应运行，再用会话 ID 区分重连前后的输出。

```mermaid
erDiagram
    RESOURCE ||--o{ TASK : "作为主资源"
    TASK ||--o{ RUN : "历次运行"
    RUN ||--o{ SESSION : "建连与重连"
    TASK ||--o{ DOWNLOAD : "发起下载"
    SESSION ||--o{ SEGMENT : "产生分片"
    RESOURCE ||--o{ CORE_FILE : "关联转储"
```

会话与分片是逻辑概念。小时目录会把多个节点的分片按时间顺序合并显示，生成连续的小时内编号。原节点的物理文件名和归档成员名仍然保留，不能仅凭两个相同的 `part-000001` 判断日志重复。

## 部署平台

### 选择入口

| 部署目标 | 入口 | 默认配置或说明 |
| --- | --- | --- |
| 一台 Linux 主机部署完整平台 | `./deploy-all.sh` | `.env`，含前端、API、本机 Worker 和三成员 MongoDB |
| 增加独立采集节点 | `./deploy-worker.sh` | `.env.worker`，接入已有平台 |
| 分开部署前端、API、数据库 | `./deploy-frontend.sh`、`./deploy-backend.sh`、`./deploy-database.sh` | 分别读取 `.env.frontend`、`.env.backend`、`.env.database` |
| Ubuntu / Debian 原生服务 | `sudo bash ./deploy-native.sh all --config /etc/camera-logs/native.env` | [原生部署步骤](docs/native-deployment.md) |
| 修改和调试源码 | Python 虚拟环境和 Vite | [本地开发](#本地开发) |

### 首次部署完整平台

在工程根目录执行。已有配置的主机跳过初始化，先核对既有配置和数据目录。

```sh
./deploy-all.sh --init
# 编辑 .env，核对磁盘路径、访问地址、端口和密钥后再启动
./deploy-all.sh
```

`--init` 只生成配置，拒绝覆盖已有文件。使用 [完整部署模板](deploy/config/all.env.example) 的默认端口时，浏览器访问 `http://<服务器地址>:5175`。生产入口应配置 HTTPS，限制数据库、Worker 内部端口及 NFS 的访问范围。首次登录后按页面提示修改初始密码。

### 跨服务器增加节点

```mermaid
flowchart TB
    subgraph A["服务器 A · 完整部署 · .env"]
        Web["前端"] --> Api["API 与调度器"]
        Api --> WA["Worker A"]
        Api --> DB[("MongoDB 副本集")]
        WA --> DB
        WA --> DA[("A 的日志盘")]
    end
    subgraph B["服务器 B · 独立部署 · .env.worker"]
        WB["Worker B"] --> DBB[("B 的日志盘")]
    end
    Api -->|通过 B 公布的地址访问| WB
    WB -->|连接同一数据库| DB
```

跨机部署从一开始就要使用两台主机均可访问的副本集成员地址。A 上的三个 MongoDB 成员仍共用一台宿主机，宿主机故障会同时影响三个成员。

1. 按[跨机部署说明](docs/deployment.md)在 A 上准备 `./deploy-all.sh --multi-host --init` 生成的配置，完成部署后再配置 B。已有单机环境先核对副本集公布地址和网络策略。
2. 在 B 上执行 `./deploy-worker.sh --multi-host --init`，编辑 `.env.worker`，再执行 `./deploy-worker.sh`。
3. 在 **后台配置 → 节点准入** 核对节点 ID、心跳、接入开关、容量和路由。若需要 Coredump，另检查设备到 NFS 服务端的连通性。

| 配置 | 应核对的内容 |
| --- | --- |
| `MONGO_URI`、`DATABASE_NAME` | API 与 Worker 使用同一业务库，URI 中的副本集名称和成员地址与实际部署一致 |
| `ENCRYPTION_KEY`、`BOOTSTRAP_TOKEN`、`INTERNAL_TOKEN` | 从受限配置或密钥管理系统注入，按部署说明在各组件间保持一致。恢复旧库时保留原加密密钥 |
| `ADMIN_USERNAME`、`ADMIN_PASSWORD` | 用于首次初始化管理员。重新部署不会重置已有管理员密码 |
| `COLLECTOR_NODE_ID`、`COLLECTOR_NODE_URL` | 完整部署的主节点标识与公布地址。独立 Worker 和源码运行使用 `NODE_ID`、`NODE_URL` |
| `NODE_BIND_IP`、`NODE_PORT` | Worker 监听地址与端口。公布地址必须能从 API 所在网络访问，跨机时不能使用另一台机器的回环地址 |
| `HOST_LOG_ROOT`、`LOG_ROOT` | 按部署方式核对宿主机持久目录与进程实际读写目录。每个节点独立管理自己的日志盘 |
| `API_DATA_ROOT` | 持久保存公告和手册文件。多 API 实例需要能读取同一份文件 |
| `NFS_ROOT`、`NFS_SERVER_IP` | Core 文件根目录和设备可访问的 NFS 服务端地址，见 [NFS 部署](docs/nfs-coredump-deployment.md) |

## 采集第一份日志

```mermaid
flowchart TD
    A{"有可用节点？"} -->|否| C["检查心跳、准入与容量"]
    A -->|是| D["设备资源 → 新建资源"]
    D -->|SSH 或设备 Telnet| F["登记网络设备并完成 ISAPI 认证"]
    D -->|Telnet 串口| G["登记串口服务器并核对端口"]
    F --> H["新建任务，确认凭据和命令"]
    G --> H
    H -->|立即启动| K["等待调度 → 连接 → 采集中"]
    H -->|仅保存| L["已停止"]
    L -->|手动启动| K
    K --> M["日志工作台 → 实时打印"]
```

1. **登记资源。** 海康网络设备保存成功后可直接确认添加任务。从资源行创建时会固定该资源，也可以从采集任务页搜索已有资源。无可接入节点时，单建、批量新增资源和新建任务都会被拒绝，即使只保存任务也一样。
2. **选择协议。** SSH 支持主机和从机目标。Telnet 设备登录使用设备凭据，Telnet 串口连接串口服务器的对应端口。串口采集不依赖设备 HTTP 认证状态。详见[设备资源](docs/device-resources.md)与[从机 SSH](docs/slave-ssh.md)。
3. **检查命令。** 管理员可在命令模板列表设置唯一的平台默认模板。改选后旧模板自动取消默认，默认模板向全平台公开。新建表单复制命令配置，未设置时命令留空。可手动改写或换模板，任务按最终保存的内容执行。
4. **保存并观察。** 浏览器新建任务默认勾选“保存后立即启动”。进入“采集中”后查看实时打印及命令记录。任务列表离开后会清除临时搜索条件，从资源进入“查看任务”时按对应资源查看。

资源和任务表较宽时，可以在当前屏幕下沿拖动横条查看其余字段。桌面操作列保持固定，翻到表尾时横条回到分页区上方。

### 命令和运行次数

| 操作 | 对现有采集的影响 |
| --- | --- |
| 初始化命令 | 每次建立采集会话后依次执行，各自应用换行符、延迟、提示符和超时 |
| 手工命令 | 从实时打印页发送，复用当前会话，在命令记录中查看发送人及结果 |
| 定时命令 | 按配置间隔和总次数执行。整条文本忽略大小写检查，包含 `outputOpen` 或 `outputClose` 均拒绝保存，包括 `outputOpen;ls` |
| 普通断线重连、暂停后继续 | 重建会话并重新初始化，保留定时命令预算。Telnet 串口不支持暂停 |
| 部署恢复或故障接管 | 可以产生新运行，仍按保留的预算继续计数 |
| 主动停止后重新启动 | 开启新的运行和计数周期 |

常用命令提供输入补全，仍可输入自定义命令。所有命令共用当前会话的发送队列。系统在发送前预留次数，发送结果不明时不会盲目重发，因此命令记录中的尝试次数不能作为设备执行成功的证明。

## 查找和下载日志

```mermaid
flowchart LR
    S["日志工作台选定任务"] --> R["实时打印"]
    S --> H["小时归档"]
    S --> Q["历史检索"]
    S --> C["命令记录"]
    R -->|需要补读| H
    Q -->|定位时间与分片| H
    H --> V["在线阅读"]
    H --> D["选择小时或时间范围下载"]
```

- **实时打印** 保留有上限的显示窗口。出现缺口时按目录和字节范围补读。关闭页面会回收上游订阅，采集任务继续运行。
- **小时归档** 按上海自然日和小时组织。行首使用 `[YYYY-MM-DD HH:MM:SS] ` 前缀，跨网络分包的同一行只加一次，重复正文保留。分片上限默认 10 MiB，支持 10–510 MiB 的 5 MiB 步长及 512 MiB。
- **历史检索** 支持跨分卷搜索、渐进返回与取消。可选 Elasticsearch 保存可重建的检索副本，索引不可用或覆盖不足时回退原文。
- **下载时间** 可以选择小时 ID，或指定起止时间。一次最多覆盖 168 小时。无时区输入按上海时间解释，起点向下、终点向上对齐小时，终点恰为整点时不额外包含下一小时。例如 12:18 到 15:00 对应 12、13、14 三个小时。

### 为什么同样大小的压缩包，下载准备时间不同

```mermaid
flowchart TD
    A{"来源可用性"} -->|全部可用| E["按逻辑小时分组"]
    A -->|部分缺失| C{"接受部分导出？"}
    A -->|全部缺失| X["停止并说明缺失来源"]
    C -->|否| X
    C -->|仅保留可用来源| E
    E --> F{"完整包且清单匹配？"}
    F -->|是| G["复用已压缩的小时包"]
    F -->|否| H["读取所需分片并重组小时包"]
    G --> I["按小时数交付"]
    H --> I
    I -->|一个| J["交付 tar.gz"]
    I -->|多个| K["ZIP 直接封装各小时包"]
```

例如两个小时的压缩包分别为 24.64 MiB、24.90 MiB，若都满足复用条件，多小时 ZIP 采用 `STORE` 模式，载荷约为 49.54 MiB，另外有少量 ZIP 目录信息。跨节点取回、源版本变化、同一小时分散在多个来源或只选到部分成员，都可能增加准备时间。不能只根据压缩后大小估算总耗时。

下载记录可以查看实际导出的日志时段。制品完成后支持 `Range` 和 `If-Range` 断点读取，制品过期后需要在来源仍保留时重新创建。

## 节点维护与恢复

在 **后台配置 → 节点准入** 里，停用用于撤销持续接入资格，受控重启用于重启当前节点进程。修改部署配置、更新镜像或升级代码需要重新部署。完整部署的主节点沿用 `.env`，独立节点沿用 `.env.worker`，受控重启继承本节点已生效的配置。

```mermaid
sequenceDiagram
    autonumber
    actor Ops as 管理员
    participant API as API 与调度器
    participant A as 节点 A
    participant DB as MongoDB
    participant B as 节点 B
    Ops->>API: 停用 A
    API->>DB: 保存停用状态，停止新分配
    A->>DB: 读取准入状态
    A->>A: 停止采集并关闭旧连接
    alt 关闭得到确认
        A->>DB: 释放旧归属，保留任务意图
        API->>DB: 查找仍期望运行的无主任务
        alt B 满足当前任务要求
            API->>DB: 事务领取并登记新运行
            B->>DB: 读取分配结果
            B->>B: 建连、初始化并继续采集
        else 暂无合格节点
            API-->>Ops: 等待调度
        end
    else 旧连接仍未确认
        API-->>Ops: 等待隔离，暂不建立第二条连接
    end
```

- **单节点维护** 时，停用后没有接替者。部署结束后重新启用节点并等待有效心跳。管理员保存的停用状态会跨部署保留。
- **多节点维护** 前，先核对其他节点的容量、设备路由、磁盘、写入压力和所需 NFS 能力。已迁移的任务不会仅因 A 重新上线就强制回迁。
- **恢复旧任务** 时，`STOPPED`、`desiredState=RUNNING` 且 `nodeId=null` 的记录表示仍有运行意图。调度器可自动重新领取，页面也提供重新调度入口。主动停止、暂停和已删除任务不应被批量改成运行。
- **部署中断** 时，保留部署记录与监督进程的状态文件，使用原入口、原配置文件和原项目名重试。不要删除锁、收据或状态文件来强行启动。调度器位于 API，升级调度逻辑需要同步更新 API。
- **观察恢复** 时，分别检查运行任务与等待回收数量。后者在确认释放前仍可能占用容量。服务节点趋势提供近七天的分钟级数据，日期圆点表示当天有采样。

## 设备监控

在海康网络设备资源上开启 Coredump 或 CPU 与内存监控。两者依赖正在采集的主机 SSH 或 Telnet 设备会话。仅有从机 SSH、Telnet 串口或已停止的任务时，资源开关可以保存，但不会单独建立设备连接。

```mermaid
flowchart TB
    S["符合条件的采集会话"] --> L["持续接收日志并顺序写入"]
    S -->|启用 Coredump| M["取得挂载监控租约"]
    S -->|启用资源监控| P["取得采样租约"]
    M --> T{"已有 NFS 目标？"}
    T -->|有| R["核对原服务端和路径"]
    T -->|无| N["选择具备 NFS 能力的节点"]
    R --> C["检查挂载，必要时重挂"]
    N --> C
    C --> F["来源节点扫描并判断文件稳定性"]
    P --> H["复用命令队列，采集 CPU 与内存"]
    H --> V["趋势、日期与 CSV / PNG 导出"]
```

设备资源目录在“任务”和“创建用户”之间显示两项监控状态。挂载异常时，悬停查看最近的原因。任务从 A 移到 B 后，如果资源沿用 A 的 NFS 目标，还要检查设备到 A 的网络和 A 的目录扫描。当前采集节点与文件来源节点可以不同。

两种监控按资源分别选出负责人。重连后重新核实会话和租约，避免旧回调覆盖新状态。稳定且仍存在的 Core 文件可直接下载，批量打包或保存冻结副本时使用导出。详见[资源监控](docs/resource-monitoring.md)和 [NFS 部署](docs/nfs-coredump-deployment.md)。

## 账号与内容

| 入口 | 使用说明 |
| --- | --- |
| 账号管理 | 按用户名、显示名称、角色和状态筛选。支持批量重置密码、修改状态、权限及有效期和删除，逐项反馈结果 |
| 注册申请 | 导航和页签在有待审批记录时显示数量。同一用户名再次申请后，登录提示以最新申请为准。拒绝时可展示管理员填写的原因 |
| 资源共享 | 可向指定用户共享资源，操作仍受平台权限限制。共享不授予资源删除资格。删除用户时可处理其资源归属 |
| 公告 | 管理员保存草稿、即时发布或定时发布。登录时只检查最新已发布公告，知晓后不再回退弹出更早的未读公告。历史公告从顶栏查看 |
| 使用手册 | 登录页右上角与登录后左下角均可打开公开目录。在新页签阅读纯文档，管理员从后台配置管理。发布前检查是否含内部凭据或敏感内容 |
| 审计与事件 | 按对象、操作者、来源 IP 和时间查询操作。接口异常可按请求 ID 定位请求记录 |

公告 Markdown 正文最多 100 万字符。手册支持在线 Markdown 编辑，或上传最大 128 MiB 的 Markdown / HTML 文件及配套图片。Markdown 可渲染 Mermaid 图表，上传目录保留相对图片路径。HTML 在受限环境中展示。公告和手册的每张配图最多 1 MiB。

备份时将 `API_DATA_ROOT/announcements/`、`API_DATA_ROOT/manuals/` 与 MongoDB 中的元数据和文件引用一起保留。

## 自动化接入

浏览器使用登录会话，第三方程序使用经授权的服务令牌。平台 API 文档根据 HTTP 模型和 WebSocket 帧模型生成。具体字段与示例见[接口文档](docs/api.md)和[访问控制](docs/user-access.md)。

```mermaid
sequenceDiagram
    participant C as 自动化程序
    participant A as 平台 API
    participant W as 采集节点
    C->>A: 查询可用节点及目标资源
    C->>A: 创建任务，指定是否启动
    A-->>C: 返回任务标识
    C->>A: 查询状态直到采集中
    C->>A: 建立日志 WebSocket
    A->>W: 订阅任务输出
    loop 会话有效期间
        W-->>A: 日志、状态或缺口
        A-->>C: 转发帧
    end
    C->>A: 关闭订阅
    A->>W: 回收上游读取
```

| 接口 | 用途 |
| --- | --- |
| `GET /health` | 检查 API 进程响应。节点能否接入要单独查询 |
| `GET /api/v1/admission/availability` | 登录后预检新增资格。预检不预留容量，保存时会重新核验 |
| `POST /api/v1/tasks` | 创建任务。必须传入 1–128 字符的 `Idempotency-Key`并显式选择 `autoStart`，API 默认值为 `false` |
| `GET /api/v1/tasks/{task_id}` | 查看任务状态、期望状态和节点归属 |
| `WS /api/v1/tasks/{task_id}/logs` | 订阅实时输出 |
| `GET /api/v1/tasks/{task_id}/log-hours` | 取得逻辑小时和可用性 |
| `POST /api/v1/downloads` | 传入任务 ID 与 `hourIds` 或 `start`、`end`，两种选择方式互斥。默认拒绝缺片，明确接受后才设置 `allowPartial=true` |
| `GET /api/v1/downloads/{identifier}` | 查询作业进度、失败信息及制品状态 |

> **保护下载链接。** 以下三个 GET 内容地址允许匿名读取可用附件。知道 URL 的人可能在有效期内直接取得文件，分享时应按日志本身的敏感级别处理。目录查询、创建作业、取消和管理接口仍有各自的鉴权要求。

- `/api/v1/downloads/{identifier}/content`
- `/api/v1/coredumps/{identifier}/content`
- `/api/v1/coredump-exports/{identifier}/content`

## 源码导航

| 目录 | 主要职责 |
| --- | --- |
| [backend/camera_logs](backend/camera_logs/) | [API 入口](backend/camera_logs/main.py)、[Worker 入口](backend/camera_logs/worker.py)、任务调度、设备会话、文件存储和平台管理 |
| [frontend/src](frontend/src/) | 应用装配、功能页面、共享请求与组件 |
| [deploy](deploy/) | 镜像、Compose、数据库初始化、Nginx 与部署配置模板 |
| [scripts](scripts/) · [tests](tests/) | 部署工具、集成验证、浏览器验收和回归测试 |
| [docs](docs/) | 详细设计、接口、部署、运维和验证边界 |

## 本地开发

使用 Python 3.12 或更高版本、Node.js 22（与 CI 一致）和支持事务的 MongoDB 副本集。以下命令从仓库根目录执行，三个服务分别使用独立终端。

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -e '.[test]'
test -f .env || cp .env.example .env
chmod 600 .env
(cd frontend && npm ci)
```

启动前调整本地 `.env`。把 `MONGO_URI` 中的容器服务名换为本机可达的副本集地址。为开发环境单独设置数据库名、可写的 `LOG_ROOT`、稳定的 `NODE_ID`，例如将 `NODE_BIND_IP=127.0.0.1`、`NODE_PORT=18081` 与 `NODE_URL=http://127.0.0.1:18081` 配套使用。通过受限配置提供 Fernet 格式的 `ENCRYPTION_KEY` 和独立的认证令牌，不要将真实密钥提交到仓库。

```sh
# 终端一，API 与调度器
.venv/bin/python -m uvicorn camera_logs.main:app --host 127.0.0.1 --port 8000
```

```sh
# 终端二，采集节点监督进程
.venv/bin/python -m camera_logs.worker
```

```sh
# 终端三，前端开发服务
cd frontend
npm run dev -- --host 127.0.0.1 --port 5173
```

访问 [本机控制台](http://127.0.0.1:5173/)。Vite 将 `/api` 下的 HTTP 和 WebSocket 请求代理至本机 8000 端口。单独检查 [API 健康状态](http://127.0.0.1:8000/health) 后，还要确认控制台中 Worker 已正常上报。

### 验证命令

```sh
.venv/bin/pytest -q
.venv/bin/ruff check backend tests scripts
(cd frontend && npm test && npm run build)
```

浏览器、真实 MongoDB 事务、跨节点接管和下载需要专项验证环境，详见[验证说明](docs/validation.md)。本机短时基准不能替代生产持续负载验收。

## 排障

| 现象 | 建议检查顺序 |
| --- | --- |
| 初始资料加载失败 | 保存请求 ID，在“审计与事件 → 请求记录”查看具体路由及异常类型。若为响应校验失败，核对 API 版本与返回字段，保留现场数据 |
| 有节点但不能新建 | 查看节点是否停用、心跳是否新鲜、集群和单节点容量、磁盘、输入速率与写入延迟，再核对设备路由和 NFS 能力 |
| 停用后一直等待调度 | 检查其他节点是否合格、旧连接是否已释放、任务是否仍期望运行，以及 API 调度周期是否报错 |
| 等待隔离或等待回收 | 按任务、运行和节点实例核对关闭收据、连接释放及数据库写入。心跳丢失不能证明旧连接已关闭 |
| 实时显示有缺口 | 先检查 WebSocket 与节点状态，再用小时目录定位可补读片段，区分显示窗口淘汰与源文件缺失 |
| 小时包排队或下载准备缓慢 | 检查来源节点、归档目录收据、成员完整性、复用条件和临时盘空间。不要直接删除待恢复的原始日志 |
| Coredump 长期检查中 | 确认资源已开启、存在合适主机任务、监控已装配，并核对挂载目标及来源节点。检查所有 Worker 是否已更新 |

## 进一步阅读

| 主题 | 文档 |
| --- | --- |
| 代码导航与当前能力 | [架构与设计](docs/architecture.md) · [实现状态总表](docs/implementation-status.md) · [历史验收](docs/history/README.md) |
| 部署与值守 | [Docker](docs/deployment.md) · [原生部署](docs/native-deployment.md) · [节点排障](docs/node-deployment-troubleshooting.md) · [日常运维](docs/operations.md) |
| 设备与命令 | [资源认证](docs/resource-authentication-policy.md) · [SSH 名额](docs/ssh-connection-admission.md) · [PSH](docs/psh-production.md) · [命令预留](docs/command-reservations.md) · [批量操作](docs/bulk-operations.md) |
| 调度与容量 | [健康与调度](docs/node-health-scheduling.md) · [调度事务](docs/scheduler-transactions.md) · [服务基准](docs/service-benchmark.md) |
| 存储与检索 | [作业恢复](docs/log-job-recovery.md) · [检索性能](docs/log-search-performance.md) · [Elasticsearch](docs/elasticsearch-sidecar.md) |
| 保留与清理 | [数据库与文件保留](docs/database-retention.md) · [记录治理](docs/record-governance-and-recovery.md) · [开发产物清理](docs/development-cleanup.md) |
