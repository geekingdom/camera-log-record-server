# 2026-11-09 公告图片存储设计

## 目标和边界

公告 Markdown 正文上限仍是 1,000,000 个字符。图片不再内联 Base64，而存入 MongoDB 的
`announcement_images`，单图解码后最大 1,048,576 字节；该集合保存用户上传的公告配图，不是
设备日志原文，也不依赖 API 本地文件系统，因此多 API 实例共用同一权威内容。

## 合同

管理员向 `POST /api/v1/announcement-images` 提交 JSON
`{"data":"<Base64>","mime":"image/png|image/jpeg|image/gif|image/webp"}`。服务端限制 Base64
字符数，严格解码，并同时核对声明 MIME 和 PNG/JPEG/GIF/WebP 文件签名，拒绝 SVG 和其它格式。
成功响应为 `{id,url,mime,size}`；`url` 是唯一可以写入公告 Markdown 的本站路径。

`GET /api/v1/announcement-images/{id}` 返回原始图片字节。管理员可以预览已上传、未绑定的图片；
普通登录用户仅在至少一条已发布公告的可信 Markdown 引用该图片时可读取。成功响应设置实际
`Content-Type`、`X-Content-Type-Options: nosniff` 和 `Cache-Control: private`。

## 一致性与保留

图片文档持久化 `refIds`，新上传设置 `expiresAt=now+24h`。创建或编辑公告时，在同一多数确认
Mongo 事务内从 Markdown 仅提取本站固定 URL，验证全部图片存在，并将该公告 ID 加入/移出图片的
`refIds`。有引用时删除 `expiresAt`；最后一个引用移除时恢复 24 小时过期时间。这样 TTL 只删除
未被公告引用的图片，事务冲突由 Mongo 驱动重试，审计事件与公告版本更新同一事务完成。

索引包括图片 `id` 唯一键和 `expiresAt` TTL；不为低选择性的 `refIds` 数组建立写放大索引。
已发布可见性仍由公告索引 `publishAt,createdAt,id` 服务，读取授权先以图片唯一 ID 取得受限
`refIds`，再限定候选公告，避免扫描正文或图片数据。
真实 Mongo 副本集专项将验证索引、事务提交及并发编辑后的引用/TTL 状态。
