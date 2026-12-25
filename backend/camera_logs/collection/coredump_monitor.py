"""复用采集连接检查 NFS 挂载；所有命令通过调用方的唯一发送队列。"""

import asyncio
import logging
import re
from ipaddress import ip_address
from pathlib import Path

from camera_logs.common.coredump_failure_reason import public_coredump_failure_reason

logger = logging.getLogger(__name__)


class CoredumpMonitorLost(RuntimeError):
    """任务归属、资源健康或资源控制租约在排队期间失效。"""


def mount_target(server: str, root: str, device: str) -> tuple[Path, str]:
    """限制 shell 参数为明确绝对路径和 IP，不接受命令分隔符或目录穿越。"""
    address = ip_address(server)
    device_ip = str(ip_address(device))
    path = Path(root)
    if not path.is_absolute() or ".." in path.parts or not re.fullmatch(r"/[A-Za-z0-9_./-]+", root):
        raise ValueError("NFS 根目录必须是仅含字母数字及 _ . / - 的绝对路径")
    directory = path / device_ip
    host = f"[{address}]" if address.version == 6 else str(address)
    return directory, f"{host}:{directory}"


class MountTableUnavailable(RuntimeError):
    """本轮输出为空、回显或格式无法证明设备提供了挂载表。"""


class MountNotConfirmed(RuntimeError):
    """已发送配置，但后续可解析挂载表仍未出现目标。"""


class CoredumpDirectoryPrepareFailed(RuntimeError):
    """本节点导出目录无法安全创建或检查。"""


def _source_identity(source: bytes) -> tuple[bytes, bytes]:
    """归一化 IP 的等价表示及目录末尾分隔符，保留服务器和目录边界。"""
    host, separator, path = source.partition(b":/")
    if not separator:
        return source, b""
    try:
        host = ip_address(host.decode("ascii").removeprefix("[").removesuffix("]")).compressed.encode()
    except (UnicodeError, ValueError):
        pass
    return host, b"/" + path.rstrip(b"/")


def mounted(output: bytes, target: str) -> bool:
    """兼容 mount 和 mounts 表，无法识别时禁止主动配置设备。"""
    target_identity = _source_identity(target.encode())
    found_table = False
    for line in output.splitlines():
        line = line.strip()
        if re.match(rb"^(?:mount|gdbcfg|echo|printf)\b", line):
            continue
        row = re.fullmatch(rb"(\S+)\s+on\s+(/.+?|/)\s+type\s+(\S+)(?:\s+.*)?", line)
        if row is None:
            row = re.fullmatch(rb"(\S+)\s+(/\S*)\s+(\S+)\s+\S+\s+\d+\s+\d+", line)
        if row is None:
            continue
        found_table = True
        source, _, filesystem = row.groups()
        if re.fullmatch(rb"nfs(?:4(?:\.[0-9]+)?)?", filesystem) and _source_identity(source) == target_identity:
            return True
    if not found_table:
        raise MountTableUnavailable
    return False


async def monitor_mount(send, report, target, *, interval: float = 60, guard=None, cleanup=None,
                        wait_after_false: bool = False, ash_ready=None, task_id=None):
    """每次接管先读取挂载表，缺失才配置并复核。租约和设备错误只影响监控。"""
    if not callable(target):
        target = lambda value=target: value
    confirmed = False
    debug_attempted = False
    ready = False
    failures = 0
    last_failure = None
    last_logged = float("-inf")

    source = None

    async def send_guard():
        """排队后重新确认控制权，区分未发出的命令和已经尝试的调试握手。"""
        try:
            # 队列等待期间可能发生跨节点接管，禁止把已拼好的旧来源写入新租约。
            if (not guard or await guard()) and (source is None or target() == source):
                return
        except Exception as error:
            raise CoredumpMonitorLost from error
        raise CoredumpMonitorLost

    while True:
        stage = "lease"
        try:
            if debug_attempted and not ready and ash_ready and not ash_ready():
                # 不续租一个无法进入 ASH 的会话，允许同资源其它采集连接接管。
                await asyncio.sleep(min(interval, 10))
                continue
            claimed = await guard() if guard else True
            if not claimed:
                if claimed is False:
                    if cleanup is not None:
                        await cleanup.run(send, report)
                    if not wait_after_false:
                        return
                confirmed = False
                await asyncio.sleep(min(interval, 5))
                continue
            source = target()
            if cleanup is not None:
                cleanup.reopen(source)
            stage = "shell"
            if not ready:
                if debug_attempted:
                    # 不自动重复提交口令。人工或其它受控流程成功切换 ASH 后继续检查。
                    if ash_ready is None:
                        return
                else:
                    try:
                        await send("debug", session_guard=send_guard)
                    except CoredumpMonitorLost:
                        if not wait_after_false:
                            return
                        raise
                    except Exception:
                        debug_attempted = True
                        raise
                ready = True
            stage = "inspect"
            present = mounted(await send("mount", session_guard=send_guard), source)
            if cleanup is not None:
                # 接管断线遗留的有效挂载也需在停止时按租约清理。
                cleanup.configure(source)
                cleanup.mark_mount_attempted()
            if not present:
                if confirmed:
                    await report("REMOUNTING", None)
                confirmed = False
                stage = "configure"
                await send(f"gdbcfg --password=hiklinux --nfsmount={source} --open=1", session_guard=send_guard)
                stage = "verify"
                # 设备可能异步应用配置。短间隔内只读复核，发送时仍需核验租约。
                for delay in (0, 1, 2):
                    if delay:
                        await asyncio.sleep(min(delay, interval))
                    if mounted(await send("mount", session_guard=send_guard), source):
                        break
                else:
                    raise MountNotConfirmed
            await report("MOUNTED", None)
            confirmed = True
            failures = 0
            if task_id and last_failure is not None:
                logger.info("Coredump 挂载检查恢复 task=%s", task_id)
            last_failure = None
        except Exception as error:  # noqa: BLE001 - 不记录可能包含设备口令的异常正文。
            reason = public_coredump_failure_reason(error)
            signature = (stage, reason)
            current = asyncio.get_running_loop().time()
            if task_id and (signature != last_failure or current - last_logged >= 60):
                logger.warning("Coredump 挂载检查失败 task=%s stage=%s reason=%s", task_id, stage, reason)
                last_logged = current
            last_failure = signature
            await report("FAILED", reason)
            if debug_attempted and not ready and ash_ready is None:
                return
            failures = min(6, failures + 1)
        await asyncio.sleep(min(interval, 10 * failures) if failures else interval)


