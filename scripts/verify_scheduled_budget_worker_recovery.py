"""以真实 MongoDB 与 Worker 验证定时预算跨重部署及人工重置的完整边界。

脚本仅连接回环 MongoDB，创建随机数据库、独立 Fernet 密钥、回环 SSH 设备及临时
日志目录。第一段通过正式 API 启动 Worker、发送 SIGTERM 并由替换 Worker 接续定时
命令；第二段调用正式任务事务入口，验证人工重置意图、预算锚归档保护及取消回滚。
无论成功或失败，finally 都会停止子进程并删除随机数据库和临时目录，不连接真实设备。
"""

import asyncio
import json
import secrets
import signal
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import psutil
from camera_logs.commands.history import execution_history
from camera_logs.commands.reservation import reserve_scheduled
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.common.models import TaskPatch
from camera_logs.common.run_archive_chunks import archive_chunk
from camera_logs.tasks.claim import claim_task
from camera_logs.tasks.control import request_control
from camera_logs.tasks.editing import edit_task
from camera_logs.tasks.recovery import request_blocked_restart
from cross_worker_ssh_resume_source import DeviceInfoSource, SshSource
from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient
from verify_cross_worker_ssh_resume import (
    ROOT,
    environment,
    free_port,
    local_mongo_uri,
    operation,
    wait_admissible_node,
    wait_ready,
    wait_task,
)


def check(condition, message):
    """用不含秘密的说明中止验证。"""
    if not condition:
        raise AssertionError(message)


async def start_worker(database, uri, root, node_id, port, token, key, password, log):
    """以同一节点身份启动替换 Worker，模拟部署进程重建而非新逻辑任务。"""
    return await asyncio.create_subprocess_exec(
        sys.executable, "-m", "camera_logs.worker", cwd=ROOT,
        env=isolated_environment(database, uri, root, node_id, port, token, key, password), stdout=log, stderr=log,
        start_new_session=True,
    )


async def recovery_phase(environment_values, phase, token, instance):
    """以正式 CLI 绑定旧实例并在物理退出后完成最终快照，输出只接受最后一行 JSON。"""
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "camera_logs.node.deployment_recovery", phase,
        "--token", token, "--expected-instance", instance, cwd=ROOT, env=environment_values,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        output, error = await asyncio.wait_for(process.communicate(), 45)
    except TimeoutError as failure:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 10)
        except TimeoutError:
            process.kill()
            await process.wait()
        raise RuntimeError(f"部署恢复 {phase} CLI 超时，已结束验证子进程") from failure
    if process.returncode:
        raise RuntimeError(f"部署恢复 {phase} CLI 失败 exit={process.returncode}: {error.decode(errors='replace')[-1000:]}")
    try:
        return json.loads(output.decode().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as failure:
        raise RuntimeError(f"部署恢复 {phase} CLI 未返回 JSON 证明") from failure


async def worker_instance(port, token):
    """通过受认证的内部 ready 合同读取真实旧 Worker 实例围栏。"""
    async with httpx.AsyncClient(timeout=5) as client:
        response = await client.get(f"http://127.0.0.1:{port}/internal/worker-ready",
                                    headers={"Authorization": "Bearer " + token})
    response.raise_for_status()
    payload = response.json()
    instance = payload.get("instanceId")
    check(payload.get("ready") is True and isinstance(instance, str) and instance, "旧 Worker 缺少 ready 实例身份")
    return instance


def isolated_environment(database, uri, root, node_id, port, token, key, password, *, start_background=False):
    """覆写所有可能继承自 .env 的可写目录，确保真实验证不触及部署数据。"""
    return environment(database, uri, root / "logs", node_id, port, token, key, password,
                       start_background=start_background) | {
        "API_DATA_ROOT": str(root / "api-data"),
        "ARCHIVE_SCRATCH_ROOT": str(root / "archive-scratch"),
        "ARCHIVE_SPOOL_ROOT": str(root / "archive-spool"),
        "DOWNLOAD_TEMP_ROOT": str(root / "download-temp"),
        "DOWNLOAD_OUTPUT_ROOT": str(root / "download-output"),
    }


async def stop_supervisor(process):
    """等待父监督器完成其 90+5 秒 child 收尾，超时才终止父进程。"""
    children = []
    try:
        children = [(item.pid, item.create_time()) for item in psutil.Process(process.pid).children(recursive=True)]
    except psutil.Error:
        pass
    if process.returncode is None:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 100)
        except TimeoutError:
            for pid, created in children:
                try:
                    item = psutil.Process(pid)
                    if item.is_running() and abs(item.create_time() - created) <= .01:
                        item.terminate()
                except psutil.Error:
                    pass
            process.kill()
            await asyncio.wait_for(process.wait(), 12)
    for pid, created in children:
        try:
            item = psutil.Process(pid)
            if item.is_running() and abs(item.create_time() - created) <= .01:
                raise RuntimeError(f"监督父退出后遗留本脚本 child pid={pid}")
        except psutil.NoSuchProcess:
            pass


