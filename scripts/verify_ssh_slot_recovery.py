"""验证真实 SSH 关闭后未知名额删除的 Worker 收尾。

脚本只监听回环 AsyncSSH 服务，并只创建随机 MongoDB 数据库与临时日志目录。
它在 ``ssh_connection_slots.update_one`` 这个唯一 Mongo 边界前两次执行 ``$pull``
时注入取消，模拟 Mongo 已接收或未接收删除都无法判断的窗口。生产
``_SshConnection.close`` 必须先完成真实 ``wait_closed``，随后
``SessionRuntime``/``Worker`` 才能使用 ``release_confirmed`` 协调同一 token。

不连接实体设备，不停止 Mongo 容器，也不修改已有集合。运行后会删除自己的随机库。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import ipaddress
import json
import logging
import tempfile
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import asyncssh
from camera_logs.collection.connections import connect
from camera_logs.collection.runtime import SessionRuntime
from camera_logs.collection.slave_shell import ShellBootstrap
from camera_logs.collection.slave_ssh import close_bootstrap
from camera_logs.collection.ssh_admission import SshAdmission, normalize_ssh_endpoint
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository
from camera_logs.logs import compression
from camera_logs.node.cleanup import runtime_counts
from camera_logs.node.worker import Worker
from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient
from pymongo.uri_parser import parse_uri

logger = logging.getLogger(__name__)


def local_mongo_uri(uri: str) -> bool:
    """只允许所有 Mongo 主机为回环地址，避免随机库误落到外部环境。"""
    if uri.startswith("mongodb+srv://"):
        return False
    try:
        nodes = parse_uri(uri)["nodelist"]
        return bool(nodes) and all(
            host == "localhost" or ipaddress.ip_address(host).is_loopback
            for host, _port in nodes
        )
    except Exception:  # noqa: BLE001 - 地址不能证明本机时宁可拒绝。
        return False


class ServerConnections:
    """记录真实 AsyncSSH 传输的活动数，不能用 Mongo claim 代替 socket 证据。"""

    def __init__(self) -> None:
        self.active = 0
        self.peak = 0

    def opened(self) -> None:
        self.active += 1
        self.peak = max(self.peak, self.active)

    def closed(self) -> None:
        self.active -= 1
        if self.active < 0:
            raise AssertionError("回环 SSH 活动连接计数小于零")


async def wait_for(value: Any, expected: int, *, timeout: float = 5) -> None:
    """等待异步 socket 回调收敛，超时时保留实际值而非隐藏生命周期问题。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value() == expected:
            return
        await asyncio.sleep(.02)
    raise AssertionError(f"活动 SSH 连接未收敛 expected={expected} actual={value()}")


@asynccontextmanager
async def temporary_log_root(before_cleanup: Callable[[], Awaitable[None]] | None = None):
    """在删除验证目录前先停日志生产者，再收敛归档进程。"""
    with tempfile.TemporaryDirectory(prefix="camera-ssh-slot-recovery-") as temporary:
        try:
            yield Path(temporary)
        finally:
            try:
                if before_cleanup is not None:
                    await before_cleanup()
            finally:
                # Collector.stop 只结束会话；它派生的归档进程仍可能写入 log_root。
                # 必须在 TemporaryDirectory 退出前真正排空或终止该进程，不能靠 sleep 掩盖竞态。
                await compression.shutdown_compression(timeout_seconds=5)


def task(identifier: str, port: int, node_id: str, *, run_id: str | None = None) -> dict[str, Any]:
    """构造足以经过运行时和 Worker 收尾的 SSH 任务，不发送设备正文。"""
    return {
        "id": identifier,
        "runId": run_id or f"{identifier}-run",
        "generation": 1,
        "nodeId": node_id,
        "protocol": "SSH",
        "ip": "127.0.0.1",
        "port": port,
        "username": "verify",
        "desiredState": "RUNNING",
        "status": "PENDING",
        "storageIdentity": identifier,
        "initialCommands": [],
        "scheduledCommands": [],
        "logIdleTimeoutSeconds": 60,
    }


