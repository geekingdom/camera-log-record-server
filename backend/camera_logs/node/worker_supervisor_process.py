"""监督器本机进程身份、原子日志和单例锁；不以网络失联推断物理退出。"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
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
_JOURNAL_COPY = "user.camera_logs.supervisor"
_CONTAINER_IDENTITY_FILE = Path("/tmp/camera-logs-worker-supervisor/container-identity")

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


def _is_docker_container() -> bool:
    """只在 Docker 容器中启用私有可写层证明，原生服务的 /tmp 绝不参与判死。"""
    try:
        return Path("/.dockerenv").is_file()
    except OSError:
        return False


def _container_identity(*, path: Path = _CONTAINER_IDENTITY_FILE) -> str | None:
    """取得容器可写层的随机身份，不能写入时宁可关闭跨 namespace 自愈。

    ``LOG_ROOT`` 是可被多容器/多主机共享的持久卷，不能在其中放置这个证明。
    相反，Docker 对同一个容器的 restart 会保留其可写层，而 recreate 或另一容器
    没有该文件。身份不是锁，也不是数据库 owner；它只将旧 journal 与当前容器
    绑定，配合 boot/PID namespace 跨代才可证明旧 child 已随容器停止。
    """
    if not _is_docker_container():
        return None
    try:
        value = path.read_text(encoding="ascii").strip()
        if len(value) == 64 and all(character in "0123456789abcdef" for character in value):
            return value
        return None
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError):
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="ascii") as handle:
            value = uuid.uuid4().hex + uuid.uuid4().hex
            handle.write(value + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return value
    except FileExistsError:
        # 并发创建者已完成后只接受格式完整的随机值，半写绝不作为围栏证明。
        try:
            value = path.read_text(encoding="ascii").strip()
            return value if len(value) == 64 and all(character in "0123456789abcdef" for character in value) else None
        except (OSError, UnicodeError):
            return None
    except (OSError, UnicodeError):
        return None


def _identity(child: subprocess.Popen) -> dict[str, object]:
    return {
        "pid": child.pid,
        "createTime": psutil.Process(child.pid).create_time(),
        "host": _host(),
        "boot": _boot(),
        "machine": _machine(),
        "pidNamespace": _pid_namespace(),
        "containerIdentity": _container_identity(),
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
            encoded = json.dumps(value, sort_keys=True)
            handle.write(encoded)
            handle.flush()
            # 副本必须随相同 inode 原子发布及退役，绝不从上一代备份恢复旧进程身份。
            if hasattr(os, "setxattr"):
                raw = encoded.encode("utf-8")
                try:
                    os.setxattr(handle.fileno(), _JOURNAL_COPY, hashlib.sha256(raw).digest() + raw)
                except OSError:
                    # NFS 或只允许小扩展属性的文件系统仍沿用原子替换和 fsync。
                    pass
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
    """主记录截断时仅采信同一文件的已校验副本，缺少证据仍禁止新建连接。"""
    try:
        handle = _journal_path(settings).open("rb")
    except FileNotFoundError:
        return None
    except OSError:
        return {"phase": "CORRUPT"}
    # 文件已打开，后续读取失败（包括扩展属性缺失）均不能当作首次启动。
    try:
        with handle:
            raw = handle.read()
            try:
                value = json.loads(raw)
                if isinstance(value, dict) and value.get("phase"):
                    return value
            except ValueError:
                pass
            if hasattr(os, "getxattr"):
                backup = os.getxattr(handle.fileno(), _JOURNAL_COPY)
                digest, payload = backup[:32], backup[32:]
                if digest == hashlib.sha256(payload).digest():
                    value = json.loads(payload)
                    if isinstance(value, dict) and value.get("phase"):
                        logging.getLogger(__name__).warning("监督状态正文损坏，使用同版本校验副本恢复")
                        return value
    except (OSError, ValueError, TypeError):
        return {"phase": "CORRUPT"}
    return {"phase": "CORRUPT"}


def _clear_journal(settings) -> None:
    try:
        _journal_path(settings).unlink()
    except FileNotFoundError:
        pass


def child_process_state(
    journal: dict, *, host: str | None = None, boot: str | None = None,
    pid_namespace: int | None = None, container_identity: str | None = None,
) -> str:
    """读取精确 OS 进程身份；只有同容器跨代证明可替代本地 PID 核验。

    boot、PID namespace、flock、超时或数据库 owner 均不能单独证明 child 已退出。
    只有正常运行时已写入 journal 的私有容器随机身份与当前可写层身份严格相同，
    且 boot 或私有 PID namespace 已跨代，才说明 Docker restart 已终止旧 child。
    """
    child = journal.get("child") if isinstance(journal, dict) else None
    if (
        not isinstance(child, dict)
        or not isinstance(child.get("pid"), int)
        or not isinstance(child.get("createTime"), (int, float))
    ):
        return "UNKNOWN"
    current_boot = boot or _boot()
    current_namespace = _pid_namespace() if pid_namespace is None else pid_namespace
    current_container = _container_identity() if container_identity is None else container_identity
    if (
        child.get("machine")
        and child["machine"] == _machine()
        and isinstance(child.get("boot"), str)
        and child["boot"]
        and isinstance(current_boot, str)
        and current_boot
        and child["boot"] != current_boot
    ):
        return "EXITED"  # 同一物理机已跨过内核启动代次，旧内核的 socket/进程不可能存活。
    container_restarted = (
        _is_docker_container() and isinstance(child.get("containerIdentity"), str)
        and child["containerIdentity"] == current_container
        and child.get("host") == (host or _host())
        and isinstance(child.get("boot"), str)
        and bool(child["boot"])
        and isinstance(current_boot, str)
        and bool(current_boot)
        and (
            child.get("boot") != current_boot
            or (
                child.get("pidNamespace") is not None
                and current_namespace is not None
                and child["pidNamespace"] != current_namespace
            )
        )
    )
    if container_restarted:
        # 同一容器的 restart 会先终止全部旧 PID；这是唯一允许 machine 不可读时
        # 跨 namespace 消费旧 child 的自围栏证明。
        return "EXITED"
    if child.get("host") != (host or _host()) or child.get("boot") != current_boot:
        return "FOREIGN_HOST"
    if child.get("pidNamespace") is not None and child["pidNamespace"] != current_namespace:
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
