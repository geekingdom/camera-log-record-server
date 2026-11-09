# 2026-11-09 公告模块验收

公告历史页使用无正文摘要投影，详情、编辑和登录最新提示才单独读取 Markdown 正文。当前页已知状态以`userId,announcementId`一次`$in`读取，首次确认仅写入`acknowledgedAt`，同一公告普通编辑不重新弹出。

正文最大 100 万字符；Markdown 和 Mermaid 均在浏览器端安全渲染。用户、管理员身份或就绪状态变化会清空摘要、详情、管理模式和编辑器，并使迟到请求及文件读取失效。2026-11-09 本机 mock 浏览器脚本在 1440/390 通过最新确认后刷新、历史详情、草稿/定时、Markdown/Mermaid 安全、降权清缓存及截图布局检查。

`scripts/verify_announcements_mongo.py` 使用专属回环副本集和 UUID 随机库，finally 删除测试库；验证公告摘要排序索引及已知批量读取复合索引。该证据不代表生产长期容量，永久保存策略及线性增长边界见`database-retention.md`。
