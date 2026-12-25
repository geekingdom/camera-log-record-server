# Linux 一键部署

本文说明 Docker 部署入口。Ubuntu/Debian 主机如需直接安装依赖、不使用 Docker，请查看 [原生部署](native-deployment.md)。

## 五个部署入口

| 脚本 | 实际部署内容 | 默认配置文件 | 可自定义示例 |
| --- | --- | --- | --- |
| `./deploy-all.sh`（兼容 `./deploy.sh`） | 前端、API/调度器、采集节点、三成员 MongoDB | `.env` | `deploy/config/all.env.example` |
| `./deploy-frontend.sh` | Nginx 静态前端、同源 API/WebSocket 代理 | `.env.frontend` | `deploy/config/frontend.env.example` |
| `./deploy-backend.sh` | API、登录服务、调度器 | `.env.backend` | `deploy/config/backend.env.example` |
| `./deploy-worker.sh` | SSH/Telnet 采集、小时归档、节点内部接口 | `.env.worker` | `deploy/config/worker.env.example` |
| `./deploy-database.sh` | 同一服务器的三个 MongoDB 成员、认证、初始化 | `.env.database` | `deploy/config/database.env.example` |

所有入口支持 `--help`、`--init` 和 `--env-file /绝对路径/配置.env`。`--init` 只生成配置，不安装或启动服务；文件已存在时拒绝覆盖。配置不作为 shell 执行。独立组件默认采用不同 Compose 项目名，不会隐式启动其它组件，也不会移除其它服务。

完整单机部署可以直接执行 `./deploy-all.sh`。需要指定磁盘路径时，先运行 `./deploy-all.sh --init`，按示例修改 `.env` 后再部署。独立部署必须先填入外部依赖：

```sh
# 分别在数据库、后端、采集节点、前端服务器执行对应入口。
./deploy-database.sh --init
# 编辑 .env.database：跨机使用实际内网IP替换127.0.0.1，设置三个独立数据目录。
./deploy-database.sh

./deploy-backend.sh --init
# 编辑 .env.backend：填写MONGO_URI、API监听地址和可信前端代理来源。
./deploy-backend.sh

./deploy-worker.sh --init
# 编辑 .env.worker：复制后端的数据库及三项共享密钥，设置唯一节点ID与可达URL。
./deploy-worker.sh

./deploy-frontend.sh --init
# 编辑 .env.frontend：将BACKEND_UPSTREAM指向后端服务器的实际地址。
./deploy-frontend.sh
```

首次单独数据库部署会随机生成管理员密码及成员认证密钥。API 和采集节点的 `MONGO_URI` 使用 `.env.database` 中的数据库用户名、密码及三成员地址，格式参见后端配置示例；密码中的 URI 保留字符必须进行 URL 编码。数据库使用固定副本集名 `rs0`，并启用认证。三个成员部署在同一主机，可提供事务与副本一致性，但不代表多主机容灾。

完整单机入口始终使用认证 MongoDB、副本集成员密钥及内部认证 URI，不发布 MongoDB 宿主机端口。部署器从 `.env` 的 `MONGO_ROOT_USERNAME`、`MONGO_ROOT_PASSWORD` 和 `DATABASE_NAME` 生成容器内部 URI；密码中的 URI 保留字符会自动编码。需要从其它主机访问数据库时使用下文的跨机入口，不能直接给完整入口增加端口发布。

`ENCRYPTION_KEY`、`BOOTSTRAP_TOKEN`、`INTERNAL_TOKEN` 在同一平台的后端与所有采集节点之间必须一致。独立节点配置故意不自动生成另一套密钥。

管理员发起的 Worker 受控重启只在目标 Worker 自己的容器或原生服务中执行：父监督进程会原样继承该服务已经生效的环境（完整部署主 Worker 使用 `.env`，独立 Worker 使用 `.env.worker`），并冻结父 Worker 的有效配置供子进程读取，只添加内部监督标记，不会读取 API 服务环境或改写 `NODE_ID`、`NODE_URL`、`MONGO_URI`、`LOG_ROOT`、工作目录、NFS 路径及共享密钥。该操作不会重启 API 或宿主机。

