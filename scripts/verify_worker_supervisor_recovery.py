"""验证父监督器接管、管理员重启及 child 强杀后的持久恢复。

本脚本只连接回环 MongoDB，随机数据库、随机节点端口和临时 ``LOG_ROOT``。它启动
标准 ``python -m camera_logs.worker`` 父子进程，故意只 SIGKILL 自己创建的父进程，
从其 fsync journal 读取 child 的精确 PID/创建时间。替换父进程必须接管同一 child，
不能重启或误认其已经关闭；随后脚本以持久管理员等价请求触发内部受理，验证旧 child
物理退出、新实例健康和 COMPLETED 的顺序。最后精确强杀该新 child，验证父进程以系统
恢复请求补齐关闭证明并得到第三个实例。另起不同 NODE_ID 共享同一 LOG_ROOT，确保 journal
哈希目录不冲突。失败时只输出随机路径和有限日志尾部，永不输出令牌或口令。
"""

from __future__ import annotations

import asyncio
import json
import secrets
import signal
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import psutil
from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from camera_logs.common.config import Settings
from camera_logs.common.database import now
from camera_logs.node.worker_supervisor import supervisor_journal_path
from verify_cross_worker_ssh_resume import environment, free_port, local_mongo_uri


def check(condition: bool, message: str) -> None:
    """以明确的验收语义中止，避免异常栈掩盖进程所有权问题。"""
    if not condition:
        raise AssertionError(message)


def process_identity(value: dict) -> tuple[int, float]:
    """提取并校验 journal 的精确 PID 身份，拒绝按 PID 猜测进程归属。"""
    child = value.get("child") if isinstance(value, dict) else None
    check(isinstance(child, dict), "supervisor journal 缺少 child 身份")
    pid, created = child.get("pid"), child.get("createTime")
    check(isinstance(pid, int) and isinstance(created, (int, float)), "journal child PID 或创建时间无效")
    return pid, float(created)


def exact_process_alive(pid: int, created: float) -> bool:
    """仅在 PID 仍指向脚本记录的同一进程时才承认其存活。"""
    try:
        process = psutil.Process(pid)
        return process.is_running() and abs(process.create_time() - created) <= .01
    except psutil.Error:
        return False


async def wait_for(predicate, message: str, *, timeout: float = 45) -> object:
    """有界等待异步状态，超时保留调用方指定的合同描述。"""
    async with asyncio.timeout(timeout):
        while True:
            value = await predicate()
            if value:
                return value
            await asyncio.sleep(.2)


async def wait_journal(settings: Settings) -> dict:
    """等待父进程完成第一条 durable CHILD_RUNNING 记录。"""
    path = supervisor_journal_path(settings)

    async def read():
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return None
        if isinstance(value, dict) and value.get("phase") == "CHILD_RUNNING":
            return value
        return None

    return await wait_for(read, "父监督器未写入 CHILD_RUNNING journal")


async def wait_node(database, node_id: str, port: int) -> dict:
    """同时等待 Mongo 精确实例与其实际 HTTP child ready，拒绝旧端口假阳性。"""
    async def ready():
        node = await database.nodes.find_one({"id": node_id})
        instance = node.get("workerInstanceId") if node else None
        if not isinstance(instance, str):
            return None
        try:
            async with httpx.AsyncClient(timeout=1, trust_env=False) as client:
                response = await client.get(f"http://127.0.0.1:{port}/internal/worker-ready")
            if response.status_code == 401:
                # 就绪路由必须有 token；匿名不可读本身不能证明精确实例。
                return node
        except httpx.HTTPError:
            return None
        return None

    return await wait_for(ready, f"节点 {node_id} 未取得 Worker 实例")


async def ready_instance(port: int, token: str, instance_id: str) -> bool:
    """读取 child 的精确 ready 响应，避免只以监听 socket 判定接管成功。"""
    try:
        async with httpx.AsyncClient(timeout=1, trust_env=False) as client:
            response = await client.get(
                f"http://127.0.0.1:{port}/internal/worker-ready",
                headers={"Authorization": "Bearer " + token},
            )
        return response.status_code == 200 and response.json() == {"ready": True, "instanceId": instance_id}
    except httpx.HTTPError:
        return False


