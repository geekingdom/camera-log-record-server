"""验证断电后归档收据恢复的真实 MongoDB 和磁盘边界。

子进程先用正式发布器写入 tar、metadata、外置索引和 catalog receipt，父进程只在
receipt 已落盘后精确 SIGKILL 该子进程，模拟发布完成而目录登记尚未来得及执行的
进程中断。验证仅使用随机 MongoDB 库及 TemporaryDirectory；人为损坏 metadata 和
注入一次登记异常只证明恢复分支，不作为真实服务器断电的独立证据。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import signal
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from camera_logs.common.config import Settings
from camera_logs.common.database import Repository, now
from camera_logs.logs.archive_catalog_recovery import recovery_snapshot, shutdown_reconciler
from camera_logs.logs.archive_receipts import receipt_path
from camera_logs.logs.archive_spool import write_json_atomic
from camera_logs.logs.compression import publish_hour_archive
from camera_logs.logs.maintenance import pump_pending_archives
from camera_logs.logs.work_directories import install_archive_directories, reset_archive_directories
from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient
from pymongo.errors import ConnectionFailure
from verify_ssh_slot_recovery import local_mongo_uri


async def _produce(root: Path, name: str, ready: Path) -> None:
    """用正式发布器生成一个已落收据但未目录登记的真实小时包。"""
    install_archive_directories({"archive_scratch_root": None, "archive_spool_root": None})
    root.mkdir(parents=True, exist_ok=True)
    folder = root / name
    folder.mkdir()
    body = f"receipt recovery {name} {uuid4().hex}\n".encode()
    received_at = now().isoformat()
    source = folder / "part-000001.log"
    index = folder / "part-000001.index.jsonl"
    source.write_bytes(body)
    index_body = json.dumps({"sequence": 1, "offset": 0, "length": len(body), "receivedAt": received_at}).encode() + b"\n"
    index.write_bytes(index_body)
    segment = {
        "taskId": f"receipt-task-{name}", "runId": f"receipt-run-{name}", "sessionId": f"receipt-session-{name}",
        "hourStart": now().replace(minute=0, second=0, microsecond=0).isoformat(),
        "rawSize": len(body), "sha256": hashlib.sha256(body).hexdigest(), "firstSequence": 1, "lastSequence": 1,
        "logPath": str(source), "logName": source.name, "indexName": index.name,
        "indexSha256": hashlib.sha256(index_body).hexdigest(), "indexBytes": len(index_body),
        "firstReceivedAt": received_at, "lastReceivedAt": received_at,
    }
    target = folder / "hour.tar.gz"
    publish_hour_archive([segment], target, create_index=False)
    if not receipt_path(target).is_file() or source.exists():
        raise RuntimeError("正式发布器未生成可恢复 receipt 或未完成原始分卷清理")
    write_json_atomic(ready, {"target": str(target), "sha256": segment["sha256"], "member": source.name})
    while True:
        await asyncio.sleep(60)


async def _start_and_kill_producer(root: Path, name: str) -> dict[str, str]:
    """仅终止本验证脚本创建且已明确落盘 receipt 的 producer 子进程。"""
    ready = root / f"{name}.ready.json"
    project_root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    for variable in ("ARCHIVE_SCRATCH_ROOT", "ARCHIVE_SPOOL_ROOT", "DOWNLOAD_TEMP_ROOT", "DOWNLOAD_OUTPUT_ROOT"):
        environment.pop(variable, None)
    backend = str(project_root / "backend")
    environment["PYTHONPATH"] = backend + os.pathsep + environment.get("PYTHONPATH", "")
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(Path(__file__).resolve()), "--producer", "--root", str(root), "--name", name,
        "--ready", str(ready), cwd=project_root, env=environment,
    )
    try:
        deadline = time.monotonic() + 15
        while not ready.is_file() and process.returncode is None and time.monotonic() < deadline:
            await asyncio.sleep(.05)
        if not ready.is_file():
            raise RuntimeError("producer 未在限定时间内生成 receipt")
        proof = json.loads(ready.read_text(encoding="utf-8"))
        target = Path(proof["target"])
        if not receipt_path(target).is_file():
            raise RuntimeError("producer ready 标记与 receipt 不一致")
        process.send_signal(signal.SIGKILL)
        await asyncio.wait_for(process.wait(), timeout=5)
        if process.returncode != -signal.SIGKILL:
            raise RuntimeError(f"producer 未由预期 SIGKILL 退出 returncode={process.returncode}")
        return {key: str(value) for key, value in proof.items()}
    finally:
        if process.returncode is None:
            process.send_signal(signal.SIGKILL)
            await asyncio.gather(process.wait(), return_exceptions=True)


def _verify_ready_archive(target: Path, proof: dict[str, str]) -> None:
    """从真实 tar 重读正文，确认恢复没有改变已发布日志字节或摘要。"""
    import tarfile

    with tarfile.open(target, "r:gz") as archive:
        stream = archive.extractfile(proof["member"])
        if stream is None:
            raise AssertionError("READY 归档缺少验证成员")
        digest = hashlib.sha256(stream.read()).hexdigest()
    if digest != proof["sha256"]:
        raise AssertionError("READY 归档正文摘要发生变化")


async def _pump_until(repo: Repository, predicate, *, timeout: float = 15) -> None:
    """重复执行真实维护入口，等待异步全文恢复或 Mongo 登记收敛。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await pump_pending_archives(repo)
        if await predicate():
            return
        await asyncio.sleep(.1)
    raise AssertionError("归档 receipt 恢复未在限定时间内收敛")