通过 `deploy-all.sh` 或 `deploy-worker.sh` 更新已有 Worker 时，部署器执行 `精确容器身份 → begin → docker stop <旧容器完整ID> → inspect确认退出 → finalize → up`。先在该旧容器内查询带鉴权的 `worker-ready` 取得实例ID，再以节点实例CAS和共享supervisor日志摘要绑定部署令牌。`begin` 撤销新任务准入、保存原始文件预快照；现有会话仍可正常重连，不要求几十个任务同时静止。Docker确认同一容器、同一启动代次退出后，`finalize` 才在事务内复读最终任务/会话/文件、写关闭证明并释放可恢复任务。暂停和停止意图保留，定时命令预算沿用既有恢复规则；不要求先手动重启、迁移或停止所有任务。

单节点部署时，采集会在旧容器退出至新Worker就绪期间中断，任务保留运行意图，待原节点恢复后重新领取；不依赖另一节点才能完成升级。多节点时，只有旧连接关闭证明成立后才放行任务，调度器按健康、资源范围、容量和存储准入选择其他节点或恢复后的原节点；不保证回迁到原节点。不具备条件时保留待调度，不重复采集。两种模式均保留暂停/停止意图及已消耗定时预算；`deploy-all.sh`还会更新API等服务，不承诺零中断。

部署记录与 `.env` 或 `.env.worker` 位于同一目录，按Compose项目隔离，并以文件及目录fsync持久化；部署期间持有主机文件锁。中断后使用**原命令、原配置文件和原项目名**再次执行，自动核验旧容器启动身份并重放未完成阶段。不能删除该记录或supervisor日志来绕过保护。旧格式prepare/complete记录仍按旧容器已退出的证据重放。新协议要求旧Worker支持返回实例ID的内部ready端点和完整supervisor日志（现有受控重启版本已具备）；缺失身份证据时明确拒绝，不把失联当退出。

最终快照仍存在 `missingRun`、`runSessionConflict` 或不完整owner时，错误会列出具体原因和数量，并保留恢复记录；Mongo、磁盘或Docker故障应先恢复基础设施，再重试原部署命令。并发人工重启、另一实例接管或容器被重新启动时，身份检查会拒绝越权恢复。部署失败保留已有数据；`begin` 后失败可能保持节点暂停新准入，原有采集仍运行，重新执行原部署流程可继续。该机制不承诺硬件或存储故障下必定完成，也不能恢复强制停止前尚未持久化的字节。

Docker 镜像构建默认使用公司 pip 制品库，可通过 `PIP_INDEX_URL` 与 `PIP_TRUSTED_HOST` 自定义；两项只用于构建依赖，不会进入运行容器环境。外部 CI 示例：`PIP_INDEX_URL=https://pypi.org/simple PIP_TRUSTED_HOST=pypi.org ./deploy-all.sh`。

独立后端默认只监听 `127.0.0.1:18080`；分机部署将 `API_BIND_IP` 改为内网 IP 或 `0.0.0.0`。`FORWARDED_ALLOW_IPS` 填前端代理实际来源 IP/CIDR，支持逗号分隔。前端容器中的 `127.0.0.1` 指向自身，`BACKEND_UPSTREAM` 应使用后端可达地址。平台白名单限制浏览器/API 客户端来源，不限制设备或串口目标。

### 跨机完整部署与独立前端的客户端 IP

`deploy-all.sh` 在 `DEPLOY_TOPOLOGY=multi-host` 时，会自动以四个组件项目部署，但所有组件均传入同一个入口 `--env-file`（默认项目根目录 `.env`）。项目名带 `-backend`、`-frontend` 不表示用户手动独立部署，也不表示读取 `.env.backend`。此模式应修改统一 `.env` 的 `FORWARDED_ALLOW_IPS`；只有单独运行组件入口且没有指定配置文件时，才使用 `.env.backend` 等默认组件文件。

独立 `deploy-frontend.sh` 容器代理 `deploy-backend.sh` API 时，API 实际看到的是代理连接来源，而不是浏览器地址。同机可能是前端容器 bridge 地址，跨机经过SNAT时可能是前端宿主机地址，须以API实际对端为准。后端 `.env.backend` 的 `FORWARDED_ALLOW_IPS` 保留默认本机 `127.0.0.1`，并加入真实代理来源。公司服务器 `10.41.203.43`、浏览器 `10.41.203.12`、API记录代理地址 `172.21.0.2` 的部署应设置：

```ini
FORWARDED_ALLOW_IPS=127.0.0.1,172.21.0.2
```

跨机完整部署修改统一 `.env` 后，在项目根目录仅重建 API 加载环境变量（如有自定义配置路径，两个配置参数须指向原文件）：

```sh
DEPLOY_ENV_FILE="$PWD/.env" docker compose --project-name camera-log-record-server-backend --env-file .env -f deploy/backend.yml up -d --no-deps --force-recreate api
```

