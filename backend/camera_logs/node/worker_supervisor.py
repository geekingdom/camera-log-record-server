"""以持久阶段推进 Worker 重启，数据库或子进程故障不会丢失原实例关闭证据。"""

from __future__ import annotations

import asyncio
import logging
import signal
import time
from datetime import datetime, timedelta

import httpx
import psutil  # noqa: F401 - 保留进程诊断及测试的模块入口。
from pymongo import AsyncMongoClient
from pymongo.errors import DuplicateKeyError

from camera_logs.common.audited_mutations import mutation_transaction
from camera_logs.common.database import Repository, now
from camera_logs.common.models import new_id
from camera_logs.common.presentation_time import utc_instant
from camera_logs.node.deployment_recovery import complete_deployment_recovery, prepare_deployment_recovery
from camera_logs.node.worker_restart import accept_restart_request
from camera_logs.node.worker_supervisor_process import (
    AttachedChild,
    CleanupProgress,
    _progress,
    _read_journal,
    _supervisor_lock,
    _terminate_exact,
    _write_journal,
    child_environment,
    child_process_state,
    cleanup_is_stalled,
    start_child,
    supervisor_journal_path,
)

__all__ = [
    "CleanupProgress",
    "child_environment",
    "child_process_state",
    "cleanup_is_stalled",
    "supervise",
    "supervisor_journal_path",
]
logger = logging.getLogger(__name__)
_TERMINAL = {"COMPLETED", "FAILED"}
_PHASES = {"CHILD_RUNNING", "DRAINING", "PREPARING", "STOPPING", "EXIT_CONFIRMED", "STARTING"}


def _elapsed(value):
    """JSON 恢复日志使用 ISO 字符串，先解析再统一 UTC，避免超时分支永远抛错。"""
    instant = datetime.fromisoformat(value) if isinstance(value, str) else value
    return (now()-utc_instant(instant)).total_seconds()


def _request_filter(settings, journal):
    """请求、节点、原实例和恢复令牌共同限定；新 child 身份不覆盖原目标。"""
    return {"id": journal["requestId"], "nodeId": settings.node_id,
            "targetWorkerInstanceId": journal["requestTargetInstanceId"],
            "$or": [{"recoveryToken": {"$exists": False}}, {"recoveryToken": journal["recoveryToken"]}]}


async def _set(repo, settings, journal, status, *, error=None):
    """同一精确请求的迟到更新不得回退终态；异常交由监督循环重试。"""
    query = _request_filter(settings, journal)
    fields = {"status": status, "error": error, "updatedAt": now(), "recoveryToken": journal["recoveryToken"]}
    if status in _TERMINAL:
        fields.update(active=False, expiresAt=now()+timedelta(days=90))
    result = await repo.db.worker_restart_requests.update_one(
        query | {"status": {"$nin": list(_TERMINAL)}}, {"$set": fields},
    )
    if result.matched_count:
        return True
    current = await repo.db.worker_restart_requests.find_one(query)
    return bool(current and current["status"] == status)


async def _system_request(repo, instance_id, reason, cleanup_tasks):
    """系统恢复与审计同事务写入；唯一活动索引防止与管理员请求竞争。"""
    identifier = new_id()
    async def create(session):
        existing = await repo.db.worker_restart_requests.find_one(
            {"nodeId": repo.settings.node_id, "active": True}, session=session,
        )
        if existing:
            return existing
        record = {"id": identifier, "nodeId": repo.settings.node_id,
                  "targetWorkerInstanceId": instance_id, "status": "ACCEPTED", "active": True,
                  "requestedBy": "system", "systemRecovery": True, "createdAt": now(), "updatedAt": now()}
        await repo.db.worker_restart_requests.insert_one(record, session=session)
        await repo.audit("system", reason, repo.settings.node_id,
                         metadata={"cleanupTasks": cleanup_tasks, "requestId": identifier}, session=session)
        return record
    return await mutation_transaction(repo, create)


