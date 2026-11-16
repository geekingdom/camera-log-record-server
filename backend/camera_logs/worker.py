"""采集节点入口：父进程监督唯一子 Worker，子进程才承载 ASGI 服务。"""

import asyncio
import json
import os
import time
from pathlib import Path

import uvicorn

from camera_logs.common.config import Settings
from camera_logs.common.observability import setup_logging
from camera_logs.node.app import create_worker_app
from camera_logs.node.worker_supervisor import supervise
from camera_logs.node.worker_supervisor_process import supervisor_journal_path


def wait_for_supervisor_gate() -> None:
    """父进程落盘实例身份后才启动业务；父崩在 spawn 窗口时子进程自行退出。"""
    gate = os.environ.get("CAMERA_LOGS_WORKER_START_GATE")
    if not gate:
        raise RuntimeError("监督子进程缺少持久启动授权")
    instance = os.environ.get("CAMERA_LOGS_WORKER_INSTANCE_ID")
    deadline = time.monotonic()+15
    while time.monotonic() < deadline:
        try:
            journal = json.loads(Path(gate).read_text())
            if journal.get("targetInstanceId") == instance and journal.get("child", {}).get("pid") == os.getpid():
                return
        except (OSError, ValueError):
            pass
        time.sleep(.05)
    raise RuntimeError("父监督器未持久确认子进程，禁止启动采集")


def main() -> None:
    if os.environ.get("CAMERA_LOGS_WORKER_CHILD") == "1":
        settings = Settings(_env_file=None, **json.loads(os.environ["CAMERA_LOGS_WORKER_SETTINGS"]))
        wait_for_supervisor_gate()
        uvicorn.run(create_worker_app(settings), host=settings.node_bind_ip, port=settings.node_port)
    else:
        settings = Settings()
        # 父/子使用不同日志目录，避免两个进程轮转同一文件；结构化恢复日志独立可查。
        listener = setup_logging(settings.log_root.parent / "service-logs" / "worker-supervisor"
                                 / supervisor_journal_path(settings).parent.name)
        try:
            asyncio.run(supervise(settings))
        finally:
            listener.stop()


if __name__ == "__main__":
    main()
