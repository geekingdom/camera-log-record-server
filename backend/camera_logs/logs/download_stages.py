"""固定下载源后逐包核验，按实际处理字节分阶段更新进度。"""

import asyncio
import gzip
import logging
import tarfile
import zlib
from collections import defaultdict
from contextlib import asynccontextmanager
from contextvars import ContextVar

from camera_logs.logs.archive_access import read_limiter

_counter = ContextVar("download_stage_bytes", default=None)


def processed(size: int) -> None:
    """线程仅更新本次作业的内存计数，禁止在文件线程直接操作异步数据库。"""
    counter = _counter.get()
    if counter is not None:
        counter[0] += size


@asynccontextmanager
async def stage(progress, low, high, total):
    """文件线程经 to_thread 继承计数器，长操作最多每秒报告一次，阶段结束立即推进。"""
    if progress is None:
        yield
        return
    await progress.publish(low)
    counter = [0]
    token = _counter.set(counter)

    async def sample():
        while True:
            await asyncio.sleep(1)
            value = low + (high - low) * counter[0] // max(1, total)
            try:
                await progress.publish(min(high - 1, value))
            except Exception:
                logging.getLogger(__name__).warning("下载进度暂时无法更新", exc_info=True)

    reporter = asyncio.create_task(sample())
    try:
        yield
    finally:
        _counter.reset(token)
        reporter.cancel()
        await asyncio.gather(reporter, return_exceptions=True)
    await progress.publish(high)


class _MeteredArchive:
    """对压缩输入计费，顺序读取时只保留一个文件句柄。"""

    def __init__(self, reader):
        self.reader = reader

    def read(self, size):
        data = self.reader.read(size)
        if data:
            read_limiter.consume(len(data))
            processed(len(data))
        return data


def inspect_pinned_sources(sources):
    """每个固定 inode 只扫描一次。保留选中成员的偏移，重组时不再逐片扫到包尾。"""
    groups = defaultdict(list)
    for source in sources:
        groups[source[2]].append(source)
    errors = []
    for path, group in groups.items():
        wanted = {file.get("archiveMember") for _, file, _, _ in group}
        members = {}
        first = None
        complete = True
        order = []
        try:
            with (path.open("rb") as reader,
                  gzip.GzipFile(fileobj=_MeteredArchive(reader), mode="rb") as uncompressed,
                  tarfile.open(fileobj=uncompressed, mode="r|", bufsize=128 * 1024) as archive):
                for member in archive:
                    if member.name not in wanted or member.name in members or not member.isfile():
                        complete = False
                    if member.name.endswith(".log"):
                        first = first or member
                        if member.name in wanted:
                            members[member.name] = member
                            order.append(member.name)
                # tar 结束块可能早于 gzip 尾部，读完以核对 CRC 并拒绝截断的压缩输入。
                while uncompressed.read(128 * 1024):
                    pass
        except (OSError, EOFError, tarfile.TarError, zlib.error) as error:
            errors.extend((frozen, error) for frozen, *_ in group)
            continue
        for frozen, file, _, _ in group:
            name = file.get("archiveMember")
            member = members.get(name) if name else first
            if member is None or not member.isfile():
                errors.append((frozen, FileNotFoundError(name or path.name)))
            elif int(frozen.get("bytes", member.size)) > member.size:
                errors.append((frozen, OSError("日志字节数小于冻结水位")))
            else:
                file["_downloadMember"] = member
                file["_downloadComplete"] = (complete and len(members) == len(group)
                                             and member.size == frozen.get("bytes"))
                file["_downloadOrder"] = order
    return errors