`DEPLOY_ENV_FILE` 指定容器环境文件，`--env-file` 指定Compose变量展开来源，两者必须一致；只运行`docker restart`不会加载新环境变量。整套平台正常部署入口仍是 `deploy-all.sh`，无需创建`.env.backend`。若需同时重建后端镜像，可使用 `bash ./deploy-backend.sh --env-file "$PWD/.env"` 做单组件维护。真正独立部署则传入原`.env.backend`。以上无需重启Worker或数据库，API会短暂不可用。

前端 Nginx 已用 `$remote_addr` 覆写浏览器提交的 `X-Forwarded-For`，故 API 的来源策略和请求审计都会读取 `10.41.203.12`。不要把浏览器 IP 写入可信代理列表，也不要以 `172.21.0.0/16` 或 `*` 扩大信任范围。

bridge 地址可能随前端容器重建变化。部署或升级前先在后端主机只读确认当前地址，再写入后端配置并重启 API：

```sh
docker inspect camera-log-record-server-frontend-frontend-1 --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}'
docker exec camera-log-record-server-backend-api-1 printenv FORWARDED_ALLOW_IPS
docker exec camera-log-record-server-frontend-frontend-1 nginx -T 2>&1 | grep -F 'X-Forwarded-For'
```

若自定义了 `COMPOSE_PROJECT_NAME`，先用 `docker ps --filter label=com.docker.compose.service=frontend --format '{{.Names}}'` 和同一方式查询 `api`，再将实际容器名代入上述命令。不要输出完整 `docker compose config`，其中可能包含数据库连接串或其它敏感配置。

## 服务器 A 平台与服务器 B Worker

跨机 Docker 仍只使用既有入口：服务器 A 使用 `deploy-all.sh` 部署数据库、API、本机 Worker 和前端；服务器 B 使用 `deploy-worker.sh` 部署独立 Worker。A 的三成员仍位于同一台主机，用于副本集事务与一致性，不能当作跨主机数据库容灾。

```sh
# 在服务器 A：首次选择跨机拓扑，编辑生成的0600配置后部署完整平台。
sudo install -d -m 700 /etc/camera-logs
sudo ./deploy-all.sh --multi-host --env-file /etc/camera-logs/platform-a.env --init
sudo editor /etc/camera-logs/platform-a.env
sudo ./deploy-all.sh --env-file /etc/camera-logs/platform-a.env

# 在服务器 B：首次生成独立Worker配置，复制A的四项共享值并填写B的节点地址和日志目录。
sudo install -d -m 700 /etc/camera-logs
sudo ./deploy-worker.sh --multi-host --env-file /etc/camera-logs/worker-b.env --init
sudo editor /etc/camera-logs/worker-b.env
sudo ./deploy-worker.sh --env-file /etc/camera-logs/worker-b.env
```

首次 A 配置带有 `DEPLOY_TOPOLOGY=multi-host`；以后正常执行 `deploy-all.sh --env-file ...` 会自动识别。填写 A 的 `DATABASE_HOST`、`DATABASE_BIND_IP`、三个端口、`MONGO_ROOT_USERNAME` 和 `MONGO_ROOT_PASSWORD`。部署器会从这些实际值生成认证 `MONGO_URI` 并写回同一配置：密码与用户名中的 `@:/?#$!` 等 URI 保留字符会安全 URL 编码，不能手工拼接。密码含 `$` 时必须在 dotenv 中使用单引号，例如 `MONGO_ROOT_PASSWORD='p@:/?#$VALUE'`，这样 Compose 不会把 `$VALUE` 解释为宿主机变量。

`DATABASE_HOST` 必须是 A 对 B 可达的 IPv4 或 DNS 名称，`DATABASE_BIND_IP` 不得只为 `127.0.0.1`。初始化脚本将公布地址和 `MONGO_PORT_1/2/3` 写入 `rs.conf()`，因此 A、B 和 API 都必须能访问同一地址及三个端口。A 的防火墙应只允许 B、A 本机和需要访问数据库的受控内网来源连接 27017、27018、27019；不要将 MongoDB 无约束暴露到公网。B 也可接入已有原生 A 的单成员 `rs0` URI，不必重建数据库，但成员地址仍必须为 B 可达的非回环地址。