async def verify(uri: str | None = None) -> dict[str, object]:
    """运行三段真实磁盘/Mongo 断点验收，并在 finally 精确清理全部临时状态。"""
    uri = uri or Settings().mongo_uri
    if not local_mongo_uri(uri):
        raise RuntimeError("本验证只允许回环 MongoDB URI")
    database_name = f"archive_receipt_{uuid4().hex}"
    client = AsyncMongoClient(uri, serverSelectionTimeoutMS=5000, tz_aware=True, w="majority", journal=True)
    root: Path | None = None
    try:
        hello = await client.admin.command("hello")
        if not hello.get("setName"):
            raise RuntimeError("归档收据验证需要 MongoDB 副本集")
        temporary = tempfile.TemporaryDirectory(prefix="camera-archive-receipt-recovery-")
        try:
            directory = temporary.name
            root = Path(directory).resolve()
            settings = Settings(_env_file=None, mongo_uri=uri, database_name=database_name,
                                encryption_key=Fernet.generate_key().decode(), log_root=root,
                                node_id="receipt-recovery-node", start_background=False,
                                archive_scratch_root=None, archive_spool_root=None,
                                download_temp_root=None, download_output_root=None)
            repo = Repository(client[database_name], settings)
            await repo.initialize()

            normal = await _start_and_kill_producer(root, "normal")
            damaged = await _start_and_kill_producer(root, "damaged")
            corrupt_receipt = await _start_and_kill_producer(root, "corrupt-receipt")
            damaged_target = Path(damaged["target"])
            original_metadata = Path(str(damaged_target) + ".metadata.json").read_bytes()
            Path(str(damaged_target) + ".metadata.json").write_bytes(b"{not-json")
            corrupt_receipt_target = Path(corrupt_receipt["target"])
            receipt_path(corrupt_receipt_target).write_bytes(b"{")

            async def normal_ready() -> bool:
                return (not receipt_path(Path(normal["target"])).exists()
                        and await repo.db.files.count_documents({"path": normal["target"], "status": "READY"}) == 1)

            await _pump_until(repo, normal_ready)
            _verify_ready_archive(Path(normal["target"]), normal)
            if not receipt_path(damaged_target).exists():
                raise AssertionError("损坏 metadata 的 receipt 被错误确认")

            async def metadata_blocked() -> bool:
                return bool(recovery_snapshot(root, [receipt_path(damaged_target)])["recoveryBlockedJobs"])

            await _pump_until(repo, metadata_blocked)

            async def corrupt_receipt_ready() -> bool:
                return (not receipt_path(corrupt_receipt_target).exists()
                        and await repo.db.files.count_documents({"path": corrupt_receipt["target"], "status": "READY"}) == 1)

            await _pump_until(repo, corrupt_receipt_ready, timeout=30)
            _verify_ready_archive(corrupt_receipt_target, corrupt_receipt)

            Path(str(damaged_target) + ".metadata.json").write_bytes(original_metadata)

            async def damaged_ready() -> bool:
                return (not receipt_path(damaged_target).exists()
                        and await repo.db.files.count_documents({"path": damaged["target"], "status": "READY"}) == 1)

            await _pump_until(repo, damaged_ready)
            _verify_ready_archive(damaged_target, damaged)

            transient = await _start_and_kill_producer(root, "transient-mongo")
            transient_target = Path(transient["target"])
            from camera_logs.logs import maintenance

            original_register, injected = maintenance._register_archive_members, False

            async def fail_once(*args, **kwargs):
                nonlocal injected
                if not injected:
                    injected = True
                    raise ConnectionFailure("injected transient catalog registration failure")
                return await original_register(*args, **kwargs)

            maintenance._register_archive_members = fail_once
            try:
                await pump_pending_archives(repo)
            finally:
                maintenance._register_archive_members = original_register
            if not injected or not receipt_path(transient_target).exists():
                raise AssertionError("短时 Mongo 登记失败未保留 receipt")

            async def transient_ready() -> bool:
                return (not receipt_path(transient_target).exists()
                        and await repo.db.files.count_documents({"path": transient["target"], "status": "READY"}) == 1)

            await _pump_until(repo, transient_ready)
            _verify_ready_archive(transient_target, transient)
            return {"passed": True, "producerSigkill": 4, "readyArchives": 4,
                    "metadataFaultInjected": True, "metadataRecoveryAutomatic": True,
                    "receiptJsonFaultInjected": True, "receiptJsonRecoveryAutomatic": True,
                    "mongoRegistrationFailureInjected": True, "receiptRetainedAfterMongoFailure": True,
                    "temporaryArtifactsCleaned": True}
        finally:
            if root is not None:
                await shutdown_reconciler(root)
            temporary.cleanup()
    finally:
        try:
            await client.drop_database(database_name)
        finally:
            await client.close()
            reset_archive_directories()


def main() -> None:
    """区分被父进程精确终止的 producer 与用户手动执行的完整验证入口。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mongo-uri", default=None)
    parser.add_argument("--producer", action="store_true")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--name")
    parser.add_argument("--ready", type=Path)
    args = parser.parse_args()
    if args.producer:
        if not all((args.root, args.name, args.ready)):
            raise SystemExit("producer requires --root --name --ready")
        asyncio.run(_produce(args.root, args.name, args.ready))
    else:
        print(json.dumps(asyncio.run(verify(args.mongo_uri)), ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
