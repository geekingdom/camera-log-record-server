"""验证跨 Worker 多小时下载不会覆盖远端临时归档。

本脚本只启动回环 Worker，使用随机 Mongo 数据库、临时日志根和两个外置下载
目录。两个远端 READY 包刻意使用与各小时导出相同的名字，以覆盖过去会令输出
路径与输入快照相同、进而把 tar 截断为空文件的真实命名碰撞。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import ipaddress
import json
import os
import secrets
import socket
import sys
import tarfile
import tempfile
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
from camera_logs.common.config import Settings
from camera_logs.logs.archive_access import gzip_tar_writer
from camera_logs.logs.hour_download import hour_export_name, segment_filename
from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient
from pymongo.uri_parser import parse_uri

ROOT = Path(__file__).resolve().parents[1]


def local_mongo_uri(uri: str) -> bool:
    """随机数据库只能连接所有成员均为回环地址的 Mongo。"""
    if uri.startswith("mongodb+srv://"):
        return False
    try:
        nodes = parse_uri(uri)["nodelist"]
        return bool(nodes) and all(host == "localhost" or ipaddress.ip_address(host).is_loopback
                                  for host, _port in nodes)
    except Exception:  # noqa: BLE001 - 地址无法证明安全时拒绝。
        return False


def free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def environment(database: str, uri: str, root: Path, node_id: str, port: int, token: str, key: str,
                download_temp: Path | None = None, download_output: Path | None = None) -> dict[str, str]:
    """为每个 Worker 固定独立根目录；协调节点额外使用外置下载目录。"""
    value = os.environ | {
        "PYTHONPATH": str(ROOT / "backend"), "MONGO_URI": uri, "DATABASE_NAME": database,
        "LOG_ROOT": str(root), "NODE_ID": node_id, "NODE_URL": f"http://127.0.0.1:{port}",
        "NODE_BIND_IP": "127.0.0.1", "NODE_PORT": str(port), "INTERNAL_TOKEN": token,
        "BOOTSTRAP_TOKEN": token, "ENCRYPTION_KEY": key, "START_BACKGROUND": "false",
    }
    if download_temp is not None and download_output is not None:
        value |= {"DOWNLOAD_TEMP_ROOT": str(download_temp), "DOWNLOAD_OUTPUT_ROOT": str(download_output)}
    return value


async def stop(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 10)
        except TimeoutError:
            process.kill()
            await process.wait()


async def wait_ready(url: str, processes: list[asyncio.subprocess.Process]) -> None:
    async with httpx.AsyncClient(timeout=1) as client, asyncio.timeout(45):
        while True:
            if any(process.returncode is not None for process in processes):
                raise RuntimeError("隔离 Worker 提前退出")
            try:
                if (await client.get(url)).is_success:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(.2)


def make_archive(root: Path, name: str, payload: bytes, hour: datetime) -> tuple[Path, str]:
    """创建一段可由节点内部 archive 接口原样传输的 READY 包。"""
    archive = root / "archives" / name
    archive.parent.mkdir(parents=True, exist_ok=True)
    member = segment_filename("跨节点下载", "192.0.2.9", hour, hour, 1)
    with archive.open("wb") as target, gzip_tar_writer(target) as output:
        info = tarfile.TarInfo(member)
        info.size = len(payload)
        output.addfile(info, io.BytesIO(payload))
    return archive, member


def digest_members(bundle: Path) -> str:
    """返回小时 tar 内唯一日志成员摘要，拒绝空包或额外成员掩盖问题。"""
    with tarfile.open(bundle, "r:gz") as archive:
        members = [item for item in archive.getmembers() if item.isfile() and item.name.endswith(".log")]
        if len(members) != 1:
            raise AssertionError("小时归档日志成员数量异常")
        stream = archive.extractfile(members[0])
        if stream is None:
            raise AssertionError("小时归档日志成员不可读取")
        return hashlib.sha256(stream.read()).hexdigest()


def assert_legacy_collision(root: Path) -> None:
    """独立复刻旧打开顺序，证明同路径输入输出会在读 tar 前被截断。"""
    hour = datetime(2026, 11, 4, 1, tzinfo=UTC)
    source, _member = make_archive(root, "collision.tar.gz", b"legacy-collision\n", hour)
    try:
        with source.open("wb"), tarfile.open(source, "r:gz"):
            pass
    except tarfile.ReadError:
        if source.stat().st_size != 0:
            raise AssertionError("旧碰撞复现没有产生被截断的输入") from None
        return
    raise AssertionError("旧输入输出同路径没有触发 tar 空文件失败")


def verify_output(result: Path, expected: dict[str, str], verification_root: Path) -> None:
    """逐小时校验制品正文摘要，单小时 tar 与多小时 ZIP 走各自正式形态。"""
    if len(expected) == 1:
        if result.name not in expected or digest_members(result) != expected[result.name]:
            raise AssertionError("单小时下载正文摘要与来源不一致")
        return
    with zipfile.ZipFile(result) as output:
        actual = {}
        for entry in output.infolist():
            target = verification_root / entry.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(output.read(entry))
            actual[entry.filename] = digest_members(target)
    if actual != expected:
        raise AssertionError("多小时 ZIP 内各小时正文摘要与来源不一致")


async def stream_worker_download(url: str, token: str, identifier: str, destination: Path) -> Path:
    """经执行 Worker 内部下载端点流式读取，避免本机共享路径掩盖传输问题。"""
    destination.parent.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(timeout=30) as client, client.stream(
        "GET", f"{url}/internal/downloads/{identifier}", headers={"Authorization": "Bearer " + token},
    ) as response:
        response.raise_for_status()
        with destination.open("wb") as output:
            async for chunk in response.aiter_bytes(262144):
                output.write(chunk)
    return destination


async def wait_job(database, identifier: str) -> dict:
    """等待真实协调 Worker 领取、执行并提交下载终态。"""
    async with asyncio.timeout(45):
        while True:
            job = await database.jobs.find_one({"id": identifier})
            if job and job["status"] in {"SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED"}:
                return job
            await asyncio.sleep(.2)


async def main() -> None:
    configured = Settings()
    if not local_mongo_uri(configured.mongo_uri):
        raise RuntimeError("本验证仅允许本机 MongoDB")
    database_name, token, key = (f"cross_download_{uuid4().hex}", secrets.token_urlsafe(32),
                                 Fernet.generate_key().decode())
    a_port, b_port = free_port(), free_port()
    mongo = AsyncMongoClient(configured.mongo_uri, serverSelectionTimeoutMS=5000, tz_aware=True,
                             w="majority", journal=True)
    processes: list[asyncio.subprocess.Process] = []
    database_ready = False
    with tempfile.TemporaryDirectory(prefix="camera-cross-worker-download-") as temporary:
        base = Path(temporary)
        roots = {"download-a": base / "worker-a", "download-b": base / "worker-b"}
        external_temp, external_output = base / "external-temp", base / "external-output"
        try:
            await mongo.admin.command("ping")
            database_ready = True
            for node_id, port in (("download-a", a_port), ("download-b", b_port)):
                process = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "camera_logs.worker", cwd=ROOT,
                    env=environment(database_name, configured.mongo_uri, roots[node_id], node_id, port, token, key,
                                    external_temp, external_output) if node_id == "download-a" else
                    environment(database_name, configured.mongo_uri, roots[node_id], node_id, port, token, key),
                )
                processes.append(process)
            await asyncio.gather(*(wait_ready(f"http://127.0.0.1:{port}/health", processes)
                                   for port in (a_port, b_port)))
            database = mongo[database_name]
            for node_id, port in (("download-a", a_port), ("download-b", b_port)):
                await database.nodes.update_one({"id": node_id}, {"$set": {"url": f"http://127.0.0.1:{port}"}},
                                                upsert=True)
            task_id, task_name, task_ip = "cross-download-task", "跨节点下载", "192.0.2.9"
            await database.tasks.insert_one({"id": task_id, "name": task_name, "ip": task_ip})
            first_hour = datetime(2026, 11, 4, 1, tzinfo=UTC)
            payloads, files, source_fingerprints = {}, [], {}
            for offset in range(2):
                hour = first_hour + timedelta(hours=offset)
                hour_key = hour.isoformat()
                naming_job = {"taskName": task_name, "taskIp": task_ip}
                collision_name = hour_export_name(naming_job, hour_key)
                node_id = "download-a" if offset == 0 else "download-b"
                payload = (f"{node_id}-hour={offset};".encode() * 1024) + b"\n"
                archive, member = make_archive(roots[node_id], collision_name, payload, hour)
                identifier = f"{node_id}-{offset}"
                payloads[collision_name] = hashlib.sha256(payload).hexdigest()
                source_fingerprints[identifier] = (hashlib.sha256(archive.read_bytes()).hexdigest(), archive.stat().st_size)
                files.append({"id": identifier, "taskId": task_id, "runId": "cross-download-run",
                              "sessionId": f"cross-download-session-{offset}", "nodeId": node_id,
                              "status": "READY", "path": str(archive), "bytes": len(payload), "hour": hour_key,
                              "archiveMember": member, "archiveName": collision_name,
                              "firstReceivedAt": hour.isoformat(), "lastReceivedAt": hour.isoformat()})
            await database.files.insert_many(files)
            # 先在完全独立的临时副本复刻修复前的打开顺序，避免为了证明旧问题破坏真实源。
            assert_legacy_collision(base / "legacy-reproduction")
            jobs = (("cross-download-single", [files[1]]), ("cross-download-multi", files),
                    ("cross-download-direct", files))
            completed = []
            for job_id, selected in jobs:
                if job_id == "cross-download-direct":
                    # 前两次覆盖无证明的历史快照，本次给两个独立节点补齐新发布合同。
                    for item in selected:
                        digest, size = source_fingerprints[item["id"]]
                        extra = {"archiveGroupId": item["id"], "archiveBytes": size,
                                 "sha256": payloads[item["archiveName"]], "segmentNumber": 1}
                        item.update(extra)
                        await database.files.update_one({"id": item["id"]}, {"$set": extra})
                        member = {"logName": item["archiveMember"], "sourceLogName": item["archiveMember"],
                                  "sha256": item["sha256"], "rawSize": item["bytes"],
                                  "firstReceivedAt": item["hour"], "lastReceivedAt": item["hour"]}
                        Path(item["path"] + ".metadata.json").write_text(json.dumps({
                            "formatVersion": 2, "members": [member], "archiveBytes": size,
                            "archiveSha256": digest,
                        }), encoding="utf-8")
                await database.jobs.insert_one({"id": job_id, "kind": "DOWNLOAD", "status": "QUEUED", "progress": 0,
                                                "nodeId": "download-a", "taskId": task_id, "taskName": task_name,
                                                "taskIp": task_ip, "actor": "verification", "files": selected,
                                                "allowPartial": False, "createdAt": datetime.now(UTC),
                                                "executionExpiresAt": datetime.now(UTC) + timedelta(hours=1),
                                                "expiresAt": datetime.now(UTC) + timedelta(hours=1)})
                job = await wait_job(database, job_id)
                if job["status"] != "SUCCEEDED":
                    raise RuntimeError(f"跨 Worker 下载失败 job={job_id}: {job.get('error')}")
                result = Path(job["resultPath"])
                if not result.is_relative_to(external_output.resolve()) or not result.is_file():
                    raise AssertionError(f"下载制品未写入配置的外置输出目录: {result}")
                expected = {hour_export_name({"taskName": task_name, "taskIp": task_ip}, item["hour"]):
                            payloads[item["archiveName"]] for item in selected}
                streamed = await stream_worker_download(f"http://127.0.0.1:{a_port}", token, job_id,
                                                        base / "streamed" / job_id / result.name)
                if hashlib.sha256(streamed.read_bytes()).digest() != hashlib.sha256(result.read_bytes()).digest():
                    raise AssertionError("执行 Worker 流式下载字节与已发布制品不一致")
                verify_output(streamed, expected, base / "verified" / job_id)
                if job_id == "cross-download-direct":
                    with zipfile.ZipFile(streamed) as bundle:
                        for item in selected:
                            entry = bundle.getinfo(item["archiveName"])
                            if (entry.compress_type != zipfile.ZIP_STORED
                                    or bundle.read(entry) != Path(item["path"]).read_bytes()):
                                raise AssertionError("跨节点整小时下载未原样打包已发布文件")
                if (external_temp / job_id).exists():
                    raise AssertionError("下载临时目录未清理")
                completed.append(job_id)
            for identifier, (digest, size) in source_fingerprints.items():
                source = next(item for item in files if item["id"] == identifier)
                path = Path(source["path"])
                if (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_size) != (digest, size):
                    raise AssertionError("下载改写了远端源归档")
            # 停止第二个隔离 Worker 后，协调节点仍真实执行作业：验证执行期竞态不能
            # 伪装完整成功，且用户明确 allowPartial 后只保留可读小时。
            await stop(processes[1])
            async def enqueue_fault(identifier: str, selected: list[dict], allow_partial: bool) -> dict:
                await database.jobs.insert_one({"id": identifier, "kind": "DOWNLOAD", "status": "QUEUED", "progress": 0,
                                                "nodeId": "download-a", "taskId": task_id, "taskName": task_name,
                                                "taskIp": task_ip, "actor": "verification", "files": selected,
                                                "allowPartial": allow_partial, "createdAt": datetime.now(UTC),
                                                "executionExpiresAt": datetime.now(UTC) + timedelta(hours=1),
                                                "expiresAt": datetime.now(UTC) + timedelta(hours=1)})
                return await wait_job(database, identifier)
            failed = await enqueue_fault("cross-download-unreachable-full", files, False)
            if failed["status"] != "FAILED" or failed.get("unavailableSources", [{}])[0].get("nodeId") != "download-b":
                raise AssertionError(f"不可达节点的完整下载未保留安全失败明细: {failed}")
            partial = await enqueue_fault("cross-download-unreachable-partial", files, True)
            if partial["status"] != "SUCCEEDED" or not partial.get("partialExport"):
                raise AssertionError(f"明确部分下载未产生标记制品: {partial}")
            partial_output = Path(partial["resultPath"])
            verify_output(partial_output, {hour_export_name({"taskName": task_name, "taskIp": task_ip}, files[0]["hour"]):
                                            payloads[files[0]["archiveName"]]}, base / "verified" / "partial")
            all_unavailable = await enqueue_fault("cross-download-unreachable-all", [files[1]], True)
            if all_unavailable["status"] != "FAILED" or Path(external_output / all_unavailable["id"]).exists():
                raise AssertionError(f"全不可用请求不应发布空制品: {all_unavailable}")
            print(json.dumps({"passed": True, "realWorkers": 2, "remoteHours": 1, "localHours": 1,
                              "legacySamePathReadError": True, "singleHourPassed": True, "multiHourPassed": True,
                              "externalTemp": True, "externalOutput": True,
                              "sourceArchivesUnchanged": True, "unreachableFullFailed": True,
                              "unreachablePartialSucceeded": True, "allUnavailableFailed": True, "jobs": completed}, ensure_ascii=False, sort_keys=True))
        finally:
            await asyncio.gather(*(stop(process) for process in reversed(processes)), return_exceptions=True)
            primary_failed = sys.exc_info()[0] is not None
            try:
                if database_ready:
                    try:
                        await mongo.drop_database(database_name)
                    except Exception:  # 已有首因时清理故障不应掩盖它。
                        if not primary_failed:
                            raise
            finally:
                await mongo.close()
            if any(process.returncode is None for process in processes):
                raise RuntimeError("隔离 Worker 未能停止")
    print(json.dumps({"temporaryDatabaseDropped": True, "temporaryLogRootsDropped": 2}, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