两份带 `DEPLOY_TOPOLOGY=multi-host` 的配置都会自动进行跨机预检，也可显式附加 `--multi-host`。预检拒绝 `mongo1`、`mongo2`、`mongo3`、`api`、`worker` 等 Compose 私网名称。B 的 `NODE_URL` 必须是 API 从 A 主动访问 B 的稳定 HTTP 地址，并与 `NODE_PORT` 一致；它不能填写 `http://worker:18081`。B 的 `HOST_LOG_ROOT` 必须是 B 本机的非根绝对路径，不能与 A 或另一台 Worker 共用。B 入口只启动已有的 `worker.yml`，不启动数据库、API 或前端。

同一 `NODE_ID` 同时只运行一个 Worker 进程。启动时通过数据库事务领取实例归属：已有新鲜心跳的进程（包括旧版本）会阻止重复启动；升级应先完成旧进程受控退出，再启动新版本。受控关闭证明在采集连接、后台作业、压缩/索引及写入池均收尾后生成。异常失联后新进程可以接管节点身份，但可能仍由旧进程持有连接的任务保持 `BLOCKED`，继续沿用已有关闭收据或外部隔离确认流程，不能仅因心跳过期便自动重连。失去实例归属的旧进程停止业务执行并返回健康检查 503；未确认关闭的本地连接持续重试隔离。

每个 `NODE_ID` 必须拥有独立的**物理**日志树，而不只是不同的配置字符串。平台不支持多个 Worker 共用同一个 `LOG_ROOT` 实体目录：归档恢复会扫描本节点根目录并以当前节点身份登记发现的成员，保留期维护也会删除本节点根内的归档文件。使用 NFS 时可以让多个 Worker 挂载同一文件系统，但必须按节点分配不重叠子目录，例如 `collector-01` 使用 `/mnt/camera-logs/collector-01`，`collector-02` 使用 `/mnt/camera-logs/collector-02`。不得通过相同 NFS 子目录、软链接、bind mount 或等价路径将同一物理目录提供给多个 `NODE_ID`。不同主机上恰好都填写 `/var/lib/camera-logs` 不代表共享存储；应以实际挂载源和目录 inode 归属判断。

四个共享值 `MONGO_URI`、`ENCRYPTION_KEY`、`BOOTSTRAP_TOKEN`、`INTERNAL_TOKEN` 必须在 A 的 API 与每个 Worker 上逐字相同。Worker 初始化刻意不会生成这四项，避免节点接入时产生无法解密既有设备密码的新密钥。`DATABASE_NAME` 必须与 `MONGO_URI` 路径中的库名逐字相同，预检会拒绝不一致的 B 配置。

部署后分别使用组件项目名诊断，避免将 B 的日志与 A 的服务混淆：

```sh
# A 数据库、API 和前端
docker compose --env-file /etc/camera-logs/platform-a.env --project-name camera-log-record-server-database --file deploy/database.yml logs --tail 100
docker compose --env-file /etc/camera-logs/platform-a.env --project-name camera-log-record-server-backend --file deploy/backend.yml logs --tail 100

# B Worker
docker compose --env-file /etc/camera-logs/worker-b.env --project-name camera-log-record-server-worker --file deploy/worker.yml logs --tail 100 worker
```

## 自定义日志与数据目录

| 配置项 | 默认值 | 修改示例与含义 |
| --- | --- | --- |
| `HOST_LOG_ROOT` | `worker-data` 命名卷 | `/srv/camera-logs/collector-01`，采集节点的日志、归档和临时文件根目录 |
| `API_DATA_ROOT` | `api-data` 命名卷 | `/srv/camera-logs/api`，后端服务日志和临时文件根目录；手册正文/配图与公告正文/配图固定保存为 `manuals/`、`announcements/` 子目录，无需额外环境变量 |
| `MONGO_DATA_1/2/3` | `mongo1-data` 等命名卷 | `/srv/camera-logs/mongo1`、`mongo2`、`mongo3`；独立数据库的三个目录必须不同 |
| `RETENTION_DAYS` | `7` | 默认日志保留天数；已保存的后台配置优先于环境默认值 |
| `FRONTEND_PORT` | `5175` | 平台 HTTP 对外访问端口 |
| `API_PORT` | `18080` | 独立后端监听端口 |
| `NODE_PORT` | `18081` | 独立节点监听端口，须与公布的 `NODE_URL` 一致 |
| `NODE_ID` | 独立节点必填 | 同一平台稳定唯一，例如 `collector-01` |
| `NODE_CAPACITY` | `100` | 节点采集容量默认值；按磁盘与实际压测能力调整 |

### Worker 工作目录

