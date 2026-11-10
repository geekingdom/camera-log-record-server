"""仅API运行的内容文件维护；与采集调度隔离，按小时有界迁移和回收公告。"""

import asyncio
import logging

from camera_logs.announcements.storage import maintain_announcement_storage, migrate_legacy_announcements

logger = logging.getLogger(__name__)


async def announcement_storage_loop(repo):
    """逐阶段隔离失败并保留取消；副本间的回收竞争由存储层租约保护。"""
    while True:
        for action in (migrate_legacy_announcements, maintain_announcement_storage):
            try:
                async with asyncio.timeout(120):
                    await action(repo, limit=100)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("公告文件维护失败 action=%s，下个周期重试", action.__name__)
        await asyncio.sleep(3600)