def _ensure_directory(directory: Path) -> None:
    """仅修复本节点导出目录，文件系统检查放在线程中，避免阻塞接收循环。"""
    if directory.parent.resolve() != directory.parent or directory.is_symlink():
        raise ValueError("NFS 目录不可使用符号链接")
    directory.mkdir(parents=True, exist_ok=True)


async def run_monitor(collector, server: str, root: str, report, *, guard=None, cleanup=None,
                      resolve_target=None, monitor_enabled=None, wait_after_false: bool = False, interval=60):
    """重新连接后复核已固定的本机目录，不为其它节点的来源创建本地目录。"""
    while True:
        try:
            # 来源准备不领取租约；仅以只读资源开关阻止已禁用/删除资源创建目录。
            if monitor_enabled is not None and not await monitor_enabled():
                if not wait_after_false:
                    return
                await asyncio.sleep(min(interval, 5))
                continue
            target = await resolve_target() if resolve_target is not None else None
            if server:
                directory, local_target = mount_target(server, root, collector.task["ip"])
                # 有本节点导出配置时，本运行明确申请自己的来源。租约层只会在
                # 旧负责人退出或到期后原子改写来源，不能在 A 仍持有时抢占。
                try:
                    await asyncio.to_thread(_ensure_directory, directory)
                except Exception as error:  # 公共状态不暴露本机目录或系统异常正文。
                    raise CoredumpDirectoryPrepareFailed from error
                target = local_target
            collector._coredump_target = target
            collector._coredump_target_local = bool(server)
            break
        except Exception as error:  # noqa: BLE001 - 来源读取和目录准备故障仅重试监控，不泄露设备信息。
            logger.warning("coredump 来源准备失败 task=%s error=%s", collector.task_id, type(error).__name__)
            await report("FAILED", public_coredump_failure_reason(error))
            if not wait_after_false:
                return
            await asyncio.sleep(min(interval, 10))

    async def send(command, *, prompt=None, session_guard=None, allow_during_shutdown=False):
        """唯一接收器按随机结束标记捕获本次挂载表，避免旧回显或缺失目标占满等待窗口。"""
        if command == "mount":
            return await collector.capture_monitor_command(command, session_guard=session_guard)
        await collector._enqueue(command, "\n", priority=2, prompt=prompt, timeout_seconds=10,
                                 session_guard=session_guard, allow_during_shutdown=allow_during_shutdown)
        return None

    await monitor_mount(send, report, lambda: collector._coredump_target, guard=guard, cleanup=cleanup,
                        wait_after_false=wait_after_false, interval=interval,
                        ash_ready=lambda: collector._commands.ash_ready(), task_id=collector.task_id)


def start_monitor(collector, server: str, root: str, report, *, guard=None, cleanup_guard=None,
                  resolve_target=None, monitor_enabled=None, wait_after_false: bool = False) -> None:
    """为采集器创建唯一监控控制器和协程，仍由其现有 SSH 会话发送命令。"""
    from .coredump_cleanup import CoredumpMountCleanup

    if collector._initializing or collector._closed.is_set() or not collector._accepting_commands:
        return
    if collector._coredump_monitor is not None:
        return
    collector._coredump_cleanup = CoredumpMountCleanup(cleanup_guard)
    collector._coredump_report = report
    kwargs = {"guard": guard, "cleanup": collector._coredump_cleanup}
    if resolve_target is not None:
        kwargs["resolve_target"] = resolve_target
    if monitor_enabled is not None:
        kwargs["monitor_enabled"] = monitor_enabled
    if wait_after_false:
        kwargs["wait_after_false"] = True
    collector._coredump_monitor = asyncio.create_task(run_monitor(collector, server, root, report, **kwargs))
