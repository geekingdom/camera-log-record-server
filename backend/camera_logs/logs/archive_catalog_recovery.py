"""独立于全文索引和历史校验的轻量目录对账，单项失败不饿死其它小时。"""

import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from camera_logs.logs.archive_receipts import (
    ArchiveIntegrityError,
    MetadataCorruptError,
    VerifiedArchive,
    acknowledge,
    load_verified,
    matches_verified,
    receipt_path,
    recovery_marker,
    verify_stable_archive,
)
from camera_logs.logs.job_threads import job_thread

logger = logging.getLogger(__name__)
BATCH_SIZE = 8
CATALOG_TIMEOUT_SECONDS = 5
RECOVERY_CONCURRENCY = 1
RECOVERY_BACKOFF_SECONDS = 5
RECOVERY_BACKOFF_MAX_SECONDS = 300
RECOVERY_MAX_ATTEMPTS = 8
RECOVERY_MAX_STATES = 128
RECOVERY_MAX_ROOTS = 8
TRANSIENT_LOG_SECONDS = 60
_cursor: dict[str, str] = {}
_recovery_tasks: dict[str, set[asyncio.Task]] = {}
_recovery_states: dict[str, dict[Path, '_RecoveryState']] = {}
_inflight: dict[str, set[Path]] = {}
_last_transient_log: dict[tuple[str, Path], float] = {}
_root_last_seen: dict[str, float] = {}
_ack_failure_log: dict[Path, float] = {}


@dataclass
class _RecoveryState:
    """单个 pending 的有界恢复状态；成功结果仅保留在进程内，重启后保守重验。"""

    marker: tuple
    attempts: int = 0
    next_retry: float = 0
    error: str | None = None
    verified: VerifiedArchive | None = None
    touched: float = 0


def _root_key(root: Path) -> str:
    key = str(root.resolve())
    _root_last_seen[key] = time.monotonic()
    if len(_root_last_seen) > RECOVERY_MAX_ROOTS:
        for stale, _stamp in sorted(_root_last_seen.items(), key=lambda item: item[1]):
            if stale == key or _recovery_tasks.get(stale):
                continue
            _root_last_seen.pop(stale, None)
            _cursor.pop(stale, None)
            _recovery_states.pop(stale, None)
            _inflight.pop(stale, None)
            for transient in [item for item in _last_transient_log if item[0] == stale]:
                _last_transient_log.pop(transient, None)
            break
    return key


def _error_code(error: Exception) -> str:
    if isinstance(error, FileNotFoundError):
        return 'ARCHIVE_INPUT_UNAVAILABLE'
    if isinstance(error, MetadataCorruptError):
        return 'METADATA_CORRUPT'
    if isinstance(error, ArchiveIntegrityError):
        return 'ARCHIVE_INTEGRITY_FAILED'
    return 'RECEIPT_CORRUPT'


def recovery_snapshot(root: Path, receipts) -> dict[str, int | str | None]:
    """仅呈现当前扫描到的 pending 的受阻恢复，成功、消失或替换项不滞留诊断。"""
    key = _root_key(root)
    targets = {Path(str(path).removesuffix('.catalog.pending.json')).resolve() for path in receipts}
    states = _recovery_states.get(key, {})
    for target in set(states) - targets:
        states.pop(target, None)
    blocked = [state for state in states.values() if state.error and state.verified is None]
    return {'recoveryBlockedJobs': len(blocked), 'recoveryError': blocked[0].error if blocked else None}


def recovery_blocked_targets(root: Path, receipts) -> dict[Path, str]:
    """按当前扫描候选返回受阻目标，供节点指标与其它 pending 精确去重。"""
    recovery_snapshot(root, receipts)
    return {target: state.error for target, state in _recovery_states.get(_root_key(root), {}).items()
            if state.error and state.verified is None}


def _replace_state(states: dict[Path, _RecoveryState], target: Path, marker: tuple) -> _RecoveryState | None:
    """受阻记录有上限，淘汰最久未用且未运行者，下一轮仍可从磁盘重新恢复。"""
    state = states.get(target)
    if state is None and len(states) >= RECOVERY_MAX_STATES:
        active = {path for paths in _inflight.values() for path in paths}
        evictable = [item for item in states.items() if item[0] not in active]
        if not evictable:
            return None
        states.pop(min(evictable, key=lambda item: item[1].touched)[0])
    if state is None or state.marker != marker:
        state = states[target] = _RecoveryState(marker)
    state.touched = time.monotonic()
    return state


