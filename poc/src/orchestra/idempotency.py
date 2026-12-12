"""幂等存储：键命中直接返回上次结果，避免扇出重试产生重复副作用。

SQLite 只是 PoC 实现，接口与 Postgres 版一致——生产换表加唯一索引即可。
"""

from __future__ import annotations

import json
import sqlite3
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
    def get(self, key: str) -> SubtaskResult | None: ...
    def put(self, key: str, result: SubtaskResult) -> None: ...
    def close(self) -> None: ...


class SqliteResultStore:
    """主键即幂等键，天然去重；重复写入用 INSERT OR REPLACE 幂等覆盖。"""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def get(self, key: str) -> SubtaskResult | None:
        row = self._conn.execute(
            "SELECT payload FROM subtask_result WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            return None
        result = SubtaskResult.from_dict(json.loads(row[0]))
        result.from_cache = True
        return result

    def put(self, key: str, result: SubtaskResult) -> None:
        payload = json.dumps(result.to_dict(), ensure_ascii=False)
        self._conn.execute(
            "INSERT OR REPLACE INTO subtask_result(key, payload, created_at) VALUES (?, ?, ?)",
            (key, payload, time.time()),
        )
        self._conn.commit()

    def count(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM subtask_result").fetchone()[0]

    def close(self) -> None:
        self._conn.close()


class NullResultStore:
    """关闭缓存时的空实现，便于对比实验。"""

    def get(self, key: str) -> SubtaskResult | None:
        return None

    def put(self, key: str, result: SubtaskResult) -> None:
        return None

    def close(self) -> None:
        return None