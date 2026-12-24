"""独立部署的配置预检、Compose 启动和有截止时间的健康验收，仅使用标准库。"""

import argparse
import base64
import fcntl
import ipaddress
import json
import os
import re
import secrets
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

from deploy_health import _compose, _run, _service_ready

_WORKER_STOP_TIMEOUT_SECONDS = 150
_MONGO_URI = re.compile(r"mongodb(?:\+srv)?://\S+", re.IGNORECASE)
_SENSITIVE_DIAGNOSTIC_VALUE = re.compile(
    r"(?i)(?P<prefix>[\"']?(?:[A-Za-z0-9_.-]*(?:password|secret|token|key)[A-Za-z0-9_.-]*)[\"']?\s*[=:]\s*)"
    r"(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,}\]]+)"
)


def require(values, *names):
    """只报告缺少的变量名称，不将密码、URI 或完整配置写入终端。"""
    for name in names:
        if not values.get(name) or "REPLACE_" in str(values[name]):
            raise ValueError(f"请在部署配置中填写 {name}，然后重新运行")


def endpoint(value, name):
    """限制代理地址为无路径和凭据的 HTTP(S) 地址，防止污染 Nginx 配置。"""
    if not re.fullmatch(r"https?://(?:[A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?", value):
        raise ValueError(f"{name} 必须为 http(s)://主机:端口，不能包含路径、凭据或其它文本")
    parsed = urlsplit(value)
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        address = None  # DNS 主机名不参与 IP 通配地址判断。
    if address is not None and address.is_unspecified:
        raise ValueError(f"{name} 不能使用通配监听地址")
    try:
        port = parsed.port
        if port is not None and port < 1:
            raise ValueError()
    except ValueError as error:
        raise ValueError(f"{name} 必须使用可达主机地址及 1 到 65535 之间的端口") from error


def validate(component, config):
    """根据 Compose 展开后的最终配置验证端口、存储目录和跨服务必需信息。"""
    services = config["services"]
    service = services[{"frontend": "frontend", "backend": "api", "worker": "worker", "database": "mongo1"}[component]]
    values = service.get("environment", {})
    for item in services.values():
        for mount in item.get("volumes", []):
            if (mount.get("type") == "bind" and mount.get("target") in {"/data", "/data/db", "/var/lib/camera-logs"}
                    and (not Path(mount["source"]).is_absolute() or mount["source"] == "/")):
                raise ValueError("数据目录必须是非根目录的绝对路径")
    if component == "frontend":
        require(values, "BACKEND_UPSTREAM")
        endpoint(values["BACKEND_UPSTREAM"], "BACKEND_UPSTREAM")
    elif component in {"backend", "worker"}:
        require(values, "MONGO_URI", "ENCRYPTION_KEY", "BOOTSTRAP_TOKEN", "INTERNAL_TOKEN")
        if not values["MONGO_URI"].startswith(("mongodb://", "mongodb+srv://")):
            raise ValueError("MONGO_URI 必须是 MongoDB 副本集 URI")
        try:
            if len(base64.urlsafe_b64decode(values["ENCRYPTION_KEY"])) != 32:
                raise ValueError()
        except (ValueError, TypeError) as error:
            raise ValueError("ENCRYPTION_KEY 必须是与后端一致的 Fernet 密钥") from error
        default_port = "18081" if component == "worker" else "18080"
        port = int(values.get("NODE_PORT" if component == "worker" else "API_PORT", default_port))
        if not 1 <= port <= 65535:
            raise ValueError("服务端口必须在 1 到 65535 之间")
        if component == "worker":
            require(values, "NODE_ID", "NODE_URL")
            endpoint(values["NODE_URL"], "NODE_URL")
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", values["NODE_ID"]):
                raise ValueError("NODE_ID 必须使用字母数字开头的安全名称，不得包含目录分隔符")
            node_address = urlsplit(values["NODE_URL"])
            if (node_address.port or (443 if node_address.scheme == "https" else 80)) != port:
                raise ValueError("NODE_URL 的端口必须与 NODE_PORT 一致")
    else:
        require(values, "MONGO_INITDB_ROOT_USERNAME", "MONGO_INITDB_ROOT_PASSWORD")
        replica_key = services["key-init"].get("environment", {}).get("MONGO_REPLICA_KEY", "")
        if not re.fullmatch(r"[A-Za-z0-9+/=]{6,1024}", replica_key):
            raise ValueError("MONGO_REPLICA_KEY 必须为脚本生成的合法副本集认证密钥")
        ports = [int(services[f"mongo{n}"]["environment"]["MONGO_PORT"]) for n in (1, 2, 3)]
        if len(set(ports)) != 3 or any(not 1 <= port <= 65535 for port in ports):
            raise ValueError("三个 MongoDB 端口必须在合法范围内且互不相同")
        host = values["DATABASE_HOST"]
        if not re.fullmatch(r"[A-Za-z0-9.-]+", host) or host == "0.0.0.0":
            raise ValueError("DATABASE_HOST 必须为客户端可达的 IPv4 或 DNS 名称")
        sources = [next(v["source"] for v in services[f"mongo{n}"]["volumes"] if v["target"] == "/data/db")
                   for n in (1, 2, 3)]
        if len(set(sources)) != 3:
            raise ValueError("三个 MongoDB 成员必须使用不同的数据目录或卷")
    return values


