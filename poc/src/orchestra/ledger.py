"""成本上限：租户级 token 账本，按天结算，超限直接拒绝。

并发配额管的是"同时跑多少"，这里管的是"这一天总共能烧多少"。
两者缺一不可：并发压得住，但一个跑飞的分片循环能把额度一次烧穿。

设计取舍：
- **落盘到 SQLite**，进程重启不清零 —— 内存计数在崩溃重启后会给出新的全额预算，
  对"日预算"这种业务口径是错的
- **先扣后跑**的近似做法不适用（一次 run 的 token 事先无法准确预估），
  所以策略是：跑前检查剩余额度，跑完按实际扣；超限发生在下次 run 的入口
- 超限抛 `QuotaExceeded(code=DAILY_TOKEN_CAP)`，和并发配额用同一个错误类型，
  上游只需处理一种"配额"异常
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

from .quota import QuotaExceeded


@dataclass
class LedgerConfig:
    daily_tokens: int = 1_000_000
    # 单次 run 的预占比例：``daily_tokens * reserve_ratio`` 在跑前原子占住，
    # 跑完按实际消耗结算、退还差额。默认 0 = 不预占（只有入口检查，旧行为）。
    #
    # 为什么需要它：check 与 charge 之间有一次完整 run 的窗口，两个并发 run
    # 都能读到"还有额度"然后都放行——记的账是两倍。预占让第二个在入口就看到
    # 额度被占住，check-then-charge 之间的 TOCTOU 洞才堵上。
    reserve_ratio: float = 0.0
    # 预占租约：超过这个时长还没 settle/release 的预占，会在下一次 reserve / reclaim 时
    # 被回收（把 reserved 减掉）。兜底进程被 kill -9 后预占永远挂在账上的问题。
    reservation_lease_s: float = 3600.0

    def __post_init__(self) -> None:
        if self.reservation_lease_s <= 0:
            raise ValueError("reservation_lease_s 必须为正数")

    @property
    def reserve_per_run(self) -> int:
        return int(self.daily_tokens * max(0.0, self.reserve_ratio))


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


class TokenLedger:
    """租户 × 天的 token 账本。"""

    def __init__(self, path: str = ":memory:", config: LedgerConfig | None = None) -> None:
        self.config = config or LedgerConfig()
        self._lock = threading.Lock()
        # isolation_level=None：autocommit，事务边界由 _tx 显式管理。
        # 不能依赖 sqlite3 的隐式事务（"开没开事务"取决于上一句是读还是写），
        # 多进程共用一个 ledger.db 时只有 BEGIN IMMEDIATE 才能保证
        # "读剩余额度 → 预占"整段不被另一个进程插进来。
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=10.0, isolation_level=None)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS token_ledger (
                tenant   TEXT NOT NULL,
                day      TEXT NOT NULL,
                tokens   INTEGER NOT NULL DEFAULT 0,
                reserved INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (tenant, day)
            )
            """
        )
        # 旧库补列：reserved 是后加的，已有 ledger.db 不该因为升级就打不开
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(token_ledger)")}
        if "reserved" not in cols:
            try:
                self._conn.execute(
                    "ALTER TABLE token_ledger ADD COLUMN reserved INTEGER NOT NULL DEFAULT 0"
                )
            except sqlite3.OperationalError as exc:
                # 两个进程同时升级旧库：另一个先改了列，这里 re-raise 仅当列仍缺
                if "duplicate column" not in str(exc).lower():
                    raise
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ledger_reservation (
                id         TEXT PRIMARY KEY,
                tenant     TEXT NOT NULL,
                day        TEXT NOT NULL,
                amount     INTEGER NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[None]:
        """写事务：BEGIN IMMEDIATE 一开始就拿写锁，读-改-写之间别人插不进来。

        没有它时同进程靠 ``threading.Lock`` 够用，但多进程各开一个连接共用同一个
        ledger.db 时，"读到 reserved=0 → 两个进程都 UPDATE"是可能的。
        """
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    def used(self, tenant: str, day: str | None = None) -> int:
        day = day or _today()
        row = self._conn.execute(
            "SELECT tokens FROM token_ledger WHERE tenant=? AND day=?", (tenant, day)
        ).fetchone()
        return int(row[0]) if row else 0

    def remaining(self, tenant: str, day: str | None = None) -> int:
        return max(0, self.config.daily_tokens - self.used(tenant, day))

    def check(self, tenant: str, *, estimate: int = 0, day: str | None = None) -> None:
        """跑前检查：已用 + 本次预估不得超过日上限。"""
        used = self.used(tenant, day)
        # estimate=0 表示只做"额度是否已经用尽"的入口检查
        exhausted = used >= self.config.daily_tokens
        if exhausted or used + max(0, estimate) > self.config.daily_tokens:
            raise QuotaExceeded(
                f"租户 {tenant} 今日 token 已用 {used}，本次预估 {estimate}，"
                f"超过日上限 {self.config.daily_tokens}",
                code="DAILY_TOKEN_CAP",
            )

    def charge(self, tenant: str, tokens: int, day: str | None = None) -> int:
        """按实际消耗记账，返回记账后当日累计。超额也记（账要真实），由下次 check 拒绝。"""
        day = day or _today()
        if tokens < 0:
            raise ValueError("tokens 不能为负")
        with self._lock, self._tx():
            self._conn.execute(
                """
                INSERT INTO token_ledger (tenant, day, tokens, reserved) VALUES (?, ?, ?, 0)
                ON CONFLICT(tenant, day) DO UPDATE SET tokens = tokens + excluded.tokens
                """,
                (tenant, day, tokens),
            )
            return self.used(tenant, day)

    def charge_or_raise(self, tenant: str, tokens: int, day: str | None = None) -> int:
        total = self.charge(tenant, tokens, day)
        if total > self.config.daily_tokens:
            raise QuotaExceeded(
                f"租户 {tenant} 今日 token 已达 {total}，超过日上限 {self.config.daily_tokens}",
                code="DAILY_TOKEN_CAP",
            )
        return total

    def snapshot(self, tenant: str, day: str | None = None) -> dict[str, object]:
        day = day or _today()
        used = self.used(tenant, day)
        reserved = self.reserved(tenant, day)
        return {
            "tenant": tenant,
            "day": day,
            "used": used,
            "reserved": reserved,
            "limit": self.config.daily_tokens,
            "remaining": max(0, self.config.daily_tokens - used),
            "available": max(0, self.config.daily_tokens - used - reserved),
        }

    # --- 预占-结算 -----------------------------------------------------
    def reserved(self, tenant: str, day: str | None = None) -> int:
        day = day or _today()
        row = self._conn.execute(
            "SELECT reserved FROM token_ledger WHERE tenant=? AND day=?", (tenant, day)
        ).fetchone()
        return int(row[0]) if row else 0

    def _reclaim_in_tx(self, now: float) -> int:
        """事务内回收过期预占（调用方已持有 `_tx`）。"""
        rows = self._conn.execute(
            "SELECT id, tenant, day, amount FROM ledger_reservation WHERE expires_at <= ?",
            (now,),
        ).fetchall()
        if not rows:
            return 0
        per_key: dict[tuple[str, str], int] = {}
        for _rid, tenant, day, amount in rows:
            key = (str(tenant), str(day))
            per_key[key] = per_key.get(key, 0) + int(amount)
        for (t, d), held in per_key.items():
            self._conn.execute(
                "UPDATE token_ledger SET reserved = MAX(0, reserved - ?) WHERE tenant=? AND day=?",
                (held, t, d),
            )
        self._conn.executemany(
            "DELETE FROM ledger_reservation WHERE id=?", [(str(r[0]),) for r in rows]
        )
        return len(rows)

    def reclaim_expired(self, now: float | None = None) -> int:
        """回收已过期的预占（进程被 kill -9 没来得及 release/settle 的兜底），返回回收条数。

        平时不用手动调：``reserve`` 在事务里会先自动回收一次，过期预占不会永久占额度。
        """
        now = time.time() if now is None else now
        with self._lock, self._tx():
            return self._reclaim_in_tx(now)

    def reserve(
        self, tenant: str, amount: int = 0, day: str | None = None, *, now: float | None = None
    ) -> Reservation:
        """跑前原子检查并预占额度；超额抛 ``DAILY_TOKEN_CAP``。

        ``amount=0`` 等价于旧 ``check(tenant)``：只做"已用是否耗尽"的入口检查。
        ``amount>0`` 时把 ``已用 + 已预占 + amount`` 与日上限比，超了就拒——
        并发 run 里第二个会在入口被挡住，而不是跑完才发现超了。
        预占带租约：``expires_at = now + reservation_lease_s``，过期未结算会在下次
        ``reserve`` 时自动回收。
        """
        if amount < 0:
            raise ValueError("预占额度不能为负")
        day = day or _today()
        now = time.time() if now is None else now
        expires_at = now + self.config.reservation_lease_s
        reservation_id: str | None = None
        with self._lock, self._tx():
            self._reclaim_in_tx(now)
            self._conn.execute(
                "INSERT OR IGNORE INTO token_ledger(tenant, day, tokens, reserved) VALUES (?, ?, 0, 0)",
                (tenant, day),
            )
            row = self._conn.execute(
                "SELECT tokens, reserved FROM token_ledger WHERE tenant=? AND day=?", (tenant, day)
            ).fetchone()
            used, held = int(row[0]), int(row[1])
            if used >= self.config.daily_tokens or used + held + amount > self.config.daily_tokens:
                raise QuotaExceeded(
                    f"租户 {tenant} 今日 token 已用 {used}、已预占 {held}，"
                    f"本次预占 {amount}，超过日上限 {self.config.daily_tokens}",
                    code="DAILY_TOKEN_CAP",
                )
            if amount:
                self._conn.execute(
                    "UPDATE token_ledger SET reserved = reserved + ? WHERE tenant=? AND day=?",
                    (amount, tenant, day),
                )
                reservation_id = uuid.uuid4().hex
                self._conn.execute(
                    "INSERT INTO ledger_reservation(id, tenant, day, amount, created_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (reservation_id, tenant, day, amount, now, expires_at),
                )
        return Reservation(
            self, tenant, day, amount, reservation_id=reservation_id, expires_at=expires_at
        )

class Reservation:
    """预占凭据：``settle`` 按实际结算并退还差额，``release`` 全额退还（异常路径）。

    两个方法都是幂等的：第二次调用直接 no-op，避免 finally 里重复 release
    把别人的预占也退了。
    """

    def __init__(
        self,
        ledger: TokenLedger,
        tenant: str,
        day: str,
        amount: int,
        *,
        reservation_id: str | None = None,
        expires_at: float | None = None,
    ) -> None:
        self.ledger = ledger
        self.tenant = tenant
        self.day = day
        self.amount = amount
        self.reservation_id = reservation_id
        self.expires_at = expires_at
        self.settled = False
        self.released = False

    def settle(self, actual_tokens: int) -> int:
        """退还预占、按实际消耗记账；返回记账后当日累计。"""
        if self.settled or self.released:
            return self.ledger.used(self.tenant, self.day)
        if actual_tokens < 0:
            raise ValueError("tokens 不能为负")
        self.settled = True
        with self.ledger._lock, self.ledger._tx():
            # 预占行还在才需要减 reserved；已被租约回收时它就已经减过了，不能重复减
            held = 0
            if self.amount and self.reservation_id:
                cur = self.ledger._conn.execute(
                    "DELETE FROM ledger_reservation WHERE id=?", (self.reservation_id,)
                )
                if cur.rowcount:
                    held = self.amount
            self.ledger._conn.execute(
                """
                UPDATE token_ledger
                SET reserved = MAX(0, reserved - ?), tokens = tokens + ?
                WHERE tenant=? AND day=?
                """,
                (held, actual_tokens, self.tenant, self.day),
            )
        return self.ledger.used(self.tenant, self.day)

    def release(self) -> None:
        """放弃本次预占（run 抛异常 / 被取消），不记消耗。"""
        if self.settled or self.released:
            return
        self.released = True
        if not self.amount or not self.reservation_id:
            return
        with self.ledger._lock, self.ledger._tx():
            cur = self.ledger._conn.execute(
                "DELETE FROM ledger_reservation WHERE id=?", (self.reservation_id,)
            )
            if cur.rowcount:
                self.ledger._conn.execute(
                    "UPDATE token_ledger SET reserved = MAX(0, reserved - ?) WHERE tenant=? AND day=?",
                    (self.amount, self.tenant, self.day),
                )


def ledger_from_env(
    path: str = "ledger.db",
    *,
    env: Mapping[str, str] | None = None,
) -> TokenLedger | None:
    """从环境变量构造日预算账本：没设 ``ORCHESTRA_DAILY_TOKEN_CAP`` 返回 None。

    - ``ORCHESTRA_DAILY_TOKEN_CAP``：日 token 上限（整数，必填才启用账本）
    - ``ORCHESTRA_RESERVE_RATIO``：单次 run 的预占比例（默认 0；长跑/并发场景
      建议 0.1–0.5，让第二个并发 run 在入口就被预占挡住）
    - ``ORCHESTRA_RESERVATION_LEASE_S``：预占租约秒数（默认 3600，过期未结算会被回收）

    把读环境变量的逻辑放这里，是为了 examples 与测试共用同一套口径——
    之前 live_scan 自己拼 LedgerConfig，预占比例没法配。
    """
    e = os.environ if env is None else env
    cap = (e.get("ORCHESTRA_DAILY_TOKEN_CAP") or "").strip()
    if not cap:
        return None
    ratio_raw = (e.get("ORCHESTRA_RESERVE_RATIO") or "").strip() or "0"
    lease_raw = (e.get("ORCHESTRA_RESERVATION_LEASE_S") or "").strip()
    cfg = LedgerConfig(
        daily_tokens=int(cap),
        reserve_ratio=float(ratio_raw),
        **({"reservation_lease_s": float(lease_raw)} if lease_raw else {}),
    )
    return TokenLedger(path, cfg)