class Supervisor:
    """一次 step 只推进一个可恢复阶段；每次副作用前保留重放依据。"""

    def __init__(self, repo, settings):
        self.repo, self.settings = repo, settings
        self.journal = _read_journal(settings)
        self.child = None
        self.previous = self.stalled_since = None
        self.last_warning = 0.0

    def persist(self, **values):
        """磁盘失败时不推进内存阶段，下一轮继续同一可靠事实。"""
        updated = dict(self.journal or {}) | values
        _write_journal(self.settings, updated)
        self.journal = updated

    def state(self):
        proof = (self.journal or {}).get("exitConfirmed")
        if (isinstance(proof, dict) and isinstance(self.journal.get("child"), dict)
                and isinstance(proof.get("confirmedAt"), str) and proof.get("child") == self.journal["child"]):
            # 普通容器 restart 会改变 PID namespace。旧父实际等待退出后留下的
            # 精确证明可跨 namespace 使用，不能仅因新 namespace 看不到 PID 放行。
            return "EXITED"
        if self.child is not None:
            # Popen.poll 回收本父的僵尸；接管对象则只用精确 OS 身份判定。
            self.child.poll()
        return child_process_state(self.journal)

    def confirm_shutdown_exit(self):
        """外部停止也持久保存已观察到的退出事实，供同容器下一次启动恢复。"""
        if self.journal and self.state() in {"EXITED", "PID_REUSED"}:
            self.persist(exitConfirmed={"child": self.journal["child"], "confirmedAt": now().isoformat()})

    def spawn(self, *, restarting):
        """新进程先等待 journal 授权，避免 spawn 与落盘间父崩产生无记录采集实例。"""
        child, instance, identity = start_child(self.settings)
        self.child = child
        try:
            self.persist(child=identity, targetInstanceId=instance, exitConfirmed=None,
                         phase="STARTING" if restarting else "CHILD_RUNNING", startedAt=now().isoformat())
        except BaseException:
            # 尚未获得 journal 放行，不会创建采集连接；仅清理本次确切子进程。
            child.terminate()
            raise

    async def begin(self, request):
        """先记录固定请求和令牌，再撤销准入；父崩不能遗漏 PREPARING 请求。"""
        if request["targetWorkerInstanceId"] != self.journal["targetInstanceId"]:
            raise RuntimeError("活动重启请求目标与本机 Worker 不一致")
        self.persist(phase="DRAINING", requestId=request["id"], recoveryToken=new_id(),
                     requestTargetInstanceId=request["targetWorkerInstanceId"],
                     oldChild=self.journal["child"], oldTargetInstanceId=self.journal["targetInstanceId"],
                     drainStartedAt=now().isoformat())

    async def running(self):
        state = self.state()
        if state not in {"LIVE", "EXITED", "PID_REUSED"}:
            raise RuntimeError("无法确认原 Worker 本机进程身份，禁止启动重复实例")
        instance = self.journal["targetInstanceId"]
        if state != "LIVE":
            owner = await self.repo.db.nodes.find_one({"id": self.settings.node_id})
            if not owner or owner.get("workerInstanceId") != instance:
                # 启动被已有实例围栏拒绝或Mongo尚未就绪：这个child从未取得当前
                # owner，不能替它制造恢复请求并永远等待错误目标。重试新child，
                # acquire仍会拒绝健康的其他实例，绝不释放其任务/名额。
                await asyncio.sleep(2)
                self.spawn(restarting=False)
                return
        request = await self.repo.db.worker_restart_requests.find_one({
            "nodeId": self.settings.node_id, "active": True, "targetWorkerInstanceId": instance,
        })
        if request and request["status"] == "PENDING" and not await accept_restart_request(self.repo, request["id"], instance):
            return
        if request:
            await self.begin(request)
            return
        if state != "LIVE":
            await self.begin(await _system_request(self.repo, instance, "restart_exited_worker", 0))
            return
        node = await self.repo.db.nodes.find_one({"id": self.settings.node_id, "workerInstanceId": instance})
        fresh = bool(node and node.get("heartbeat") and (now()-utc_instant(node["heartbeat"])).total_seconds() < 30)
        current = _progress(node or {})
        if fresh and node.get("activeTasks", 0) == 0 and current.tasks > 0:
            if current != self.previous:
                self.previous, self.stalled_since = current, time.monotonic()
            elif cleanup_is_stalled(self.previous, current, stalled_since=self.stalled_since,
                                    now_monotonic=time.monotonic()):
                await self.begin(await _system_request(self.repo, instance, "auto_restart_stalled_cleanup", current.tasks))
        else:
            self.previous = self.stalled_since = None

    async def draining(self):
        journal = self.journal
        await _set(self.repo, self.settings, journal, "PREPARING")
        state = self.state()
        if state in {"EXITED", "PID_REUSED"}:
            self.persist(phase="PREPARING")
            return
        if state != "LIVE":
            raise RuntimeError("排空阶段无法核验旧 Worker 身份")
        selector = {"id": self.settings.node_id, "workerInstanceId": journal["requestTargetInstanceId"]}
        # 重放时仅首次写标记才清旧 ACK；后续等待不能反复清掉刚生成的确认。
        await self.repo.db.nodes.update_one(selector | {"restartShuttingDown": {"$ne": True}}, {
            "$set": {"restartShuttingDown": True, "accepting": False},
            "$unset": {"restartDrainAcknowledgedAt": ""},
        })
        node = await self.repo.db.nodes.find_one(selector)
        if not node:
            raise RuntimeError("旧 Worker 已失去节点归属，不能冻结其他实例的任务")
        if node.get("restartDrainAcknowledgedAt"):
            self.persist(phase="PREPARING")
        elif _elapsed(journal["drainStartedAt"]) > 30:
            await _set(self.repo, self.settings, journal, "RETRYING", error="Worker 尚未确认暂停新任务准入，自动重试中")

    async def preparing(self):
        journal = self.journal
        node = await self.repo.db.nodes.find_one({"id": self.settings.node_id})
        if node and node.get("workerInstanceId") not in {None, journal["requestTargetInstanceId"]}:
            raise RuntimeError("目标节点已被其他实例接管，拒绝为其生成关闭证明")
        await prepare_deployment_recovery(self.repo, self.settings.node_id, token=journal["recoveryToken"],
                                          expected_instance=journal["requestTargetInstanceId"])
        self.persist(phase="STOPPING", stoppingAt=now().isoformat(), termSent=False)

    async def stopping(self):
        journal = self.journal
        state = self.state()
        if state in {"EXITED", "PID_REUSED"}:
            self.persist(phase="EXIT_CONFIRMED", exitedAt=now().isoformat())
            return
        if state != "LIVE":
            raise RuntimeError("旧 Worker 物理退出尚不可确认")
        if not journal.get("termSent"):
            # 先持久发送意图；崩在写日志和信号之间可每轮核对进程并补发。
            if not _terminate_exact(journal):
                return
            self.persist(termSent=True)
        elapsed = _elapsed(journal["stoppingAt"])
        if elapsed > 90 and not journal.get("killSent"):
            # 已冻结精确旧 owner；优雅关闭超过期限才升级终止。发送信号本身不是
            # 退出证明，下一轮仍须确认 OS 身份已结束，才能释放名额及恢复原始文件。
            try:
                await self.repo.audit("system", "worker_restart_force_stop", self.settings.node_id,
                                      event_id="worker-force-stop:"+journal["requestId"],
                                      metadata={"requestId": journal["requestId"], "graceSeconds": 90})
            except DuplicateKeyError:
                pass  # 同一请求的审计已成功；父崩在记录与发信号之间仍应补发。
            if _terminate_exact(journal, kill=True):
                self.persist(killSent=True)
        await _set(self.repo, self.settings, journal, "RETRYING" if elapsed > 90 else "STOPPING",
                   error="旧 Worker 收尾超过90秒，已升级终止并等待操作系统确认退出；未放行重复连接" if elapsed > 90 else None)

    async def exited(self):
        journal = self.journal
        # EXIT_CONFIRMED 先持久化；complete 原子消费同 token，多次重放无额外释放。
        await self.finish_instance(journal["requestTargetInstanceId"], journal["recoveryToken"])
        await _set(self.repo, self.settings, journal, "STARTING")
        self.spawn(restarting=True)

    async def finish_instance(self, instance, token):
        """OS 退出证明之后补齐最后会话/文件快照，并发布精确实例关闭收据。"""
        node = await self.repo.db.nodes.find_one({"id": self.settings.node_id})
        if node and node.get("workerInstanceId") not in {None, instance}:
            raise RuntimeError("节点已由其他实例持有，禁止替后继实例生成关闭证明")
        # drain 阻止新任务，但已有连接可能在 SIGTERM 前完成最后一次重连/轮转。
        # 旧进程已确证退出后用同 token 再冻结一次，涵盖这一窗口且仍保持幂等。
        # 断电也可能发生在调度刚领取、尚未建立会话时。与容器 finalize 一致，
        # 只有退出已确认且 PENDING、run、代次与实例均吻合才允许无会话收尾。
        await prepare_deployment_recovery(self.repo, self.settings.node_id, token=token,
                                          expected_instance=instance, allow_sessionless=True)
        await complete_deployment_recovery(self.repo, self.settings.node_id, token, expected_instance=instance)
        changed = await self.repo.db.nodes.update_one(
            {"id": self.settings.node_id, "workerInstanceId": instance},
            {"$set": {"shutdownToken": instance, "shutdownCompletedAt": now(), "accepting": False,
                      "activeTasks": 0, "cleanupTasks": 0}},
        )
        if not changed.matched_count:
            raise RuntimeError("写入关闭收据前节点归属已变化，禁止继续启动新实例")

    async def ready(self):
        """内部鉴权+精确实例+正常装配共同证明新 Worker 可用。"""
        journal = self.journal
        node = await self.repo.db.nodes.find_one({"id": self.settings.node_id,
                                                "workerInstanceId": journal["targetInstanceId"]})
        if not node or not node.get("url"):
            return False
        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
            response = await client.get(node["url"].rstrip("/")+"/internal/worker-ready",
                                        headers={"Authorization": "Bearer "+self.settings.internal_token})
        return response.status_code == 200 and response.json() == {
            "ready": True, "instanceId": journal["targetInstanceId"],
        }

    async def starting(self):
        journal = self.journal
        state = self.state()
        if state in {"EXITED", "PID_REUSED"}:
            # 新 child 可能已短暂就绪并领取任务；先对该精确实例重新冻结，不能只重放旧 token。
            # 沿用原管理员请求，但使用新的关闭 token/身份完成本次失败 child 的恢复。
            node = await self.repo.db.nodes.find_one({"id": self.settings.node_id})
            if node and node.get("workerInstanceId") == journal["targetInstanceId"]:
                token = journal.get("failedChildToken")
                if not token:
                    token = new_id()
                    self.persist(failedChildToken=token)
                await self.finish_instance(journal["targetInstanceId"], token)
            await _set(self.repo, self.settings, self.journal, "RETRYING", error="新 Worker 启动退出，正在退避重试")
            await asyncio.sleep(2)
            self.spawn(restarting=True)
            self.persist(failedChildToken=None)
            return
        if state != "LIVE":
            raise RuntimeError("新 Worker 进程身份不可确认，禁止创建重复实例")
        if await self.ready():
            if await _set(self.repo, self.settings, journal, "COMPLETED"):
                # 不删除 journal：正常运行期间父崩也必须能够接管同一 child。
                _write_journal(self.settings, {"phase": "CHILD_RUNNING", "child": journal["child"],
                                              "targetInstanceId": journal["targetInstanceId"]})
                self.journal = _read_journal(self.settings)
            return
        if _elapsed(journal["startedAt"]) > 60:
            await _set(self.repo, self.settings, journal, "RETRYING",
                       error="新 Worker 尚未通过实例就绪校验，自动重试中")

    async def step(self):
        """明确阶段派发，不用同一循环变量混合旧/新子进程身份。"""
        if self.journal is None:
            self.spawn(restarting=False)
            return
        if self.journal.get("phase") not in _PHASES:
            # 暂时的卷读取错误、挂载恢复或运维修复后重新读取，不能永久缓存 CORRUPT。
            restored = _read_journal(self.settings)
            if restored and restored.get("phase") in _PHASES:
                self.journal = restored
                return
            raise RuntimeError("监督恢复日志损坏或阶段未知；保留现场，禁止建立重复连接")
        if self.journal.get("requestId"):
            request = await self.repo.db.worker_restart_requests.find_one(_request_filter(self.settings, self.journal))
            if not request or request["status"] == "FAILED":
                raise RuntimeError("持久重启请求与恢复日志不匹配或已拒绝，禁止继续进程副作用")
            if request["status"] == "COMPLETED" and self.journal["phase"] != "STARTING":
                raise RuntimeError("终态请求不允许重放旧进程重启阶段")
        if self.child is None and self.journal.get("child"):
            self.child = AttachedChild(self.journal)
        action = {"CHILD_RUNNING": self.running, "DRAINING": self.draining,
                  "PREPARING": self.preparing, "STOPPING": self.stopping,
                  "EXIT_CONFIRMED": self.exited, "STARTING": self.starting}
        await action[self.journal["phase"]]()

    async def report_error(self, error):
        """错误可观察且有界降噪；Mongo 写失败不能再次击穿父循环。"""
        if time.monotonic()-self.last_warning > 30:
            logger.warning("Worker监督阶段重试 phase=%s errorType=%s", (self.journal or {}).get("phase"),
                           type(error).__name__, exc_info=(type(error), error, error.__traceback__))
            self.last_warning = time.monotonic()
        if self.journal and self.journal.get("requestId"):
            try:
                async with asyncio.timeout(3):
                    await _set(self.repo, self.settings, self.journal, "RETRYING",
                               error=f"节点恢复阶段暂未完成（{type(error).__name__}），自动重试中")
            except Exception:  # noqa: BLE001,S110 - Mongo 故障报告失败不应击穿父监督循环。
                pass


