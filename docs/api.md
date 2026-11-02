# API 使用说明

管理员节点隔离确认接口 `POST /api/v1/nodes/{id}/confirm-isolation` 使用副本集事务提交节点、任务及审计变更。仍有新鲜心跳返回 409；数据库事务失败返回 503，客户端应先查询节点状态再重试。操作者必须先确认外部基础设施隔离，接口不会执行物理隔离。恢复运行的任务保留原运行和命令预算，暂停任务保持暂停；配置编辑引起的重启使用新运行。未知发送结果不会自动重发。

公开业务接口以 `/api/v1` 开头。除三类附件内容下载接口外，控制台使用登录后签发的 HttpOnly Cookie，第三方使用 Bearer Token：

```http
Authorization: Bearer <access-token>
```

创建设备资源、任务、模板、管理员常用命令、手动命令、搜索和下载作业要求 `Idempotency-Key`；编辑使用版本号，启停接口按期望状态幂等处理。以下值均为示例，不能作为真实凭据使用。

## 时间参数约定

所有公开接口的日期时间入参均可直接传 `2026-10-19T12:00:00`，未带时区时统一解释为北京时间（Asia/Shanghai），无需添加 `+08:00`。兼容已有显式偏移或 `Z` 的调用；内部存储仍为UTC，响应时间仍保留上海时区偏移。日期参数继续使用 `YYYY-MM-DD`，小时目录标识和分页游标按接口返回值原样传递。

## 登录与会话

`POST /api/v1/auth/login` 接收 `username`、`password`；`GET /api/v1/auth/me` 查询当前登录身份；`POST /api/v1/auth/logout` 退出；`POST /api/v1/auth/password` 接收 `currentPassword`、`newPassword`。浏览器写请求需 `X-Requested-With: XMLHttpRequest` 且来源匹配。登录路由不要求既有身份，但受客户端 IP 策略和登录频率限制。内置管理员首次登录需改密。

登录事务重新检查验密时的认证版本、密码摘要及账号启用状态，将旧会话撤销、新会话和登录审计一起提交；账号并发变更返回 409。自身改密同时提交新密码、认证版本、新会话及审计，数据库写入失败不会单独改变密码。退出将会话撤销与审计原子提交，无匹配会话时幂等返回 204。Cookie 仅在提交已确认后设置或删除，令牌明文不进入数据库或审计。

提交确认异常时仅通过本次固定审计标识及会话状态作多数主库只读恢复，不重新发起写入；不能确认返回 503 且不发送新的 Cookie。客户端可重新登录确认密码，或重试退出。数据库提交后发生网络断开或 Cookie 响应失败不代表事务回滚。账号停用、删除、权限/密码版本变更在后续鉴权时即时生效，多浏览器会话仍被允许。

## 站内接口目录

请求参数、请求正文与响应正文的字段表直接从当前服务的 OpenAPI 模型生成，包含嵌套对象、数组元素、必填性、可空性、类型及源码声明的中文业务说明。JSON 响应模型同时参与实际接口返回校验，新增字段、错误类型或缺失必填字段不能被静默忽略；新增接口可以直接声明 Pydantic `response_model`，无需再登记一份文档字段清单。已有接口的共享响应合同位于 `common/api_contracts`，由安装器转为运行时模型，文档只读取生成后的 OpenAPI。实时日志帧的说明同样读取实际发送所用的帧模型。

后续接口调整应在实际模型的 `Field(description=...)`、`Query` 或 `Path` 中更新准确中文说明；字段缺少说明会导致文档校验失败。说明需区分同名字段在不同接口中的含义，并写明时间范围是否包含端点、数值单位、状态值与空值语义。自动生成保证结构和声明同源，业务释义的准确性仍须结合实现审查与测试，不能从字段名称自动猜测。页面示例仅提供虚拟值，正文结构按当前模型投影，不作为完整字段合同。

平台导航中的“API 文档”展示当前部署版本的公共接口，提供分类、搜索、权限、参数、请求与响应示例以及接入指南。目录来自 `GET /api/v1/api-reference`，有效服务 Token 或登录会话均可访问；查阅目录不会授予调用权限。目录只展示虚拟示例，不执行设备操作，不依赖 GitHub 或外部 CDN。

目录版本为 `1.1`。每个操作包含可直接改造的 Python 调用示例；示例使用占位服务地址、令牌和标识，调用前必须替换，且不改变接口权限、幂等键、Cookie 或二进制响应的处理要求。

### Python 示例使用方式

进入“API 文档”，选择接口后点击“Python 调用示例”旁的复制按钮，保存为 `example.py`。使用 Python 3.11 或更新版本，HTTP 示例安装 `requests`，实时日志 WebSocket 示例安装 `websockets`：

```sh
python -m pip install requests websockets
export CAMERA_LOGS_BASE_URL='http://你的平台地址:端口'
export CAMERA_LOGS_TOKEN='你的服务账号令牌'
python example.py
```

上述环境变量写法适用于 macOS/Linux；Windows PowerShell 使用 `$env:CAMERA_LOGS_BASE_URL='http://你的平台地址:端口'`，其他变量同理。服务地址不包含 `/api/v1` 后缀。三类附件内容下载的Python示例无需 `CAMERA_LOGS_TOKEN`。每段源码顶部列出本例需要的变量；登录、当前会话、改密和退出示例使用 `CAMERA_LOGS_USERNAME`、`CAMERA_LOGS_PASSWORD` 建立 Cookie 会话，不以服务令牌替代登录。源码中的任务/资源/文件 ID、版本号、设备地址、时间范围和业务内容仍需按实际对象修改；编辑、删除时先查询当前 `version`。

创建类示例要求设置 `CAMERA_LOGS_IDEMPOTENCY_KEY`：同一次业务请求的未知结果重试保留同一键和正文，新业务操作使用新键。下载和检索的创建接口返回异步作业，需先查询作业状态，成功后再调用内容或结果接口，不能把创建响应当成文件。文件示例使用流式写入，下载完成后才将 `.partial` 重命名；实时日志示例通过首帧认证并记录续传游标。调用错误通过 HTTP 状态异常暴露；示例不会自动重试写操作。

## 资源看板

`GET /api/v1/dashboard?days=7&date=2026-09-09` 需要 `tasks:read`，用于返回截至指定 `Asia/Shanghai` 自然日的资源、任务、已登记日志目录和 Coredump 概览。`days` 只能为 `7`、`14` 或 `30`；`date` 可省略为上海当天，不能晚于上海当天。查询超时返回 `503`，客户端应保留最近一次有效页面数据后重试。

响应中的 `overview` 只计算未删除的当前资源和任务，历史日志目录仍按原资源归属汇总。`availability.logs=false` 时，`daily`、`topResources`、`topResourcesTruncated` 和 `coredumps` 均为 `null`，表示调用者没有 `logs:read`，不是零值。只有管理员获得 `nodes`、节点数和 `availability.nodes=true`；离线节点固定报告 `accepting=false`。日志统计只累计登记为 `OPEN` 或 `READY` 的原始分卷 `bytes`，不会读取设备正文，也不会因共享压缩包的 `archiveBytes` 重复计数。

```json
{"date":"2026-09-09","days":7,"range":{"startDate":"2026-09-03","endDate":"2026-09-09"},"overview":{"resources":1,"onlineResources":1,"collectingTasks":0,"tasks":1,"nodes":1},"availability":{"logs":true,"nodes":true},"daily":[{"date":"2026-09-09","bytes":1024,"fileCount":1}],"topResourcesTruncated":false}
```

## 资源发现与任务摘要

资源、任务、模板列表支持 `createdBy=<用户ID>` 按创建人精确筛选。控制台普通用户默认携带自己的ID，打开“查看全部”后可不限制创建人或指定其他创建人；管理员默认全部。API本身维持共享读取合同，不自动将无筛选参数请求缩窄为本人，模板始终额外应用本人/共享可见范围。

`GET /api/v1/users/creators?page=1&pageSize=20&search=名称` 提供创建用户筛选目录，包含历史已禁用和已删除用户，仅返回 `id`、`username`、`displayName`；要求 `tasks:read` 或 `templates:read`，不授予用户管理权限。

