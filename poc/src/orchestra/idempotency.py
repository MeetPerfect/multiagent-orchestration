"""幂等存储：键命中直接返回上次结果，避免扇出重试产生重复副作用。

SQLite 只是 PoC 实现，接口与 Postgres 版一致——生产换表加唯一索引即可。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Protocol

from .models import SubtaskResult

_SCHEMA = """
CREATE TABLE IF NOT EXISTS subtask_result (
    key        TEXT PRIMARY KEY,
    payload    TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


class ResultStore(Protocol):
    def get(self, key: str) -> SubtaskResult | None: ...  # noqa: E704
    def put(self, key: str, result: SubtaskResult) -> None: ...
    def close(self) -> None: ...


class SqliteResultStore:
    """主键即幂等键，天然去重；重复写入用 INSERT OR REPLACE 幂等覆盖。

    TTL 是必要的：没有它，一条已修复缺陷的旧结论会被永远返回，而且无声——
    比"缓存穿透"难发现得多。过期即删、按未命中处理（下次重算并覆盖），
    不返回 stale 结果，因为 stale 结论比多花一次调用更危险。
    """

    def __init__(self, path: str | Path = ":memory:", ttl_s: float | None = None) -> None:
        if ttl_s is not None and ttl_s <= 0:
            raise ValueError("ttl_s 必须为正数或 None")
        # 单连接放开 check_same_thread 后必须自己互斥：并发 get 同一过期 key 不能各删一次
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        self.ttl_s = ttl_s
        self.expired = 0

    def get(self, key: str) -> SubtaskResult | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload, created_at FROM subtask_result WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            payload, created_at = row
            if self.ttl_s is not None and time.time() - created_at > self.ttl_s:
                # 过期即删：留着只会在下次写入前被反复判过期，白扫一遍
                self._conn.execute("DELETE FROM subtask_result WHERE key = ?", (key,))
                self._conn.commit()
                self.expired += 1
                return None
            result = SubtaskResult.from_dict(json.loads(payload))
            result.from_cache = True
            return result

    def put(self, key: str, result: SubtaskResult) -> None:
        payload = json.dumps(result.to_dict(), ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO subtask_result(key, payload, created_at) VALUES (?, ?, ?)",
                (key, payload, time.time()),
            )
            self._conn.commit()

    def count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM subtask_result").fetchone()[0])

    def purge_expired(self, now: float | None = None) -> int:
        """批量清掉过期条目，返回删除条数。

        ``get`` 里的惰性删除只覆盖「又被访问到」的 key——一个过期后再也不会被查的
        结论会永远留在表里（SQLite 文件只增不减）。需要定期扫一次。没设 TTL 时
        没有"过期"这个概念，直接返回 0。
        """
        if self.ttl_s is None:
            return 0
        cutoff = (time.time() if now is None else now) - self.ttl_s
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM subtask_result WHERE created_at < ?", (cutoff,)
            )
            self._conn.commit()
            removed = max(0, cur.rowcount or 0)
            self.expired += removed
            return removed

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class NullResultStore:
    """关闭缓存时的空实现，便于对比实验。"""

    expired = 0

    def __init__(self, ttl_s: float | None = None) -> None:
        self.ttl_s = ttl_s

    def get(self, key: str) -> SubtaskResult | None:
        return None

    def put(self, key: str, result: SubtaskResult) -> None:
        return None

    def purge_expired(self, now: float | None = None) -> int:
        return 0

    def close(self) -> None:
        return None