"""真实本机进程验证强制收尾：发信号不能直接替代物理退出证明。"""

import asyncio
import subprocess
import sys
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.node.worker_supervisor import Supervisor
from camera_logs.node.worker_supervisor_process import _identity
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient


@pytest.mark.asyncio
async def test_stubborn_child_is_reaped_only_after_exact_os_exit(tmp_path, monkeypatch):
    """专属子进程忽略 TERM，监督器升级 KILL 后下一轮才持久 EXIT_CONFIRMED。"""
    ready = tmp_path / "signal-ready"
    script = "import signal,time,pathlib,sys; signal.signal(signal.SIGTERM,signal.SIG_IGN); pathlib.Path(sys.argv[1]).touch(); time.sleep(30)"
    child = await asyncio.to_thread(subprocess.Popen, [sys.executable, "-c", script, str(ready)])
    try:
        async with asyncio.timeout(5):
            while not ready.exists():
                await asyncio.sleep(.01)
        settings = Settings(log_root=tmp_path, node_id="signal-probe", database_name="signal-probe",
                            encryption_key=Fernet.generate_key().decode())
        repo = Repository(AsyncMongoMockClient().db, settings)
        await repo.initialize()
        token = "a"*32
        await repo.db.worker_restart_requests.insert_one({
            "id": "request", "nodeId": settings.node_id, "targetWorkerInstanceId": "old",
            "recoveryToken": token, "status": "STOPPING", "active": True,
        })
        supervisor = Supervisor(repo, settings)
        supervisor.child = child
        supervisor.journal = {"phase": "STOPPING", "child": _identity(child), "targetInstanceId": "old",
                              "requestTargetInstanceId": "old", "requestId": "request", "recoveryToken": token,
                              "stoppingAt": (now()-timedelta(seconds=91)).isoformat()}
        complete = AsyncMock()
        monkeypatch.setattr("camera_logs.node.worker_supervisor.complete_deployment_recovery", complete)
        await supervisor.step()
        assert supervisor.journal["phase"] == "STOPPING"
        assert supervisor.journal["killSent"] is True
        complete.assert_not_awaited()
        await asyncio.wait_for(asyncio.to_thread(child.wait), 5)
        await supervisor.step()
        assert supervisor.journal["phase"] == "EXIT_CONFIRMED"
        complete.assert_not_awaited()
        assert await repo.db.audit.count_documents({"action": "worker_restart_force_stop"}) == 1
    finally:
        if child.poll() is None:
            child.kill()
        await asyncio.wait_for(asyncio.to_thread(child.wait), 5)


def test_new_kernel_boot_proves_old_process_exit_only_for_same_machine(monkeypatch):
    """主机重启可恢复；复制到其他主机或容器命名空间不能靠 PID 不存在放行。"""
    from camera_logs.node import worker_supervisor_process as process
    monkeypatch.setattr(process, "_machine", lambda: "same-hardware")
    journal = {"child": {"pid": 999, "createTime": 1., "host": "old-container", "boot": "old-boot",
                          "machine": "same-hardware", "pidNamespace": 123}}
    assert process.child_process_state(journal, host="new-container", boot="new-boot") == "EXITED"
    journal["child"]["machine"] = "another-hardware"
    assert process.child_process_state(journal, host="new-container", boot="new-boot") == "FOREIGN_HOST"
    journal["child"].update(host="host", boot="boot", machine="same-hardware")
    monkeypatch.setattr(process, "_pid_namespace", lambda: 456)
    assert process.child_process_state(journal, host="host", boot="boot") == "FOREIGN_HOST"


def test_child_uses_effective_worker_settings_not_a_new_dotenv(tmp_path, monkeypatch):
    """原生入口重启也冻结原Worker有效配置，不能因.env编辑转向另一数据库或目录。"""
    from camera_logs import worker
    original = Settings(_env_file=None, node_id="original-worker", database_name="original-db",
                        log_root=tmp_path / "original", encryption_key=Fernet.generate_key().decode())
    monkeypatch.setenv("CAMERA_LOGS_WORKER_CHILD", "1")
    monkeypatch.setenv("CAMERA_LOGS_WORKER_SETTINGS", original.model_dump_json())
    monkeypatch.setenv("NODE_ID", "wrong-api-node")
    monkeypatch.setenv("DATABASE_NAME", "wrong-database")
    monkeypatch.setattr(worker, "wait_for_supervisor_gate", lambda: None)
    received = []
    monkeypatch.setattr(worker, "create_worker_app", lambda settings: received.append(settings))
    monkeypatch.setattr(worker.uvicorn, "run", lambda *args, **kwargs: None)
    worker.main()
    assert received[0].node_id == "original-worker"
    assert received[0].database_name == "original-db"
    assert received[0].log_root == original.log_root