async def wait_scheduled_records(database, task_id, expected, processes, message):
    """轮询真实命令记录，进程提前退出则带出失败而不把超时误报为预算不足。"""
    async with asyncio.timeout(45):
        while True:
            records = await database.commands.find({"taskId": task_id, "kind": "SCHEDULED"}).to_list()
            if len(records) >= expected:
                return sorted(records, key=lambda item: item["attempt"])
            if any(process.returncode is not None for process in processes):
                raise RuntimeError(f"{message}: Worker/API 提前退出")
            await asyncio.sleep(.2)


async def archive_in_transaction(repo, run):
    """通过真实副本集事务执行归档块，与领取/预算事务保持相同隔离级别。"""
    async with repo.db.client.start_session() as session:
        async def commit(transaction):
            return await archive_chunk(repo.db, run, now(), transaction)

        return await session.with_transaction(commit)


async def verify_real_worker(uri, database_name, database, root, token, key, password, processes, logs, *, mode):
    """真实 SIGTERM 后的替换 Worker 必须继续旧周期，记录仍绑定新的物理 run。"""
    print(json.dumps({"phase": "worker-starting"}, ensure_ascii=False), flush=True)
    api_port, worker_port, isapi_port = free_port(), free_port(), free_port()
    node_id = "budget-worker-" + mode
    source, device = SshSource(password), DeviceInfoSource(password, isapi_port)
    process_start = len(processes)
    try:
        await device.start()
        await source.start()
        worker_log = (root / "worker-old.log").open("w")
        logs.append(worker_log)
        old_environment = isolated_environment(database_name, uri, root / node_id, node_id, worker_port, token, key, password)
        old_worker = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "camera_logs.worker", cwd=ROOT, env=old_environment,
            stdout=worker_log, stderr=worker_log, start_new_session=True,
        )
        processes.append(old_worker)
        api_log = (root / "api.log").open("w")
        logs.append(api_log)
        api_env = isolated_environment(database_name, uri, root / "api", "budget-api-" + mode, api_port, token, key, password,
                                       start_background=True)
        api_env["ISAPI_TEST_PORT"] = str(isapi_port)
        api = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "scripts.cross_worker_ssh_resume_api", cwd=ROOT,
            env=api_env,
            stdout=api_log, stderr=api_log,
        )
        processes.append(api)
        await wait_ready(f"http://127.0.0.1:{api_port}/health", [api, old_worker])
        await wait_ready(f"http://127.0.0.1:{worker_port}/health", [api, old_worker])
        headers = {"Authorization": "Bearer " + token}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{api_port}", headers=headers, timeout=20) as client:
            response = await client.post("/api/v1/admin/nodes", json={
                "id": node_id, "url": f"http://127.0.0.1:{worker_port}", "capacity": 16, "accepting": True,
            })
            response.raise_for_status()
            await wait_admissible_node(database, node_id)
            standby = None
            if mode == "multi":
                standby_id, standby_port = "budget-worker-standby", free_port()
                standby_log = (root / "worker-standby.log").open("w")
                logs.append(standby_log)
                standby = await start_worker(database_name, uri, root / standby_id, standby_id, standby_port,
                                             token, key, password, standby_log)
                processes.append(standby)
                await wait_ready(f"http://127.0.0.1:{standby_port}/health", [api, old_worker, standby])
                response = await client.post("/api/v1/admin/nodes", json={
                    "id": standby_id, "url": f"http://127.0.0.1:{standby_port}", "capacity": 16, "accepting": False,
                })
                response.raise_for_status()
            resource = await client.post("/api/v1/resources", headers={"Idempotency-Key": "budget-resource-" + uuid4().hex}, json={
                "name": "预算回环设备", "kind": "HIKVISION_NETWORK", "ip": "127.0.0.1", "username": "collector",
                "password": password, "authType": "BASIC",
            })
            resource.raise_for_status()
            resource_value = resource.json()
            created = await client.post("/api/v1/tasks", headers={"Idempotency-Key": "budget-task-" + uuid4().hex}, json={
                "name": "Worker重启预算接续", "description": "", "sharedWith": [], "sharedWithAll": False,
                "protocol": "SSH", "ip": "127.0.0.1", "port": source.port, "username": "collector", "password": password,
                "resourceId": resource_value["id"], "autoStart": True, "initialCommands": [],
                "scheduledCommands": [{"id": "periodic", "command": "scheduled-budget", "intervalSeconds": 2, "totalExecutions": 3}],
            })
            created.raise_for_status()
            task_id = created.json()["id"]
            first = await wait_task(client, task_id, lambda item: item.get("status") == "COLLECTING" and item.get("nodeId") == node_id, "首个 Worker 未领取任务")
            before = await wait_scheduled_records(database, task_id, 2, [api, old_worker], "SIGTERM 前未写入两次定时记录")
            check([item["attempt"] for item in before] == [1, 2], "首个 Worker 的 attempt 不连续")
            stored_before_restart = await database.tasks.find_one({"id": task_id})
            old_scope = stored_before_restart["scheduledBudgetRunId"]
            command_id = stored_before_restart["scheduledCommands"][0]["id"]
            check(old_scope == first["runId"], "首个 Worker 未建立预算锚")
            instance = await worker_instance(worker_port, token)
            recovery_token = secrets.token_hex(16)
            begun = await recovery_phase(old_environment, "begin", recovery_token, instance)
            check(begun.get("token") == recovery_token and begun.get("expectedInstance") == instance,
                  "begin 未回显精确旧实例与令牌")
            if mode == "multi":
                check(standby is not None, "多节点备用 Worker 未启动")
                nodes = (await client.get("/api/v1/admin/nodes")).json()["items"]
                standby_config = next(item for item in nodes if item["id"] == standby_id)
                enabled = await client.patch(f"/api/v1/admin/nodes/{standby_id}", json={
                    "version": standby_config["version"], "accepting": True,
                })
                enabled.raise_for_status()
                still_old = (await client.get(f"/api/v1/tasks/{task_id}")).json()
                check(still_old.get("nodeId") == node_id and still_old.get("runId") == first["runId"],
                      "begin 后启用备用节点时旧任务已提前迁移")
                replacement, successor_node = standby, standby_id
            print(json.dumps({"phase": "begin-sigterm-after-two-attempts", "mode": mode}, ensure_ascii=False), flush=True)
            old_worker.send_signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(old_worker.wait(), 100)
            except TimeoutError as error:
                raise RuntimeError("SIGTERM 后监督父进程超过100秒未完成90+5秒收尾") from error
            finalized = await recovery_phase(old_environment, "finalize", recovery_token, instance)
            check(finalized.get("proved", 0) >= 1, "finalize 未写入旧运行关闭证明")
            if mode == "single":
                await wait_task(client, task_id,
                                lambda item: item.get("nodeId") is None and item.get("desiredState") == "RUNNING",
                                "finalize 后未释放旧运行")
            old_run = await database.runs.find_one({"id": first["runId"]})
            check(bool(old_run and old_run.get("endedAt")), "SIGTERM 后旧物理运行没有结束")
            if mode == "single":
                replacement_log = (root / "worker-new.log").open("w")
                logs.append(replacement_log)
                replacement = await start_worker(
                    database_name, uri, root / node_id, node_id, worker_port, token, key, password, replacement_log,
                )
                processes.append(replacement)
                await wait_ready(f"http://127.0.0.1:{worker_port}/health", [api, replacement])
                successor_node = node_id
            else:
                # 备用节点已在 begin 后启用；SIGTERM 窗口允许它在 finalize 前自然接续。
                pass
            print(json.dumps({"phase": "replacement-ready"}, ensure_ascii=False), flush=True)
            second = await wait_task(client, task_id, lambda item: item.get("status") == "COLLECTING" and item.get("nodeId") == successor_node and item.get("runId") != first["runId"], "替换 Worker 未建立新运行")
            records = await wait_scheduled_records(database, task_id, 3, [api, replacement], "替换 Worker 未接续剩余预算")
            check([item["attempt"] for item in records] == [1, 2, 3], "跨 Worker attempt 未连续")
            check({item["runId"] for item in records[:2]} == {first["runId"]} and records[2]["runId"] == second["runId"], "执行记录未保持实际物理运行")
            await asyncio.sleep(4.2)  # 至少跨越两个二秒 interval，排除耗尽后仍第4次实际写入。
            records = await database.commands.find({"taskId": task_id, "kind": "SCHEDULED"}).to_list()
            command_count = sum(line == "scheduled-budget" for shell in source.command_lines() for line in shell)
            check(len(records) == 3 and command_count == 3, "预算耗尽后仍向真实 SSH socket 发送第4次命令")
            task = await database.tasks.find_one({"id": task_id})
            check(task["scheduledBudgetRunId"] == old_scope and second["runId"] != old_scope, "自动重部署错误重置预算范围")
            budget = await database.budgets.find_one({"_id": old_scope + ":" + command_id})
            check(budget and budget["attempts"] == 3, "旧范围预算未由替换 Worker 消耗")
            runs_before_pause = await database.runs.count_documents({"taskId": task_id})
            paused = await client.post(f"/api/v1/tasks/{task_id}/pause")
            paused.raise_for_status()
            await operation(client, paused.json()["id"])
            await wait_task(client, task_id,
                            lambda item: item.get("status") == "PAUSED" and item.get("nodeId") is None,
                            "暂停任务后未释放为 PAUSED")
            await asyncio.sleep(2.5)
            check(await database.runs.count_documents({"taskId": task_id}) == runs_before_pause,
                  "暂停任务后 Worker 又创建了新的运行")
            runs_before_stop = await database.runs.count_documents({"taskId": task_id})
            stopped = await client.post(f"/api/v1/tasks/{task_id}/stop")
            stopped.raise_for_status()
            await operation(client, stopped.json()["id"])
            await asyncio.sleep(2.5)
            check(await database.runs.count_documents({"taskId": task_id}) == runs_before_stop,
                  "停止任务后 Worker 又创建了新的运行")
            return {"mode": mode, "taskId": task_id, "oldRun": first["runId"], "newRun": second["runId"], "scope": old_scope}
    finally:
        # 失败断言也必须先断开活动 SSH；SshSource.close 只负责监听器，直接等待会卡住。
        source_results = await asyncio.gather(
            asyncio.wait_for(source.disconnect_active(), 15),
            asyncio.wait_for(asyncio.gather(source.close(), device.close(), return_exceptions=True), 15),
            return_exceptions=True,
        )
        # 每个模式的 API/Worker 都必须先退出，避免 single 的存活节点参与 multi 调度。
        mode_processes = processes[process_start:]
        cleanup = await asyncio.gather(*(stop_supervisor(item) for item in reversed(mode_processes)), return_exceptions=True)
        errors = [item for item in [*source_results, *cleanup] if isinstance(item, BaseException)]
        if errors:
            raise BaseExceptionGroup(f"{mode} 模式专属进程未全部退出", errors)