下列四项均是 Worker 专用可选目录。留空或不设置时保持已有目录语义：归档 `partial` 与不可变 spool 都在最终归档目标目录；下载/搜索准备临时文件位于 `LOG_ROOT/exports/.tmp`，下载成品位于 `LOG_ROOT/exports`，下载锁始终保留在 `LOG_ROOT/exports/.locks`。最终小时归档始终写入 `LOG_ROOT`，不会被 `ARCHIVE_SCRATCH_ROOT` 改写。

| 配置项 | 适用数据 | 选择建议 |
| --- | --- | --- |
| `ARCHIVE_SCRATCH_ROOT` | 归档压缩 `partial` 工作文件 | 可放 Worker 本地快盘；跨文件系统发布仍执行 copy、fsync、replace。 |
| `ARCHIVE_SPOOL_ROOT` | 不可变待压缩清单 | 必须是持久、可恢复存储；不要当作可随时清空的临时目录。 |
| `DOWNLOAD_TEMP_ROOT` | 下载与搜索准备临时文件 | 可放 Worker 本地快盘，需预留峰值临时空间。 |
| `DOWNLOAD_OUTPUT_ROOT` | 下载成品 | 按下载保留期规划为可读持久存储。 |

这些路径只要求执行该任务的 Worker 进程可访问。API 不必与 Worker 同机，也不挂载这些目录；它经 Worker 内部 HTTP 流式获取下载结果。独立 Worker 可使用本地路径或已经挂载到该 Worker 主机的网络文件系统，但多个 `NODE_ID` 不得共享同一 spool 或下载成品根，避免恢复/清理和写入所有权冲突。即使工作目录已分开，`LOG_ROOT` 本身也必须遵守上文的节点级物理隔离；跨节点读取和下载由 `NODE_URL` 内部接口完成，不依赖共享日志目录。

Docker 配置非空路径时必须填写 Worker Docker 主机上的无空格非根绝对路径，部署入口会将宿主机路径映射到容器中的同一路径，仅 Worker 可见。空值不会增加绑定挂载，因而与既有命名卷和 `HOST_LOG_ROOT` 布局兼容。原生 systemd 部署直接使用这些绝对路径。以下仅为按实际磁盘替换的示例，不能据此推断服务器挂载：

```ini
ARCHIVE_SCRATCH_ROOT=/mnt/fast/camera-logs/archive-scratch
ARCHIVE_SPOOL_ROOT=/mnt/persistent/camera-logs/archive-spool
DOWNLOAD_TEMP_ROOT=/mnt/fast/camera-logs/download-temp
DOWNLOAD_OUTPUT_ROOT=/mnt/persistent/camera-logs/download-output
```

使用 `deploy/worker-node.yml` 直接调用 Compose 时，需仅为每个非空变量额外叠加对应的 `-f deploy/worker-archive-scratch.yml`、`-f deploy/worker-archive-spool.yml`、`-f deploy/worker-download-temp.yml` 或 `-f deploy/worker-download-output.yml`；推荐使用 `deploy-worker.sh`，它会自动选择。将现有 Worker 的 `HOST_LOG_ROOT` 改为新路径前，必须停止该节点、完成旧 `data/` 和必要工作目录迁移并核对权限；路径示例不证明任何物理磁盘或网络挂载已存在。

容器内统一使用 `/var/lib/camera-logs`：Worker 的 `data/` 保存设备日志、小时归档及作业数据，`service-logs/` 保存服务运行日志；API 的 `API_DATA_ROOT` 挂载根包含 `data/`、`service-logs/` 和固定的 `manuals/`、`announcements/`。例如 `API_DATA_ROOT=/home/integ/camera-api` 时，手册正文/配图与公告正文/配图分别保存为宿主机 `/home/integ/camera-api/manuals/`、`/home/integ/camera-api/announcements/`；独立 Worker 不挂载这些目录。脚本只为固定目录设置应用 UID/GID `10001:10001`，不会递归改写已有日志。不要将 `/`、其它服务目录或三个数据库成员的共用目录设为数据根。

改变已有节点的存储路径不会自动搬迁历史数据。应先停止对应节点并确认连接关闭，完整迁移原目录，再使用相同节点 ID 和新路径启动；直接指向空目录会使已有日志目录记录无法找到文件。密码、数据库卷、节点日志和 `.env` 应按运维流程备份。

## 重启自动恢复

所有常驻 Docker 服务使用 `restart: unless-stopped`：进程异常退出及宿主机重启后会自动恢复。部署脚本在 systemd Linux 上执行 `systemctl enable --now docker`，确保 Docker daemon 本身开机启动。普通账号执行该步骤需要 sudo 权限。