`GET /api/v1/resources` 支持 `search` 跨资源名称、IP、型号、短序列号和软件版本做字面子串搜索；可分别传入 `name`、`model`、`subSerialNumber`、`softwareVersion` 做不区分大小写的字面匹配，`ip` 则为规范化 IPv4/IPv6 精确匹配。工作台默认“查看全部”；`mine=true` 对应“仅查看自己”，只返回当前认证用户创建的资源和 `sharedUserIds` 包含该用户的资源，身份由服务端会话绑定，客户端不能传其他用户 ID；`createdBy` 仍可精确筛选创建者，与 `mine` 同时传递时取交集。`includeDeleted=true` 与上述范围独立组合。多个条件取交集。

```http
GET /api/v1/resources?ip=192.0.2.10&subSerialNumber=SN-EXAMPLE&page=1&pageSize=20&taskLimit=100
Authorization: Bearer <SERVICE_TOKEN>
```

每项资源及单资源详情均包含 `tasks` 摘要（任务 ID、名称、协议、目标、当前与期望状态、资源关联）、`taskCount`、`activeTaskCount`、`tasksTruncated` 和 `tasksUrl`。摘要默认最多 100 条，`taskLimit` 可设 1 至 500；截断时通过 `tasksUrl` 继续分页。具备 `tasks:read` 的有效用户可读取全部资源与任务，不含设备密码；不再使用资源或任务 ID 白名单限制可见性。

按任务 ID 的启动、停止、暂停、恢复、实时订阅、命令与下载接口见下文。SSH 和 Telnet 设备支持暂停/恢复，Telnet 串口不支持。SSH从机任务首次切换后会每60秒复用同一采集会话和命令队列执行 `ifconfig`，校验目标从机IP并排除外层主机IP；身份不符、命令失败或超时会关闭当前连接，沿既有从机重连流程重新登录、切换并验证。不占用用户定时命令次数，暂停和停止会取消巡检。

## 无关键词时间查询

```http
POST /api/v1/log-searches
Authorization: Bearer <SERVICE_TOKEN>
Idempotency-Key: range-query-example-001
Content-Type: application/json

{"taskId":"task-example","start":"2026-09-09T10:00:00","end":"2026-09-09T11:00:00"}
```

省略 `keyword` 或传空字符串时，按接收块索引的 `[start,end)` 查询，最多 24 小时；时间不从设备正文推断。查询为异步作业，先获取状态，再调用 `/log-searches/{id}/results?page=1&pageSize=100`。结果示例：

```json
{"items":[{"fileId":"file-example","offset":0,"length":4,"receivedAt":"2026-09-09T10:00:00+08:00","data":"bG9nCg==","text":"log\n"}],"total":1,"page":1,"pageSize":100,"status":"SUCCEEDED","truncated":false}
```

每片最多 4096 字节，`data` 是原始字节的 Base64；按 `fileId` 和 `offset` 顺序拼接后解码。`text` 仅供预览，片段可跨中文字符或日志行，不应把替换字符当作原文。缺少时间索引时作业失败，不猜测时间。结果上限 1000 片，`truncated=true` 时缩小区间或读取原始文件；非空关键词继续使用原有字面检索规则。

## 设备资源

新任务必须先有设备资源。`POST /api/v1/resources/authenticate` 预览认证，`POST /api/v1/resources` 保存时重新执行服务端认证；后者需要幂等键。海康请求示例：

```json
{"name":"机房摄像机","kind":"HIKVISION_NETWORK","ip":"192.0.2.10","username":"admin","password":"<http-password>","authType":"DIGEST"}
```

`authType` 默认 `DIGEST`，也支持 `BASIC`。成功返回 `model`、`subSerialNumber`、`softwareVersion`，创建结果另含资源 `id`。设备最终返回 401 时接口报告设备凭据错误；超时、其他非 200 和非法 XML 报告设备异常，均不会创建资源。串口服务器创建请求只需：

```json
{"name":"机房串口服务器","kind":"SERIAL_SERVER","ip":"192.0.2.8"}
```

`GET /api/v1/resources?page=1&pageSize=20&kind=HIKVISION_NETWORK&search=机房` 分页查询，`GET /api/v1/resources/{id}` 查询详情。读取要求 `tasks:read`；创建和认证探测要求 `resources:create`。资源由服务端写入 `createdBy` 与 `createdByName`，普通用户只可编辑或删除自己创建的资源，管理员可操作全部资源。完整连接与目录约束见 [设备资源说明](device-resources.md)。

`PATCH /api/v1/resources/{id}` 提交上述完整资源字段及 `version` 修改名称或 HTTP 凭据；空密码表示保留原值，IP、类型和物理设备身份不允许改变。编辑要求 `resources:write` 且调用者为创建者或管理员。`POST /api/v1/resources/{id}/authenticate` 携带完整 `ResourceInput` 时只预览编辑器凭据；空请求体使用已保存密文并更新资源健康状态，认证失败可能停止关联任务，因此还需要 `tasks:control`。两种形式均要求资源创建者或管理员；空请求体认证的非管理员不得关联其他用户创建的任务。`DELETE /api/v1/resources/{id}?version=1` 返回 202 并软删除资源，需要 `resources:write`、`tasks:control` 且调用者为创建者或管理员；非管理员删除关联其他用户创建任务的资源会被拒绝。关联任务受控停止，任务记录和已有日志不删除。重复 DELETE 可重试未完成的停止请求，调度器也会补偿。

列表及详情包含 `taskCount`、`activeTaskCount`。列表默认排除已删除资源，增加 `includeDeleted=true` 可查询；已删除资源详情保留 `deletedAt`，`deletionState=PENDING` 表示关联任务仍在停止或等待回收，所有任务停止且运行锁释放后才标记 `DONE`。文件查询和下载接口保持可用。

## 资源 CPU 与内存历史日期

`GET /api/v1/resources/{resourceId}/resource-metric-dates?month=2026-10` 需要 `tasks:read`，为 CPU/内存自定义时间选择器返回指定上海自然月内存在历史指标的日期：

```json
{"days":["2026-10-19","2026-10-20"]}
```

`month` 固定使用 `YYYY-MM`，不是带时区的时间参数。服务端只标记至少有一条未过期实际采样的日期，不返回指标正文；没有数据的日期不在列表中。按上海自然日归属，跨 UTC 月界的样本按其北京时间日期处理。已删除资源在指标保留期内仍可查询历史日期。选择日期范围后，再调用 `GET /api/v1/resources/{resourceId}/resource-metrics` 并传入不带时区的 `start`、`end`（例如 `2026-10-19T12:00:00`）读取对应采样。

## 任务

创建采集任务：

```http
POST /api/v1/tasks
Idempotency-Key: 46a0f16d-8c5c-4b05-a9d4-2d8b972030bf
Content-Type: application/json

{
  "name": "机房摄像机 01",
  "resourceId": "<saved-resource-id>",
  "protocol": "SSH",
  "sshTarget": "HOST",
  "ip": "192.0.2.10",
  "port": 22,
  "username": "operator",
  "password": "<device-password>",
  "initialCommands": [{"command": "show log", "newline": "\n"}],
  "scheduledCommands": []
}
```

响应包含服务端生成的 `id`、`version`、`status`、`desiredState`、`createdBy` 和 `createdByName`，不会返回 `password` 或 `passwordEncrypted`。创建任务要求 `tasks:create`，可使用其他用户创建的资源；新任务独立归属创建者。列表接口为 `GET /api/v1/tasks?page=1&pageSize=20`；单项读取与更新分别为 `GET`、`PATCH /api/v1/tasks/{taskId}`。读取要求 `tasks:read`；编辑要求 `tasks:write` 且调用者为任务创建者或管理员。更新 body 必须带当前 `version`，版本过期返回 `409`。