async def seed_direct(repo, identifier):
    """构造结束旧运行但仍需自动领取的任务；不依赖模拟事务或设备连接。"""
    task = {"id": identifier, "resourceId": identifier + "-resource", "createdBy": "admin", "name": identifier,
            "description": "", "sharedWith": [], "sharedWithAll": False, "protocol": "SSH", "ip": "192.0.2.44",
            "port": 22, "username": "collector", "passwordEncrypted": repo.encrypt("password"), "hasPassword": True,
            "encoding": "utf-8", "loginPrompt": "login:", "passwordPrompt": "Password:", "sshTarget": "HOST",
            "initialCommands": [], "nodeId": None, "runId": identifier + "-old", "generation": 1, "version": 1,
            "status": "STOPPED", "desiredState": "RUNNING", "scheduledCommands": [
                {"id": "periodic", "command": "probe", "totalExecutions": 2, "intervalSeconds": 10}]}
    await repo.db.resources.insert_one({"id": task["resourceId"], "ip": task["ip"], "kind": "HIKVISION_NETWORK",
                                        "authenticatedAt": now(), "model": "local", "subSerialNumber": identifier})
    await repo.db.tasks.insert_one(task)
    await repo.db.runs.insert_one({"id": task["runId"], "taskId": task["id"], "endedAt": now()})
    await repo.db.budgets.insert_one({"_id": task["runId"] + ":periodic", "attempts": 1})
    return task


