"""损坏归档清单的有界重试与诊断；保留全部磁盘证据，修复后自动重新读取。"""

import asyncio
import hashlib
import logging
import time
from collections import OrderedDict
from pathlib import Path

from camera_logs.logs.archive_receipts import signature

logger = logging.getLogger(__name__)
MAX_FAILURES = 1024
_failures = OrderedDict()


class ManifestDeferred(Exception):
    """同版本清单尚在退避期；调用方保留积压但不重复提交或告警。"""


async def read_manifest(root, path, reader):
    """按文件版本退避解析失败；I/O错误不冒充结构损坏，文件消失保持原异常。"""
    key = (str(Path(root).resolve()), str(path.resolve()))
    version = await asyncio.to_thread(signature, path)
    previous = _failures.get(key)
    tick = time.monotonic()
    if previous and previous['version'] == version and tick < previous['retryAt']:
        raise ManifestDeferred()
    try:
        value = await asyncio.to_thread(reader, path)
    except (ValueError, TypeError, AttributeError) as error:
        # 只记录异常类型，不输出JSON正文或异常消息中的内容。
        same = previous and previous['version'] == version
        attempts = min(previous['attempts'] + 1, 5) if same else 1
        delay = min(30 * 2 ** (attempts - 1), 300)
        if not same or tick >= previous['loggedAt'] + 60:
            logger.error('归档清单恢复受阻，原文和清单已保留 key=%s errorType=%s retrySeconds=%s',
                         hashlib.sha256(str(path).encode()).hexdigest()[:16], type(error).__name__, delay)
            logged_at = tick
        else:
            logged_at = previous['loggedAt']
        _failures[key] = {'version': version, 'attempts': attempts, 'retryAt': tick + delay,
                          'loggedAt': logged_at, 'error': type(error).__name__}
        _failures.move_to_end(key)
        while len(_failures) > MAX_FAILURES:
            _failures.popitem(last=False)
        raise ManifestDeferred() from error
    except FileNotFoundError:
        _failures.pop(key, None)
        raise
    _failures.pop(key, None)
    return value


def blocked_manifests(root, paths):
    """只返回本轮扫描仍存在的损坏项，并裁剪已完成/清理项，避免永久指标残留。"""
    root_key = str(Path(root).resolve())
    current = {str(path.resolve()) for path in paths}
    for key in list(_failures):
        if key[0] == root_key and key[1] not in current:
            _failures.pop(key, None)
    return {Path(key[1]): state['error'] for key, state in _failures.items()
            if key[0] == root_key and key[1] in current}
