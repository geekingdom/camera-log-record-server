"""受控部署期间持久 supervisor journal 的精确退役。

部署 ``complete`` 只能在外部已经证明旧 Worker 物理停止后调用。本模块仍不以该
前提盲删文件：prepare 固化整个 journal 的摘要和目标实例，complete 取得同一
supervisor 锁后仅删除完全相同的旧内容。新容器、主机重启后的新进程或任意并发改写
都会导致摘要不匹配并保留现场，交给部署入口拒绝启动另一 child。
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any

from camera_logs.node.worker_supervisor_process import (
    _read_journal,
    _supervisor_lock,
    supervisor_journal_path,
)


def _digest(value: dict[str, Any]) -> str:
    """绑定阶段及完整身份；允许旧父停机后追加绑定同child的物理退出证明。"""
    stable = {key: item for key, item in value.items() if key != "exitConfirmed"}
    encoded = json.dumps(stable, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def prepare_supervisor_journal(settings: Any) -> tuple[str, dict[str, Any] | None]:
    """读取可退役的稳定 child 证明；未知阶段一律阻断受控替换。"""
    journal = _read_journal(settings)
    if journal is None:
        return "absent", None
    child = journal.get("child")
    instance = journal.get("targetInstanceId")
    if journal.get("phase") != "CHILD_RUNNING" or not isinstance(child, dict) or not isinstance(instance, str):
        return "unverified", None
    if not isinstance(child.get("pid"), int) or not isinstance(child.get("createTime"), (int, float)):
        return "unverified", None
    if not all(isinstance(child.get(key), str) and child[key] for key in ("host", "boot")):
        return "unverified", None
    return "prepared", {"digest": _digest(journal), "targetInstanceId": instance}


def retire_supervisor_journal(settings: Any, expected: dict[str, Any]) -> str:
    """在单例锁内精确删除旧 journal，绝不删除与 prepare 不同的 child 证明。"""
    if not isinstance(expected, dict) or not isinstance(expected.get("digest"), str):
        return "unverified"
    with _supervisor_lock(settings):
        journal = _read_journal(settings)
        if journal is None:
            return "absent"
        if _digest(journal) != expected["digest"]:
            return "changed"
        path = supervisor_journal_path(settings)
        try:
            path.unlink()
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except FileNotFoundError:
            return "absent"
    return "retired"