async def collecting(repo, task):
    """用正式领取事务创建物理运行，再模拟协议已完成建连以调用正式预留入口。"""
    claimed = await claim_task(repo, task, repo.settings.node_id)
    check(claimed is not None, "任务领取被意外拒绝")
    await repo.db.tasks.update_one({"id": task["id"]}, {"$set": {"status": "COLLECTING", "sessionId": "session"}})
    return await repo.get("tasks", task["id"])


async def verify_claim_cancellation_rollback(repo):
    """最终任务 CAS 已写入后取消事务，旧周期锚与重置意图必须整体回滚。"""
    task = await seed_direct(repo, "direct-claim-cancel")
    await repo.db.tasks.update_one({"id": task["id"]}, {"$set": {"scheduledBudgetResetPending": True}})

    class CancelAfterTaskCas:
        """保留真实 collection，仅在领取最终 CAS 返回后模拟协程取消。"""
        def __init__(self, collection):
            self.collection = collection

        def __getattr__(self, name):
            return getattr(self.collection, name)

        async def find_one_and_update(self, query, *args, **kwargs):
            changed = await self.collection.find_one_and_update(query, *args, **kwargs)
            if query.get("id") == task["id"]:
                raise asyncio.CancelledError()
            return changed

    guarded = SimpleNamespace(db=SimpleNamespace(
        client=repo.db.client, tasks=CancelAfterTaskCas(repo.db.tasks), nodes=repo.db.nodes,
        node_configs=repo.db.node_configs, resources=repo.db.resources, endpoint_locks=repo.db.endpoint_locks,
        runs=repo.db.runs, events=repo.db.events,
    ), settings=repo.settings)
    try:
        await claim_task(guarded, await repo.get("tasks", task["id"]), repo.settings.node_id)
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("领取最终 CAS 后的取消没有向调用方传播")
    stored = await repo.get("tasks", task["id"])
    check(stored.get("scheduledBudgetRunId") is None and stored.get("scheduledBudgetResetPending") is True,
          "领取取消后错误提交了预算范围或清除了重置意图")
    check(await repo.db.runs.count_documents({"taskId": task["id"]}) == 1,
          "领取取消后残留新的物理运行")
    check(await repo.db.endpoint_locks.count_documents({"taskId": task["id"]}) == 0,
          "领取取消后残留运行锁")