任务编辑把配置、关联资源声明、必要的停止操作和审计放入同一事务。暂停意图已接受时，即使实际状态尚未变成暂停，也只允许修改名称和说明。已分配节点的运行任务修改连接或命令时，需要 `tasks:control`，返回任务包含 `controlOperationId`，可查询对应停止操作；旧运行正常结束后才按新配置重启。旧运行有故障则操作失败、任务保持 `ERROR/STOPPED`，需排查后显式启动。无节点的排队任务在确认不存在遗留运行锁及未结束运行后，直接更新配置并保留启动意图。事务确认未知返回 503，客户端先重新查询版本与配置，不盲目使用旧版本重试。

列表可使用 `resourceId` 筛选所属资源。所有任务必须带 `resourceId`，缺失返回 422；保存后不能更换所属资源。海康 SSH/Telnet 设备任务和串口服务器串口任务的 IP 必须匹配资源。海康的 Telnet 串口任务支持 `serialServerResourceId` 选择已添加串口服务器，IP 必须匹配；省略或置 null 则允许自定义串口目标 IP。端口无重复限制，仍须是 1–65535 的整数。本版使用统一资源结构，不提供历史独立任务的兼容或迁移接口。

SSH 任务默认可直接启动：服务以任务的 `username` 和 `password` 认证，不要求请求携带主机指纹、`known_hosts` 内容或任何登记确认。默认部署不校验 SSH 主机密钥，因此同一 IP 和端口的设备替换或密钥轮换不会使任务因指纹变化被拒绝。主机密钥严格校验仅能由部署设置 `SSH_VERIFY_HOST_KEY=true` 启用；该部署模式下无效 `KNOWN_HOSTS` 文件或已登记密钥失配会使 SSH 会话失败，客户端仍无需通过 API 管理指纹。

`sshTarget` 表示 SSH 日志采集任务类型，可为 `HOST`（默认，主机）、`SLAVE_1`、`SLAVE_2` 或 `SLAVE_3`（三个从机）。该字段仅适用于 SSH；Telnet 设备和串口任务必须为 `HOST`。任务列表和日志任务选择器会显示主机或从机标签，避免相同 IP、端口的采集目标混淆。

启动和停止：

```http
POST /api/v1/tasks/{taskId}/start
POST /api/v1/tasks/{taskId}/stop
```

两者返回操作对象；可通过 `GET /api/v1/operations/{operationId}` 查询状态。

SSH 和 Telnet 设备任务还可暂停和恢复：

```http
POST /api/v1/tasks/{taskId}/pause
POST /api/v1/tasks/{taskId}/resume
```

任务页“删除所选”复用既有 `DELETE /api/v1/tasks/{id}?version=...`，按当前页确认的任务ID和版本逐项串行执行，不新增批量后端接口。取消、确认期间改选或权限失效不会提交旧选择；单项失败逐项显示，其余符合条件的任务继续处理。软删除保留日志与已有下载制品，仍按原保留期处理。

暂停适用于正在运行的 SSH 或 Telnet 设备任务；Telnet 串口调用 pause/resume 返回 `409`。暂停保留运行与定时预算，关闭连接；恢复重新连接并执行初始化。海康设备恢复会使下一次新探测成为候选，恢复不主动释放已在途认证的租约；该认证结束后归还自己的租约，再由下一次短周期扫描领取。正常资源仍按 60 秒认证周期检查。两种网络设备任务均可启用 `enableCoredumpMonitor`，共享同一资源的唯一监控负责人，暂停或停止时使用 `umount -l` 卸载，恢复后重新挂载。

### 控制操作与事务边界

控制请求要求 `tasks:control`，且调用者须为任务创建者或管理员。返回的操作对象包含 `id`、`taskId`、`desiredState`、`action`（start/stop/pause/resume）、`actor`、`status`、`createdAt`，实际达到目标时另有 `completedAt`。审计动作分别为 `control:RUNNING`、`control:STOPPED` 和 `control:PAUSED`，审计动作不包含设备地址、口令或命令正文。

创建任务（包括 `autoStart=true`）将任务、幂等成功映射、可选自动启动操作和审计一起原子提交。提交确认未知时使用同一 `Idempotency-Key` 重试，返回原任务；自动启动响应的 `operationId` 始终关联最初创建的启动操作，不会因后续停止/继续而改变。

服务会在同一 MongoDB 快照事务中写入任务控制声明、关联资源声明、相反 PENDING 操作取消、新操作、任务 `desiredState` 与成功审计。重复请求同一已接受状态会复用任务 `controlOperationId` 指向的 PENDING 操作；只有目标已经实际达到时才复用 SUCCEEDED 操作。重复 `resume` 也是此规则：它只复用已接受的 RUNNING 恢复操作，不会新建运行或重置原运行的命令预算。

控制意图并不等于设备连接已经建立、暂停或关闭。Worker 仍负责实际连接和物理收尾；客户端应查询 `GET /api/v1/operations/{operationId}` 及任务状态。事务提交结果无法确认时接口返回 `503`，客户端应先查询任务和操作，不能把该响应当作可以无条件重发控制请求的承诺。

无节点的排队任务暂停会先确认任务没有运行锁，随后直接进入 PAUSED 并清除陈旧 `runId`、`sessionId`。无节点且已暂停的任务停止会在同一事务中按 `taskId + runId` 释放匹配锁、结束该 run，并保留该 run 的既有命令预算。恢复要求 SSH 或 Telnet 设备任务已完成暂停、`desiredState=PAUSED` 且不再归属节点；状态不满足时返回 `409`。

### 等待隔离恢复

`POST /api/v1/tasks/{taskId}/restart`，正文 `{"confirmIsolation": false}`，请求旧运行关闭并收尾后建立新运行。返回 `202` 与 `PENDING` 操作，直到新运行实际 `COLLECTING` 才完成。旧节点不可达时返回 `409` 和 `ISOLATION_REQUIRED`；在线但没有可靠关闭证明时，操作 `phase=ISOLATION_REQUIRED`。管理员核实目标任务旧实例实际停止或隔离后，可提交 `{"confirmIsolation": true, "evidence": "旧实例已停止并核验连接关闭的具体依据"}`。此确认仅作用于目标任务，不修改整个节点隔离状态。普通停止会撤销重启意图，关闭证据不足时仍保留阻塞及待收尾提示。

资源响应 `activeTaskCount` 只统计 `COLLECTING/RUNNING` 任务，`unsettledTaskCount` 表示删除前仍需处理的任务数量。

资源删除与启动、暂停或恢复使用同一资源文档的控制声明写入来产生事务冲突。删除先提交时，后到控制请求返回 `409`；控制先提交时，删除扫尾会写入 STOPPED、标记 `resourceDeleted` 并取消不再适用的 PENDING 操作。资源删除不会删除既有日志。

## 设备认证记录

`GET /api/v1/resources/{resourceId}/authentication-records` 使用 `tasks:read` 权限。可同时传 `result=SUCCESS|AUTH_FAILED|OFFLINE|ERROR`、`start/end` ISO 8601 时间范围（不带时区按北京时间解释）及 `identityChanged=true|false`；省略对应参数表示不限制该条件，时间范围为左闭右开。响应按 `createdAt,id` 稳定倒序：界面与兼容调用继续使用 `items/total/page/pageSize`，长期历史调用可先传空 `cursor=`，之后传上一页返回的 `nextCursor`，游标路径返回 `hasMore` 且不执行全量计数，响应中的 `total` 为 `null`。游标不能和大于 1 的 `page` 同时使用。每项含认证时间、触发来源、结果和型号/序列号前后值；首次认证 `initialAuthentication=true` 且不计为设备更换，认证失败不修改身份。软删除不删除认证记录；部署前未保存的逐次认证结果不推测补造。

