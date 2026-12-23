"""已校验归档的持久目录待办：绑定实际文件版本，重启后无需重复读取正文。"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import tarfile
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from camera_logs.logs.archive_access import LimitedReader
from camera_logs.logs.archive_spool import write_json_atomic

MAX_METADATA_BYTES = 1024 * 1024


class MetadataCorruptError(ValueError):
    """旁路成员元数据无法证明归档身份，恢复不得猜测其成员。"""


class ArchiveIntegrityError(ValueError):
    """tar 或外置索引的全文校验失败，目录登记必须保持受阻。"""


def _validate_archive_proof(document: dict, archive_bytes: int) -> None:
    """校验新旁路中的压缩字节凭据；历史 metadata 缺失整组字段仍可恢复。"""
    digest, size = document.get('archiveSha256'), document.get('archiveBytes')
    if digest is None and size is None:
        return
    if (not isinstance(digest, str) or len(digest) != 64
            or any(character not in '0123456789abcdef' for character in digest)
            or not isinstance(size, int) or isinstance(size, bool) or size < 0):
        raise MetadataCorruptError('archive compressed-byte proof is invalid')
    if size != archive_bytes:
        raise ArchiveIntegrityError('archive compressed-byte proof does not match public file')


@dataclass(frozen=True)
class VerifiedArchive:
    """全文校验期间捕获的稳定版本；不得据此重新采样或重写 pending 收据。"""

    members: list[dict]
    archive_bytes: int
    receipt_version: list[int]
    archive_version: list[int]
    metadata_version: list[int]
    index_versions: dict[str, list[int]]


def signature(path: Path) -> list[int]:
    """绑定当前inode、大小和纳秒修改时间，替换或修改后必须重新全文验证。"""
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def receipt_path(target: Path) -> Path:
    """每个小时包一个待办，重复发布覆盖为新版本，不新增数据库历史集合。"""
    return Path(str(target) + '.catalog.pending.json')


def persist_verified(target: Path, members: list[dict]) -> None:
    """仅由完成正文和索引摘要校验的发布器调用，先落待办再清理原文。"""
    metadata = Path(str(target) + '.metadata.json')
    indexes = {member['indexName']: signature(target.parent / member['indexName']) for member in members}
    write_json_atomic(receipt_path(target), {
        'formatVersion': 1, 'archiveSignature': signature(target),
        'metadataSignature': signature(metadata), 'indexSignatures': indexes,
    })


def load_verified(target: Path) -> tuple[list[dict], int, list[int]]:
    """只复用相同tar、metadata和索引版本的校验结果；变化或损坏回退重型恢复。"""
    receipt = receipt_path(target)
    receipt_version = signature(receipt)
    if receipt.stat().st_size > 1024 * 1024:
        raise ValueError('archive receipt too large')
    proof = json.loads(receipt.read_text(encoding='utf-8'))
    metadata = Path(str(target) + '.metadata.json')
    if (proof.get('formatVersion') != 1 or proof.get('archiveSignature') != signature(target)
            or proof.get('metadataSignature') != signature(metadata)):
        raise ValueError('archive receipt version mismatch')
    if metadata.stat().st_size > 1024 * 1024:
        raise ValueError('archive metadata too large')
    document = json.loads(metadata.read_text(encoding='utf-8'))
    members = document.get('members')
    if document.get('formatVersion') != 2 or not isinstance(members, list) or not members:
        raise ValueError('invalid archive metadata')
    _validate_archive_proof(document, proof['archiveSignature'][2])
    indexes = proof.get('indexSignatures')
    if not isinstance(indexes, dict):
        raise TypeError('invalid archive index proof')
    for member in members:
        name = member.get('indexName')
        if not isinstance(name, str) or Path(name).name != name or not name.endswith('.index.jsonl'):
            raise ValueError('invalid archive index name')
        if indexes.get(name) != signature(target.parent / name):
            raise ValueError('archive index version mismatch')
    return members, proof['archiveSignature'][2], receipt_version


def recovery_marker(target: Path) -> tuple[tuple[str, tuple[int, ...] | None], ...]:
    """提取有限版本标记；元数据坏时也只依赖路径和 stat，不读取或推断成员身份。"""
    paths = [receipt_path(target), target, Path(str(target) + '.metadata.json')]
    try:
        if paths[-1].stat().st_size > MAX_METADATA_BYTES:
            raise ValueError('archive metadata too large')
        document = json.loads(paths[-1].read_text(encoding='utf-8'))
        members = document.get('members') if isinstance(document, dict) else None
        if isinstance(members, list):
            paths.extend(target.parent / name for member in members if isinstance(member, dict)
                         if isinstance((name := member.get('indexName')), str) and Path(name).name == name)
    except (OSError, UnicodeDecodeError, ValueError):
        pass
    marker = []
    for path in paths:
        try:
            marker.append((str(path), tuple(signature(path))))
        except OSError:
            marker.append((str(path), None))
    return tuple(marker)


def _safe_members(target: Path) -> tuple[list[dict], dict[str, list[int]]]:
    """读取可识别的共享归档元数据；格式错误明确为受阻而非沿用旧身份。"""
    metadata = Path(str(target) + '.metadata.json')
    if metadata.stat().st_size > MAX_METADATA_BYTES:
        raise MetadataCorruptError('archive metadata too large')
    try:
        document = json.loads(metadata.read_text(encoding='utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise MetadataCorruptError('archive metadata is invalid') from error
    members = document.get('members') if isinstance(document, dict) else None
    required = {'taskId', 'runId', 'sessionId', 'hourStart', 'rawSize', 'sha256', 'firstSequence', 'lastSequence',
                'logName', 'indexName', 'indexSha256', 'indexBytes'}
    if not isinstance(document, dict) or document.get('formatVersion') != 2 or not isinstance(members, list) or not members:
        raise MetadataCorruptError('archive metadata members are invalid')
    _validate_archive_proof(document, signature(target)[2])
    expected, sources, indexes, copied = set(), set(), {}, []
    for item in members:
        if not isinstance(item, dict) or not required <= item.keys():
            raise MetadataCorruptError('archive metadata member is incomplete')
        log_name, index_name = item['logName'], item['indexName']
        source_name = item.get('sourceLogName', log_name)
        try:
            hour = datetime.fromisoformat(item['hourStart']) if isinstance(item['hourStart'], str) else None
        except ValueError:
            hour = None
        if (not all(isinstance(item[key], str) and item[key] for key in ('taskId', 'runId', 'sessionId'))
                or hour is None or hour.tzinfo is None or hour.utcoffset() is None
                or not all(isinstance(value, str) and Path(value).name == value for value in (log_name, source_name, index_name))
                or not log_name.endswith('.log') or not source_name.endswith('.log') or not index_name.endswith('.index.jsonl')
                or log_name in expected or source_name in sources
                or not all(isinstance(item[key], int) and not isinstance(item[key], bool) and item[key] >= 0
                           for key in ('rawSize', 'indexBytes', 'firstSequence', 'lastSequence'))
                or item['firstSequence'] > item['lastSequence']):
            raise MetadataCorruptError('archive metadata member is invalid')
        try:
            indexes[index_name] = signature(target.parent / index_name)
        except FileNotFoundError as error:
            raise ArchiveIntegrityError('archive index is missing') from error
        expected.add(log_name); sources.add(source_name); copied.append(dict(item))
    return copied, indexes


def _digest(stream, cancelled: threading.Event | None = None) -> tuple[str, int]:
    """流式累计摘要，输入由 LimitedReader 统一遵从节点读取预算。"""
    digest, size = hashlib.sha256(), 0
    while True:
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError('archive recovery cancelled')
        chunk = stream.read(1024 * 1024)
        if not chunk:
            break
        digest.update(chunk); size += len(chunk)
    return digest.hexdigest(), size


def verify_stable_archive(target: Path, cancelled: threading.Event | None = None) -> VerifiedArchive:
    """全文验证稳定 tar 与旁路索引，返回捕获版本，绝不重写损坏 receipt。"""
    receipt = receipt_path(target)
    receipt_version, archive_version = signature(receipt), signature(target)
    metadata = Path(str(target) + '.metadata.json')
    metadata_version = signature(metadata)
    members, index_versions = _safe_members(target)
    expected = {member['logName']: member for member in members}
    checked = set()
    try:
        with target.open('rb') as source, gzip.GzipFile(
                fileobj=LimitedReader(source, archive_version[2]), mode='rb') as compressed:
            with tarfile.open(fileobj=compressed, mode='r|') as archive:
                for info in archive:
                    member = expected.get(info.name)
                    if not info.isfile() or member is None or info.name in checked:
                        raise ArchiveIntegrityError('archive members are invalid')
                    payload = archive.extractfile(info)
                    if payload is None or _digest(payload, cancelled) != (member['sha256'], member['rawSize']):
                        raise ArchiveIntegrityError('archive log checksum or size mismatch')
                    index = target.parent / member['indexName']
                    with index.open('rb') as stream:
                        if _digest(LimitedReader(stream, index_versions[index.name][2]), cancelled) != (member['indexSha256'], member['indexBytes']):
                            raise ArchiveIntegrityError('archive index checksum or size mismatch')
                        stream.seek(0)
                        first = stream.read(65536).splitlines()[0:1]
                        if first and member.get('firstReceivedAt') is None:
                            member['firstReceivedAt'] = json.loads(first[0]).get('receivedAt')
                    checked.add(info.name)
            # tar EOF 不保证已消费 gzip trailer；读到 gzip EOF 才会校验 CRC 与 ISIZE。
            while compressed.read(1024 * 1024):
                if cancelled is not None and cancelled.is_set():
                    raise InterruptedError('archive recovery cancelled')
    except (OSError, EOFError, tarfile.TarError) as error:
        raise ArchiveIntegrityError('archive cannot be fully verified') from error
    if checked != set(expected):
        raise ArchiveIntegrityError('archive members are missing')
    result = VerifiedArchive(members, archive_version[2], receipt_version, archive_version, metadata_version, index_versions)
    if not matches_verified(target, result):
        raise ArchiveIntegrityError('archive changed during recovery verification')
    return result


def matches_verified(target: Path, verified: VerifiedArchive) -> bool:
    """登记前重查所有捕获版本，拒绝把并发发布的新文件当作已校验版本。"""
    try:
        return (signature(receipt_path(target)) == verified.receipt_version
                and signature(target) == verified.archive_version
                and signature(Path(str(target) + '.metadata.json')) == verified.metadata_version
                and all(signature(target.parent / name) == version for name, version in verified.index_versions.items()))
    except FileNotFoundError:
        return False


def acknowledge(target: Path, version: list[int]) -> None:
    """仅删除刚处理的版本；并发新发布的待办必须保留。"""
    path = receipt_path(target)
    claimed = path.with_name(path.name + '.' + uuid.uuid4().hex + '.ack')
    try:
        os.replace(path, claimed)
        _fsync_directory(path.parent)
    except FileNotFoundError:
        return
    if signature(claimed) == version:
        claimed.unlink(missing_ok=True)
        _fsync_directory(path.parent)
        return
    # 先原子领取再核对，避免 stat 与 unlink 之间误删新发布版本。链接错误时
    # 必须保留 claimed，供启动扫描恢复，不能把唯一 pending 证据当作已确认。
    try:
        os.link(claimed, path)
        _fsync_directory(path.parent)
    except FileExistsError:
        # 已有新 pending 也先持久化，才能安全清理较老的 claimed 版本。
        _fsync_directory(path.parent)
    claimed.unlink(missing_ok=True)
    _fsync_directory(path.parent)


def _fsync_directory(directory: Path) -> None:
    """原子 rename、link、unlink 后同步目录项，避免断电遗漏 pending 状态。"""
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
