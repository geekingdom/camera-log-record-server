"""Coredump 挂载失败的公开原因白名单及旧运行记录兼容。

采集链路只保存本模块产生的受控现象；资源目录再次规范化存量值。两侧都不得
透传异常正文、设备输出、地址、NFS 路径、命令或认证材料。
"""

ATTACH_FAILURE_REASON = "节点启动挂载监控失败，正在重试"

COREDUMP_FAILURE_REASONS = frozenset({
    ATTACH_FAILURE_REASON,
    "设备未提供可解析的挂载表",
    "设备配置后未确认 NFS 挂载",
    "本机核心转储目录准备失败",
    "采集会话或挂载租约已变更",
    "设备挂载检查超时",
    "设备连接暂不可用",
    "挂载检查命令执行失败或响应超出采集上限",
    "设备命令通道尚未就绪",
    "设备挂载检查失败",
    "节点未配置 NFS_SERVER_IP，等待资源 NFS 来源",
})

MISSING_NFS_SOURCE_REASON = "节点未配置 NFS_SERVER_IP，等待资源 NFS 来源"

_LEGACY_REASON_CODES = {
    "MountTableUnavailable": "设备未提供可解析的挂载表",
    "MountNotConfirmed": "设备配置后未确认 NFS 挂载",
    "CoredumpDirectoryPrepareFailed": "本机核心转储目录准备失败",
    "CoredumpMonitorLost": "采集会话或挂载租约已变更",
    "TimeoutError": "设备挂载检查超时",
    "CommandCaptureError": "挂载检查命令执行失败或响应超出采集上限",
    "CommandChannelBlocked": "设备命令通道尚未就绪",
    "ConnectionError": "设备连接暂不可用",
    "OSError": "设备连接暂不可用",
}


def normalize_coredump_failure_reason(value: object) -> str:
    """将新旧任务记录收敛到公开白名单，未知内容不可作为响应回传。"""
    if not isinstance(value, str):
        return "设备挂载检查失败"
    if value in COREDUMP_FAILURE_REASONS:
        return value
    return _LEGACY_REASON_CODES.get(value, "设备挂载检查失败")


def public_coredump_failure_reason(error: BaseException) -> str:
    """由异常对象生成受控原因，按基类识别超时和连接类异常。"""
    if type(error).__name__ in _LEGACY_REASON_CODES:
        return _LEGACY_REASON_CODES[type(error).__name__]
    if isinstance(error, TimeoutError):
        return "设备挂载检查超时"
    if isinstance(error, (ConnectionError, OSError)):
        return "设备连接暂不可用"
    return normalize_coredump_failure_reason(type(error).__name__)