def worker_ready(prefix, deadline):
    """在节点容器中同时验证本地接口和副本集心跳，不依赖本机 Python 安装项目。"""
    code = '''import asyncio, os, urllib.request
from datetime import datetime, timezone, timedelta
from pymongo import AsyncMongoClient
from camera_logs.common.config import Settings
async def verify():
    s = Settings()
    c = AsyncMongoClient(s.mongo_uri, serverSelectionTimeoutMS=3000)
    try:
        n = await c[s.database_name].nodes.find_one({"id": s.node_id})
        assert n and n["heartbeat"] >= datetime.now(timezone.utc).replace(tzinfo=None)-timedelta(seconds=60)
        urllib.request.urlopen("http://127.0.0.1:"+str(s.node_port)+"/health",timeout=3)
    finally:
        await c.close()
asyncio.run(verify())'''
    return _run([*prefix, "exec", "-T", "worker", "python", "-c", code], deadline).returncode == 0


def completed_successfully(prefix, service, deadline):
    """确认一次性初始化作业已存在且成功退出，避免空容器 ID 被错误传给 Docker inspect。"""
    container = _run([*prefix, "ps", "-a", "-q", service], deadline).stdout.strip()
    if not container:
        return False
    state = _run(["docker", "inspect", "--format", "{{.State.Status}} {{.State.ExitCode}}", container], deadline)
    return state.returncode == 0 and state.stdout.strip() == "exited 0"


def frontend_backend_ready(config):
    """通过真实同源代理检查后端认证路由，401/403 也是已连通的有效响应。"""
    port = next(p["published"] for p in config["services"]["frontend"]["ports"] if p["target"] == 80)
    try:
        with urlopen(f"http://127.0.0.1:{port}/api/v1/auth/me", timeout=3) as response:
            return response.status == 200
    except HTTPError as error:
        return error.code in {401, 403}
    except (OSError, URLError):
        return False


def _recovery_result(prefix, phase, deadline, *, token=None, expected_instance=None):
    """用新 Worker 镜像执行一次性恢复阶段，并只接受模块输出的单行 JSON。"""
    command = [*prefix, "run", "--rm", "--no-deps", "worker", "python", "-m",
               "camera_logs.node.deployment_recovery", phase]
    if token is not None:
        command.extend(["--token", token])
    if expected_instance is not None:
        command.extend(["--expected-instance", expected_instance])
    result = _run(command, deadline, command_timeout=max(1, deadline - time.monotonic()))
    if result.returncode:
        counts = _failure_reason_counts(result)
        suffix = f"；原因计数：{json.dumps(counts, sort_keys=True)}" if counts else ""
        raise RuntimeError(f"Worker 部署恢复{phase}阶段失败 exit={result.returncode}；{_diagnostic(result)}{suffix}")
    for line in reversed(result.stdout.splitlines()):
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    raise RuntimeError(f"Worker 部署恢复{phase}阶段未返回有效证明")