def _record_transient_log(key: str, target: Path) -> bool:
    """登记失败日志按根目录有界聚合，连续失败不每五秒刷屏。"""
    item, current = (key, target), time.monotonic()
    if current < _last_transient_log.get(item, 0):
        return False
    per_root = [entry for entry in _last_transient_log if entry[0] == key]
    if item not in _last_transient_log and len(per_root) >= RECOVERY_MAX_STATES:
        oldest = min(per_root, key=_last_transient_log.__getitem__)
        _last_transient_log.pop(oldest, None)
    _last_transient_log[item] = current + TRANSIENT_LOG_SECONDS
    return True


def _record_ack_failure(claimed: Path, error: OSError) -> None:
    """ACK I/O 故障保留可调查日志，同时限制只读盘持续失败的噪声。"""
    current = time.monotonic()
    if current < _ack_failure_log.get(claimed, 0):
        return
    if claimed not in _ack_failure_log and len(_ack_failure_log) >= RECOVERY_MAX_STATES:
        _ack_failure_log.pop(min(_ack_failure_log, key=_ack_failure_log.__getitem__), None)
    _ack_failure_log[claimed] = current + TRANSIENT_LOG_SECONDS
    logger.warning('归档确认残留未恢复 path=%s errorType=%s', claimed, type(error).__name__)


def _start_recovery(key: str, target: Path, state: _RecoveryState) -> None:
    """最多一个低优先级全文恢复任务；不在五秒维护循环中等待 tar 解压。"""
    tasks = _recovery_tasks.setdefault(key, set())
    if target in _inflight.setdefault(key, set()) or len(tasks) >= RECOVERY_CONCURRENCY:
        return
    _inflight[key].add(target)

    async def recover():
        cancelled = threading.Event()
        try:
            verified = await job_thread(verify_stable_archive, target, cancelled=cancelled, stop=cancelled)
            if await job_thread(matches_verified, target, verified):
                state.verified, state.error = verified, None
            else:
                raise ArchiveIntegrityError('archive changed before recovery result was accepted')
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - 单个损坏文件不得终止其它目录补偿。
            state.verified = None
            state.error = _error_code(error)
            state.attempts = min(RECOVERY_MAX_ATTEMPTS, state.attempts + 1)
            state.next_retry = time.monotonic() + min(
                RECOVERY_BACKOFF_MAX_SECONDS, RECOVERY_BACKOFF_SECONDS * 2 ** (state.attempts - 1))
            logger.warning('归档目录恢复受阻 target=%s recoveryError=%s errorType=%s',
                           target, state.error, type(error).__name__)
        finally:
            _inflight.get(key, set()).discard(target)

    task = asyncio.create_task(recover(), name=f'archive-catalog-recovery:{target.name}')
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def restore_acknowledgements(acknowledgements) -> list[Path]:
    """恢复断电遗留 ACK；已有新 pending 时旧 ACK 可丢弃，避免覆盖后续发布版本。"""
    restored = []
    for claimed in acknowledgements:
        name = claimed.name
        prefix, separator, _suffix = name.partition('.catalog.pending.json.')
        if not separator or not name.endswith('.ack'):
            continue
        target = claimed.with_name(prefix)
        receipt = receipt_path(target)
        if any(target.resolve() in targets for targets in _inflight.values()):
            continue
        remove_claimed = False
        try:
            await job_thread(os.link, claimed, receipt)
            await job_thread(_fsync_directory, claimed.parent)
            restored.append(receipt)
            remove_claimed = True
        except FileExistsError:
            try:
                # 已有新 pending 前先同步目录，确认断电后不会只留下待删 ACK。
                await job_thread(_fsync_directory, claimed.parent)
                remove_claimed = True
            except OSError as error:
                _record_ack_failure(claimed, error)
                continue
        except FileNotFoundError:
            continue
        except OSError as error:
            # 保留唯一 ACK 供下一轮重试，单项 I/O 失败不阻断其它待办。
            _record_ack_failure(claimed, error)
            continue
        if remove_claimed:
            try:
                await job_thread(claimed.unlink, missing_ok=True)
                await job_thread(_fsync_directory, claimed.parent)
            except FileNotFoundError:
                pass
            except OSError as error:
                # unlink 成功而 fsync 失败时，下一次扫描即使仍看到旧目录项也会
                # 发现 pending 已存在后安全清理；绝不因此中断同批其它 ACK。
                _record_ack_failure(claimed, error)
    return restored


