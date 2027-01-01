"""跨进程消息队列（SQLite 落盘），用来验证 traceparent 能不能穿透进程边界。

为什么用 SQLite 而不是内存队列：内存队列测不出"序列化 → 落盘 → 另一进程读出"
这条链上的丢失点。真实 MQ（Kafka/RabbitMQ）的消息头也是这么走的，中间任何一环
没把 header 带上，父 span 就断了，日志里只能看到一堆孤立 trace。

接口刻意做成 at-least-once：`consume` 取出不删，`ack` 才删；
失败要 `nack(requeue=True)`，重投时必须原样带回头部——这是最容易漏的一点。

线程安全：单个连接被 `check_same_thread=False` 放开后，多个线程（例如 worker 主线程
与 `VisibilityHeartbeat` 续租线程）会并发读写同一连接。所有公开方法都在内部锁里执行，
`consume` 的"过期回收 → 选一条 → 标记 inflight"也在同一把锁内完成，避免两个消费者
同时取到同一条消息。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Message:
    id: int
    topic: str
    payload: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)
    attempts: int = 0

    def traceparent(self) -> str | None:
        return self.headers.get("traceparent")

    def tracestate(self) -> str | None:
        return self.headers.get("tracestate")


class SQLiteQueue:
    """单文件队列，够用来做跨进程测试与本地压测；公开方法线程安全（内部一把 RLock）。"""

    def __init__(self, path: str = ":memory:") -> None:
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                topic    TEXT NOT NULL,
                payload  TEXT NOT NULL,
                headers  TEXT NOT NULL DEFAULT '{}',
                attempts INTEGER NOT NULL DEFAULT 0,
                state    TEXT NOT NULL DEFAULT 'ready',
                visible_at REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            )
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    def publish(
        self,
        topic: str,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
        *,
        delay_s: float = 0.0,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO messages (topic, payload, headers, state, visible_at, created_at)"
                " VALUES (?, ?, ?, 'ready', ?, ?)",
                (
                    topic,
                    json.dumps(payload, ensure_ascii=False),
                    json.dumps(headers or {}, ensure_ascii=False),
                    time.time() + max(0.0, delay_s),
                    time.time(),
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def consume(self, topic: str, *, visibility_s: float = 30.0) -> Message | None:
        """取一条并置为 inflight；到期未 ack 会被重新投递（at-least-once）。

        整段在锁内完成：回收过期 → 选最老的一条 ready → 标 inflight，两个线程并发调用
        不会拿到同一条消息。
        """
        with self._lock:
            now = time.time()
            self._conn.execute(
                "UPDATE messages SET state='ready' WHERE state='inflight' AND visible_at < ?",
                (now,),
            )
            row = self._conn.execute(
                "SELECT id, payload, headers, attempts FROM messages"
                " WHERE topic=? AND state='ready' AND visible_at <= ? ORDER BY id LIMIT 1",
                (topic, now),
            ).fetchone()
            if row is None:
                self._conn.commit()
                return None
            msg_id, payload, headers, attempts = row
            self._conn.execute(
                "UPDATE messages SET state='inflight', attempts=attempts+1, visible_at=? WHERE id=?",
                (now + visibility_s, msg_id),
            )
            self._conn.commit()
            return Message(
                id=int(msg_id),
                topic=topic,
                payload=json.loads(payload),
                headers=json.loads(headers or "{}"),
                attempts=int(attempts) + 1,
            )

    def extend_visibility(
        self, msg_id: int, visibility_s: float = 30.0, *, expected_attempts: int | None = None
    ) -> bool:
        """给在途消息续租：把可见时间推到 now + visibility_s，长任务免于被重投。

        只有 ``state='inflight'`` 且（若给了 ``expected_attempts``）``attempts`` 匹配时才续租；
        消息已 ack / 已过期被重投给别的 worker（attempts 变了）都返回 False 不生效。
        ``visibility_s <= 0`` 抛 ``ValueError``。
        """
        if visibility_s <= 0:
            raise ValueError("visibility_s 必须大于 0")
        with self._lock:
            sql = "UPDATE messages SET visible_at=? WHERE id=? AND state='inflight'"
            args: tuple[Any, ...] = (time.time() + visibility_s, msg_id)
            if expected_attempts is not None:
                sql += " AND attempts=?"
                args = (*args, expected_attempts)
            cur = self._conn.execute(sql, args)
            self._conn.commit()
            return cur.rowcount > 0

    def ack(self, msg_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM messages WHERE id=?", (msg_id,))
            self._conn.commit()

    def nack(self, msg_id: int, *, requeue: bool = True, delay_s: float = 0.0) -> None:
        with self._lock:
            if requeue:
                self._conn.execute(
                    "UPDATE messages SET state='ready', visible_at=? WHERE id=?",
                    (time.time() + max(0.0, delay_s), msg_id),
                )
            else:
                self._conn.execute(
                    "UPDATE messages SET state='dead' WHERE id=?", (msg_id,)
                )
            self._conn.commit()

    def stats(self, topic: str | None = None) -> dict[str, int]:
        with self._lock:
            sql = "SELECT state, COUNT(*) FROM messages"
            args: tuple[Any, ...] = ()
            if topic:
                sql += " WHERE topic=?"
                args = (topic,)
            rows = self._conn.execute(sql + " GROUP BY state", args).fetchall()
            return {state: int(n) for state, n in rows}

    def dead_letters(
        self, topic: str | None = None, *, limit: int | None = None, offset: int = 0
    ) -> list[Message]:
        """查看死信（按 id 升序），支持 ``topic`` 过滤与 ``limit`` / ``offset`` 分页。

        ``limit`` 为 None 表示不限条数；``limit=0`` 返回空列表；``limit`` / ``offset``
        为负抛 ``ValueError``。死信总量不变，分页只影响本次返回的切片。
        """
        if limit is not None and limit < 0:
            raise ValueError("limit must be >= 0")
        if offset < 0:
            raise ValueError("offset must be >= 0")
        with self._lock:
            sql = "SELECT id, topic, payload, headers, attempts FROM messages WHERE state='dead'"
            args: list[Any] = []
            if topic:
                sql += " AND topic=?"
                args.append(topic)
            sql += " ORDER BY id"
            if limit is not None or offset:
                sql += " LIMIT ? OFFSET ?"
                args.extend([-1 if limit is None else limit, offset])
            rows = self._conn.execute(sql, args).fetchall()
            return [
                Message(
                    id=int(r[0]),
                    topic=r[1],
                    payload=json.loads(r[2]),
                    headers=json.loads(r[3] or "{}"),
                    attempts=int(r[4]),
                )
                for r in rows
            ]

    def redrive(self, topic: str | None = None, *, delay_s: float = 0.0) -> int:
        """把死信（state='dead'）重放回 ready：attempts 归零、返回重放条数。

        header 原样保留（含 traceparent），重放后的重试仍挂在同一条链路上。
        ``delay_s > 0`` 时重放为「延迟可见」（visible_at = now + delay_s），用于错峰重放
        避免一次把大量死信同时打回队列；负数按 0 处理（立即可见）。
        """
        with self._lock:
            visible_at = time.time() + delay_s if delay_s > 0 else 0.0
            sql = "UPDATE messages SET state='ready', visible_at=?, attempts=0 WHERE state='dead'"
            args: tuple[Any, ...] = (visible_at,)
            if topic:
                sql += " AND topic=?"
                args = (*args, topic)
            cur = self._conn.execute(sql, args)
            self._conn.commit()
            return int(cur.rowcount)

    def purge_dead(self, topic: str | None = None, *, ids: Iterable[int] | None = None) -> int:
        """物理删除死信，返回删除条数。

        ``ids`` 为 None 时删除该 topic 下全部死信；给出 id 集合时只删其中仍是死信的那些
        （不是死信或已不存在的 id 静默忽略，不报错）。``ids=[]`` 是空操作返回 0，
        不会退化成"删全部"。非正整数 id 抛 ``ValueError``；结果条数不会超过去重后的 id 数。
        """
        with self._lock:
            sql = "DELETE FROM messages WHERE state='dead'"
            args: list[Any] = []
            if topic:
                sql += " AND topic=?"
                args.append(topic)
            if ids is not None:
                clean: list[int] = []
                for raw in ids:
                    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
                        raise ValueError(f"ids 只能包含正整数: {raw!r}")
                    if raw not in clean:
                        clean.append(raw)
                if not clean:
                    return 0
                sql += " AND id IN (" + ",".join("?" for _ in clean) + ")"
                args.extend(clean)
            cur = self._conn.execute(sql, args)
            self._conn.commit()
            return int(cur.rowcount)