def _failure_reason_counts(result):
    """后端失败仍可能输出 JSON 计数；只展示整数计数，排除令牌等任意文本字段。"""
    for line in reversed((result.stdout + "\n" + result.stderr).splitlines()):
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict):
            return {key: value for key, value in payload.items()
                    if isinstance(key, str) and isinstance(value, int) and not isinstance(value, bool) and value}
    return {}


def _diagnostic(result):
    """返回部署子进程最后的脱敏诊断，避免 prepare 失败时仅剩抽象错误。"""
    output = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
    output = _MONGO_URI.sub("<redacted-mongo-uri>", output)
    output = _SENSITIVE_DIAGNOSTIC_VALUE.sub(r"\g<prefix><redacted>", output)
    return output[-1200:] or "无安全诊断输出"


def _phase_deadline(timeout, *, minimum=0):
    """每个部署阶段独立计时，构建或 prepare 不得侵占 Worker 停止宽限期。"""
    return time.monotonic() + max(timeout, minimum)


def _stopped_container(container, deadline):
    """轮询 Docker inspect 的真实运行标志，不能用 Compose 心跳代替旧容器已停止证明。"""
    while time.monotonic() < deadline:
        result = _run(["docker", "inspect", "--format", "{{.State.Running}}", container], deadline)
        if result.returncode:
            raise RuntimeError("无法确认旧 Worker 容器状态")
        if result.stdout.strip() == "false":
            return
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    raise RuntimeError("旧 Worker 容器停止确认超时，未释放任何任务锁")


def _container_running(container, deadline):
    """读取精确容器的运行状态；inspect 失败绝不能被当作已停止。"""
    result = _run(["docker", "inspect", "--format", "{{.State.Running}}", container], deadline)
    if result.returncode:
        raise RuntimeError("无法确认旧 Worker 容器状态")
    value = result.stdout.strip()
    if value not in {"true", "false"}:
        raise RuntimeError("旧 Worker 容器状态格式无效")
    return value == "true"


def _require_exited_container(container, deadline):
    """旧版 journal 没有实例围栏，只接受 Docker 明确的 exited 终态。"""
    result = _run(["docker", "inspect", "--format", "{{.State.Status}}", container], deadline)
    if result.returncode:
        raise RuntimeError("无法确认旧 Worker 容器状态")
    if result.stdout.strip() != "exited":
        raise RuntimeError("旧 Worker 容器尚未确认退出，拒绝重放旧部署恢复记录")


def _container_identity(candidate, deadline):
    """读取完整 ID 与 StartedAt，防止同 ID 容器重启后误操作新进程。"""
    result = _run(["docker", "inspect", "--format", "{{.Id}} {{.State.StartedAt}}", candidate], deadline)
    parts = result.stdout.strip().split(maxsplit=1)
    if result.returncode or len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]) or not parts[1]:
        raise RuntimeError("无法取得现有 Worker 的精确完整容器 ID")
    return {"container": parts[0], "startedAt": parts[1]}


def _require_same_container(record, deadline):
    """停止和 finalize 前复核 ID 与启动时间，拒绝触碰重启后的新 Worker 进程。"""
    actual = _container_identity(record["container"], deadline)
    if actual != {"container": record["container"], "startedAt": record.get("startedAt")}:
        raise RuntimeError("旧 Worker 容器已重启或身份变化，保留部署 journal")


