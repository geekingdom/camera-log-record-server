"""用户资源写入围栏，阻止已删除账户留下迟到的资源或任务。"""

import asyncio
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary

from fastapi import HTTPException

_SYSTEM_RESOURCE_WRITERS = frozenset({"bootstrap"})


async def claim_active_user_for_resource_write(database, user_id: str, session) -> None:
    """在创建资源或任务的事务内领取用户写入围栏。

    用户删除会修改同一用户文档。Mongo 事务因此会在二者并发时重试，并由本函数
    最终拒绝已经软删除或停用的账户，避免删除后提交新的归属资源或任务。
    """
    if user_id in _SYSTEM_RESOURCE_WRITERS:
        return
    claimed = await database.users.find_one_and_update(
        {"id": user_id, "enabled": True, "deletedAt": None},
        {"$inc": {"resourceWriteVersion": 1}},
        session=session,
    )
    if claimed is None:
        raise HTTPException(409, "用户已停用或删除，不能创建资源或任务")


@asynccontextmanager
async def serialize_creation(repo, user_id: str):
    """同一 API 进程内按账号排队提交创建事务，避免并发反复冲突同一用户写围栏。

    只覆盖事务，设备认证与其它账号仍可并行。跨进程正确性仍由 Mongo 事务保证；
    等待者和持有者均离开后弱引用自动清除，取消不会遗留锁。
    """
    if user_id in _SYSTEM_RESOURCE_WRITERS:
        yield
        return
    locks = getattr(repo, "_creation_locks", None)
    if locks is None:
        locks = repo._creation_locks = WeakValueDictionary()
    # 仓储仅供本事件循环使用，读取至持有强引用之间没有挂起点。
    lock = locks.setdefault(user_id, asyncio.Lock())
    try:
        async with asyncio.timeout(10):
            await lock.acquire()
    except TimeoutError as error:
        raise HTTPException(503, "当前账号创建请求繁忙，请使用相同幂等键重试") from error
    try:
        yield
    finally:
        lock.release()
