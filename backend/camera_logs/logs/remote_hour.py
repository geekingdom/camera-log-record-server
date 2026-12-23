"""远端完整小时归档的受证据复用。

只在冻结目录、节点当前 v2 发布清单和压缩包发布证明完全一致时下载原始
gzip 字节。任何旧节点、目录漂移或传输错误均由调用方回退到逐分卷快照；本
模块绝不解开 tar 正文，也不把内部成员清单发送到节点外。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from camera_logs.logs.archive_access import gzip_header_has_filename, read_limiter
from camera_logs.logs.naming import segment_name_from_source
from camera_logs.logs.order import ordered_files

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_PART = re.compile(r"(?:^|-)part-([0-9]+)\.log\Z")
_FINGERPRINT_HEADER = "X-Camera-Complete-Hour-Members-Sha256"


def _safe_name(value: object) -> str | None:
    """只接受单层日志成员名，拒绝路径、控制字符和超长内部目录名。"""
    if not isinstance(value, str) or not value.endswith(".log") or len(value.encode()) > 255:
        return None
    if Path(value).name != value or any(ord(char) < 32 for char in value):
        return None
    return value


def _members(files: list[dict[str, Any]], segment_bytes: int) -> list[dict[str, Any]] | None:
    """验证冻结成员可直接复用的最小合同，并给出用户下载的全局顺序。"""
    if (not files or type(segment_bytes) is not int or segment_bytes <= 0
            or any(not isinstance(file, dict) for file in files)):
        return None
    node_ids = {file.get("nodeId") for file in files}
    if len(node_ids) != 1 or not isinstance(next(iter(node_ids)), str) or not next(iter(node_ids)):
        return None
    identifiers = set()
    for file in files:
        identifier, name, size, digest = file.get("id"), _safe_name(file.get("archiveMember")), file.get("bytes"), file.get("sha256")
        if (not isinstance(identifier, str) or not identifier or identifier in identifiers
                or file.get("status") != "READY" or name is None
                or type(size) is not int or size < 0 or size > segment_bytes
                or not isinstance(digest, str) or _SHA256.fullmatch(digest) is None):
            return None
        identifiers.add(identifier)
    ordered = ordered_files(files)
    for number, file in enumerate(ordered, start=1):
        match = _PART.search(str(file["archiveMember"]))
        if match is None or int(match.group(1)) != number:
            return None
    return ordered


def complete_hour_fingerprint(files: list[dict[str, Any]], segment_bytes: int) -> str | None:
    """生成不泄露成员名的有序冻结目录摘要，供内部请求和响应相互绑定。"""
    ordered = _members(files, segment_bytes)
    if ordered is None:
        return None
    material = [{"id": item["id"], "name": item["archiveMember"], "bytes": item["bytes"], "sha256": item["sha256"]}
                for item in ordered]
    encoded = json.dumps(material, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def complete_hour_proof(files: list[dict[str, Any]], metadata: object, segment_bytes: int) -> tuple[str, str, int] | None:
    """用本地目录逐项核验 v2 清单及压缩发布摘要，绝不把清单内容回传给调用方。"""
    fingerprint = complete_hour_fingerprint(files, segment_bytes)
    if fingerprint is None or not isinstance(metadata, dict) or metadata.get("formatVersion") != 2:
        return None
    members = metadata.get("members")
    digest, size = metadata.get("archiveSha256"), metadata.get("archiveBytes")
    if (not isinstance(members, list) or len(members) != len(files) or not isinstance(digest, str)
            or _SHA256.fullmatch(digest) is None or type(size) is not int or size < 0):
        return None
    ordered = _members(files, segment_bytes)
    assert ordered is not None
    for frozen, member in zip(ordered, members):
        if not isinstance(member, dict):
            return None
        name = _safe_name(member.get("logName"))
        source = _safe_name(member.get("sourceLogName"))
        try:
            first, last = (_metadata_stamp(member.get(key)) for key in ("firstReceivedAt", "lastReceivedAt"))
        except (TypeError, ValueError):
            return None
        if (name != frozen["archiveMember"] or source is None
                or name != segment_name_from_source(source, first, last)
                or type(member.get("rawSize")) is not int or member["rawSize"] != frozen["bytes"]
                or member.get("sha256") != frozen["sha256"]):
            return None
    return fingerprint, digest, size


def _metadata_stamp(value: object) -> datetime:
    """v2 元数据的接收时间必须带偏移，旧清单不能借快路径跳过重组。"""
    if not isinstance(value, str):
        raise TypeError("metadata received time is missing")
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("metadata received time has no timezone")
    return stamp


async def fetch_complete_hour(repo: Any, files: list[dict[str, Any]], target: Path,
                              segment_bytes: int, limit: int) -> bool:
    """单次内部请求取回经发布证明约束的完整远端小时包，失败后清理并回退。

    ``False`` 只表示本优化不可用；取消必须让作业立即进入既有取消收尾，不能
    被伪装成可回退的网络失败。传输期间同时核验响应声明、压缩字节数和摘要。
    """
    fingerprint = complete_hour_fingerprint(files, segment_bytes)
    local_id = getattr(repo.settings, "node_id", None)
    node_id = files[0].get("nodeId") if files else None
    if (fingerprint is None or not isinstance(node_id, str) or node_id == local_id
            or type(limit) is not int or limit <= 0):
        target.unlink(missing_ok=True)
        return False
    complete = False
    try:
        node = await repo.get("nodes", node_id)
        url = node.get("url") if isinstance(node, dict) else None
        if not isinstance(url, str) or not url:
            return False
        headers = {"Authorization": "Bearer " + repo.settings.internal_token,
                   _FINGERPRINT_HEADER: fingerprint}
        digest = hashlib.sha256()
        written = 0
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        async with httpx.AsyncClient(timeout=120) as client, client.stream(
            "GET", url.rstrip("/") + f"/internal/archive/{files[0]['id']}",
            params={"completeHour": "v2"}, headers=headers,
        ) as response:
            if response.status_code != 200:
                return False
            response_fingerprint = response.headers.get(_FINGERPRINT_HEADER)
            expected_digest = response.headers.get("X-Camera-Archive-Sha256")
            try:
                expected_size = int(response.headers["X-Camera-Archive-Bytes"])
            except (KeyError, ValueError):
                return False
            if (response_fingerprint != fingerprint or not isinstance(expected_digest, str)
                    or _SHA256.fullmatch(expected_digest) is None or expected_size < 0 or expected_size > limit):
                return False
            with target.open("xb") as output:
                async for chunk in response.aiter_bytes(1024 * 1024):
                    if written + len(chunk) > limit:
                        return False
                    await asyncio.to_thread(read_limiter.consume, len(chunk))
                    output.write(chunk)
                    digest.update(chunk)
                    written += len(chunk)
        if written != expected_size or digest.hexdigest() != expected_digest:
            return False
        # gzip FNAME 会让某些客户端把节点的临时/物理名称暴露为下载名；只读头，
        # 不解压正文。坏 gzip 同样回退到既有逐段校验。
        if gzip_header_has_filename(target):
            return False
        complete = True
        return True
    except asyncio.CancelledError:
        raise
    # HTTPException（旧节点 404/409）、gzip 的 TarError、网络和目录读取错误都
    # 只说明该优化不能采用；取消在前一分支保留给作业状态机。
    except Exception:  # noqa: BLE001 - 此处的合同就是任意优化失败回退。
        return False
    finally:
        # 成功才留下调用方传入的独立临时文件；所有回退条件必须无残留。
        if not complete:
            target.unlink(missing_ok=True)
