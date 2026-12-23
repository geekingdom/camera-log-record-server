"""节点侧的受限导出和字面关键词搜索作业。

文件只在鉴权后的节点内解析，跨节点通过内部接口流式取回；当前小时按创建
作业时冻结的水位截取。并发数、读带宽及产物大小受限，失败和取消持久化回报。
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tarfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any

import httpx

from camera_logs.logs.archive_access import (
    LimitedReader,
    copy_limited,
    gzip_header_has_filename,
    read_limiter,
    snapshot,
)
from camera_logs.logs.download_availability import artifact_retention
from camera_logs.logs.download_stages import check_hours, processed, stage
from camera_logs.logs.export_locks import ExportLock
from camera_logs.logs.export_output import write_zip
from camera_logs.logs.export_writer import (  # noqa: F401 - 保留既有 writer helper 导入路径。
    _begin_download_output,
    _close_download_output,
    _writer_filter,
)
from camera_logs.logs.hour_download import (
    Source,
    SourceReadError,
    hour_export_name,
    pin_hour_sources,
    pin_rebuild_index,
    reusable_hour_archive,
    write_hour_archive,
)
from camera_logs.logs.job_completion import complete_job
from camera_logs.logs.job_threads import job_thread
from camera_logs.logs.naming import safe_filename_component
from camera_logs.logs.remote_hour import fetch_complete_hour
from camera_logs.logs.search_archives import ReadyArchiveGroup
from camera_logs.logs.search_candidates import search_candidates
from camera_logs.logs.search_results import publish_search_results
from camera_logs.logs.search_stream import StreamSearch, index_entries
from camera_logs.logs.segment_size import DEFAULT_LOG_SEGMENT_MIB, MIB, configured_log_segment_bytes
from camera_logs.logs.time_range import TimeRangeScan
from camera_logs.logs.work_directories import download_roots

OUTPUT_LIMIT = 20_000_000_000
TEMP_LIMIT = 100_000_000_000
SEARCH_SNAPSHOT_LIMIT = 20_000_000_000
SEARCH_RESULTS_TEXT_LIMIT = 8 * 1024 * 1024
SEARCH_RESULT_PUBLISH_SECONDS = 1
_jobs = asyncio.Semaphore(2)
_temp_reservation_lock = asyncio.Lock()
_temp_reservations: dict[str, int] = {}
_log = logging.getLogger(__name__)


def _unavailable_source(frozen: dict[str, Any], error: BaseException) -> dict[str, Any]:
    """执行期读取故障只输出可恢复的公开原因，避免泄漏路径或内部认证信息。"""
    if isinstance(error, httpx.TimeoutException): reason, message = "NODE_TIMEOUT", "采集节点读取超时。"
    elif isinstance(error, httpx.HTTPStatusError):
        reason, message = (("NODE_UNAUTHORIZED", "采集节点拒绝读取。") if error.response.status_code in (401, 403)
                           else ("SOURCE_NOT_FOUND", "归档源文件不存在。") if error.response.status_code == 404
                           else ("NODE_UNAVAILABLE", "采集节点文件暂不可用。"))
    elif isinstance(error, FileNotFoundError): reason, message = "SOURCE_NOT_FOUND", "归档源文件不存在或已清理。"
    elif isinstance(error, (tarfile.TarError, ValueError)): reason, message = "SOURCE_CORRUPT", "归档源文件损坏或校验失败。"
    else: reason, message = "SOURCE_READ_FAILED", "归档源文件读取失败。"
    return {"nodeId": frozen.get("nodeId"), "hour": frozen.get("hour"), "fileId": frozen.get("id"), "reason": reason, "message": message}


def _record_unavailable(unavailable: list[dict[str, Any]], frozen: dict[str, Any], error: BaseException) -> None:
    """同一冻结文件的预检和执行期故障只保留首个安全明细，避免重复提示。"""
    item = _unavailable_source(frozen, error)
    if item.get("fileId") is None or not any(existing.get("fileId") == item["fileId"] for existing in unavailable):
        unavailable.append(item)


def _root(repo: Any) -> Path:
    return Path(repo.settings.log_root).resolve()


def _contained(repo: Any, path: str | Path) -> Path:
    """规范化后验证路径归属，拒绝越过本节点日志根目录的文件访问。"""
    candidate = Path(path)
    candidate = candidate.resolve() if candidate.is_absolute() else (_root(repo) / candidate).resolve()
    if candidate != _root(repo) and _root(repo) not in candidate.parents:
        raise ValueError("file path is outside LOG_ROOT")
    return candidate


def _file_path(repo: Any, file: dict[str, Any]) -> Path:
    return _contained(repo, file.get("path") or file.get("rawPath") or "")


async def _file_doc(repo: Any, snapshot: dict[str, Any]) -> dict[str, Any]:
    current = await repo.db.files.find_one({"id": snapshot["id"]})
    if not current or current.get("status") not in ("OPEN", "READY"):
        raise FileNotFoundError(snapshot["id"])
    return current


async def _remote_archive(repo: Any, file: dict[str, Any], frozen: dict[str, Any], target: Path, include_index: bool = False, max_output_bytes: int | None = None) -> Path:
    """跨节点取回冻结快照，并限制读取速率和临时文件大小。"""
    node = await repo.get("nodes", file["nodeId"])
    params = {"includeIndex": "true"} if include_index else {}
    if frozen.get("status") != "READY":
        params["bytes"] = frozen.get("bytes", file.get("bytes", 0))
    written = 0
    async with httpx.AsyncClient(timeout=120) as client, client.stream("GET", node["url"] + f"/internal/archive/{file['id']}", params=params, headers={"Authorization": "Bearer " + repo.settings.internal_token}) as response:
        response.raise_for_status()
        with target.open("wb") as output:
            async for chunk in response.aiter_bytes(1024 * 1024):
                written += len(chunk)
                if written > (TEMP_LIMIT if max_output_bytes is None else max_output_bytes):
                    raise ValueError("snapshot storage limit exceeded")
                await asyncio.to_thread(read_limiter.consume, len(chunk))
                output.write(chunk)
    return target


def _archive_name(file: dict[str, Any], fallback_id: str, *, use_path: bool = True) -> str:
    """从文件元数据或当前路径取得可读归档名，旧目录记录回退到 file ID。"""
    metadata_name = file.get("archiveName") or file.get("rawFileName")
    if metadata_name:
        name = str(metadata_name)
    else:
        path = (file.get("path") or file.get("rawPath")) if use_path else None
        name = Path(str(path)).name if path else f"{fallback_id}.tar.gz"
    if name in {"", ".", ".."}:
        name = f"{fallback_id}.tar.gz"
    stem = name.removesuffix(".tar.gz").removesuffix(".log")
    return safe_filename_component(stem, max_utf8_bytes=180, fallback=fallback_id) + ".tar.gz"


def _unique_scratch_name(name: str, used: set[str]) -> str:
    """保留可读 basename，并为同一作业内的快照冲突追加稳定序号。"""
    suffix = "".join(Path(name).suffixes)
    stem = name.removesuffix(suffix)
    candidate, number = name, 2
    while candidate in used:
        candidate = f"{stem}-{number}{suffix}"
        number += 1
    used.add(candidate)
    return candidate


def _directory_size(path: Path) -> int:
    """统计临时根目录中现有常规文件字节数，忽略并发删除造成的竞态。"""
    if not path.exists():
        return 0
    total = 0
    for child in path.rglob("*"):
        try:
            if child.is_file():
                total += child.stat().st_size
        except FileNotFoundError:
            continue
    return total


async def _reserve_temp(repo: Any, job_id: str, estimate: int) -> None:
    """在创建作业临时目录前保留节点级空间，避免并发导出同时越过配额。"""
    _, temporary_root = download_roots(repo.settings)
    # 纯文件辅助与旧测试不持有数据库；正式 Worker Repo 才有实时下载盘准入快照。
    database = getattr(repo, "db", None)
    node = (await database.nodes.find_one({"id": repo.settings.node_id}, {"storageAdmission": 1})) if database is not None else {}
    node = node or {}
    if (node.get("storageAdmission") or {}).get("downloadBlocked"):
        # 下载盘满只拒绝新的下载；绝不能通过节点总 accepting 干扰已有采集连接。
        raise ValueError("node download storage admission is blocked")
    async with _temp_reservation_lock:
        existing = await asyncio.to_thread(_directory_size, temporary_root)
        if existing + sum(_temp_reservations.values()) + estimate > TEMP_LIMIT:
            raise ValueError("node temporary export storage limit exceeded")
        _temp_reservations[job_id] = estimate


async def _release_temp(job_id: str) -> None:
    """文件线程和清理均结束后，在事件循环内无等待地释放配额。

    准入锁用于串行化扫描和新增预留；删除只降低用量，不会造成超额准入，
    因此不能再等待该锁，让第二次取消绕过已完成作业的配额释放。
    """
    _temp_reservations.pop(job_id, None)


async def _archive(
    repo: Any,
    frozen: dict[str, Any],
    scratch: Path,
    scratch_name: str | None = None,
    include_index: bool = False,
    max_output_bytes: int | None = None,
    *, resolved_file: dict[str, Any] | None = None,
) -> tuple[Path, bool]:
    """查找已封存归档或建立固定水位快照，返回路径及是否为临时文件。"""
    file = resolved_file if resolved_file is not None else await _file_doc(repo, frozen)
    local = file.get("nodeId") == repo.settings.node_id
    target = scratch / (scratch_name or _archive_name(file, str(file["id"]), use_path=local))
    try:
        if not local:
            if include_index or max_output_bytes is not None:
                await _remote_archive(repo, file, frozen, target, include_index, max_output_bytes)
            else:
                await _remote_archive(repo, file, frozen, target)
            return target, True
        path = _file_path(repo, file)
        # 具有明确成员的已发布包在固定后统一校验，避免逐片解压头部。
        if frozen.get("status") == "READY" and not include_index and (
            (file.get("archiveMember") and path.name.endswith(".tar.gz")) or await job_thread(tarfile.is_tarfile, path)
        ):
            return path, False
        index = _contained(repo, file["indexPath"]) if file.get("indexPath") else None
        await job_thread(snapshot, path, target, int(frozen.get("bytes", file.get("bytes", 0))), index, file["id"], file.get("archiveMember"), include_index, max_output_bytes=max_output_bytes)
        return target, True
    except BaseException:
        # job_thread 已等待快照写入退出，失败文件不应跨到下一个允许缺片的尝试。
        await job_thread(target.unlink, missing_ok=True)
        raise


async def _cancelled(repo: Any, identifier: str) -> bool:
    current = await repo.db.jobs.find_one({"id": identifier}, {"status": 1})
    return bool(current and current.get("status") == "CANCELLED")


def _expired(job: dict[str, Any]) -> bool:
    value = job.get("executionExpiresAt", job.get("expiresAt"))
    if value is None:
        return False
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return stamp.astimezone(UTC) <= datetime.now(UTC)


class JobProgress:
    """按冻结片段推进作业进度，避免高频扫描或复制逐块写入数据库。

    下载来源收集仅计前20%，其余由校验、重组和输出分阶段推进。检索运行中最大
    只报告 99，最终的 100 与 SUCCEEDED 在同一次条件更新中提交，失败和取消
    因而不会被错误地显示为完成。
    """

    def __init__(self, repo: Any, job: dict[str, Any]) -> None:
        self.repo, self.job = repo, job
        files = job.get("files", [])
        weights = [max(0, int(file.get("bytes", 0))) for file in files]
        self.weights = weights if sum(weights) else [1] * len(files)
        self.total = sum(self.weights)
        self.completed = self.position = 0
        self.persisted = int(job.get("progress", 0))

    async def advance(self) -> None:
        """在一个冻结片段已处理后更新，百分点未变化时不额外落库。"""
        if self.position >= len(self.weights) or self.total <= 0:
            return
        self.completed += self.weights[self.position]
        self.position += 1
        ceiling, fraction = (20, 20) if self.job.get("kind") == "DOWNLOAD" else (99, 100)
        await self.publish(min(ceiling, self.completed * fraction // self.total))

    async def publish(self, candidate: int) -> None:
        """通过原执行令牌和租约发布单调进度，100 只由成功终态提交。"""
        if candidate <= self.persisted:
            return
        query = {"id": self.job["id"], "status": "RUNNING"}
        if self.job.get("executionToken"):
            query.update(executionToken=self.job["executionToken"], nodeId=self.job["nodeId"],
                         leaseUntil={"$gt": datetime.now(UTC)})
        else:
            query["executionToken"] = {"$exists": False}
        changed = await self.repo.db.jobs.update_one(
            query,
            {"$max": {"progress": candidate}},
        )
        if changed.modified_count:
            self.persisted = candidate


class SearchResultPublisher:
    """按成员检查点发布搜索前缀，首项立即可见并限制高频大文档覆写。"""

    def __init__(self, repo: Any, job: dict[str, Any]) -> None:
        self.repo, self.job = repo, job
        self.count, self.published_at = 0, 0.0

    async def publish(self, results: list[dict[str, Any]], *, force: bool = False) -> None:
        """新结果首项立即写入，其余至少相隔一秒；丢失归属后不再继续扫描。"""
        if len(results) == self.count:
            return
        current = monotonic()
        if not force and self.count and current - self.published_at < SEARCH_RESULT_PUBLISH_SECONDS:
            return
        if not await publish_search_results(self.repo, self.job, results):
            if await _cancelled(self.repo, self.job["id"]):
                raise asyncio.CancelledError()
            raise RuntimeError("execution ownership lost while publishing search results")
        self.count, self.published_at = len(results), current


async def _download(repo: Any, job: dict[str, Any]) -> dict[str, Any]:
    """按小时重组用户下载；用户包只包含日志 tar，不包含索引或清单。"""
    exports, temporary_root = (path.resolve() for path in download_roots(repo.settings))
    scratch = temporary_root / job["id"]
    output = exports / job["id"]
    sources: list[Source] = []
    unavailable: list[dict[str, Any]] = list(job.get("unavailableSources") or [])
    progress: JobProgress | None = job.get("_progress")
    segment_bytes = await configured_log_segment_bytes(repo)
    await _reserve_temp(repo, job["id"], OUTPUT_LIMIT * 2)
    try:
        await job_thread(scratch.mkdir, parents=True, exist_ok=True)
        scratch_names: set[str] = set()
        snapshot_bytes = 0
        current = {}
        remote_groups = {}
        remote_verified = {}
        for item in job["files"]:
            if item.get("hour"):
                remote_groups.setdefault(str(item["hour"]), []).append(item)
        for position, frozen in enumerate(job["files"]):
            if position % 128 == 0:
                # 批量读取最新目录，仍按原冻结顺序处理。一次只保留有限批次。
                batch = job["files"][position:position + 128]
                query = {"id": {"$in": [item["id"] for item in batch]}, "status": {"$in": ["OPEN", "READY"]}}
                current = {row["id"]: row async for row in repo.db.files.find(query)}
            if await _cancelled(repo, job["id"]):
                raise asyncio.CancelledError()
            try:
                # 整小时来自同一远端时，优先让来源节点核对有序清单。认证失败、
                # 旧版本或部分选择不会直接发布原包，仍走原有逐片错误归因流程。
                hour = str(frozen.get("hour"))
                group = remote_groups.pop(hour, None)
                if group and frozen.get("nodeId") and frozen["nodeId"] != repo.settings.node_id:
                    target = scratch / "remote-hours" / f"{position}.tar.gz"
                    if await fetch_complete_hour(repo, group, target, segment_bytes, OUTPUT_LIMIT - snapshot_bytes):
                        remote_verified[hour] = target
                        snapshot_bytes += target.stat().st_size
                if hour in remote_verified:
                    sources.append((frozen, frozen.copy(), remote_verified[hour], True))
                    continue
                file = current.get(frozen["id"])
                if file is None:
                    raise FileNotFoundError(frozen["id"])
                local = file.get("nodeId") == repo.settings.node_id
                scratch_name = _unique_scratch_name(
                    _archive_name(file, frozen["id"], use_path=local), scratch_names
                )
                # 远端和仍在写入的本地源必须把索引随冻结正文带回；本地 READY 包
                # 在必须重组时才固定旁路索引。
                include_index = not local or frozen.get("status") != "READY"
                path, temporary = await _archive(repo, frozen, scratch, scratch_name, include_index,
                                                 OUTPUT_LIMIT - snapshot_bytes, resolved_file=file)
                if temporary:
                    snapshot_bytes += path.stat().st_size
                sources.append((frozen, file, path, temporary))
            except Exception as error:  # noqa: BLE001 - partial export must retain safe per-source cause.
                _log.warning("导出源不可用 jobId=%s fileId=%s error=%s", job["id"], frozen.get("id"), type(error).__name__)
                _record_unavailable(unavailable, frozen, error)
            finally:
                if progress is not None:
                    await progress.advance()
        if not sources:
            if unavailable:
                await repo.db.jobs.update_one({"id": job["id"]}, {"$set": {"unavailableSources": unavailable}})
            raise FileNotFoundError("no selected archives are available")
        if unavailable and not job.get("allowPartial", False):
            await repo.db.jobs.update_one({"id": job["id"]}, {"$set": {"unavailableSources": unavailable}})
            raise FileNotFoundError("selected archive is unavailable")
        collected_at = monotonic()
        _log.info("下载固定来源开始 jobId=%s nodeId=%s fragments=%s archives=%s remoteHours=%s readMiBps=%.1f",
                  job["id"], repo.settings.node_id, len(sources), len({s[2] for s in sources}),
                  len(remote_verified), read_limiter.rate / MIB)
        checked = sources.copy()
        pin_attempt = 0
        # 固定按共享路径去重计量，跨盘复制时也可见进度。
        pin_bytes = sum({path: file.get("archiveBytes") or frozen.get("bytes") or 0
                         for frozen, file, path, temporary in sources if not temporary}.values())
        async with stage(progress, 20, 25, pin_bytes):
            while True:
                pinned_directory = scratch / f"pinned-{pin_attempt}"
                try:
                    sources = await job_thread(
                        pin_hour_sources,
                        checked, pinned_directory, max_source_bytes=OUTPUT_LIMIT, defer_indexes=True,
                    )
                    break
                except SourceReadError as error:
                    # 失败固定可能已经跨文件系统复制了大来源；只回收本作业当前尝试，
                    # 不能等到整个作业 finally 才释放该份重复占用。
                    if await job_thread(pinned_directory.exists):
                        await job_thread(shutil.rmtree, pinned_directory)
                    broken = next((source for source in checked if str(source[0]["id"]) == error.file_id), None)
                    if broken is None:
                        raise
                    _record_unavailable(unavailable, broken[0], error.cause)
                    if not job.get("allowPartial", False):
                        await repo.db.jobs.update_one({"id": job["id"]}, {"$set": {"unavailableSources": unavailable}})
                        raise FileNotFoundError("selected archive is unavailable") from error
                    checked.remove(broken)
                    if not checked:
                        await repo.db.jobs.update_one({"id": job["id"]}, {"$set": {"unavailableSources": unavailable}})
                        raise FileNotFoundError("no selected archives are available") from error
                    pin_attempt += 1
        pinned_at = monotonic()
        source_bytes = sum(path.stat().st_size for path in {item[2] for item in sources})
        _log.info("下载固定来源完成 jobId=%s pinMs=%d pinnedBytes=%d copiedArchives=%d snapshots=%d retries=%d",
                  job["id"], (pinned_at - collected_at) * 1000, source_bytes,
                  len({s[2] for s in sources if s[1].get("_downloadCopyVersions")}),
                  len({s[2] for s in sources if s[3] and s[2] not in remote_verified.values()}), pin_attempt)
        if source_bytes > OUTPUT_LIMIT:
            raise ValueError("export output exceeds 20GB limit")
        async with stage(progress, 25, 30, source_bytes):
            # 只有本次作业内部已校验的远端临时路径可跳过扫描，不能采信数据库中的标志。
            remote_paths = set(remote_verified.values())
            pending = [source for source in sources if source[2] not in remote_paths]
            errors, verified = await job_thread(check_hours, pending, segment_bytes)
            verified.update(remote_verified)
        verified_at = monotonic()
        _log.info("下载校验完成 jobId=%s verifyMs=%d verifiedHours=%d failedFragments=%d",
                  job["id"], (verified_at - pinned_at) * 1000, len(verified), len(errors))
        if errors:
            for frozen, error in errors:
                _record_unavailable(unavailable, frozen, error)
            broken_ids = {frozen["id"] for frozen, _ in errors}
            sources = [source for source in sources if source[0]["id"] not in broken_ids]
            if not sources or not job.get("allowPartial", False):
                await repo.db.jobs.update_one({"id": job["id"]}, {"$set": {"unavailableSources": unavailable}})
                raise FileNotFoundError("selected archive is unavailable")
        by_hour: dict[str, list[Source]] = {}
        for source in sources:
            by_hour.setdefault(str(source[0].get("hour") or source[1].get("hour") or "unknown-hour"), []).append(source)
        hourly: list[tuple[Path, str]] = []
        written_sources: list[Source] = []
        hourly_bytes = 0
        reused = 0
        raw_bytes = sum(int(source[0].get("bytes", 0)) for source in sources)
        async with stage(progress, 30, 85, raw_bytes):
            for hour, members in sorted(by_hour.items()):
                if await _cancelled(repo, job["id"]):
                    raise asyncio.CancelledError()
                filename = hour_export_name(job, hour)
                # 十 MiB 是历史默认，保持既有一参调用以兼容同进程诊断/验证替身；
                # 非默认平台值才要求复用校验同时验证成员大小上限。
                reusable = verified.get(hour) or await job_thread(
                    reusable_hour_archive, members,
                    **({} if segment_bytes == DEFAULT_LOG_SEGMENT_MIB * MIB else {"max_member_bytes": segment_bytes}),
                )
                if reusable is not None and not await job_thread(gzip_header_has_filename, reusable):
                    reused += 1
                    hourly_bytes += reusable.stat().st_size
                    if hourly_bytes > OUTPUT_LIMIT:
                        raise ValueError("export output exceeds 20GB limit")
                    hourly.append((reusable, filename))
                    processed(sum(int(source[0].get("bytes", 0)) for source in members))
                    written_sources.extend(members)
                    continue
                # 远端/冻结快照按原归档名落入 scratch；该名字与用户小时包名相同。
                # 重组产物必须使用独立目录，不能在打开输出时截断仍待读取的源 tar。
                for _, file, path, temporary in members:
                    if not temporary:
                        source_bytes = await job_thread(pin_rebuild_index, file, path, source_bytes, OUTPUT_LIMIT)
                hourly_path = scratch / "rebuilt" / filename
                members_to_write = members
                while True:
                    try:
                        await job_thread(write_hour_archive, hourly_path, members_to_write,
                                         task_name=job.get("taskName") or job.get("taskId"),
                                         device_ip=job.get("taskIp"), max_output_bytes=OUTPUT_LIMIT - hourly_bytes,
                                         max_member_bytes=segment_bytes)
                        break
                    except SourceReadError as error:
                        source_ids = [str(frozen.get("id")) for frozen, _file, _path, _temporary in members_to_write]
                        _log.warning("小时归档来源读取失败 jobId=%s hour=%s sourceFileIds=%s sourceCount=%s error=%s",
                                     job["id"], hour, source_ids[:8], len(source_ids), type(error.cause).__name__)
                        broken = next((member for member in members_to_write if str(member[0]["id"]) == error.file_id), None)
                        if broken is None:
                            raise
                        _record_unavailable(unavailable, broken[0], error.cause)
                        await job_thread(hourly_path.unlink, missing_ok=True)
                        if not job.get("allowPartial", False):
                            await repo.db.jobs.update_one({"id": job["id"]}, {"$set": {"unavailableSources": unavailable}})
                            raise FileNotFoundError("selected archive is unavailable") from error
                        members_to_write = [member for member in members_to_write if member is not broken]
                        if not members_to_write:
                            break
                    except Exception:
                        # 输出、压缩或容量异常不可归属为某个输入源，也绝不能触发部分重试。
                        source_ids = [str(frozen.get("id")) for frozen, _file, _path, _temporary in members_to_write]
                        _log.exception("hour archive rebuild failed jobId=%s hour=%s sourceFileIds=%s sourceCount=%s",
                                       job["id"], hour, source_ids[:8], len(source_ids))
                        raise
                if not members_to_write:
                    continue
                hourly_bytes += hourly_path.stat().st_size
                hourly.append((hourly_path, filename))
                written_sources.extend(members_to_write)
        if not hourly:
            await repo.db.jobs.update_one({"id": job["id"]}, {"$set": {"unavailableSources": unavailable}})
            raise FileNotFoundError("no selected archives are available")
        await job_thread(output.mkdir, parents=True, exist_ok=True)
        result_path: Path
        prepared_at = monotonic()
        async with stage(progress, 85, 98, hourly_bytes):
            if len(hourly) == 1:
                source, filename = hourly[0]
                result_path = output / filename
                try:
                    await job_thread(os.link, source, result_path)
                    size = result_path.stat().st_size
                except OSError:
                    size = await job_thread(copy_limited, source, result_path, max_output_bytes=OUTPUT_LIMIT, on_chunk=processed)
            else:
                task_component = safe_filename_component(str(job.get("taskName") or job.get("taskId") or job["id"]), fallback=job["id"])
                filename = f"{task_component}-hours.zip"
                destination = output / filename
                size = await job_thread(write_zip, destination, hourly, OUTPUT_LIMIT)
                result_path = destination
        if size > OUTPUT_LIMIT:
            raise ValueError("export output exceeds 20GB limit")
        _log.info("下载制品完成 jobId=%s reusedHours=%d rebuiltHours=%d prepareMs=%d publishMs=%d outputBytes=%d",
                  job["id"], reused, len(hourly) - reused, (prepared_at - verified_at) * 1000,
                  (monotonic() - prepared_at) * 1000, size)
        return {"resultPath": str(result_path), "filename": filename,
                "missing": [item["fileId"] for item in unavailable if item.get("fileId") is not None],
                "partialExport": bool(unavailable), "unavailableSources": unavailable or None, "bytes": size,
                "artifactLogSegments": _artifact_log_segments(written_sources), "artifactLogSegmentCount": len(written_sources)}
    except BaseException:
        await job_thread(shutil.rmtree, output, True)
        raise
    finally:
        try:
            await job_thread(shutil.rmtree, scratch, True)
        finally:
            await _release_temp(job["id"])


def _artifact_log_segments(sources: list[Source]) -> list[dict[str, object]]:
    """从已写入制品的冻结来源逐项保留时间，禁止将不连续分卷合并为连续范围。"""
    return [{
        "fileId": str(frozen["id"]),
        "hour": str(frozen.get("hour") or file.get("hour") or ""),
        "firstReceivedAt": frozen.get("firstReceivedAt"),
        "lastReceivedAt": frozen.get("lastReceivedAt"),
    } for frozen, file, _path, _temporary in sources]


def _scan_archive(path: Path, scanner: StreamSearch, file: dict, cancelled, archive_member: str | None = None):
    """按旁路索引关联接收时间，流式扫描解压后的日志正文。"""
    if path.suffix == ".log":
        with path.open("rb") as raw:
            yield from scanner.scan(LimitedReader(raw, path.stat().st_size), [], file, cancelled)
        return
    # 正文和索引交替读取不能共享 gzip 游标，否则补读索引会反复回扫整个正文。
    with tarfile.open(path, "r:gz") as archive, tarfile.open(path, "r:gz") as index_archive:
        try:
            raw = archive.getmember(archive_member) if archive_member else next((item for item in archive.getmembers() if item.name.endswith(".log")), None)
        except KeyError:
            raw = None
        index = next((item for item in archive.getmembers() if item.name.endswith(".index.jsonl")), None)
        if raw is None or not raw.name.endswith(".log"):
            raise FileNotFoundError(archive_member or path.name)
        entries = index_entries(LimitedReader(index_archive.extractfile(index), index.size), cancelled) if index else []
        stream = archive.extractfile(raw)
        if stream:
            yield from scanner.scan(LimitedReader(stream, raw.size), entries, file, cancelled)


def _search_archive(path: Path, needle: bytes, start: datetime, end: datetime, cancelled, archive_member: str | None = None):
    """单归档扫描入口，保留偏移与文本的调用合同。"""
    scanner = StreamSearch(needle, start, end)
    for result in _scan_archive(path, scanner, {}, cancelled, archive_member):
        yield result["offset"], result["text"]
    for result in scanner.finish():
        yield result["offset"], result["text"]


def _search_limited(path: Path, scanner: StreamSearch, file: dict, limit: int, text_limit: int,
                    cancelled, archive_member: str | None = None):
    """在线程内限制结果正文，避免单文件先累积大结果集再交给事件循环。"""
    results, text_bytes = [], 0
    for result in _scan_archive(path, scanner, file, cancelled, archive_member):
        size = len(result.get("text", "").encode("utf-8"))
        if text_bytes + size > text_limit:
            return results, text_bytes, True
        results.append(result)
        text_bytes += size
        if len(results) >= limit:
            return results, text_bytes, True
    return results, text_bytes, False


def _finish_search_limited(scanner: StreamSearch, limit: int, text_limit: int):
    """提交最后一行时同样在线程内执行条数和正文预算限制。"""
    results, text_bytes = [], 0
    for result in scanner.finish():
        size = len(result["text"].encode("utf-8"))
        if text_bytes + size > text_limit:
            return results, text_bytes, True
        results.append(result)
        text_bytes += size
        if len(results) >= limit:
            return results, text_bytes, True
    return results, text_bytes, False


async def _ready_archive_group(repo: Any, frozen_files: list[dict[str, Any]], position: int,
                               first_file: dict[str, Any]):
    """取得连续的同包 READY 成员；任何不完整旁路索引均回退到单文件快照流程。"""
    first = frozen_files[position]
    if first.get("status") != "READY" or first_file.get("nodeId") != repo.settings.node_id:
        return []
    path = _file_path(repo, first_file)
    if path.suffixes[-2:] != [".tar", ".gz"] or not first_file.get("archiveMember"):
        return []
    try:
        index = _contained(repo, first_file["indexPath"])
    except (KeyError, ValueError):
        return []
    if not index.is_file():
        return []
    if first_file.get("archiveMember") != first.get("archiveMember") or int(first_file.get("bytes", -1)) != int(first.get("bytes", -2)):
        return []
    group = [(first, index)]
    for candidate in frozen_files[position + 1:]:
        if candidate.get("status") != "READY":
            break
        file = await _file_doc(repo, candidate)
        if file.get("nodeId") != repo.settings.node_id or not file.get("archiveMember"):
            break
        try:
            candidate_path = _file_path(repo, file)
            candidate_index = _contained(repo, file["indexPath"])
        except (KeyError, ValueError):
            break
        if (candidate_path != path or not candidate_index.is_file()
                or file.get("archiveMember") != candidate.get("archiveMember")
                or int(file.get("bytes", -1)) != int(candidate.get("bytes", -2))):
            break
        group.append((candidate, candidate_index))
    return group


async def _search(repo: Any, job: dict[str, Any]) -> dict[str, Any]:
    """搜索最多返回一千项，记录截断标识并始终清理本作业临时目录。"""
    needle = job.get("keyword", "").encode()
    start = datetime.fromisoformat(job["start"])
    end = datetime.fromisoformat(job["end"])
    scanner = StreamSearch(needle, start, end) if needle else TimeRangeScan(start, end)
    results, truncated, result_text_bytes = [], False, 0
    progress: JobProgress | None = job.get("_progress")
    publisher = SearchResultPublisher(repo, job)
    scratch, stopped = download_roots(repo.settings)[1] / job["id"], threading.Event()
    # 每次只保留一个快照；以实际写入上限预留，不能把正文大小当作含索引压缩包上限。
    await _reserve_temp(repo, job["id"], SEARCH_SNAPSHOT_LIMIT)
    try:
        await job_thread(scratch.mkdir, parents=True, exist_ok=True)
        candidate_ids = await search_candidates(repo, job["files"], job.get("keyword", ""),
                                               cancelled=lambda: _cancelled(repo, job["id"]))
        position = 0
        while position < len(job["files"]):
            frozen = job["files"][position]
            if await _cancelled(repo, job["id"]):
                stopped.set()
                raise asyncio.CancelledError()
            if frozen["id"] not in candidate_ids:
                if progress is not None:
                    await progress.advance()
                position += 1
                continue
            file = await _file_doc(repo, frozen)
            # 分组只包含连续候选；跳过部分不能令扫描器误拼接不相邻的日志。
            end = position + 1
            while end < len(job["files"]) and job["files"][end]["id"] in candidate_ids:
                end += 1
            group = await _ready_archive_group(repo, job["files"][:end], position, file)
            if group:
                archive_group = ReadyArchiveGroup(_file_path(repo, file), scanner, stopped.is_set)
                with ThreadPoolExecutor(max_workers=1, thread_name_prefix="log-search") as executor:
                    try:
                        await job_thread(archive_group.open, stop=stopped, executor=executor)
                        for member_frozen, index in group:
                            if await _cancelled(repo, job["id"]):
                                stopped.set()
                                raise asyncio.CancelledError()
                            matches, text_bytes, bounded = await job_thread(
                                archive_group.scan_member, member_frozen, index, 1000 - len(results),
                                SEARCH_RESULTS_TEXT_LIMIT - result_text_bytes, stopped.is_set,
                                stop=stopped, executor=executor,
                            )
                            results.extend(matches)
                            result_text_bytes += text_bytes
                            await publisher.publish(results)
                            if progress is not None:
                                await progress.advance()
                            position += 1
                            if bounded:
                                await publisher.publish(results, force=True)
                                return {"results": results, "resultCount": len(results), "truncated": True}
                    finally:
                        await job_thread(archive_group.close, executor=executor)
                continue
            path, temporary = await _archive(repo, frozen, scratch, include_index=True, max_output_bytes=SEARCH_SNAPSHOT_LIMIT)
            matches, text_bytes, bounded = await job_thread(
                _search_limited, path, scanner, frozen, 1000 - len(results),
                SEARCH_RESULTS_TEXT_LIMIT - result_text_bytes, stopped.is_set,
                file.get("archiveMember"), stop=stopped,
            )
            if temporary:
                await job_thread(path.unlink, missing_ok=True)
            if progress is not None:
                await progress.advance()
            results.extend(matches)
            result_text_bytes += text_bytes
            await publisher.publish(results)
            if bounded:
                await publisher.publish(results, force=True)
                return {"results": results, "resultCount": len(results), "truncated": True}
            position += 1
        if isinstance(scanner, StreamSearch):
            matches, text_bytes, bounded = await job_thread(
                _finish_search_limited, scanner, 1000 - len(results),
                SEARCH_RESULTS_TEXT_LIMIT - result_text_bytes, stop=stopped,
            )
            results.extend(matches)
            result_text_bytes += text_bytes
            await publisher.publish(results, force=True)
            if bounded:
                return {"results": results, "resultCount": len(results), "truncated": True}
        await publisher.publish(results, force=True)
        return {"results": results, "resultCount": len(results), "truncated": truncated}
    finally:
        stopped.set()
        try:
            await job_thread(shutil.rmtree, scratch, True)
        finally:
            await _release_temp(job["id"])


async def run_job(repo: Any, job: dict[str, Any]) -> dict[str, Any]:
    """执行与数据库收尾分阶段；仅在确认取消后清理本作业产物。"""
    async with _jobs:
        job["_progress"] = JobProgress(repo, job)
        writer_started = False
        try:
            try:
                if await _cancelled(repo, job["id"]):
                    return {"status": "CANCELLED"}
                if _expired(job):
                    update = {"status": "EXPIRED"}
                else:
                    if job["kind"] == "DOWNLOAD":
                        writer_lock = ExportLock(repo, job["id"])
                        if not await writer_lock.acquire(blocking=True):
                            raise RuntimeError("export writer lock unavailable")
                        try:
                            # 等待旧 writer 锁期间可能已被租约恢复；取得锁后必须重新 CAS，
                            # 不能让过期执行者继续创建或覆盖导出目录。
                            if not await _begin_download_output(repo, job):
                                update = {"status": "FAILED", "error": "EXECUTION_OWNERSHIP_LOST"}
                            else:
                                writer_started = True
                                result = await _download(repo, job)
                                result |= await artifact_retention(repo, datetime.now(UTC))
                        finally:
                            await writer_lock.close()
                        if not writer_started:
                            # complete_job 会返回取消或租约恢复后的实际终态；不能由旧执行者
                            # 直接返回失败而跳过可审计的 CAS 收尾。
                            raise RuntimeError("execution ownership lost before output write")
                    else:
                        result = await _search(repo, job)
                    update = result | {"status": "SUCCEEDED", "progress": 100}
            except asyncio.CancelledError:
                update = ({"status": "FAILED", "error": "WORKER_EXECUTION_LOST"}
                          if job.get("_execution_lost") else {"status": "CANCELLED"})
            except Exception as error:  # noqa: BLE001 - 所有执行异常记录原因并尝试原子收尾
                _log.exception("job failed id=%s kind=%s nodeId=%s",
                               job.get("id"), job.get("kind"), repo.settings.node_id)
                update = {"status": "FAILED", "error": type(error).__name__}
            if job["kind"] == "DOWNLOAD" and writer_started:
                # _download 的 finally 已等待每个文件线程和临时目录删除；这一步之后
                # 才允许维护器把失败、取消及过期目录列入回收候选。
                await _close_download_output(repo, job)
            update["completedAt"] = datetime.now(UTC)
            confirmed = await complete_job(repo, job, update)
            if confirmed["status"] in ("CANCELLED", "EXPIRED"):
                await job_thread(shutil.rmtree, download_roots(repo.settings)[0] / job["id"], True)
            return confirmed
        finally:
            job.pop("_progress", None)
