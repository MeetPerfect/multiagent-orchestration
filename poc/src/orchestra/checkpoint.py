"""断点续跑：每完成一个子任务就落一次状态。

与幂等库的分工要说清楚：
- 幂等库按 **子任务输入** 缓存，目的是不重复产生副作用
- checkpoint 按 **task_id** 记录这次编排走到哪了，目的是进程崩了能接着跑

两者可以同时用；只有 checkpoint 时，重跑也会跳过已完成分支。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .models import Status, SubtaskResult

_SCHEMA = """
CREATE TABLE IF NOT EXISTS run_state (
    task_id    TEXT PRIMARY KEY,
    payload    TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""


@dataclass
class RunState:
    task_id: str
    status: str = "running"
    completed: dict[str, dict[str, Any]] = field(default_factory=dict)
    updated_at: float = field(default_factory=time.time)

    def mark_done(self, result: SubtaskResult) -> None:
        if result.status in (Status.OK, Status.DEGRADED):
            self.completed[result.subtask_id] = result.to_dict()
        self.updated_at = time.time()

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "completed": self.completed,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RunState:
        return cls(
            task_id=data["task_id"],
            status=data.get("status", "running"),
            completed=data.get("completed", {}),
            updated_at=data.get("updated_at", time.time()),
        )


class CheckpointStore(Protocol):
    def get(self, task_id: str) -> RunState | None: ...
    def put(self, state: RunState) -> None: ...
    def clear(self, task_id: str) -> None: ...
    def purge_stale(self, max_age_s: float, now: float | None = None) -> int: ...
    def close(self) -> None: ...


class SqliteCheckpointStore:
    def __init__(self, path: str | Path = ":memory:") -> None:
        # 单连接放开 check_same_thread 后必须自己互斥：多线程/心跳线程可能并发读写
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def get(self, task_id: str) -> RunState | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM run_state WHERE task_id = ?", (task_id,)
            ).fetchone()
            return RunState.from_dict(json.loads(row[0])) if row else None

    def put(self, state: RunState) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO run_state(task_id, payload, updated_at) VALUES (?, ?, ?)",
                (state.task_id, json.dumps(state.to_dict(), ensure_ascii=False), time.time()),
            )
            self._conn.commit()

    def clear(self, task_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM run_state WHERE task_id = ?", (task_id,))
            self._conn.commit()

    def purge_stale(self, max_age_s: float, now: float | None = None) -> int:
        """删除最后更新早于 ``now - max_age_s`` 的 checkpoint，返回删除条数。

        服务"只保留最近 N 天续跑状态"：已结束的 run 不会再来续跑，但行会一直留在表里。
        边界严格小于（``updated_at == cutoff`` 保留）；``max_age_s <= 0`` 抛 ValueError。
        """
        if max_age_s <= 0:
            raise ValueError("max_age_s 必须为正数")
        cutoff = (time.time() if now is None else now) - max_age_s
        with self._lock:
            cur = self._conn.execute("DELETE FROM run_state WHERE updated_at < ?", (cutoff,))
            self._conn.commit()
            return max(0, cur.rowcount or 0)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class NullCheckpointStore:
    def get(self, task_id: str) -> RunState | None:
        return None

    def put(self, state: RunState) -> None:
        return None

    def clear(self, task_id: str) -> None:
        return None

    def purge_stale(self, max_age_s: float, now: float | None = None) -> int:
        if max_age_s <= 0:
            raise ValueError("max_age_s 必须为正数")
        return 0

    def close(self) -> None:
        return None