async def start_parent(env: dict[str, str], log) -> asyncio.subprocess.Process:
    """只通过标准模块入口创建本轮父监督器。"""
    return await asyncio.create_subprocess_exec(
        sys.executable, "-m", "camera_logs.worker", cwd=ROOT, env=env, stdout=log, stderr=log,
    )


async def stop_owned_parent(process: asyncio.subprocess.Process) -> None:
    """回收脚本创建的父进程；不使用 killpg，以免越界结束 child。"""
    if process.returncode is None:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 12)
        except TimeoutError:
            process.kill()
            await process.wait()


def terminate_exact_child(identity: tuple[int, float]) -> None:
    """finally 仅结束 journal 可证明由本轮父进程创建的孤儿 child。"""
    pid, created = identity
    if exact_process_alive(pid, created):
        psutil.Process(pid).terminate()


async def assert_socket_closed(port: int) -> None:
    """父子都收尾后验证专属监听端口没有遗留服务。"""
    async def closed():
        try:
            _reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            return True
        writer.close()
        await writer.wait_closed()
        return False

    await wait_for(closed, f"端口 {port} 在回收后仍可连接", timeout=15)


async def request_restart(database, node_id: str, port: int, token: str, instance_id: str) -> str:
    """构造管理员已持久化的等价请求，并向精确旧 child 获取真实受理。"""
    request_id = uuid4().hex
    await database.worker_restart_requests.insert_one({
        "id": request_id, "nodeId": node_id, "targetWorkerInstanceId": instance_id,
        "status": "PENDING", "active": True, "requestedBy": "supervisor-recovery-probe",
        "createdAt": now(), "updatedAt": now(), "expiresAt": now() + timedelta(days=1),
    })
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        response = await client.post(
            f"http://127.0.0.1:{port}/internal/worker-restart",
            headers={"Authorization": "Bearer " + token},
            json={"requestId": request_id, "targetWorkerInstanceId": instance_id},
        )
    check(response.status_code == 202, f"旧 child 未受理持久重启请求: HTTP {response.status_code}")
    return request_id


def record_direct_children(parent: asyncio.subprocess.Process, identities: list[tuple[int, float]]) -> None:
    """从脚本创建的父进程读取直接子进程，补足重启后 journal 已清理的回收来源证据。"""
    if parent.returncode is not None:
        return
    try:
        for child in psutil.Process(parent.pid).children(recursive=False):
            identity = (child.pid, child.create_time())
            if identity not in identities:
                identities.append(identity)
    except psutil.Error:
        return