同一 UTC 日内连续、身份未变化且结果相同的**周期**认证会合并为一条，适用于 `SUCCESS`、`AUTH_FAILED`、`OFFLINE` 和 `ERROR`；`createdAt` 是首次观测、`latestAt` 是最近观测、`occurrenceCount` 是次数。结果变化、身份变化、首次认证、创建、编辑和人工认证均建立新的记录边界。周期认证得到 HTTP 401 后会锁存 `authRejectedAt` 并记录 `AUTH_FAILED`；后续 `OFFLINE` 或 `ERROR` 不会把它覆盖为凭据已恢复。该锁存不是永久的 `healthStatus=AUTH_FAILED`：得到 `SUCCESS` 的周期认证或人工认证都会清除它。成功认证只会为带有 `OFFLINE` 或 `AUTH_FAILED` 系统停止标记、且仍处于 `STOPPED` 的网络任务授权恢复，再由调度周期消费；持续输出的已领取会话不会因后台认证失败被抢停，需连接断开或连续 10 秒无输出才由本机收尾。用户停止或暂停的任务没有可消费的系统恢复标记，不会被自动重启，Telnet 串口不参与设备 HTTP 认证门控。

## 命令与模板

`GET /api/v1/tasks/{taskId}/command-executions` 支持 `commandId` 按定时配置筛选、`kind=MANUAL|SCHEDULED` 按来源筛选及 `page/pageSize` 分页。记录的 `command`、`totalExecutions`、`intervalSeconds` 是发送预留时的配置快照，`attempt` 是本运行第几次占用发送预算。响应额外提供当前 `runId` 和 `scheduledCommands`，每项包含配置 ID、正文、总次数、间隔及当前运行 `attempts`；不会按相同正文合并。`commandSource=SNAPSHOT` 表示保存的正文，`CURRENT_CONFIGURATION` 表示旧记录依精确配置 ID 恢复，`UNAVAILABLE` 表示已无法还原。任务编辑会重新生成定时配置 ID，不能用编辑后的命令猜测已删除配置的历史正文。发送次数不等同于设备执行成功次数。

`POST /api/v1/command-templates` 创建命令模板，`GET/PATCH/DELETE /api/v1/command-templates/{templateId}` 管理模板。向正在采集的任务发送手动命令：

管理员维护的全局常用命令与任务模板相互独立：`GET /api/v1/common-commands?page=1&pageSize=100&query=关键字` 对所有已登录用户返回启用项，供日志工作台输入手工命令时做快捷补全；`query` 对命令和描述作不区分大小写的字面筛选。普通用户不能读取禁用项，也不能编辑此列表。管理员通过 `GET/POST /api/v1/admin/common-commands` 查看和创建完整表格，通过 `PATCH /api/v1/admin/common-commands/{id}` 携带 `version` 修改命令、描述或 `enabled`，将 `enabled=false` 即为禁用；`DELETE /api/v1/admin/common-commands/{id}?version=当前版本` 删除。创建需要 `Idempotency-Key`，同键同正文重试返回原记录，命令正文全局唯一，冲突或陈旧版本返回 409。所有创建、编辑、禁用与删除均写入审计；常用命令仅提供输入提示，不会绕过任务所有权、`commands:send`、会话状态或手动命令队列校验。

模板创建者由服务端写入，客户端不能提交 `createdBy` 或 `createdByName`。创建者、`sharedWith` 中存在且启用、未删除的用户，以及 `sharedWithAll=true` 时的全部有效用户可读取模板；管理员可读取所有模板。只有创建者或管理员可编辑、删除模板。`sharedWithAll` 仅管理员可设置，模板名称在同一创建者范围内唯一。可通过 `GET /api/v1/users/share-targets?page=1&pageSize=20` 查询共享对象，该接口要求 `templates:read`，每项仅返回 `id`、`username` 和 `displayName`。

任务在创建或实际切换 `sourceTemplateId` 时校验模板可读，并保存命令快照。选择模板后允许手动修改命令；已保存任务不会因共享撤销或模板删除失效。

```http
POST /api/v1/tasks/{taskId}/commands
Idempotency-Key: 5141e0ef-e2be-4a7d-8475-8137eb58c784
Content-Type: application/json

{"command":"show status","newline":"\n","timeoutSeconds":30}
```

新手动命令要求 `commands:send`，且调用者须为任务创建者或管理员；命令必须绑定有效的运行与会话，初始化未完成、断连、暂停或缺少会话身份时返回 409。排队配额按当前运行、当前会话的手动命令统计，达到 100 条时返回 429；旧会话积压不占新会话配额。节点按当前会话 FIFO 分发，每周期最多取消 100 条已取得身份快照的旧排队记录；不会把旧命令迁移至重连后的连接。任务归属检查、并发配额准入、命令入队、幂等成功映射及操作审计在同一 MongoDB 事务内提交。

相同操作者、幂等键和请求内容重试时返回原命令，即使任务已经停止也不重新入队；重放仍需通过当前权限检查。同键不同内容返回 409。事务提交确认丢失时仅查询原命令，无法确认则返回 503，调用方须使用相同幂等键重试。设备 socket 发送不属于数据库事务；历史 PENDING 映射若已有原命令仅重放原记录，不补发或补造历史审计。

提交响应中的命令 `id` 可用于查询处理结果；任务级执行记录同时包含手动和定时命令：

```http
GET /api/v1/commands/{commandId}
GET /api/v1/tasks/{taskId}/command-executions?page=1&pageSize=50
```

PSH 调试失败只影响当次命令，不停止日志采集。后续定时或手动 `debug`、重连后的初始化 `debug` 均可独立执行；单次握手失败不重复提交口令。采集器先发送 Ctrl-C，确认新的普通提示符且无 Password 提示后才用 `ls` 恢复命令通道。恢复未确认时普通命令不会写入设备，后续 `debug` 可重新尝试恢复再执行。已阻断的定时普通命令不占用预算，也不生成执行记录；已开始的定时 `debug` 失败保留已占用的一次预算，记录为 `FAILED`。

SSH 任务的 `sshTarget` 默认 `HOST`；SSH 主机与 `TELNET_DEVICE` 的自动 ASH 是尽力行为，切换失败不阻塞采集。选择 `SLAVE_1`、`SLAVE_2` 或 `SLAVE_3` 时，服务登录指定内网从机并必须重新确认从机的协议模式和目标身份；主机模式缓存不会替代从机验证，从机退出标记后的主机输出也不会写入从机日志。初始化、手动命令、定时命令和保活复用同一会话、接收器与发送队列。SSH 主机、已验证的 SSH 从机和 `TELNET_DEVICE` 在普通 shell 输入空闲 60 秒后才发送 `:` 空操作；从机保活只会写入已验证的单一从机 shell，不新建连接。发送前会再次检查连接、停止状态和 PSH 命令通道，不能发送时跳过。`TELNET_SERIAL` 不使用此应用层 shell 保活；暂停、停止、失败和取消都会取消保活并回收连接。资源 CPU、内存和 Coredump 监控可复用 `sshTarget=HOST` 的 SSH 主机连接或 `TELNET_DEVICE` 连接；SSH 从机和 `TELNET_SERIAL` 不会成为监控负责人。

## 后台配置与节点

服务节点的 `telemetry`、`health` 以及最佳节点分配规则见[节点健康与动态分配](node-health-scheduling.md)。`GET /api/v1/nodes` 返回这些新增字段；旧 Worker 未上报的指标为未知。

以下接口要求 `admin` 作用域。平台保留期和集群总容量是数据库中的版本化配置；修改必须携带当前版本，避免两个管理员互相覆盖。旧客户端只提交 `retentionDays` 时，集群容量保持原值。节点登记与 worker 心跳分离：登记不会启动 worker，也不会把节点标记为在线。

```http
GET /api/v1/platform-settings
PATCH /api/v1/platform-settings
Content-Type: application/json

{"retentionDays":14,"clusterCapacity":1200,"version":1}
```

`retentionDays` 范围为 1 到 3650 天。节点配置使用以下接口：

```http
GET  /api/v1/admin/nodes
POST /api/v1/admin/nodes
PATCH /api/v1/admin/nodes/{nodeId}
```