async def verify(uri: str | None = None, *, bootstrap: bool = False) -> dict[str, object]:
    """驱动真实 close/reconcile/release，并核验只删除目标 token。"""
    uri = uri or Settings().mongo_uri
    if not local_mongo_uri(uri):
        raise RuntimeError("本验证只允许回环 MongoDB URI")

    database_name = f"ssh_slot_recovery_verify_{uuid4().hex}"
    client = AsyncMongoClient(uri, serverSelectionTimeoutMS=5000, tz_aware=True, w="majority", journal=True)
    server: Any = None
    runtime: SessionRuntime | None = None
    tracker = ServerConnections()
    injection_count = 0

    async def close_scoped_resources() -> None:
        """临时目录删除前停掉可能继续写日志的运行时与回环 SSH server。"""
        if runtime is not None:
            try:
                await runtime.stop()
            except Exception as error:  # noqa: BLE001 - 主验证异常优先，仍继续关闭 server 与归档。
                logger.warning("验证器 finally 的运行时收尾失败 errorType=%s", type(error).__name__)
        if server is not None:
            server.close()
            await server.wait_closed()

    try:
        hello = await client.admin.command("hello")
        if not hello.get("setName"):
            raise RuntimeError("SSH 名额恢复验证需要 MongoDB 副本集")

        async with temporary_log_root(close_scoped_resources) as temporary:
            log_root = Path(temporary) / "logs"
            settings = Settings(
                _env_file=None,
                mongo_uri=uri,
                database_name=database_name,
                encryption_key=Fernet.generate_key().decode(),
                log_root=log_root,
                node_id="slot-recovery-worker",
                start_background=False,
            )
            repo = Repository(client[database_name], settings)
            await repo.initialize()

            class Server(asyncssh.SSHServer):
                """只提供真实认证和可正常关闭的 shell，不输出设备日志正文。"""

                def connection_made(self, _connection: Any) -> None:
                    tracker.opened()

                def connection_lost(self, _error: Exception | None) -> None:
                    tracker.closed()

                def begin_auth(self, username: str) -> bool:
                    return username == "verify"

                def password_auth_supported(self) -> bool:
                    return True

                def validate_password(self, username: str, password: str) -> bool:
                    return username == "verify" and password == "verify-password"

            async def shell(process: Any) -> None:
                # 真实 SSH 采集器会探测 shell；提示符让协议初始化及时完成，但不发送设备正文。
                process.stdout.write("BusyBox built-in shell (ash)\n# ")
                await process.stdout.drain()
                await process.stdin.read()

            server = await asyncssh.listen(
                "127.0.0.1", 0, server_factory=Server, process_factory=shell,
                server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")], line_editor=False,
            )
            port = server.get_port()
            target = task("slot-recovery-target", port, settings.node_id)
            if bootstrap:
                # 模拟从机任务保存22端口，而工厂实际连接共享服务的动态端口。
                target["port"] = 22
            target["resourceId"] = "slot-recovery-resource"
            target["passwordEncrypted"] = repo.encrypt("verify-password")
            same_endpoint = task("slot-recovery-other", port, "other-worker")
            other_port = task("slot-recovery-other-endpoint", port + 1, "other-worker")
            await repo.db.resources.insert_one({
                "id": target["resourceId"], "ip": target["ip"], "deletedAt": None,
                "healthStatus": "ONLINE",
            })
            await repo.db.tasks.insert_one(target.copy())
            await repo.db.runs.insert_one({"id": target["runId"], "taskId": target["id"]})
            await repo.db.endpoint_locks.insert_one({"taskId": target["id"], "runId": target["runId"]})

            endpoint = normalize_ssh_endpoint(target["ip"], port)
            other_endpoint = normalize_ssh_endpoint(other_port["ip"], other_port["port"])
            await repo.db.ssh_connection_slots.insert_one({
                "_id": endpoint,
                "claims": [
                    {"taskId": same_endpoint["id"], "runId": same_endpoint["runId"],
                     "generation": same_endpoint["generation"], "nodeId": same_endpoint["nodeId"],
                     "token": "other-owner-token", "port": port},
                ],
            })
            await repo.db.ssh_connection_slots.insert_one({
                "_id": other_endpoint,
                "claims": [
                    {"taskId": other_port["id"], "runId": other_port["runId"],
                     "generation": other_port["generation"], "nodeId": other_port["nodeId"],
                     "token": "other-endpoint-token", "port": other_port["port"]},
                ],
            })

            # 仅此 Mongo 方法边界注入一次。真实 socket、运行时和 Worker 其余写入都不替换。
            slots = repo.db.ssh_connection_slots
            collection_type = type(slots)
            original_update_one = collection_type.update_one

            async def cancel_first_release(
                collection: Any, filter: dict[str, Any], update: dict[str, Any], *args: Any, **kwargs: Any,
            ) -> Any:
                nonlocal injection_count
                if (collection.database.name == database_name
                        and collection.name == "ssh_connection_slots"
                        and "$pull" in update and injection_count < 2):
                    injection_count += 1
                    raise asyncio.CancelledError("injected uncertain Mongo $pull")
                return await original_update_one(collection, filter, update, *args, **kwargs)

            collection_type.update_one = cancel_first_release

            async def admitted_connect(config: dict[str, Any]) -> Any:
                actual = dict(config) | ({"port": port} if bootstrap else {})
                admission = SshAdmission(repo, actual)
                connection = await connect(actual | {"_sshAdmission": admission})
                if bootstrap:
                    # 真实临时引导连接先关闭，Mongo 删除未知必须经外层包装保真到运行时。
                    await close_bootstrap(ShellBootstrap(connection, config), config)
                    raise AssertionError("故障注入应阻止引导工厂正常返回")
                return connection

            try:
                runtime = SessionRuntime(repo, target, admitted_connect)
                worker = Worker(repo)
                worker.active[target["id"]] = runtime
                if bootstrap:
                    await asyncio.wait_for(asyncio.shield(runtime.background), timeout=15)
                    if runtime.connection_uncertain is None:
                        raise AssertionError("bootstrap关闭未知未到达运行时")
                else:
                    await wait_for(lambda: tracker.active, 1)

                # 每次失败都先由 Worker 标 BLOCKED 并记录同一 runtime；不得把 Mongo
                # 结果未知伪装成成功。退避到期后，真实 retry_blocked_cleanup 根据 RUNNING
                # 意图走关闭收据恢复，最终才可以解除阻塞。
                worker.cleanup_backoff[id(runtime)] = (1, 0)
                try:
                    await worker.finish_runtime(runtime, "release")
                except asyncio.CancelledError as error:
                    raise AssertionError("Mongo 取消不能取消验证器收尾协程") from error
                except Exception as error:
                    if error.__class__.__name__ != "SshSlotUncertain":
                        raise
                blocked = await repo.db.tasks.find_one({"id": target["id"]})
                if (blocked is None or blocked.get("status") != "BLOCKED"
                        or blocked.get("desiredState") != "RUNNING"
                        or target["id"] not in worker.active):
                    raise AssertionError(f"首次未知收尾未保留可恢复状态 task={blocked!r}")

                if runtime_counts(worker)["cleanupTasks"] != 1:
                    raise AssertionError("未知收尾应计入等待回收")

                # reader 与控制收尾会竞争同一个 close 锁。第二次注入可能由 reader
                # 消费，随后同一 Worker 的重试应以关闭收据完成恢复，而非无限 BLOCKED。
                worker.cleanup_backoff[id(runtime)] = (2, 0)
                if not await worker.retry_blocked_cleanup(runtime):
                    raise AssertionError("两次未知删除后 Worker 未执行本机收尾重试")
                await wait_for(lambda: tracker.active, 0)
            finally:
                collection_type.update_one = original_update_one

            saved = await repo.db.tasks.find_one({"id": target["id"]})
            same_slot = await repo.db.ssh_connection_slots.find_one({"_id": endpoint})
            protected_slot = await repo.db.ssh_connection_slots.find_one({"_id": other_endpoint})
            if injection_count != 2:
                raise AssertionError(f"Mongo $pull 注入次数应为2，实际为{injection_count}")
            if saved is None or saved.get("status") == "BLOCKED" or saved.get("nodeId") is not None:
                raise AssertionError(f"目标任务未完成正常收尾 task={saved!r}")
            if runtime_counts(worker)["cleanupTasks"] != 0:
                raise AssertionError("成功收尾后等待回收没有归零")
            if target["id"] in worker.active:
                raise AssertionError("Worker active 残留目标运行")
            if await repo.db.endpoint_locks.count_documents({"taskId": target["id"]}) != 0:
                raise AssertionError("目标端点锁在收尾后仍残留")
            same_claims = (same_slot or {}).get("claims", [])
            if any(claim.get("taskId") == target["id"] for claim in same_claims):
                raise AssertionError(f"目标 SSH 名额未清除 slot={same_slot!r}")
            if [claim.get("token") for claim in same_claims] != ["other-owner-token"]:
                raise AssertionError(f"同端点其他 owner 被误伤 slot={same_slot!r}")
            if [claim.get("token") for claim in (protected_slot or {}).get("claims", [])] != ["other-endpoint-token"]:
                raise AssertionError(f"其它 endpoint 被误伤 slot={protected_slot!r}")

            # 关闭已确认且 Worker 已移除 active 后，重复同一收尾不能恢复旧 owner 或改写终态。
            await worker.finish_runtime(runtime, "release", already_stopped=True)
            repeated = await repo.db.tasks.find_one({"id": target["id"]})
            if repeated != saved:
                raise AssertionError("重复 Worker 收尾改变了已完成任务")

            body_files = [item async for item in repo.db.files.find({"taskId": target["id"]})]
            body_bytes = b"".join(
                Path(item["path"]).read_bytes() for item in body_files if Path(item["path"]).exists()
            )
            return {
                "passed": True,
                "temporaryDatabase": database_name,
                "mongoUri": uri,
                "releaseConfirmed": True,
                "bootstrapClosePath": bootstrap,
                "configuredPort": target["port"],
                "actualPort": port,
                "cleanupTasks": runtime_counts(worker)["cleanupTasks"],
                "injectedPullCancellationCount": injection_count,
                "finalTaskStatus": saved.get("status"),
                "activeRuntimes": len(worker.active),
                "activeSshConnections": tracker.active,
                "peakSshConnections": tracker.peak,
                "targetClaimRemoved": True,
                "sameEndpointOtherOwnerPreserved": True,
                "otherEndpointPreserved": True,
                "twoUnknownFinalizationsRecovered": True,
                "repeatedWorkerFinalizeIdempotent": True,
                "bodyScenario": "shell-prompt-only-no-device-log-output",
                "bodyFileCount": len(body_files),
                "bodyBytes": len(body_bytes),
                "bodySha256": hashlib.sha256(body_bytes).hexdigest(),
                "noDeviceAccess": True,
            }
    finally:
        await client.drop_database(database_name)
        deleted = database_name not in await client.list_database_names()
        await client.close()
        if not deleted:
            raise AssertionError("SSH 名额恢复验证临时数据库没有删除")


def main() -> None:
    """提供可审计 CLI；默认只访问用户授权的回环 Mongo7 容器。"""
    parser = argparse.ArgumentParser(description="验证 SSH release_confirmed 名额恢复")
    parser.add_argument("--mongo-uri", default=Settings().mongo_uri)
    parser.add_argument("--bootstrap", action="store_true", help="经过真实从机引导关闭包装路径")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(verify(args.mongo_uri, bootstrap=args.bootstrap)), ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