def _offline_instance(container, payload, deadline):
    """仅认默认 Docker 容器的跨代记录。这里只取得候选身份，不能代替 begin 和退出证明。"""
    result = _run(["docker", "inspect", "--format",
                   "{{json .Config.Hostname}} {{json .HostConfig.PidMode}}", container], deadline)
    # Docker 默认主机名等于容器短 ID。自定义主机名、共享 PID 空间或另一容器的
    # 数据卷不能证明旧进程属于将被停止的容器，不能据此签发恢复证明。
    host = container[:12]
    if (result.returncode or not re.fullmatch(r"[0-9a-f]{64}", container)
            or result.stdout.strip() != f'"{host}" ""'
            or payload.get("host") != host or payload.get("oldHost") != host):
        raise RuntimeError("旧 Worker 未就绪，无法确认监督记录属于本容器的独立 PID 空间")
    old_boot, boot = payload.get("oldBoot"), payload.get("boot")
    old_ns, namespace = payload.get("oldNamespace"), payload.get("namespace")
    # Linux 会复用 PID namespace inode。同一私有容器中新 PID 1 晚于旧 child
    # 同样证明跨代，比较保留一秒余量，不能仅靠连接被拒绝兜底。
    init_time, old_time = payload.get("initTime"), payload.get("oldTime")
    newer_init = (type(init_time) in (int, float) and type(old_time) in (int, float)
                  and 0 < old_time < init_time - 1)
    if (not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value) for value in (old_boot, boot))
            or not all(type(value) is int and value > 0 for value in (old_ns, namespace))
            or (old_boot == boot and old_ns == namespace and not newer_init)
            or payload.get("phase") != "CHILD_RUNNING"
            or not re.fullmatch(r"[0-9a-f]{32}", str(payload.get("instanceId", "")))):
        raise RuntimeError("旧 Worker 未就绪且缺少同容器跨代证据，未停止容器")
    return payload["instanceId"]


def _worker_instance(prefix, container, deadline):
    """在精确旧容器内调用受认证内部端点，读取实例围栏而不输出内部令牌。"""
    code = '''import json
from urllib.error import URLError
from urllib.request import Request, urlopen
from camera_logs.common.config import Settings
s = Settings()
r = Request("http://127.0.0.1:" + str(s.node_port) + "/internal/worker-ready",
            headers={"Authorization": "Bearer " + s.internal_token})
try:
    with urlopen(r, timeout=3) as response:
        body = json.load(response)
except URLError as error:
    if not isinstance(error.reason, ConnectionRefusedError):
        raise
    # 兼容尚未升级的旧镜像。仅导出核验必要字段，禁止回传配置、令牌或整份 journal。
    import psutil
    from camera_logs.node.worker_supervisor_process import _boot, _host, _pid_namespace, _read_journal
    state = _read_journal(s) or {}
    child = state.get("child") or {}
    print(json.dumps({"initTime": psutil.Process(1).create_time(), "oldTime": child.get("createTime"),
                      "offline": True, "phase": state.get("phase"), "instanceId": state.get("targetInstanceId"),
                      "host": _host(), "oldHost": child.get("host"), "boot": _boot(), "oldBoot": child.get("boot"),
                      "namespace": _pid_namespace(), "oldNamespace": child.get("pidNamespace")}))
    raise SystemExit(0)
if body.get("ready") is not True or not isinstance(body.get("instanceId"), str) or not body["instanceId"]:
    raise RuntimeError("worker-ready 缺少实例身份")
print(json.dumps({"instanceId": body["instanceId"]}))'''
    result = _run(["docker", "exec", container, "python", "-c", code], deadline,
                  command_timeout=max(1, deadline - time.monotonic()))
    if result.returncode:
        raise RuntimeError(f"无法读取旧 Worker 实例身份；{_diagnostic(result)}")
    try:
        payload = json.loads(result.stdout.splitlines()[-1])
        instance = payload["instanceId"]
        if payload.get("offline") is True:
            return _offline_instance(container, payload, deadline)
    except (IndexError, KeyError, TypeError, ValueError) as error:
        raise RuntimeError("旧 Worker worker-ready 未返回有效实例身份") from error
    if not isinstance(instance, str) or not instance:
        raise RuntimeError("旧 Worker worker-ready 未返回有效实例身份")
    return instance


