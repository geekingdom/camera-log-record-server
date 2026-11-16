"""监督器本机进程身份、原子日志和单例锁；不以网络失联推断物理退出。"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import psutil

_STALL_SECONDS = 300

@dataclass(frozen=True)
class CleanupProgress:
    """待回收数量和稳定阶段签名；重试次数本身不是进展。"""
    tasks: int
    version: object | None
    updated_at: object | None

def child_environment(instance_id: str) -> dict[str, str]:
    """保持 `.env.worker` 的有效环境，只加入子进程实例围栏。"""
    return os.environ.copy() | {
        "CAMERA_LOGS_WORKER_CHILD": "1",
        "CAMERA_LOGS_WORKER_SUPERVISED": "1",
        "CAMERA_LOGS_WORKER_INSTANCE_ID": instance_id,
    }


def _host() -> str:
    return socket.gethostname()


def _boot() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return f"boot-time:{psutil.boot_time():.6f}"


def _machine() -> str | None:
    """Linux 物理机标识仅保存摘要；缺失时不凭主机名推断重启后的物理退出。"""
    # 不使用镜像内 machine-id：同一个镜像可能被复制到多个物理节点。
    for path in ("/sys/class/dmi/id/product_uuid",):
        try:
            value = Path(path).read_text(encoding="utf-8").strip()
            if value:
                return hashlib.sha256(value.encode()).hexdigest()
        except OSError:
            continue
    return None


def _pid_namespace() -> int | None:
    """同宿主机的不同容器拥有独立 PID 空间，不能互相按 PID 查证退出。"""
    try:
        return os.stat("/proc/self/ns/pid").st_ino
    except OSError:
        return None


def _identity(child: subprocess.Popen) -> dict[str, object]:
    return {
        "pid": child.pid,
        "createTime": psutil.Process(child.pid).create_time(),
        "host": _host(),
        "boot": _boot(),
        "machine": _machine(),
        "pidNamespace": _pid_namespace(),
    }


def start_child(settings) -> tuple[subprocess.Popen, str, dict[str, object]]:
    """启动 child 后立即取得 PID 创建时间，后续可拒绝 PID 重用。"""
    instance_id = uuid.uuid4().hex
    environment = child_environment(instance_id)
    # 原生 python 入口可能只通过 dotenv 读配置，未导出到 os.environ；冻结父进程
    # 的有效值，防止重启恰好读到被编辑中的 .env 或切换到另一套数据库/日志目录。
    environment["CAMERA_LOGS_WORKER_SETTINGS"] = settings.model_dump_json()
    environment["CAMERA_LOGS_WORKER_START_GATE"] = str(supervisor_journal_path(settings))
    child = subprocess.Popen([sys.executable, "-m", "camera_logs.worker"], env=environment)
    return child, instance_id, _identity(child)


class AttachedChild:
    """父进程崩溃后对同机精确旧 child 的受限观察器，绝不伪装成可 waitpid 的亲子关系。"""

    def __init__(self, journal: dict):
        self.journal = journal
        self.returncode = None

    def poll(self):
        return None if child_process_state(self.journal) in {"LIVE", "UNKNOWN", "FOREIGN_HOST"} else 0

    def terminate(self):
        _terminate_exact(self.journal)

    def wait(self):
        while self.poll() is None:
            time.sleep(0.1)
        self.returncode = 0
        return self.returncode


def supervisor_journal_path(settings) -> Path:
    """共享 LOG_ROOT 按节点隔离，避免不同节点父进程覆盖恢复事实。"""
    node_key = hashlib.sha256(f"{settings.database_name}\0{settings.node_id}".encode()).hexdigest()
    return settings.log_root / ".worker-restart-supervisor" / node_key / "state.json"


def _journal_path(settings) -> Path:
    return supervisor_journal_path(settings)


@contextmanager
def _supervisor_lock(settings):
    """同 NODE_ID 只有一个父监督器；崩溃时内核释放 flock。"""
    path = _journal_path(settings).with_name("supervisor.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("同一 NODE_ID 已有 Worker 监督父进程") from exc
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def _write_journal(settings, value: dict) -> None:
    """原子替换并 fsync 目录；半写 JSON 绝不能成为退出证明。"""
    path = _journal_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _read_journal(settings) -> dict | None:
    try:
        value = json.loads(_journal_path(settings).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {"phase": "CORRUPT"}
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError):
        return {"phase": "CORRUPT"}


def _clear_journal(settings) -> None:
    try:
        _journal_path(settings).unlink()
    except FileNotFoundError:
        pass


def child_process_state(journal: dict, *, host: str | None = None, boot: str | None = None) -> str:
    """读取精确 OS 进程身份；心跳超时从不参与退出判断。"""
    child = journal.get("child") if isinstance(journal, dict) else None
    if (
        not isinstance(child, dict)
        or not isinstance(child.get("pid"), int)
        or not isinstance(child.get("createTime"), (int, float))
    ):
        return "UNKNOWN"
    current_boot = boot or _boot()
    if child.get("machine") and child["machine"] == _machine() and child.get("boot") != current_boot:
        return "EXITED"  # 同一物理机已跨过内核启动代次，旧内核的 socket/进程不可能存活。
    if child.get("host") != (host or _host()) or child.get("boot") != current_boot:
        return "FOREIGN_HOST"
    if child.get("pidNamespace") is not None and child["pidNamespace"] != _pid_namespace():
        return "FOREIGN_HOST"
    try:
        process = psutil.Process(child["pid"])
        if abs(process.create_time() - child["createTime"]) > 0.01:
            return "PID_REUSED"
        return "EXITED" if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE else "LIVE"
    except psutil.NoSuchProcess:
        return "EXITED"
    except (psutil.AccessDenied, OSError):
        return "UNKNOWN"


def cleanup_is_stalled(
    previous: CleanupProgress | None,
    current: CleanupProgress,
    *,
    stalled_since: float | None,
    now_monotonic: float,
) -> bool:
    """任何关闭进度变化都重置计时，只有真实无进展才允许自动恢复请求。"""
    return (
        previous is not None
        and stalled_since is not None
        and previous == current
        and now_monotonic - stalled_since >= _STALL_SECONDS
    )


def _progress(node: dict) -> CleanupProgress:
    return CleanupProgress(
        int(node.get("cleanupTasks", 0) or 0),
        node.get("cleanupProgressVersion"),
        node.get("cleanupProgressUpdatedAt"),
    )


def _terminate_exact(journal: dict, *, kill: bool = False) -> bool:
    """同一个 Process 对象核验身份后发送信号，psutil 亦防止 PID 重用。"""
    identity = journal.get("child") or {}
    if identity.get("host") != _host() or identity.get("boot") != _boot():
        return False
    if identity.get("pidNamespace") is not None and identity["pidNamespace"] != _pid_namespace():
        return False
    try:
        process = psutil.Process(identity["pid"])
        if abs(process.create_time() - identity["createTime"]) > .01:
            return False
        if kill:
            process.kill()
        else:
            process.terminate()
        return True
    except (KeyError, psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return False
