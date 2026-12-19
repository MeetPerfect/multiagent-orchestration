"""幂等存储的判据：key 组成、TTL 过期语义。

TTL 这块的重点不是"能不能过期"，而是**过期后按未命中处理**——
返回 stale 结论比多花一次调用危险得多。
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.idempotency import NullResultStore, SqliteResultStore
from orchestra.models import Status, Subtask, SubtaskKind, SubtaskResult


def result(text: str = "结论") -> SubtaskResult:
    return SubtaskResult(subtask_id="orig", status=Status.OK, summary=text)


def sub(**kw) -> Subtask:
    base = {"id": "s1", "kind": SubtaskKind.RESEARCH, "input": "同一个问题", "role": "researcher"}
    base.update(kw)
    return Subtask(**base)


class TestIdempotencyKey(unittest.TestCase):
    def test_role_separates_keys(self):
        self.assertNotEqual(sub(role="researcher").idempotency_key("t"), sub(role="worker").idempotency_key("t"))

    def test_model_version_separates_keys(self):
        a = sub(model_id="gpt-5.6").idempotency_key("t")
        b = sub(model_id="claude-x").idempotency_key("t")
        self.assertNotEqual(a, b)

    def test_prompt_version_separates_keys(self):
        a = sub(prompt_version="v1").idempotency_key("t")
        b = sub(prompt_version="v2").idempotency_key("t")
        self.assertNotEqual(a, b)

    def test_no_version_keeps_legacy_key(self):
        # 不给版本信息的调用方不该被迫改 key，否则升级即全量 cache miss
        legacy = f"t:researcher:research:{sub().input_hash()}"
        self.assertEqual(sub().idempotency_key("t"), legacy)


class TestResultStoreTTL(unittest.TestCase):
    def test_hit_within_ttl(self):
        store = SqliteResultStore(ttl_s=60)
        key = sub().idempotency_key("t")
        store.put(key, result())
        hit = store.get(key)
        self.assertIsNotNone(hit)
        self.assertTrue(hit.from_cache)
        self.assertEqual(store.expired, 0)

    def test_miss_after_ttl(self):
        store = SqliteResultStore(ttl_s=0.05)
        key = sub().idempotency_key("t")
        store.put(key, result())
        time.sleep(0.06)
        self.assertIsNone(store.get(key))
        self.assertEqual(store.expired, 1)

    def test_expired_row_deleted_not_left(self):
        store = SqliteResultStore(ttl_s=0.05)
        key = sub().idempotency_key("t")
        store.put(key, result())
        time.sleep(0.06)
        store.get(key)
        self.assertEqual(store.count(), 0)

    def test_no_ttl_never_expires(self):
        store = SqliteResultStore()
        key = sub().idempotency_key("t")
        store.put(key, result())
        # 手改 created_at 到很久以前，确认"没设 TTL 就不按时间判过期"
        store._conn.execute("UPDATE subtask_result SET created_at = 0 WHERE key = ?", (key,))
        store._conn.commit()
        self.assertIsNotNone(store.get(key))

    def test_zero_ttl_rejected(self):
        with self.assertRaises(ValueError):
            SqliteResultStore(ttl_s=0)

    def test_null_store_has_expired_counter(self):
        store = NullResultStore(ttl_s=60)
        self.assertEqual(store.expired, 0)
        self.assertIsNone(store.get("whatever"))
        self.assertEqual(store.purge_expired(), 0)


class TestPurgeExpired(unittest.TestCase):
    def test_purge_removes_only_expired_rows(self):
        store = SqliteResultStore(ttl_s=60)
        key_a = sub().idempotency_key("t")
        key_b = sub(role="verifier").idempotency_key("t")
        store.put(key_a, result("旧"))
        store.put(key_b, result("新"))
        store._conn.execute("UPDATE subtask_result SET created_at = 0 WHERE key = ?", (key_a,))
        store._conn.commit()
        removed = store.purge_expired()
        self.assertEqual(removed, 1)
        self.assertEqual(store.count(), 1)
        self.assertEqual(store.expired, 1)
        self.assertIsNotNone(store.get(key_b))
        self.assertIsNone(store.get(key_a))

    def test_purge_is_noop_when_nothing_expired(self):
        store = SqliteResultStore(ttl_s=60)
        store.put(sub().idempotency_key("t"), result())
        self.assertEqual(store.purge_expired(), 0)
        self.assertEqual(store.count(), 1)

    def test_purge_without_ttl_returns_zero(self):
        store = SqliteResultStore()
        key = sub().idempotency_key("t")
        store.put(key, result())
        store._conn.execute("UPDATE subtask_result SET created_at = 0 WHERE key = ?", (key,))
        store._conn.commit()
        self.assertEqual(store.purge_expired(), 0)
        self.assertEqual(store.count(), 1)

    def test_purge_respects_now_argument(self):
        store = SqliteResultStore(ttl_s=10)
        store.put(sub().idempotency_key("t"), result())
        self.assertEqual(store.purge_expired(now=time.time() + 5), 0)
        self.assertEqual(store.purge_expired(now=time.time() + 11), 1)
        self.assertEqual(store.count(), 0)

    def test_second_purge_does_not_double_count(self):
        store = SqliteResultStore(ttl_s=10)
        store.put(sub().idempotency_key("t"), result())
        self.assertEqual(store.purge_expired(now=time.time() + 11), 1)
        self.assertEqual(store.purge_expired(now=time.time() + 11), 0)
        self.assertEqual(store.expired, 1)


if __name__ == "__main__":
    unittest.main()
