"""节点本地SQLite检查点只存读取位置和源身份；正文始终可从原始文件重建。"""

import json
import sqlite3
import time


def _state(value):
    """解析检查点元数据；无效值只表示可从原文重放的进度丢失。"""
    try:
        state = json.loads(value)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if (not isinstance(state, dict)
            or not all(isinstance(state.get(key), int) and not isinstance(state[key], bool)
                       and state[key] >= 0 for key in ("offset", "chunks"))):
        return None
    return state


class Checkpoints:
    """单进程使用事务提交批次位置，重启后不依赖内存或Worker存活。"""
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('CREATE TABLE IF NOT EXISTS positions (revision TEXT PRIMARY KEY, state TEXT NOT NULL)')
        self.db.commit()

    def get(self, revision):
        """不存在或损坏的源版本从零开始，稳定 ID 重放不会复制正文块。"""
        row = self.db.execute('SELECT state FROM positions WHERE revision=?', (revision,)).fetchone()
        if row is None:
            return {"offset": 0, "chunks": 0}
        state = _state(row[0])
        if state is not None:
            return state
        # 检查点只表示可由原始文件与稳定 ES ID 重建的已确认前缀；损坏时删除
        # 这条派生元数据并从零重放，不能让单个旧行阻断整个索引巡回。
        with self.db:
            self.db.execute('DELETE FROM positions WHERE revision=?', (revision,))
        return {"offset": 0, "chunks": 0}

    def save(self, revision, state):
        """仅由ES全部批次项确认后调用；事务失败允许按稳定ID重放。"""
        state = state | {"updatedAt": time.time()}
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO positions VALUES (?, ?)', (revision, json.dumps(state)))

    def prune(self, days):
        """清理过期或损坏元数据，不能让 SQLite JSON 解析阻断本轮索引。"""
        cutoff = time.time() - (days + 1) * 86400
        with self.db:
            self.db.execute(
                "DELETE FROM positions WHERE CASE "
                "WHEN json_valid(state) = 0 THEN 1 "
                "WHEN json_type(state, '$.updatedAt') IN ('integer', 'real') "
                "AND json_extract(state, '$.updatedAt') < ? THEN 1 "
                "ELSE 0 END",
                (cutoff,),
            )

    def close(self):
        """释放持久检查点句柄。"""
        self.db.close()