`key-init`、每个数据卷的管理员预初始化作业和 `mongo-init` 都是一次性作业，成功后退出，不反复重启。首次独立数据库部署时，三个管理员预初始化作业处在各自隔离的 Compose 网络命名空间中，分别在容器本地 `127.0.0.1:27017` 写入管理员；之后才启动使用 host 网络及自定义端口的成员，避免官方 Mongo 镜像首次初始化争用宿主机 `27017`。数据目录非空时预初始化作业直接退出，不修改既有认证、数据或副本集，也不会触碰正在运行成员的数据锁。手动执行 `docker stop` 停止的容器依据 `unless-stopped` 语义保持停止，需要手动启动或再次运行部署脚本。脚本不会自动重启管理员明确停掉的任务；容器启动后的采集行为仍由任务期望状态决定。

## 健康检查与重复部署

完整部署等待数据库、API、前端和节点心跳。独立数据库检查一主两从及初始化退出码；独立后端检查数据库 ping；独立采集节点同时检查 HTTP 接口和一分钟内数据库心跳；独立前端同时检查静态页面及真实 API 代理链路。失败均返回非零退出码。可用 `DEPLOY_HEALTH_TIMEOUT=300` 修改等待秒数。

重复执行保留配置和数据。独立组件更新只影响它自己的 Compose 服务，不执行 `down --volumes` 或 `--remove-orphans`。诊断使用对应的项目名、配置和 Compose 文件，例如：

```sh
docker compose --env-file .env.worker --project-name camera-log-record-server-worker --file deploy/worker.yml logs --tail 100
```

完整部署的运行说明如下。

在仓库根目录执行：

```sh
./deploy.sh
```

脚本仅在 Linux 运行。Ubuntu 和 Debian 缺少 Docker Engine 或 Compose 插件时，会使用 Docker 官方 APT 源安装所需组件；其他发行版需要预先安装可用的 `docker compose`。

首次运行会独占创建根目录 `.env`，权限为 `0600`。其中包含 Fernet 加密密钥、服务令牌和初始管理员账号：用户名固定为 `admin`，初始密码为 `asdf!234`，脚本不会输出密码或令牌。首次登录修改密码时新密码须为 8 至 128 位；已部署数据库中的管理员密码不会被后续 `.env` 默认值覆盖。随后按组织要求轮换管理员凭据和服务令牌。

默认会话有效期为 8 小时。`SESSION_COOKIE_SECURE=false` 适用于 HTTP 初始部署；在 HTTPS 请求下服务会自动使用 Secure Cookie。生产 HTTPS 部署可在首次启动前或完成凭据轮换后按站点策略更新 `.env`。

重复执行是幂等的：已有 `.env`、MongoDB、API 与 worker 卷都会保留，Compose 项目名默认为 `camera-log-record-server`。多套部署可设置 `COMPOSE_PROJECT_NAME`，例如：

```sh
COMPOSE_PROJECT_NAME=camera-log-staging ./deploy.sh
```

当 `.env` 缺失但检测到同项目 Compose 卷时，脚本会拒绝启动。恢复应从原主机备份取回相同 `.env`，而不是生成新密钥，否则既有加密密码和令牌无法恢复。

部署会构建并启动三成员 MongoDB 副本集、API、worker 和前端。长期运行服务使用 `unless-stopped` 重启策略及 Docker 本地日志轮转。启动完成前脚本会等待 MongoDB、API、前端健康检查与一分钟内 worker 心跳；任一项失败将以非零状态退出。诊断时可运行：

```sh
docker compose --env-file .env --project-name camera-log-record-server --file deploy/docker-compose.yml logs --tail 150
```
# HTTP/IP 访问更新

节点保存报 HTTP 校验错误、`.env` 与 `.env.worker` 的使用区别、无心跳和目录共用排查，见 [节点部署排障](node-deployment-troubleshooting.md)。

Docker与原生部署共用前端，均支持通过`http://服务器IP:端口`访问并操作。`crypto.randomUUID is not a function`已在前端统一幂等键生成器修复；已有Docker环境必须拉取代码后重新构建前端镜像，仅重启旧容器无效。完整部署使用原来的`deploy-all.sh`，独立前端使用`deploy-frontend.sh`，保留原配置文件参数。更新后强制刷新浏览器。

## 平台内重启 Worker

管理员在后台配置的节点准入表中点击“重启”，二次确认后可查询等待受理、准备、停止、启动、重试及完成状态。离线节点无法从浏览器提交重启，暂停准入的在线节点仍可重启。请求绑定原 Worker 实例且同节点只允许一个活动请求；浏览器超时会保留幂等键或请求号，可重新查询，不应重复创建操作。

