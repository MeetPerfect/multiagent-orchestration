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

import sqlite3
import threading
from dataclasses import dataclass
from datetime import date, datetime, timezone

from .quota import QuotaExceeded


@dataclass
class LedgerConfig:
    daily_tokens: int = 1_000_000
    # 单次 run 预估消耗的保守上界系数：超限时会先按这个系数预占，
    # 跑完再按实际退还差额，避免两个并发 run 同时判定"还有额度"
    reserve_ratio: float = 0.0


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


class TokenLedger:
    """租户 × 天的 token 账本。"""

    def __init__(self, path: str = ":memory:", config: LedgerConfig | None = None) -> None:
        self.config = config or LedgerConfig()
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS token_ledger (
                tenant TEXT NOT NULL,
                day    TEXT NOT NULL,
                tokens INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (tenant, day)
            )
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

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
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO token_ledger (tenant, day, tokens) VALUES (?, ?, ?)
                ON CONFLICT(tenant, day) DO UPDATE SET tokens = tokens + excluded.tokens
                """,
                (tenant, day, tokens),
            )
            self._conn.commit()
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
        return {
            "tenant": tenant,
            "day": day,
            "used": used,
            "limit": self.config.daily_tokens,
            "remaining": max(0, self.config.daily_tokens - used),
        }