登记请求包含 `id`、`url`、`capacity`，以及可选的 `accepting`、`inputRateLimitMiB`、`writeLatencyLimitMs`、`isGeneralNode`、`resourceNetworks`。`url` 支持 HTTP 和 HTTPS，包括 Docker 服务名、内网 IPv4/IPv6；不得包含用户信息、查询参数、片段、附加路径或通配监听地址。公布地址须从 API 所在容器或主机可达，且与同 ID Worker 的上报地址一致。更新节点携带 `version`，可以调整容量、准入、输入速率限制、写入延迟限制和设备地址规则；当前版本不提供已登记节点地址修改接口。登记响应和节点列表会同时给出人工配置与 Worker 的实际心跳，例如 `registered`、`online`、`reportedAt`、`reportedUrl` 与 `urlMismatch`；以心跳为准判断在线状态。未登记但有心跳的节点以 `registered=false`、`version=0` 返回。管理员保存的容量是权威值，仅未登记节点使用 `NODE_CAPACITY` 默认值。登记不会启动 Worker，也不能把不同 ID 的心跳合并。

`writeLatencyLimitMs` 为每个节点独立的写入延迟准入上限，整数1～60000毫秒，缺省200。达到阈值75%开始预警，超过阈值限制新会话接入，等于阈值仍可接入。修改需要管理员权限和版本确认，保存后无需重启；调度采用保存值，Worker下一周期更新上报和准入，若旧心跳已关闭准入则等待新心跳恢复。调低阈值不会主动关闭已有采集；调高阈值只放宽准入判断，不改变批量写入、同步、日志顺序及故障处理策略。

```http
PATCH /api/v1/admin/nodes/collector-01
Content-Type: application/json
Authorization: Bearer <管理员服务账号口令>

{"version": 3, "writeLatencyLimitMs": 500}
```

## 服务账号与审计

`DELETE /api/v1/admin/nodes/{nodeId}?version={version}` 软删除节点；发现项版本为 0，已登记项携带当前版本。有采集归属、未结束运行或活动连接时返回 409。删除与调度领取在事务中串行化，配置删除、禁用准入和审计共同提交；不删除日志、文件目录和历史节点地址，也不停止操作系统中的 worker 服务。后续心跳不恢复该节点，管理员可用 POST 显式重新登记；旧版本删除请求不能删除恢复后的节点。

服务账号的新增、编辑、撤销和重新生成要求 `admin`。管理员可查看全部服务账号，普通用户只可查看分配给本人的账号。令牌必须绑定既有用户，Bearer请求实时使用该用户当前权限和管理员身份；用户禁用或删除后立即失效，恢复启用后可恢复，除非令牌本身已撤销或过期。每项包含 `userId`、最小用户摘要、`expiresAt` 和实时 `effectiveStatus`（`ACTIVE`、`REVOKED`、`EXPIRED`、`USER_DISABLED`、`USER_DELETED` 或 `USER_MISSING`）。列表不会返回明文、密文或散列。

新口令加密保存，可通过 `POST /api/v1/service-tokens/{id}/reveal` 随时查看，响应为 `{"token":"<SERVICE_TOKEN>"}`。列表和查看接口要求 `service-tokens:read`，普通用户只允许读取当前绑定自己的账号；改绑后原用户的查看权限立即失效。查看操作记录审计，但不记录口令内容。来源IP策略依然生效。

旧版本只保存摘要的口令无法还原，查看返回409。仅管理员可以通过 `POST /api/v1/service-tokens/{id}/rotate` 携带 `{"version":1}` 重新生成口令。重新生成立即使旧口令失效，必须在控制台二次确认；不会改变绑定用户、有效期或撤销状态。过期令牌不能通过延长有效期或重新生成恢复认证。创建、撤销、轮换与操作审计共同提交，事务确认丢失时只读核对本次提交，不能盲目反复轮换。

```http
POST /api/v1/service-tokens
Content-Type: application/json

{"name":"reporting","userId":"user-example","expiresInDays":30}

GET    /api/v1/service-tokens?page=1&pageSize=20
PATCH  /api/v1/service-tokens/{tokenId}
DELETE /api/v1/service-tokens/{tokenId}
```

`expiresInDays` 省略时为 30 天，传 `null` 创建永久令牌。编辑请求须携带当前 `version`，可任选 `name`、`userId` 和 `expiresInDays`；编辑中的 `expiresInDays: null` 将已有令牌改为永久，未提供该字段则保持有效期。有效普通用户自动拥有 `tasks:read`、`logs:read`、`logs:download`、`templates:read`、`templates:write`、`service-tokens:read` 和 `commands:send`；用户配置的 `scopes` 仅增加额外写入和控制能力（管理员角色另有全部平台功能）。服务令牌实时继承绑定用户当前权限、管理员身份和启用状态，平台来源 IP 策略仍会收窄本次请求的有效权限；用户或令牌不再用资源/任务 ID 白名单收窄可见范围。

管理员可查询操作审计、运行事件和请求排障事件。三个接口均支持 `page`（从 1 开始）和 `pageSize`（最多 100）：

```http
GET /api/v1/audit-events?summary=%E5%90%AF%E5%8A%A8%E4%BB%BB%E5%8A%A1&actor=admin&taskId=task-example&start=2026-09-08T00:00:00%2B00:00&end=2026-09-09T00:00:00%2B00:00
GET /api/v1/runtime-events?taskId=task-example&nodeId=node-a&summary=%E9%87%87%E9%9B%86%E8%BF%9E%E6%8E%A5&object=192.0.2.10&level=WARNING&outcome=UNKNOWN&start=2026-09-08T00:00:00%2B00:00&end=2026-09-09T00:00:00%2B00:00
GET /api/v1/request-events?method=POST&route=%2Fapi%2Fv1%2Ftasks&status=202&requestId=request-example&taskId=task-example
```

`audit-events` 和 `request-events` 同时支持 `actorOrIp`：按操作者显示名称、登录用户名、历史主体 ID 或来源 IP 作不区分大小写的字面子串查询，包含已删除账户；空白不筛选。与其它条件取交集，筛选先于分页和统计。名称按当前保留的用户目录解析；匹配超过 1000 个账户时返回 422，需缩小关键词。原 `actor` 和 `clientIp` 参数继续兼容。任意子串不承诺 B-tree 索引加速，建议同时限定事件时间范围。

`audit-events` 可按 `summary`（中文事件摘要，兼容输入操作代码）、`actor`、`taskId`（审计目标）、`level`、`outcome`、`requestId` 和时间范围筛选。旧 `action` 参数保留为内部操作代码精确筛选，页面不再要求用户输入它；`runtime-events` 可按 `taskId`、`nodeId`、`summary`（中文事件摘要，兼容输入事件代码）、`object`（资源、任务、节点或核心转储文件的名称、IP 或标识）、`level`、`outcome`、`requestId` 和时间范围筛选。旧 `type` 参数保留为内部事件类型精确筛选，页面不再要求用户输入它。`request-events` 可按 `method`、`route`、`status`（HTTP 状态）、`level`、`outcome`、`requestId`、`clientIp`、`taskId` 和时间范围筛选。

三类接口支持可选游标分页：`cursor=`表示首屏，后续传入上页的`nextCursor`，并保持相同筛选与时间范围。响应为`items`、`pageSize`、`hasMore`、`nextCursor`及`total`；默认`total:null`，仅`includeTotal=true`额外统计匹配条件的精确总数。默认读取至多`pageSize+1`条匹配记录判断下一页，不执行深层skip或精确count；低选择性派生条件仍可能扫描较多候选。游标绑定集合、筛选和时间兼容模式，错误或跨条件游标返回422，不能与`page>1`同时使用。未传cursor的旧page/pageSize调用保持不变。游标不提供跨请求快照；新增事件需刷新首屏，TTL删除的记录不会补回。

```http
GET /api/v1/runtime-events?cursor=&pageSize=50&type=COREDUMP_MOUNT
```

```json
{"items":[{"type":"COREDUMP_MOUNT","status":"MOUNTED","summary":"核心转储 NFS 已挂载","outcome":"SUCCEEDED","sourceKind":"NODE","sourceName":"采集节点：collector-01"}],"pageSize":50,"hasMore":false,"nextCursor":null,"total":null}
```