父监督器先停止新任务准入并获取子进程确认，再冻结精确旧运行。只有操作系统确认旧 child 已退出，才生成恢复证明、发布实例关闭收据并启动新 child。优雅收尾超过90秒才升级终止，仍要确认实际退出，不能以发送信号成功当成关闭。新实例需通过内部鉴权和精确实例健康校验才标记完成。强制终止不能承诺保留尚未持久化的用户态缓冲；持续磁盘/内核故障仍需现场处理。

待回收对象按10至60秒退避持续重试；无活动采集且回收阶段连续5分钟未推进时，系统会创建有审计记录的恢复请求。不会为了清空等待回收数直接删除 SSH claims 或 endpoint locks。

监督恢复记录位于各节点 LOG_ROOT 的 `.worker-restart-supervisor/<数据库与节点哈希>/state.json`，不要手动删除。父进程的结构化日志位于 LOG_ROOT 同级 `service-logs/worker-supervisor/<相同哈希>/`；请求编号可用于关联审计、重启状态与阶段。普通采集日志路径保持原配置。

普通 `docker compose restart` 不走镜像替换的prepare命令；父监督器会在实际等待旧child退出后，把绑定其完整身份的退出事实持久化，供容器新PID命名空间恢复使用。命名空间变化本身绝不作为退出证明。

### Worker 断电恢复与旧镜像升级

完整部署的主 Worker 和独立 Worker 分别继承 `.env`、`.env.worker`，无需增加配置。同一 Docker 容器重启时，监督器比对私有可写层内的随机标识、主机名和内核启动代次或 PID 命名空间。即使读不到 DMI，也能在证据匹配时确认旧进程已退出。随后仍按数据库实例、任务运行和代次核对关闭证明，再恢复调度。不要跨容器共享或覆盖 `/tmp/camera-logs-worker-supervisor`。支持扩展属性的卷可利用同一文件上带校验的副本恢复截断的监督记录。

旧镜像若停留在 CHILD_RUNNING 且内部就绪端口拒绝连接，在原项目目录使用新版 `deploy-all.sh` 或 `deploy-worker.sh` 正常升级。保留原容器、节点配置、数据卷和部署记录。脚本通过 docker exec 在容器内核对记录，要求默认容器主机名、私有 PID 空间和跨代证据。命名空间编号复用时还检查 PID 1 是否晚于旧子进程创建。随后核验 Mongo 实例、容器完整 ID 与启动时间，停止成功后才完成交接。容器未对外发布端口时，仍可通过容器内部就绪检查。

恢复后核对节点心跳、原有任务是否按运行意图恢复、日志时间与命令计数是否接续。若身份不匹配、容器被另行重建或监督记录与副本均损坏，保留现场，核查同 NODE_ID 的其它实例、原容器生命周期及持久卷来源。切勿仅凭端口不通删除 state.json、清空连接名额或启动第二个采集进程。

### 资源监控与节点停用

监控复用正在采集的主机 SSH 或设备 Telnet。首次连接和重连均读取设备挂载表，缺少指定 NFS 来源时配置并复查，正常每 60 秒核对，异常从 10 秒逐步退避到 60 秒。检查设备能否访问 `NFS_SERVER_IP`、导出目录是否匹配 `NFS_ROOT/<设备IP>`、Worker 是否能创建本机目录，接管节点若配置本地 NFS，只有旧租约释放或过期后才能同时更新负责人和挂载来源。无本地导出时复用当前登记来源，设备仍须能访问该 NFS。设备资源的两列显示实际监控状态，悬停在挂载“异常”上可查看最近的脱敏现象。挂载检查只解析设备返回的有界结果，支持常见挂载表格式及等价 IP 和末尾斜杠。下发配置后最多核对三次真实挂载表。空回显或未知挂载格式不会触发盲目重复配置。 同一会话持续失败时，Worker 记录脱敏阶段和原因，重复原因的审计事件最多每五分钟写入一次。调试握手失败后避免在同一连接反复提交口令。CPU 与内存按实际采样结果展示，换连接后旧成功记录不再代表健康。

升级时请更新 API 和所有 Worker。主节点沿用 `.env`，独立节点沿用 `.env.worker`。逐个核对实际运行镜像，单独重启旧镜像不会修复监控装配错误。无需清空 MongoDB、删除挂载目录或重建采集任务。