async def shutdown_reconciler(root: Path | None = None) -> None:
    """关闭时取消并等待全文线程收尾，不能遗留读取或确认任务。"""
    keys = [_root_key(root)] if root is not None else list(_recovery_tasks)
    tasks = [task for key in keys for task in _recovery_tasks.get(key, set())]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def cancel_reconciler(root: Path) -> None:
    """失权路径同步标记恢复任务取消；异步关闭入口随后等待线程完全退出。"""
    for task in tuple(_recovery_tasks.get(_root_key(root), ())):
        task.cancel()


def _fsync_directory(directory: Path) -> None:
    """ACK 链接或删除后同步目录项，断电后不会把恢复结果只留在页缓存。"""
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


async def reconcile_receipts(repo, receipts, register):
    """每轮最多八包循环推进；进程重启从持久receipt继续，更新成功后才确认。"""
    key = _root_key(Path(repo.settings.log_root))
    states = _recovery_states.setdefault(key, {})
    previous = _cursor.get(key, '')
    candidates = sorted(receipts, key=lambda path: (str(path) <= previous, str(path)))[:BATCH_SIZE]
    completed = set()
    for receipt in candidates:
        _cursor[key] = str(receipt)
        target = Path(str(receipt).removesuffix('.catalog.pending.json'))
        fast_verified = False
        try:
            target_key = target.resolve()
            state = states.get(target_key)
            if state:
                marker = await job_thread(recovery_marker, target)
                if state.marker != marker:
                    state = _replace_state(states, target_key, marker)
                if state is not None and state.verified:
                    if not await job_thread(matches_verified, target, state.verified):
                        state = _replace_state(states, target_key, marker)
                    else:
                        fast_verified = True
                        async with asyncio.timeout(CATALOG_TIMEOUT_SECONDS):
                            await register(repo, target, state.verified.members, state.verified.archive_bytes)
                        await job_thread(acknowledge, target, state.verified.receipt_version)
                        states.pop(target_key, None)
                        _last_transient_log.pop((key, target_key), None)
                        completed.add(target_key)
                        continue
                if state is not None and time.monotonic() < state.next_retry:
                    continue
            if state is None or state.verified is None:
                members, size, version = await job_thread(load_verified, target)
                fast_verified = True
                # 已校验文件的目录补偿只有数据库更新需要超时；超时保留待办供下轮幂等重试。
                async with asyncio.timeout(CATALOG_TIMEOUT_SECONDS):
                    await register(repo, target, members, size)
                await job_thread(acknowledge, target, version)
                _last_transient_log.pop((key, target.resolve()), None)
                completed.add(target.resolve())
                continue
        except asyncio.CancelledError:
            raise
        except FileNotFoundError:
            # 仅 pending 自身消失才是另一轮确认/保留清理；其它依赖缺失必须保留受阻证据。
            if not receipt.is_file():
                continue
            target_key = target.resolve()
            marker = await job_thread(recovery_marker, target)
            state = _replace_state(states, target_key, marker)
            if state is not None and state.verified is None and time.monotonic() >= state.next_retry:
                _start_recovery(key, target, state)
        except Exception as error:  # noqa: BLE001 - 单包异常保留待办，继续其它已校验小时。
            if fast_verified:
                if isinstance(error, ValueError):
                    target_key = target.resolve()
                    marker = await job_thread(recovery_marker, target)
                    state = _replace_state(states, target_key, marker)
                    if state is not None:
                        state.verified = None
                        state.error = 'METADATA_CORRUPT'
                        state.attempts = min(RECOVERY_MAX_ATTEMPTS, state.attempts + 1)
                        state.next_retry = time.monotonic() + min(
                            RECOVERY_BACKOFF_MAX_SECONDS, RECOVERY_BACKOFF_SECONDS * 2 ** (state.attempts - 1))
                    continue
                if _record_transient_log(key, target.resolve()):
                    logger.warning('归档目录待办未确认 target=%s errorType=CATALOG_REGISTER_FAILED', target)
                continue
            target_key = target.resolve()
            marker = await job_thread(recovery_marker, target)
            state = states.get(target_key)
            state = _replace_state(states, target_key, marker)
            if state is not None and state.verified is None and time.monotonic() >= state.next_retry:
                _start_recovery(key, target, state)
    return completed