`level` 只能是 `DEBUG`、`INFO`、`WARNING` 或 `ERROR`；`outcome` 只能是 `PENDING`、`SUCCEEDED`、`FAILED`、`CANCELLED` 或 `UNKNOWN`，其他值返回 422。旧事件没有持久化这些字段时，服务端按与页面相同的规则在数据库聚合中推导后筛选和计数；分页完成后才批量补齐操作者、任务、资源、模板、节点、作业和命令名称。返回条目可包含 `summary`、`level`、`outcome`、`actorName`、`targetName`、`taskName`、`deviceIp`、`requestId`、`clientIp`、`reason`、`runId`、`sessionId` 和 `nodeId`。摘要为中文；例如 `CONNECTION_GAP` 显示为“采集连接中断”，其结果为 `UNKNOWN`、级别为 `WARNING`。

接口返回“服务内部异常”时，管理员应打开“审计与事件 → 请求记录”，将报错中的请求编号填入“按请求编号筛选”，并将时间范围调整为包含故障发生时间（页面默认近24小时）。也可调用 `GET /api/v1/request-events?requestId=...`。运行事件只记录采集、节点等状态，不是所有 HTTP 请求的排障入口。

响应合同校验失败时，请求记录及 API JSONL 会额外包含 `responseValidation`：错误总数 `count`、是否截断 `truncated`、最多20项 `issues`。每项仅有最多12层 `location` 与标准错误码 `type`；字段路径来自响应合同，未知字段及动态字典键隐藏。不会记录原始响应值、Pydantic `input`、`ctx` 或错误正文。各字段中文释义由同一运行时响应合同自动生成。升级前的历史错误没有这些细节，无法从旧请求编号还原被省略的字段。

请求事件记录 `/api/v1/` 下的所有 HTTP 请求，包括成功的 `GET`/`HEAD` 查询和下载；健康检查不在该路径下，不进入该集合。请求成功发送完毕时，HTTP 202 为 `PENDING`，其他 2xx 为 `SUCCEEDED`，4xx/5xx 为 `FAILED`；响应未完整发送时为 `UNKNOWN`。数据库持久化最多等待 0.2 秒，失败不改变原请求结果；已取消请求不会在清理阶段等待写入。因此数据库异常时，可查询的请求事件可能缺失，不能把它视为所有故障请求均可靠落库的保证。事件不保存 query、header、请求/响应 body 或设备日志正文，失败原因仅来自已脱敏的安全错误文本。`request_events` 以 `createdAt` 建立 30 天 TTL，另建 `requestId` 和 `(taskId, createdAt)` 索引；该 TTL 不作用于设备日志、下载或归档。

时间范围必须成对提供、不带时区时按北京时间解释、长度大于零且不超过 31 天。旧的连接缺口事件使用 `detectedAt`，接口会按其发生时间稳定排序，并返回统一的 `createdAt` 供显示。上述事件接口不读取设备日志正文或口令。

## 日志与导出

按小时查看目录：

```http
GET /api/v1/tasks/{taskId}/log-hours?page=1&pageSize=100
```

可选 `date=YYYY-MM-DD` 按 `Asia/Shanghai` 自然日筛选。一个小时可包含重连或回拨形成的多个片段；响应的 `fragmentCount`、`readyCount`、`openCount` 与 `unavailableCount` 给出覆盖状态，`files` 按运行、会话和首块序号排序。每个片段含逻辑文件 `id`、状态、字节数、归档名、可用的 `sha256` 与序号范围；内部路径、密码和令牌不会返回。

`archiveName` 是小时压缩包名称，仍使用逻辑小时范围；`archiveMember` 是该片段在包内的实际 `.log` 名称。新封存成员的名称包含首末服务器接收时间（上海时区、秒级），对应可选字段 `firstReceivedAt`、`lastReceivedAt`；它们不是设备日志正文中的时间。`rawFileName` 为片段名称，采集中可能仍为临时小时范围名，封存后与实际成员名一致。历史记录可能缺少首末时间；旧包不会原地重写，新下载作业根据固定索引重组，无法确认时使用 `unknown-time`。文件 ID、内容读取偏移和已有下载链接不因成员改名而改变。动态 API 文档从响应模型同步生成这些字段的中文释义。

按月获取可选日志日期（需要 `logs:read`）：

```http
GET /api/v1/tasks/{taskId}/log-days?month=YYYY-MM
```

`month` 必填，按 `Asia/Shanghai` 自然月计算边界，响应格式为 `{"days":["YYYY-MM-DD"]}`，按日期升序且不重复。仅 `OPEN` 或 `READY` 且登记 `bytes` 大于零的片段参与；删除中、已删除、不可用或空文件不会显示。接口只查询小时目录，不返回片段元数据或读取设备日志正文。

小时 `status` 为 `READY`、`OPEN` 或 `UNAVAILABLE`。`integrity` 为 `VERIFIED`（所有 READY 片段有摘要）、`UNVERIFIED`（已封存但缺少摘要）、`OPEN`（仍在写入）或 `UNAVAILABLE`（存在删除中或不可用片段）。它描述目录中的片段状态，不替代下载作业的最终清单校验。

按文件 ID 查询安全元数据（需要 `logs:read`）：

```http
GET /api/v1/log-files/{fileId}
```

返回文件身份、任务/运行/会话、状态、登记字节数及归档文件名，不返回宿主机路径、索引路径或凭据。可使用搜索结果的 `fileId` 获取元数据，再读取开放或已归档日志的一段内容：

```http
GET /api/v1/log-files/{fileId}/content?offset=0&limit=65536
```

响应中的 `data` 是 Base64，`nextOffset` 可用于下一次读取。开放文件和已归档文件均可读取；gzip 归档定位可能需要顺序解压，响应字节仍保持落盘顺序。

成功响应可包含标准 `Server-Timing` 头，所有 `dur` 数值单位为毫秒。`catalog` 是节点文件目录查询，
`path` 是路径及水位校验，`queue` 是进入专用读取线程前的等待，`io` 是线程内文件操作
（包含文件打开、归档解压及读取限速等待），`encode` 是节点 Base64 和 JSON 响应编码。
API 还附加 `api_catalog`（文件目录查询与权限检查）、`api_node`（节点地址查询）、
`api_upstream`（上游 HTTP 调用，包含节点执行、连接池等待及最多一次只读重试）和
`api_decode`（上游 JSON 解码）。`api_upstream` 包含节点阶段，不能重复相加。
这些阶段不包含全部鉴权、响应发送和客户端等待时间，不能将其和直接视为端到端延迟。
计时头不包含正文、路径或凭据，不影响原有 JSON 字段；客户端须兼容节点升级期间缺少该头。

对于当前采集会话的 OPEN 文件，节点在核对任务、运行和会话身份后，按内存中已确认写入的字节水位读取，不必等待秒级目录刷新。因此 `nextOffset` 可以超过最近一次小时目录响应中的 `bytes`。其他会话、历史文件及 READY 归档只使用登记水位，不按磁盘额外尾部推断写入成功。下载作业仍冻结创建时的文件清单和字节数，不因实时读取水位推进而扩大快照。

创建下载任务：

```http
POST /api/v1/downloads
Idempotency-Key: dfa82b76-09d8-4d96-a0e8-74f9c6e97a5d
Content-Type: application/json

{"taskId":"task-example","hourIds":["2026-09-08T08:00:00+08:00"],"allowPartial":false}
```

也可按北京时间范围创建同类作业，与 `hourIds` 二选一：

```json
{"taskId":"task-example","start":"2026-10-19T12:18:41","end":"2026-10-19T15:10:08","allowPartial":false}
```

该请求覆盖北京时间 `[2026-10-19T12:00:00, 2026-10-19T16:00:00)` 的四个小时，生成一个下载制品。开始时间向下取整，结束时间向上取整；结束恰为整点时不多取下一小时。必须同时提供起止时间且结束晚于开始，扩展后最多168小时。小时缺失时仍遵守 `allowPartial`，不会静默忽略缺失小时。