若资源持续显示“检查中”，先按任务 ID 查看负责节点的 `camera_logs.collection.runtime_monitors` 日志。出现 `unexpected keyword argument 'monitor_enabled'` 说明该 Worker 的采集器未接收资源开关回调，尚未执行挂载检查。新版在当前会话内每 5 秒重试装配，首次及持续失败每分钟记录一次，允许上报时显示“节点启动挂载监控失败，正在重试”。“装配恢复”只说明已启动监控，仍需等待设备返回可解析的目标 NFS 挂载行。

`GET /api/v1/resources/{identifier}/coredump-monitor` 的 `active` 表示负责人有效。仅当结果属于同一运行、当前会话、本次启用后且在最近 120 秒内时，才返回 `mountStatus`。断线时无法确认卸载会留下 `UNMOUNT_FAILED` 事件，新会话重新读表核对。设备侧显示已挂载仍需结合实际文件发现验证写入能力。

在节点准入页停用节点会停止新采集领取。尚未连接的任务交还调度，活动任务先安全关闭，取得证明后再由可用节点接管。仅有一个节点或容量不足时保留运行意图，待启用或有可用节点再启动。暂停任务保持暂停。停用采集准入仍允许健康节点提供历史下载。

### 小时归档下载排查

完整且经过核验的本地小时包可以直接下载，多个小时以 ZIP STORE 原样打包。跨 Worker 时若远端支持整包证明，可按小时直接传输。滚动升级期间旧节点和不满足条件的归档自动回退。无需更改环境变量或批量重建历史包，不要删除归档清单或索引。

按下载作业的 jobId 在协调 Worker 的 camera_logs.logs.jobs 日志中查看以下字段。

|字段|排查用途|
|---|---|
|fragments、archives、remoteHours、readMiBps|片段数、来源文件数、远端整包数及实际逻辑读取预算|
|pinMs、pinnedBytes、copiedArchives、snapshots、retries|固定耗时、固定文件字节数、跨盘复制包数、临时分片快照数及重新固定次数|
|verifyMs、verifiedHours、failedFragments|校验耗时、直接证明完整的小时数及不可用片段数|
|reusedHours、rebuiltHours、prepareMs、publishMs、outputBytes|实际复用与重组小时数、制品准备末段和发布耗时、产物字节数|

耗时单位为毫秒。20% 至 24% 为固定来源，25% 至 29% 为校验。若固定耗时高，核对归档和下载临时目录是否跨挂载点、磁盘与 NFS 延迟、节点并发读取和实际带宽预算。若重组小时数大于零，检查是否为不完整选择、一个小时分布在多个节点、分卷编号不连续、历史分片超过当前上限或清单无法核验。保留设备原始归档及相关目录，避免手工修改校验数据。

## 停用节点、重新部署和旧任务恢复

升级包含调度变更时要更新 **API**、前端及全部 Worker。单独部署 Worker 不会替换 API 进程内的调度器。部署前保留原 MongoDB、加密密钥、节点身份与数据目录。无需修改历史任务或清空数据库。

1. 停用 A 后，已连接任务要先取得 A 的精确关闭凭据并释放旧锁。合格的 B 可自动接管。只有一个节点时，停用期间会保留运行意图，升级完成后须在「节点准入」重新启用 A。管理员设置的停用状态跨部署保留。
2. 新调度器启动后持续扫描未删除、无节点归属且期望运行的任务。上一版留下的 STOPPED 也在其中。界面显示「等待调度」，可直接等待、重新调度或停止。自动恢复和重新调度均保留定时命令预算。人工停止、暂停、删除和未经确认的隔离任务不会按此规则启动。
3. 若持续等待，先检查节点准入、心跳、集群与节点容量、设备 IP 路由、磁盘和写入压力、NFS 能力及资源认证。心跳过期不能单独作为释放运行锁的证据。设备拒绝 SSH 连接需另查设备端口与可达性。
4. 无可接入节点时禁止新增资源（含批量）和任务（含仅保存）。可先用登录态访问 `GET /api/v1/admission/availability` 查看全局准入。保存时仍须通过对应地址和能力检查，预检不预留容量。恢复合格节点后重试。
5. 若出现「调度维护超时」，根据 phase 定位删除、授权、停止或隔离处理，并检查 MongoDB 延迟和连接池。持续「调度周期失败」仍需排查调度主路径。Docker 部署的 Worker 健康后会打印容器内 Collector 接口诊断，缺少 monitor_enabled 时核对构建来源、镜像和实际容器。只读检查不触发额外重启。