async def verify_direct_transactions(repo):
    """验证 reset 意图只在领取成功时切换，归档与失败领取均不能提前放开旧锚。"""
    user = {"id": "admin", "isAdmin": True, "scopes": ["*"]}
    await verify_claim_cancellation_rollback(repo)
    task = await seed_direct(repo, "direct-redeploy")
    current = await collecting(repo, task)
    execution = await reserve_scheduled(repo, current, "periodic", "session")
    check(execution and execution["attempt"] == 2 and execution["runId"] == current["runId"], "自动重部署没有沿用旧范围的剩余预算")
    check(await reserve_scheduled(repo, current, "periodic", "session") is None, "预算耗尽后仍可预留")
    old_run = await repo.db.runs.find_one({"id": task["runId"]})
    await repo.db.commands.insert_one({"id": "old-record", "taskId": task["id"], "runId": task["runId"], "status": "SENT"})
    check((await archive_in_transaction(repo, old_run))[0] is False, "预算锚运行在自动重部署时被归档")

    await repo.db.endpoint_locks.delete_many({"taskId": task["id"]})
    await repo.db.runs.update_one({"id": current["runId"]}, {"$set": {"endedAt": now()}})
    await repo.db.tasks.update_one({"id": task["id"]}, {"$set": {"nodeId": None, "status": "STOPPED", "desiredState": "STOPPED"}})
    await request_control(repo, task["id"], "RUNNING", user)
    pending = await repo.get("tasks", task["id"])
    check(pending.get("scheduledBudgetResetPending") is True, "人工停止后启动没有登记预算重置")
    await repo.db.nodes.update_one({"id": repo.settings.node_id}, {"$set": {"accepting": False}})
    check(await claim_task(repo, pending, repo.settings.node_id) is None, "拒绝准入仍领取了任务")
    check((await archive_in_transaction(repo, old_run))[0] is False, "领取失败提前解除旧预算锚保护")
    check((await repo.get("tasks", task["id"])).get("scheduledBudgetResetPending") is True, "领取失败错误清除了重置意图")
    await repo.db.nodes.update_one({"id": repo.settings.node_id}, {"$set": {"accepting": True}})
    reset = await collecting(repo, await repo.get("tasks", task["id"]))
    check(reset["scheduledBudgetRunId"] == reset["runId"] != task["runId"] and "scheduledBudgetResetPending" not in reset, "成功领取未原子切换预算范围")
    check((await archive_in_transaction(repo, old_run))[0] is True, "成功领取后旧预算锚仍阻塞归档")
    check((await reserve_scheduled(repo, reset, "periodic", "session"))["attempt"] == 1, "新周期没有从 attempt 1 开始")

    async def empty_listing(*_args):
        return {"items": [], "total": 0}

    history = await execution_history(repo, empty_listing, task["id"], 1, 20)
    check(history["scheduledCommands"][0]["attempts"] == 1, "history 未按新预算范围读取")

    pause = await seed_direct(repo, "direct-pause")
    await request_control(repo, pause["id"], "PAUSED", user)
    await request_control(repo, pause["id"], "RUNNING", user, require_paused=True)
    resumed = await collecting(repo, await repo.get("tasks", pause["id"]))
    check((await reserve_scheduled(repo, resumed, "periodic", "session"))["attempt"] == 2, "暂停恢复错误重置预算")

    edited = await seed_direct(repo, "direct-edit")
    await edit_task(repo, user, edited["id"], TaskPatch(version=1, scheduledCommands=[{
        "command": "changed-probe", "totalExecutions": 2, "intervalSeconds": 10,
    }]))
    check((await repo.get("tasks", edited["id"])).get("scheduledBudgetResetPending") is True, "行为编辑没有登记预算重置")
    blocked = await seed_direct(repo, "direct-blocked")
    await repo.db.tasks.update_one({"id": blocked["id"]}, {"$set": {
        "status": "BLOCKED", "error": "blocked", "nodeId": repo.settings.node_id, "sessionId": "blocked-session",
        "closedReceipt": {"taskId": blocked["id"], "runId": blocked["runId"], "generation": blocked["generation"],
                          "nodeId": repo.settings.node_id, "sessionId": "blocked-session", "instanceId": "old", "closedAt": now()},
    }})
    await request_blocked_restart(repo, blocked["id"], user)
    check((await repo.get("tasks", blocked["id"])).get("scheduledBudgetResetPending") is True, "阻塞重启没有登记预算重置")