使用 `GET /api/v1/downloads/{jobId}` 查询状态；成功后从 `GET /api/v1/downloads/{jobId}/content` 下载，客户端可发送标准 `Range` 头继续未完成下载。`DELETE /api/v1/downloads/{jobId}` 取消队列或运行中的下载。

`GET /api/v1/tasks/{taskId}/downloads?page=1&pageSize=20` 使用 `logs:download` 分页读取该任务的下载历史。每项给出作业状态和 `downloadAvailable`，后者仅表示当前制品仍可下载；历史列表不返回节点路径、写入租约或日志正文。

创建下载或检索时，冻结文件清单、文件保留期保护、作业入队、幂等成功映射和操作审计共同提交。范围无效或审计失败不会单独延长保护期或留下可执行作业。同键同内容重试返回原作业和原文件快照，不会再次扫描扩大范围；同键不同内容返回409，提交确认不明且无法只读确认时返回503，须使用相同幂等键重试。历史PENDING映射若已有作业仅返回原记录，不补建作业或补造审计。

取消状态与取消审计在同一事务提交；已取消或已结束的作业再次取消不会追加成功状态审计，每次调用仍记录请求事件。工作节点执行、压缩产物和HTTP下载传输不属于上述数据库事务。

工作节点的成功、失败、取消和过期终态也与对应审计共同提交。终态提交无法确认时保留作业执行槽及产物，按1秒至30秒指数退避，仅重试数据库收尾；已提交终态不重复记审计，取消竞争返回实际状态。进程关闭或崩溃可能遗留RUNNING状态和未确认产物，跨进程持久恢复尚待完善，不能将该状态视为成功或直接删除产物。

下载和搜索作业从 `progress=0` 开始，按冻结片段的字节权重推进；运行中最大为 99，只有 `status=SUCCEEDED` 时才写入 100。失败、过期或取消的作业不会被显示为完成。下载最多选择 168 个小时，预计归档大小超过 20 GB 会被拒绝；节点临时导出空间上限为 100 GB，成功产物和下载保护最长保留 24 小时。多片段导出使用 ZIP STORE；`allowPartial=false` 时任一不可用片段会拒绝或失败，设为 `true` 时结果清单会明确列出 `missing`。

旧客户端兼容下载会话（新客户端无需调用）：

```http
POST /api/v1/downloads/{jobId}/browser-session
```

该接口为旧客户端保留，返回同源 `url` 和兼容Cookie；新客户端直接访问内容URL，无需先创建票据。`GET /api/v1/downloads/{jobId}/content`、`GET /api/v1/coredumps/{id}/content`、`GET /api/v1/coredump-exports/{id}/content` 均为公开附件链接，不检查登录、令牌、创建者权限或平台来源IP策略。可直接粘贴到缺陷管理系统，支持Range/If-Range和原生流式下载。文件必须已经生成或固定，且仍在保留期内；免身份校验不会延长文件保留期。列表、创建、取消与原始分卷接口继续使用原权限。

票据摘要与授权审计在同一数据库事务提交，确认成功后才设置 Cookie。提交确认丢失时仅从多数确认的主库查询本次固定票据；无法确认则返回503且不设置 Cookie，可重新申请。请求取消不会吞掉取消异常。数据库不保存票据明文；整个HTTP响应丢失后重新申请可能产生另一张独立短期票据，旧票据自然到期。

字面量搜索最多覆盖 24 小时时间范围：

```http
POST /api/v1/log-searches
Idempotency-Key: c7a96caa-c5e1-467e-a2cc-b8776c8b4e5c
Content-Type: application/json

{"taskId":"task-example","keyword":"ERROR","start":"2026-09-08T08:00:00","end":"2026-09-08T09:00:00"}
```

创建历史检索作业后，先用 `GET /api/v1/log-searches/{jobId}?includeResults=false` 查询作业状态，再用 `GET /api/v1/log-searches/{jobId}/results?page=1&pageSize=100` 分页读取已确认结果；`DELETE /api/v1/log-searches/{jobId}` 取消本人作业，取消他人作业需要管理员。非空关键词的结果按完整匹配行返回，不含相邻行和行尾换行符；同一逻辑行多个命中只返回一项。

```json
{"fileId":"file-example","offset":6,"lineStartFileId":"file-example","lineStartOffset":0,"text":"[DSP] ERROR device disconnected"}
```

`fileId/offset` 是首个范围内命中的原始字节位置；`lineStartFileId/lineStartOffset` 是完整逻辑行的起点，连续分卷中的一行可能从另一个文件开始。前端从命中位置附近读取上下文并定位该行。单条匹配行最多256KiB，命中超长行会明确失败，不会静默截断正文；每次最多1000条结果，正文总计最多8MiB，达到任一结果预算时 `truncated=true`，应缩小时间范围或读取原始文件。空关键词的字节片段契约保持不变。

非 UTF-8 设备正文的 `text` 使用替换字符预览，并返回 `encodingError=true`；原始字节通过文件内容接口读取。旧归档缺少旁路时间索引时，非空关键词沿用兼容检索，不能据此声称按精确接收时间筛选；空关键词时间查询仍明确拒绝缺失索引。

日志工作台默认展示上海时区当天归档，使用单日选择；历史检索独立设置开始与结束日期时间，可精确到分钟，默认最近一小时，单次不超过24小时。切换归档日期不覆盖检索范围。页面将上海时间转换为带时区的UTC参数提交，检索按服务端接收索引采用`[start,end)`区间，不解析设备正文中自行打印的时间。实时查找针对当前有界视图，段内查找针对当前读取段，均不等于扫描全部历史日志。字号、级别着色、匹配高亮、暂停视图和清空视图只影响浏览器显示。

日志搜索和下载作业的执行者失联且租约到期后，状态查询返回 `status=FAILED`、`error=WORKER_EXECUTION_LOST` 和中文 `errorMessage`。服务不会自动重做不确定的文件操作，调用方可使用新的幂等键重新提交；原幂等键仍返回原作业。旧执行租约、令牌和实例ID不公开。该行为只适用于带执行租约的日志作业，详情见[作业恢复说明](log-job-recovery.md)。

`GET /api/v1/tasks/{taskId}/search-index-status?start=<ISO8601北京时间>&end=<ISO8601北京时间>` 使用 `logs:read` 查询历史检索候选索引的覆盖情况；省略时间范围时沿用服务端默认查询范围。响应包含 `enabled`、`status`、`totalFiles`、`coveredFiles`、`coverageComplete`、`latestIndexedHour`、`contiguousCoveredThrough`、`truncated` 和 `fallback`。`fallback=RAW_SCAN` 或 `coverageComplete=false` 表示本次检索需要扫描对应原始日志，索引只用于跳过不可能命中的分卷，不改变最终字节确认结果。

## 错误格式

实时接口路径为 `/api/v1/tasks/{taskId}/logs`：HTTP 部署使用 `ws://<host>/api/v1/tasks/{taskId}/logs`，HTTPS 部署使用 `wss://<host>/api/v1/tasks/{taskId}/logs`。连接后十秒内发送首帧 `{"token":"<access-token>","cursor":null}`，后续消息包含 `fileId`、`sessionId`、`offset`、`endOffset`、Base64 `data` 及 `cursor`。重连传回最后游标；收到 `gap` 表示实时缓冲过期，需要从文件接口补读，原始文件并未因此丢失。服务端会持续检查令牌有效性。

错误响应使用统一结构：

```json
{"error":{"code":"422","message":"输入校验失败","requestId":"request-example"}}
```

保留响应头 `X-Request-ID`，便于与服务端日志关联。`401` 表示令牌无效，`403` 表示缺少权限，`409` 通常表示幂等键冲突、版本冲突或资源尚未就绪。

## 稳定 Coredump 按文件 ID 下载

查询 `GET /api/v1/resources/{resourceId}/coredumps` 获取文件列表，可使用 `receivedFrom=2026-10-19T12:00:00`、`receivedTo=2026-10-19T16:00:00` 筛选北京时间范围。文件显示“文件已稳定”（`sourceState=STABLE`）后，直接使用其 `id` 访问 `GET /api/v1/coredumps/{id}/content`，无需先创建导出作业。该内容链接无需登录或Token，支持Range与If-Range，适合缺陷附件分享。有效冻结副本保持兼容；多文件打包仍可使用Coredump导出作业。稳定观测后源文件仍可能被设备改写，下载入口须确认当前源版本可用，不将未稳定或已变化的文件作为稳定内容提供。