async def main() -> None:
    """执行接管、受控重启、child 强杀恢复和共享日志根隔离验收。"""
    configured = Settings()
    if not local_mongo_uri(configured.mongo_uri):
        raise RuntimeError("本验证仅允许所有成员均为回环地址的 MongoDB")
    database_name, token, key, password = (
        "supervisor_recovery_" + uuid4().hex,
        secrets.token_urlsafe(32), Fernet.generate_key().decode(), secrets.token_urlsafe(24),
    )
    root = Path(tempfile.mkdtemp(prefix="camera-supervisor-recovery-"))
    database = AsyncMongoClient(configured.mongo_uri, serverSelectionTimeoutMS=5000, tz_aware=True,
                                w="majority", journal=True)[database_name]
    parents: list[asyncio.subprocess.Process] = []
    child_identities: list[tuple[int, float]] = []
    logs = []
    ports: list[int] = []
    failed = True
    try:
        primary_port, other_port = free_port(), free_port()
        ports.extend([primary_port, other_port])
        primary_id, other_id = "supervisor-primary", "supervisor-other"
        primary_env = environment(database_name, configured.mongo_uri, root, primary_id, primary_port, token, key, password)
        other_env = environment(database_name, configured.mongo_uri, root, other_id, other_port, token, key, password)
        primary_settings = Settings(**{k.lower(): v for k, v in {
            "DATABASE_NAME": database_name, "NODE_ID": primary_id, "LOG_ROOT": str(root), "NODE_PORT": primary_port,
        }.items()})
        other_settings = Settings(**{k.lower(): v for k, v in {
            "DATABASE_NAME": database_name, "NODE_ID": other_id, "LOG_ROOT": str(root), "NODE_PORT": other_port,
        }.items()})
        # Settings 的显式构造只用于 journal 路径，真实子进程仍由完整隔离环境启动。
        first_log = (root / "primary-first.log").open("w")
        other_log = (root / "other.log").open("w")
        logs.extend([first_log, other_log])
        first_parent = await start_parent(primary_env, first_log)
        other_parent = await start_parent(other_env, other_log)
        parents.extend([first_parent, other_parent])
        first_journal, other_journal = await asyncio.gather(wait_journal(primary_settings), wait_journal(other_settings))
        first_identity, other_identity = process_identity(first_journal), process_identity(other_journal)
        child_identities.extend([first_identity, other_identity])
        check(supervisor_journal_path(primary_settings) != supervisor_journal_path(other_settings), "不同 NODE_ID 共享 LOG_ROOT 的 journal 路径冲突")
        check(exact_process_alive(*first_identity) and exact_process_alive(*other_identity), "初始 child 未按 journal 精确存活")
        first_node, _other_node = await asyncio.gather(wait_node(database, primary_id, primary_port), wait_node(database, other_id, other_port))
        old_instance = first_node["workerInstanceId"]
        check(first_identity[0] != other_identity[0], "不同 NODE_ID 异常共用了同一 child PID")
        check(await ready_instance(primary_port, token, old_instance), "初始 child 没有精确 ready 证明")

        # 唯一故意崩溃动作：只 SIGKILL 这个脚本启动的父，绝不杀进程组。
        first_parent.send_signal(signal.SIGKILL)
        await asyncio.wait_for(first_parent.wait(), 12)
        check(exact_process_alive(*first_identity), "父崩溃后旧 child 意外退出，未覆盖遗留 child 接管")
        replacement_log = (root / "primary-replacement.log").open("w")
        logs.append(replacement_log)
        replacement_parent = await start_parent(primary_env, replacement_log)
        parents.append(replacement_parent)

        async def attached():
            node = await database.nodes.find_one({"id": primary_id, "workerInstanceId": old_instance})
            return node if node and exact_process_alive(*first_identity) and await ready_instance(primary_port, token, old_instance) else None

        await wait_for(attached, "替换父进程未接管同一存活 child", timeout=30)
        check(replacement_parent.returncode is None, "接管期间替换父进程提前退出")
        check((await database.nodes.count_documents({"id": primary_id})) == 1, "接管后同 NODE_ID 生成重复节点实例")
        journal_after_attach = json.loads(supervisor_journal_path(primary_settings).read_text(encoding="utf-8"))
        check(process_identity(journal_after_attach) == first_identity, "接管后 journal 错误改写为新 child")

        request_id = await request_restart(database, primary_id, primary_port, token, old_instance)

        async def completed():
            value = await database.worker_restart_requests.find_one({"id": request_id})
            return value if value and value.get("status") == "COMPLETED" else None

        result = await wait_for(completed, "受控重启未到达 COMPLETED", timeout=90)
        new_node = await database.nodes.find_one({"id": primary_id})
        new_instance = new_node.get("workerInstanceId") if new_node else None
        check(isinstance(new_instance, str) and new_instance != old_instance, "COMPLETED 未对应新的 Worker 实例")
        check(not exact_process_alive(*first_identity), "COMPLETED 后旧 child 仍存活")
        check(await ready_instance(primary_port, token, new_instance), "COMPLETED 后新实例没有精确 ready 证明")
        check(result.get("active") is False, "COMPLETED 请求仍保持 active")
        completed_journal = json.loads(supervisor_journal_path(primary_settings).read_text(encoding="utf-8"))
        check(completed_journal.get("phase") == "CHILD_RUNNING", "COMPLETED 后 journal 未回到 CHILD_RUNNING")
        completed_identity = process_identity(completed_journal)
        check(completed_identity != first_identity, "COMPLETED 后 journal 仍指向旧 child")
        check(exact_process_alive(*completed_identity), "COMPLETED 后 journal 中的新 child 未精确存活")
        check(completed_journal.get("targetInstanceId") == new_instance, "COMPLETED 后 journal 未保存新实例身份")
        child_identities.append(completed_identity)

        # 只对刚从精确 journal 读取、且仍保持同一 create_time 的本轮 child 强制终止。
        # 父进程必须把它当作系统恢复：旧实例关闭证明先落库，再启动第三个实例。
        psutil.Process(completed_identity[0]).kill()

        async def child_stopped():
            return not exact_process_alive(*completed_identity)

        await wait_for(
            child_stopped,
            "精确强杀后的 child 仍存活",
            timeout=15,
        )

        async def system_recovered():
            requests = [
                item
                async for item in database.worker_restart_requests.find(
                    {
                        "nodeId": primary_id,
                        "targetWorkerInstanceId": new_instance,
                        "systemRecovery": True,
                    }
                )
            ]
            for item in requests:
                if item.get("status") == "COMPLETED":
                    return item
            return None

        system_result = await wait_for(
            system_recovered,
            "child SIGKILL 后系统恢复未到达 COMPLETED",
            timeout=90,
        )
        recovered_node = await database.nodes.find_one({"id": primary_id})
        recovered_instance = recovered_node.get("workerInstanceId") if recovered_node else None
        check(
            isinstance(recovered_instance, str) and recovered_instance not in {old_instance, new_instance},
            "系统恢复未产生第三个 Worker 实例",
        )
        check(await ready_instance(primary_port, token, recovered_instance), "强杀恢复后的实例没有精确 ready 证明")
        recovered_journal = json.loads(supervisor_journal_path(primary_settings).read_text(encoding="utf-8"))
        recovered_identity = process_identity(recovered_journal)
        check(recovered_journal.get("phase") == "CHILD_RUNNING", "强杀恢复后 journal 未回到 CHILD_RUNNING")
        check(recovered_identity not in {first_identity, completed_identity}, "强杀恢复错误复用了旧 child 身份")
        check(exact_process_alive(*recovered_identity), "强杀恢复后的 journal child 未精确存活")
        check(system_result.get("active") is False, "系统恢复请求仍保持 active")
        child_identities.append(recovered_identity)
        failed = False
        print(json.dumps({"passed": True, "requestStatus": result["status"], "sameChildAttached": True,
                          "oldChildExited": True, "forcedChildRecovered": True,
                          "sharedLogRootIsolated": True}, ensure_ascii=False))
    finally:
        # journal 可能在异常路径尚未保存新 child，故从仍属本脚本的父进程补充来源证据。
        for process in parents:
            record_direct_children(process, child_identities)
        for process in reversed(parents):
            await stop_owned_parent(process)
        for identity in child_identities:
            terminate_exact_child(identity)
        await asyncio.sleep(.25)
        for log in logs:
            try:
                log.flush()
                if failed:
                    tail = Path(log.name).read_text(encoding="utf-8", errors="replace")[-3000:]
                    if tail:
                        print(f"{Path(log.name).name} tail:\n{tail}")
            finally:
                log.close()
        try:
            for port in ports:
                await assert_socket_closed(port)
        finally:
            await database.client.drop_database(database_name)
            await database.client.close()
            for path in sorted(root.rglob("*"), reverse=True):
                if path.is_file() or path.is_symlink():
                    path.unlink(missing_ok=True)
                elif path.is_dir():
                    path.rmdir()
            root.rmdir()


if __name__ == "__main__":
    asyncio.run(main())
