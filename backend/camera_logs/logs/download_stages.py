"""固定下载源后逐包核验，按实际处理字节分阶段更新进度。"""

import asyncio
import gzip
import hashlib
import logging
import re
import tarfile
import zlib
from collections import defaultdict
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path

from camera_logs.logs.archive_access import gzip_header_has_filename, read_limiter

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


def _catalog_only(members, segment_bytes):
    """老包缺旁路文件时只接受完整冻结的规范目录，仍须扫描实际成员并逐一验摘要。"""
    from camera_logs.logs.order import ordered_files
    from camera_logs.logs.remote_hour import complete_hour_fingerprint

    if any(temporary for _, _, _, temporary in members) or len({item[2] for item in members}) != 1:
        return None
    frozen = [item[0] for item in members]
    if not complete_hour_fingerprint(frozen, segment_bytes):
        return None
    paths = {item[1].get("path") for item in members}
    if len(paths) != 1 or not (canonical := next(iter(paths))):
        return None
    try:
        if Path(str(canonical) + ".metadata.json").exists():
            return None
    except OSError:
        return None
    for record, current, _, _ in members:
        if (current.get("status") != "READY"
                or any(record.get(key) != current.get(key) for key in ("archiveMember", "sha256", "bytes", "nodeId"))
                or not re.fullmatch(r'[^<>:"/\\|?*]+-\d{14}-\d{14}-part-\d{6}\.log', record["archiveMember"])):
            return None
    return ordered_files(frozen)


def inspect_pinned_sources(sources, *, catalog=None):
    """每个固定 inode 只扫描一次。保留选中成员的偏移，重组时不再逐片扫到包尾。"""
    groups = defaultdict(list)
    for source in sources:
        groups[source[2]].append(source)
    errors = []
    for path, group in groups.items():
        wanted = {file.get("archiveMember") for _, file, _, _ in group}
        members = {}
        digests = {}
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
                            if catalog and member.isfile():
                                with archive.extractfile(member) as payload:
                                    digests[member.name] = hashlib.file_digest(payload, "sha256").hexdigest()
                # tar 结束块可能早于 gzip 尾部，读完以核对 CRC 并拒绝截断的压缩输入。
                while tail := archive.fileobj.read(128 * 1024):
                    if tail.strip(b"\0"):
                        complete = False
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
            elif catalog and digests.get(name) != frozen["sha256"]:
                errors.append((frozen, OSError("历史归档成员与冻结摘要不一致")))
            else:
                file["_downloadMember"] = member
                file["_downloadComplete"] = (complete and len(members) == len(group)
                                             and member.size == frozen.get("bytes"))
                file["_downloadOrder"] = order
    return errors


def _verify_compressed(path, proof):
    """对比发布前已全文核验的同一压缩字节流，无需再次展开原文。"""
    size = proof["size"]
    if type(size) is not int or size != path.stat().st_size:
        raise OSError("小时归档压缩大小与发布记录不符")
    # 跨盘固定副本已在复制时计费并计算摘要，版本复核通过后无需再次读盘。
    if proof.get("copied"):
        if proof["copied"] != proof["digest"]:
            raise OSError("小时归档复制摘要与发布记录不符")
        processed(size)
        return
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            read_limiter.consume(len(chunk))
            digest.update(chunk)
            processed(len(chunk))
    if digest.hexdigest() != proof["digest"]:
        raise OSError("小时归档压缩摘要与发布记录不符")


def check_hours(sources, segment_bytes):
    """完整包按发布摘要验证。历史或混合来源保留一次流式扫描和成员级错误。"""
    from camera_logs.logs.hour_download import reusable_hour_archive

    hours = defaultdict(list)
    for source in sources:
        hours[str(source[0].get("hour") or source[1].get("hour") or "unknown-hour")].append(source)
    errors, verified = [], {}
    for hour, members in hours.items():
        proof = {}
        path = reusable_hour_archive(members, max_member_bytes=segment_bytes, proof=proof)
        if path and proof:
            try:
                if not gzip_header_has_filename(path):
                    _verify_compressed(path, proof)
                    verified[hour] = path
                    continue
            except (OSError, tarfile.TarError) as error:
                errors.extend((frozen, error) for frozen, *_ in members)
                continue
        catalog = _catalog_only(members, segment_bytes) if not path else None
        issues = inspect_pinned_sources(members, catalog=catalog)
        errors.extend(issues)
        if (catalog and not issues and all(item[1].get("_downloadComplete") for item in members)
                and members[0][1]["_downloadOrder"] == [row["archiveMember"] for row in catalog]
                and not gzip_header_has_filename(members[0][2])):
            verified[hour] = members[0][2]
    return errors, verified