def _recovery_journal(path, payload=None):
    """原子保存主机侧停机事实，重试不能从数据库标记猜测容器是否已经停止。"""
    if payload is None:
        if not path.exists():
            return None
        return json.loads(path.read_text())
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as output:
        json.dump(payload, output, sort_keys=True)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return payload


def _require_safe_supervisor_journal(completed):
    """完成阶段发现别的 child 证明时，任何部署重放都不得继续启动。"""
    if any(completed.get(reason, 0) for reason in ("supervisorJournalChanged", "supervisorJournalUnverified")):
        raise RuntimeError("旧 Worker supervisor journal 已变化，保留现场且拒绝启动新容器")


def _unsafe_reasons(payload):
    """begin 仅拒绝 supervisor 证明异常；任务计数由 finalize 的最终快照裁决。"""
    unsafe = ("supervisorJournalUnverified", "supervisorJournalOwnerChanged")
    return {reason: payload.get(reason, 0) for reason in unsafe if payload.get(reason, 0)}


@contextmanager
def _deployment_lock(journal):
    """journal 同目录的非阻塞 flock 防止两个部署进程交错停止同一实例。"""
    if journal is None:
        yield
        return
    lock_path = journal.with_name(journal.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("已有 Worker 部署恢复正在执行，未操作容器") from error
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _start_worker(prefix, timeout, message):
    """仅在关闭证明成功后启动新 Worker；启动失败可重试，已完成证明留在数据库。"""
    started_deadline = _phase_deadline(timeout, minimum=30)
    started = _run([*prefix, "up", "--detach", "worker"], started_deadline,
                   command_timeout=max(1, started_deadline - time.monotonic()))
    if started.returncode:
        raise RuntimeError(message)


def _finalize_new_recovery(prefix, timeout, record):
    """只在 Docker 已确认同一旧容器停止后执行带身份围栏的最终快照。"""
    _require_same_container(record, _phase_deadline(timeout, minimum=_WORKER_STOP_TIMEOUT_SECONDS))
    _stopped_container(record["container"], _phase_deadline(timeout, minimum=_WORKER_STOP_TIMEOUT_SECONDS))
    completed = _recovery_result(prefix, "finalize", _phase_deadline(timeout), token=record["token"],
                                 expected_instance=record["instance"])
    _require_safe_supervisor_journal(completed)
    return completed


def _deploy_worker_with_recovery(prefix, timeout, *, build=True, journal=None):
    """新协议以实例围栏替换精确旧容器；任何不确定状态均保留 journal 和现场。"""
    if build:
        built_deadline = _phase_deadline(timeout)
        built = _run([*prefix, "build", "worker"], built_deadline,
                     command_timeout=max(1, built_deadline - time.monotonic()))
        if built.returncode:
            raise RuntimeError(f"Worker 新镜像构建失败 exit={built.returncode}；{_diagnostic(built)}")
    pending = _recovery_journal(journal) if journal else None
    if pending:
        if pending.get("compose") != prefix:
            raise RuntimeError("Worker 部署恢复记录不属于当前 Compose 项目或环境")
        if pending.get("instance") is None:
            # 兼容已落盘的旧 prepare/complete 格式，不能让它绕过已退出事实。
            _require_exited_container(pending["container"], _phase_deadline(timeout, minimum=_WORKER_STOP_TIMEOUT_SECONDS))
            completed = _recovery_result(prefix, "complete", _phase_deadline(timeout), token=pending["token"])
        else:
            running = _container_running(pending["container"], _phase_deadline(timeout, minimum=30))
            if running:
                _require_same_container(pending, _phase_deadline(timeout))
                instance = _worker_instance(prefix, pending["container"], _phase_deadline(timeout))
                if instance != pending["instance"]:
                    raise RuntimeError("旧 Worker 实例身份已变化，拒绝重放部署恢复记录")
                begun = _recovery_result(prefix, "begin", _phase_deadline(timeout), token=pending["token"],
                                         expected_instance=instance)
                reasons = _unsafe_reasons(begun)
                if reasons:
                    raise RuntimeError(f"Worker 部署恢复 begin 阶段存在不安全原因：{json.dumps(reasons, sort_keys=True)}")
                pending["begun"] = True
                _recovery_journal(journal, pending)
                _require_same_container(pending, _phase_deadline(timeout))
                stopped = _run(["docker", "stop", "--time", "120", pending["container"]],
                               _phase_deadline(timeout, minimum=_WORKER_STOP_TIMEOUT_SECONDS),
                               command_timeout=_WORKER_STOP_TIMEOUT_SECONDS)
                if stopped.returncode:
                    raise RuntimeError(f"旧 Worker 容器停止失败 exit={stopped.returncode}；{_diagnostic(stopped)}")
            completed = _finalize_new_recovery(prefix, timeout, pending)
        _require_safe_supervisor_journal(completed)
        journal.unlink(missing_ok=True)
        _start_worker(prefix, timeout, "Worker 恢复完成后启动失败")
        return completed

    current = _run([*prefix, "ps", "-q", "worker"], _phase_deadline(timeout, minimum=30))
    if current.returncode:
        raise RuntimeError("无法读取现有 Worker 容器，未开始部署恢复")
    candidate = current.stdout.strip()
    if not candidate:
        # 首次部署没有本次脚本可停止的旧容器，不能把遗留 BLOCKED 任务当成关闭证据。
        _start_worker(prefix, timeout, "Worker 首次启动失败")
        return {"prepared": 0, "proved": 0, "released": 0, "reason": "NO_RUNNING_OLD_WORKER"}
    identity = _container_identity(candidate, _phase_deadline(timeout))
    old = identity["container"]
    instance = _worker_instance(prefix, old, _phase_deadline(timeout))
    record = {"token": secrets.token_hex(16), **identity, "instance": instance,
              "compose": prefix, "begun": False}
    if journal:
        _recovery_journal(journal, record)
    begun = _recovery_result(prefix, "begin", _phase_deadline(timeout), token=record["token"],
                             expected_instance=instance)
    if (begun.get("token") != record["token"] or begun.get("expectedInstance") != instance
            or not isinstance(begun.get("nodeId"), str) or not begun["nodeId"]):
        raise RuntimeError("Worker 部署恢复 begin 阶段未返回匹配的令牌、节点或实例身份")
    reasons = _unsafe_reasons(begun)
    if reasons:
        raise RuntimeError(f"Worker 部署恢复 begin 阶段存在不安全原因：{json.dumps(reasons, sort_keys=True)}")
    record["begun"] = True
    if journal:
        _recovery_journal(journal, record)
    _require_same_container(record, _phase_deadline(timeout))
    stopped = _run(["docker", "stop", "--time", "120", old],
                   _phase_deadline(timeout, minimum=_WORKER_STOP_TIMEOUT_SECONDS),
                   command_timeout=_WORKER_STOP_TIMEOUT_SECONDS)
    if stopped.returncode:
        raise RuntimeError(f"旧 Worker 容器停止失败 exit={stopped.returncode}；{_diagnostic(stopped)}")
    completed = _finalize_new_recovery(prefix, timeout, record)
    if journal:
        journal.unlink(missing_ok=True)
    _start_worker(prefix, timeout, "Worker 新容器启动失败；已写入的关闭证明保留供后续恢复")
    return completed


def deploy_worker_with_recovery(prefix, timeout, *, build=True, journal=None):
    """持有主机 journal 锁执行恢复，避免并行部署穿插 begin、停止和 finalize。"""
    with _deployment_lock(journal):
        return _deploy_worker_with_recovery(prefix, timeout, build=build, journal=journal)


def worker_runtime_diagnostic(prefix, deadline):
    """只读确认 Worker 容器内安装的监控接口；诊断异常不干预采集或部署恢复。"""
    code = '''import inspect, json
from camera_logs.collection.collector import Collector
parameter = inspect.signature(Collector.start_coredump_monitor).parameters.get("monitor_enabled")
print(json.dumps({"monitorEnabledKeywordOnly": bool(parameter and parameter.kind is inspect.Parameter.KEYWORD_ONLY)}))'''
    try:
        result = _run([*prefix, "exec", "-T", "worker", "python", "-c", code], deadline)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return "无法读取 Worker 容器内的 Coredump 监控签名"
    if result.returncode:
        return "无法读取 Worker 容器内的 Coredump 监控签名"
    try:
        payload = json.loads(result.stdout.splitlines()[-1])
    except (IndexError, TypeError, ValueError):
        return "运行 Worker 未返回有效的 Coredump 监控签名"
    if not isinstance(payload, dict) or not isinstance(payload.get("monitorEnabledKeywordOnly"), bool):
        return "运行 Worker 未返回有效的 Coredump 监控签名"
    if payload["monitorEnabledKeywordOnly"]:
        return "Worker 容器内代码支持 monitor_enabled 关键字回调"
    return "Worker 容器内代码不支持 monitor_enabled 关键字回调，可能仍在使用旧代码"


def deploy(component, project, compose_files, env_file, timeout, *, build=True):
    """配置错误在启动前退出；只启动选定组件，等待依赖可用且不移除其它组件。"""
    prefix = _compose(project, compose_files, env_file)
    result = _run([*prefix, "config", "--format", "json"], time.monotonic() + 30)
    if result.returncode:
        raise ValueError("Compose 配置无效或缺少必填项；请对照 deploy/config 中的中文示例检查")
    config = json.loads(result.stdout)
    values = validate(component, config)
    if component == "worker":
        journal = Path(env_file).resolve().parent / f".worker-deployment-recovery-{project}.json"
        recovery = deploy_worker_with_recovery(prefix, timeout, build=build, journal=journal)
        print(f"Worker 部署恢复结果：{json.dumps(recovery, ensure_ascii=False, sort_keys=True)}")
    else:
        command = [*prefix, "up", "--detach"]
        if build:
            command.insert(-1, "--build")
        subprocess.run(command, check=True)
    # 构建与受控关闭有独立阶段预算；健康检查必须从新容器启动后重新计时。
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if component == "database":
            ready = all(_service_ready(project, compose_files, env_file, f"mongo{n}", True, deadline) for n in (1, 2, 3))
            jobs = ("key-init", "mongo1-user-init", "mongo2-user-init", "mongo3-user-init", "mongo-init")
            ready = ready and all(completed_successfully(prefix, job, deadline) for job in jobs)
        elif component == "worker":
            ready = _service_ready(project, compose_files, env_file, "worker", False, deadline) and worker_ready(prefix, deadline)
        else:
            service = "api" if component == "backend" else "frontend"
            ready = _service_ready(project, compose_files, env_file, service, True, deadline)
            if component == "frontend" and ready:
                ready = frontend_backend_ready(config)
        if ready:
            print(f"{component} 部署健康检查通过；容器已设置服务器重启后自动恢复")
            if component == "worker":
                print(f"采集节点：{values['NODE_ID']}；请在后台节点配置中核对公布地址与容量")
                # 使用已经存在的健康检查截止时间；诊断只读且失败不会回滚已健康的采集节点。
                print(f"Worker 运行诊断：{worker_runtime_diagnostic(prefix, deadline)}")
            return
        time.sleep(min(2, max(0, deadline-time.monotonic())))
    raise RuntimeError(f"{component} 健康检查超时；请检查该组件容器日志和跨主机网络")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--component", choices=("frontend", "backend", "worker", "database"), required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--compose-file", type=Path, required=True, action="append")
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=float(os.getenv("DEPLOY_HEALTH_TIMEOUT", "240")))
    parser.add_argument("--no-build", action="store_true", help="镜像已由完整部署阶段构建，不重复构建")
    args = parser.parse_args()
    try:
        deploy(args.component, args.project, args.compose_file, args.env_file, args.timeout, build=not args.no_build)
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        # CalledProcessError 的命令不含凭据；不输出 Compose 原始配置或数据库连接字符串。
        import sys
        print(f"部署未完成：{error}；已有数据未删除", file=sys.stderr)
        raise SystemExit(1)
