"""统一解释节点健康与调度成本；未知指标不能伪装为空闲，压力只限制新任务。"""

import math
from datetime import UTC, datetime, timedelta

from camera_logs.common.config import DEFAULT_NODE_CAPACITY
from camera_logs.common.database import now
from camera_logs.node.input_admission import input_rate_blocked, input_rate_limit
from camera_logs.node.resource_routing import accepts_resource
from camera_logs.node.write_pressure import write_latency_blocked, write_latency_limit


def number(value):
    """仅接收非负有限测量值，拒绝布尔、NaN及重置产生的负数。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
        return float(value)
    return None


def fresh(timestamp, current, seconds=15):
    """心跳和采样采用服务端UTC；未来过远或格式错误的时间同样视为未知。"""
    return heartbeat_freshness_reason(timestamp, current, seconds) is None


def heartbeat_freshness_reason(timestamp, current, seconds=15):
    """判断接收时间的新鲜度；异常未来值提示平台时钟或历史节点格式问题。"""
    if timestamp is None:
        return "未收到节点心跳"
    if isinstance(timestamp, str):
        try:
            timestamp = datetime.fromisoformat(timestamp)
        except ValueError:
            return "节点心跳时间无效"
    if not isinstance(timestamp, datetime):
        return "节点心跳时间无效"
    age = (current - timestamp.replace(tzinfo=UTC) if timestamp.tzinfo is None else current - timestamp).total_seconds()
    if age < -2:
        return "心跳接收时间晚于API时间，请检查平台数据库时钟及Worker版本"
    if age > seconds:
        return f"超过{seconds}秒未收到节点心跳"
    return None


def measurements(node, current=None):
    """按接收时间减单调采样年龄判断新鲜度，兼容尚未升级节点的历史字段。"""
    sample = node.get("telemetry") or {}
    if "telemetryAgeSeconds" in node:
        age = number(node.get("telemetryAgeSeconds"))
        received = node.get("heartbeat")
        if age is None or age > 15 or not sample.get("sampledAt"):
            return {}
        if not fresh(received, current or now()):
            return {}
        if isinstance(received, str):
            received = datetime.fromisoformat(received)
        if received.tzinfo is None:
            received = received.replace(tzinfo=UTC)
        sample = sample | {"workerSampledAt": sample["sampledAt"],
                           "sampledAt": received - timedelta(seconds=age)}
    return sample if fresh(sample.get("sampledAt"), current or now()) else {}


def resource_pressure(node, current=None):
    """新鲜CPU或内存达到95%时暂停新任务，不主动断开已有连接。"""
    sample = measurements(node, current)
    return bool((node.get("performanceStatus") or {}).get("admissionBlocked")) or any(
        number(sample.get(key)) is not None and sample[key] >= 95 for key in ("cpuPercent", "memoryPercent"))


def node_health(node, current=None):
    """由真实指标给出健康状态及可排查原因，离线覆盖历史健康快照。"""
    current = current or now()
    heartbeat_reason = heartbeat_freshness_reason(node.get("heartbeat"), current, 30)
    if heartbeat_reason:
        return {"status": "OFFLINE", "reasons": [heartbeat_reason]}
    critical, warnings, unknown = [], [], []
    performance = node.get("performanceStatus") or {}
    admission = node.get("writeAdmission") or {}
    if performance.get("admissionBlocked"):
        critical.append("节点有效内存不足或采集缓冲积压，暂停新任务准入")
    storage_admission = node.get("storageAdmission") or {}
    if storage_admission.get("collectingBlocked"):
        critical.append("采集或归档目录磁盘压力/采样异常，暂停新采集和后台归档准入")
    if storage_admission.get("downloadBlocked"):
        warnings.append("下载目录磁盘压力/采样异常，暂停新下载；既有采集不受影响")
    archives = performance.get("archives") or {}
    blocked_jobs = number(archives.get("recoveryBlockedJobs")) or 0
    if blocked_jobs:
        error = archives.get("recoveryError")
        detail = f"：{error}" if isinstance(error, str) and error else ""
        warnings.append(f"小时归档恢复受阻 {int(blocked_jobs)} 个{detail}；请修复收据或完整性错误后再恢复")
    # 现有磁盘快照只携带所有 pending 的最老年龄。存在受阻目标时，无法把该年龄
    # 安全归因给仍可恢复的排队项，不能据此建议调整后台读取预算。
    if not blocked_jobs and archives.get("oldestSeconds", 0) >= 300:
        if "waitingJobs" in archives:
            waiting, running = number(archives.get("waitingJobs")) or 0, number(archives.get("runningJobs")) or 0
            if waiting:
                warnings.append(f"小时归档超过5分钟：排队{int(waiting)}个、处理中{int(running)}个；"
                                "请结合后台读取预算和处理时长排查")
            elif running:
                warnings.append(f"小时归档处理超过5分钟：处理中{int(running)}个；请结合处理时长排查")
        else:
            warnings.append("小时归档等待超过5分钟，请检查磁盘与后台处理预算")
    if input_rate_blocked(node):
        critical.append(f"日志输入速率达到准入上限或测量缺失（{input_rate_limit(node)} MiB/s）")
    if node.get("isolated"):
        critical.append("节点已隔离")
    if node.get("configurationMismatch"):
        critical.append("节点地址配置与运行地址不一致")
    sample = measurements(node, current)
    for key, label, warning, limit, source in (
        ("cpuPercent", "CPU使用率", 80, 95, sample),
        ("memoryPercent", "内存使用率", 85, 95, sample),
        ("diskPercent", "采集与归档磁盘使用率", 80, 90, node),
        ("writeLatencyMs", "写入延迟", write_latency_limit(node) * .75, write_latency_limit(node), node),
    ):
        value = number(source.get(key))
        if value is None:
            unknown.append(f"{label}暂无有效数据")
        elif key == "writeLatencyMs" and value > limit and isinstance(admission, dict) \
                and admission.get("blocked") is False and admission.get("scope") == "SESSION" \
                and admission.get("limitMs") == limit and not write_latency_blocked(node):
            warnings.append(f"{label}由少数会话升高（{value:.1f}ms），节点仍保留写入余量")
        elif (value > limit if key == "writeLatencyMs" else value >= limit):
            critical.append(f"{label}过高（{value:.1f}{'ms' if key == 'writeLatencyMs' else '%'}）")
        elif value >= warning:
            warnings.append(f"{label}接近限值（{value:.1f}{'ms' if key == 'writeLatencyMs' else '%'}）")
    if not sample:
        unknown.append("服务器指标未采样或已超过15秒")
    elif any(number(sample.get(key)) is None for key in ("networkUploadBytesPerSecond", "networkDownloadBytesPerSecond")):
        unknown.append("网络速率尚未形成连续采样")
    capacity = number(node.get("capacity")) or DEFAULT_NODE_CAPACITY
    if (number(node.get("activeTasks")) or 0) >= capacity:
        warnings.append("任务容量已满")
    if not node.get("accepting", False):
        warnings.append("节点当前不接收新任务")
    status = "CRITICAL" if critical else "WARNING" if warnings else "UNKNOWN" if unknown else "HEALTHY"
    return {"status": status, "reasons": critical + warnings + unknown}


def rank_nodes(nodes, occupancy, task=None):
    """先检查硬准入，再按容量/CPU/内存/磁盘/写延迟/网络的加权成本排序。

    网络按本轮候选最大上下行总速率归一，避免假定网卡带宽。新鲜指标缺失时使用
    保守成本；旧节点仍可回退接收，但不会因为缺少测量被误认为零负载。
    """
    current, candidates = now(), []
    for node in nodes:
        if task is not None and not accepts_resource(node, task.get("resourceIp", task.get("ip"))):
            continue
        if task and task.get("requiresNfs") and not (node.get("capabilities") or {}).get("coredumpNfs"):
            continue
        capacity = number(node.get("capacity", DEFAULT_NODE_CAPACITY))
        if capacity is None or capacity <= 0:
            continue
        count = occupancy.get(node["id"], 0)
        if not fresh(node.get("heartbeat"), current) or not node.get("accepting") or node.get("isolated") \
                or node.get("deletedAt") or node.get("configurationMismatch") or count >= capacity \
                or (node.get("storageAdmission") or {}).get("collectingBlocked", (number(node.get("diskPercent")) or 0) >= 90) or write_latency_blocked(node) \
                or resource_pressure(node, current) or input_rate_blocked(node):
            continue
        sample = measurements(node, current)
        upload, download = (number(sample.get(key)) for key in ("networkUploadBytesPerSecond", "networkDownloadBytesPerSecond"))
        network = upload + download if upload is not None and download is not None else None
        candidates.append((node, count / capacity, sample, network))
    peak_network = max([value[3] or 0 for value in candidates] + [1])
    ranked = []
    for node, utilisation, sample, network in candidates:
        cpu, memory = (number(sample.get(key)) for key in ("cpuPercent", "memoryPercent"))
        score = (.30 * utilisation + .20 * (cpu / 100 if cpu is not None else .75)
                 + .20 * (memory / 100 if memory is not None else .75)
                 + .10 * ((number(node.get("diskPercent")) or 0) / 100)
                 + .10 * min(1, (number(node.get("writeLatencyMs")) or 0) / write_latency_limit(node))
                 + .10 * (network / peak_network if network is not None else .75))
        buffer = (node.get("performanceStatus") or {}).get("buffer") or {}
        limit = number(buffer.get("limitBytes")) or 1
        score += .10 * min(1, (number(buffer.get("reservedBytes")) or 0) / limit)
        # 健康专用节点优先；同一类别仍使用原加权成本，硬准入失败已在上面剔除。
        priority = 2 if task is not None and node.get("isGeneralNode", True) else 0
        ranked.append((priority + score, node["id"]))
    return sorted(ranked)