## 任务软删除与历史查询

`DELETE /api/v1/tasks/{task_id}?version=<当前版本>` 使用 `tasks:write`、`tasks:control` 及任务创建者/管理员权限，返回202。任务写入删除标记和停止意图，正在运行的连接由Worker收尾；202不代表连接已物理关闭。删除不清理任务日志、归档或已有下载制品，内容链接按原保留期继续可用。

`GET /api/v1/tasks` 默认不返回已删除任务，传 `includeDeleted=true` 可查看历史。已删除任务不能重新启动、恢复、编辑或发送命令。删除设备资源会软删除其主设备/串口服务器关联采集任务。资源任务数量和看板当前活跃采集数量排除已删除任务，历史日志统计继续保留。

## 常用命令分页与批量操作

管理员列表 `GET /api/v1/admin/common-commands` 支持 `page/pageSize`，页面默认20条、可选50或100；`query` 对命令及描述执行不区分大小写的字面子串查询，`enabled=true/false` 筛选启用或禁用，省略表示全部。

`POST /api/v1/admin/common-commands/batch` 要求管理员及 `Idempotency-Key`，提交 `action=ENABLE|DISABLE|DELETE` 和 `items=[{"id":"命令ID","version":1}]`，一次1至100条。版本冲突或记录缺失时整批不生效；成功返回 `action` 和 `affected`。请求结果未知时用同一幂等键及原请求重试，不重新生成请求键。

## 日志分片与 Core 历史连续性

`GET/PATCH /api/v1/platform-settings` 的 `logSegmentMiB` 表示日志分片上限，单位 MiB，默认 10，允许 10、15、20…510，另允许 512 MiB 上限端点。PATCH 省略该字段会保留现值；越界、非 5 MiB 档位且不是 512、布尔值、字符串及浮点数返回 422。Worker 每秒刷新配置，新打开分片生效，已打开分片按原大小收尾；已封存文件不重写。请求和响应中文释义由实际模型生成。

同 IP、型号、子序列号的海康设备软删后重新认证添加，历史 Core 的 `resourceId` 关联到新资源，但 `id`、`firstSeenAt`、`receivedAt` 保持原值。列表时间筛选仍对应原始发现时刻，已有文件 ID 下载地址保持兼容；不会因此新增首次发现事件。身份不完整或不一致时不关联历史。


## 账户角色与额外权限有效期

用户创建和编辑使用 `role`：`USER` 普通用户（新增默认值）、`ADMIN` 管理员。`SUPER_ADMIN` 仅供内置 admin 身份使用，不接受接口创建或提升。响应同时提供配置 `role`、当前 `effectiveRole` 和 `isAdmin`；旧的 `isAdmin` 创建参数兼容保留，与明确传入的 role 冲突时返回422。管理员拥有所有平台功能，但不能编辑、删除、禁用或重置其他管理员及超级管理员的账户，也不能通过操作对方服务凭据绕过此限制。超级管理员可管理其他账户，内置账户保持仅本人改密保护。

`permissionsExpiresOn` 接受 `YYYY-MM-DD` 日期（例如 `2026-10-13`），北京时间该日结束后额外权限失效；传 null 为长期有效，编辑省略保持原值，旧账户无此字段按长期处理。`permissionsExpired` 表示当前是否到期。到期判断在认证时执行，Cookie会话及服务令牌均实时生效，账号不被禁用。管理员到期后生效角色降为普通用户。

固定基础权限保留原有 `tasks:read`、`logs:read`、`logs:download`、`templates:read`、`templates:write`、`service-tokens:read`，新增 `commands:send`。`GET /users/permissions` 每项 `fixed` 标明是否固定。到期后仍保留这些基础权限，另允许对本人创建的设备资源和采集任务编辑、删除及必要收尾；不能新增，不能用此例外编辑共享或他人对象，独立启停控制不会因此开放，IP权限交集仍有效。

所有有效用户均可向已有可交互采集任务发送手工命令，无需任务所有者或共享资格；命令记录保存提交用户名快照和执行状态，操作审计与入队同事务提交，幂等重试不重复发送。已删除、已停止或没有有效会话的任务不接受新命令。

下载历史新增 `createdBy`、`createdByName`、`artifactLogSegmentCount` 和 `artifactLogSegments`。创建人展示名冻结于提交；旧作业可用既有actor标识展示归属，缺少快照不猜测名称。成功制品按实际写入来源记录每段的fileId、hour、firstReceivedAt和lastReceivedAt，部分导出不包含缺失源；旧段缺少首末接收时间时仅展示已知逻辑小时。历史列表只返回前8段，完整数组由既有 `GET /api/v1/downloads/{id}` 读取。


### 实时订阅的关闭与重连

实时帧字段从`common/log_frames.py`的实际模型生成站内文档。客户端首帧订阅后无需持续发送应用心跳；服务器持续接收连接断开事件并取消上游读取。任务软删除或确认停止且已无节点归属时以WebSocket关闭码1000结束，客户端应停止对此终态的自动重连；任务再次启动后才建立新订阅。PAUSED任务保持订阅，网络异常恢复时仍可携带原cursor续传。订阅取消不删除任务日志，也不替代采集任务停止操作。

### 自动化高并发订阅与节点写入准入

实时订阅首帧合同不变；节点没有新帧时最多等待1秒，有帧立即唤醒，断开仍取消在途请求。每轮重新验证用户/令牌、IP权限和任务状态，撤销在后续轮次关闭订阅，不跨请求缓存授权。设备重启与会话重建时客户端应携带最后已接收游标重订阅；正常任务停止/删除的1000关闭应停止自动重试。

节点响应新增运行时校验的 `writeAdmission`：`blocked` 表示写入压力是否阻止新任务，`scope` 区分NODE整体判断与SESSION少数慢会话告警，`reason` 给出原因，`limitMs` 是做出结论时的配置阈值。计数仅在诊断充分时出现。`writeLatencyMs` 保留最慢会话的真实最大P99/未完成年龄；少数会话异常但其它会话成功写入且执行器和缓冲有余量时，可告警而继续接入。配置阈值变化或旧Worker缺字段时使用保守规则。各字段、枚举与空值说明以站内从实际模型生成的接口表为准。

## 公开注册申请与审批

登录页注册只提交申请，不创建可用会话。`POST /api/v1/auth/registrations` 接收 `displayName`、`username`、`password`、`confirmPassword`；成功返回 201 和待审批申请标识。与公司 OA 中文名/拼音格式一致的文字仅作填写提示，不接入或校验 OA 身份。密码遵循现有账号密码规则，只保存哈希；非拒绝的同名申请或未删除的同名账户阻止重复申请。拒绝后可重新申请。

管理员和超级管理员在账户管理中分页筛选申请，或使用 `GET /api/v1/users/registration-requests`。支持状态、综合查询、用户名、显示名称及申请时间筛选。`POST /api/v1/users/registration-requests/{identifier}/review` 携带当前 `version` 和 `APPROVE`/`REJECT` 决定；过期版本及重复审批返回 409。批准只创建普通用户，`scopes` 省略或为空时使用固定基础权限；可另行指定额外权限与 `permissionsExpiresOn`。批准账户使用申请时密码，首次登录无需再修改默认密码。批量操作逐项提交，部分失败按项核对，不把结果未知当作未执行后自动重试。实际字段、限制和返回合同以站内动态 OpenAPI 文档为准。

采集任务 `GET /api/v1/tasks?mine=true` 使用当前认证身份筛选本人创建或主设备资源显式共享给本人的任务；与指定创建人条件取交集，不接受客户端指定“本人”身份。页面默认全部，切换“仅查看自己”会重置页码与多选；后台自动刷新保留仍可操作的当前页选择，并使用最新对象版本执行批量操作。