async def main():
    """运行真实 Worker 与真实事务验证；资源回收先于数据库删除。"""
    configured = Settings()
    check(local_mongo_uri(configured.mongo_uri), "本验证仅允许回环 MongoDB")
    database_name = "scheduled_budget_verify_" + uuid4().hex
    key, token, password = Fernet.generate_key().decode(), secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    client = AsyncMongoClient(configured.mongo_uri, serverSelectionTimeoutMS=5000, tz_aware=True, w="majority", journal=True)
    processes, logs, failed = [], [], True
    with tempfile.TemporaryDirectory(prefix="camera-scheduled-budget-") as temporary:
        root = Path(temporary)
        try:
            check(bool((await client.admin.command("hello")).get("setName")), "定时预算事务验证需要 MongoDB 副本集")
            worker_result = []
            for mode in ("single", "multi"):
                mode_database = database_name + "_" + mode
                try:
                    worker_result.append(await verify_real_worker(
                        configured.mongo_uri, mode_database, client[mode_database], root, token, key, password,
                        processes, logs, mode=mode,
                    ))
                finally:
                    await client.drop_database(mode_database)
                    check(mode_database not in await client.list_database_names(), f"{mode} 随机验证数据库未删除")
            database = client[database_name]
            settings = Settings(_env_file=None, mongo_uri=configured.mongo_uri, database_name=database_name,
                                node_id="direct-budget-node", encryption_key=key, log_root=root / "direct" / "logs",
                                api_data_root=root / "direct" / "api-data", archive_scratch_root=root / "direct" / "archive-scratch",
                                archive_spool_root=root / "direct" / "archive-spool", download_temp_root=root / "direct" / "download-temp",
                                download_output_root=root / "direct" / "download-output", start_background=False)
            repo = Repository(database, settings)
            await repo.initialize()
            await repo.db.nodes.insert_one({"id": settings.node_id, "heartbeat": now(), "accepting": True, "diskPercent": 1})
            await verify_direct_transactions(repo)
            print(json.dumps({"passed": True, "realMongoReplicaSet": True, "workerSigtermContinuation": worker_result,
                              "claimCancellationRollback": True, "resetPendingAndArchiveFence": True,
                              "pauseResumePreservesScope": True, "editAndBlockedReset": True}, ensure_ascii=False))
            failed = False
        finally:
            cleanup_results = await asyncio.gather(
                *(stop_supervisor(process) for process in reversed(processes)), return_exceptions=True)
            for log in logs:
                try:
                    if failed:
                        log.flush()
                        tail = Path(log.name).read_text(errors="replace")[-3000:]
                        if tail:
                            print(f"{Path(log.name).stem} tail:\n{tail}")
                finally:
                    log.close()
            await client.drop_database(database_name)
            check(database_name not in await client.list_database_names(), "随机验证数据库未删除")
            await client.close()
            cleanup_errors = [result for result in cleanup_results if isinstance(result, BaseException)]
            if cleanup_errors:
                raise BaseExceptionGroup("隔离进程清理未全部确认", cleanup_errors)
    print(json.dumps({"temporaryDatabaseDropped": True, "temporaryLogRootsDropped": 1}, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