async def supervise(settings):
    """父进程始终保持恢复循环；SIGTERM 只关闭自己的 child，不影响同机 API。"""
    with _supervisor_lock(settings):
        stopping = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stopping.set)
        client = AsyncMongoClient(settings.mongo_uri, serverSelectionTimeoutMS=5000,
                                  socketTimeoutMS=10000, tz_aware=True, w="majority", journal=True)
        repo = Repository(client[settings.database_name], settings)
        supervisor = Supervisor(repo, settings)
        initialized = False
        try:
            while not stopping.is_set():
                try:
                    async with asyncio.timeout(20):
                        if not initialized:
                            await repo.initialize()
                            initialized = True
                        await supervisor.step()
                except DuplicateKeyError:
                    pass  # 管理员与系统请求竞争，由唯一活动请求继续。
                except Exception as error:  # noqa: BLE001 - 阶段错误必须保留本地证据并持续恢复。
                    await supervisor.report_error(error)
                try:
                    await asyncio.wait_for(stopping.wait(), .5)
                except TimeoutError:
                    pass
        finally:
            # 留在 Docker 120 秒停止宽限内：先90秒优雅关闭，再精确升级终止并核验。
            # 不让父先退出而由容器杀死尚存 child，否则无法留下可跨 namespace 的证明。
            journal = supervisor.journal
            if journal and supervisor.state() == "LIVE":
                _terminate_exact(journal)
                deadline = time.monotonic()+90
                while supervisor.state() == "LIVE" and time.monotonic() < deadline:
                    await asyncio.sleep(.2)
                if supervisor.state() == "LIVE":
                    logger.warning("外部停止时Worker收尾超过90秒，升级终止并等待精确退出")
                    _terminate_exact(journal, kill=True)
                    deadline = time.monotonic()+5
                    while supervisor.state() == "LIVE" and time.monotonic() < deadline:
                        await asyncio.sleep(.2)
            supervisor.confirm_shutdown_exit()
            await client.close()
