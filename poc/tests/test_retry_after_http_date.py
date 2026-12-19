"""Retry-After 的 HTTP-date 形式：按注入的 now 换算剩余秒数、上限夹取、异常输入回退 None。"""

from __future__ import annotations

import sys
import unittest
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.errors import RetryableError
from orchestra.llm import MAX_RETRY_AFTER_S, OpenAICompatClient, parse_retry_after

NOW = 1760844430.0  # 2025-10-19T03:27:10Z


def _http_date(epoch: float) -> str:
    return format_datetime(datetime.fromtimestamp(epoch, tz=UTC), usegmt=True)


class TestParseRetryAfterHttpDate(unittest.TestCase):
    def test_seconds_form_unchanged(self):
        self.assertEqual(parse_retry_after("0", now=NOW), 0.0)
        self.assertEqual(parse_retry_after("30", now=NOW), 30.0)
        self.assertEqual(parse_retry_after(" 2.5 ", now=NOW), 2.5)

    def test_non_finite_and_negative_seconds_rejected(self):
        for raw in ["nan", "inf", "-inf", "-3", "-0.1"]:
            self.assertIsNone(parse_retry_after(raw, now=NOW), raw)

    def test_http_date_in_future_converted(self):
        self.assertAlmostEqual(parse_retry_after(_http_date(NOW + 45), now=NOW), 45.0, delta=0.01)

    def test_http_date_in_past_is_zero(self):
        self.assertEqual(parse_retry_after(_http_date(NOW - 600), now=NOW), 0.0)

    def test_http_date_far_future_clamped(self):
        raw = _http_date(NOW + 7200)
        self.assertEqual(parse_retry_after(raw, now=NOW), MAX_RETRY_AFTER_S)

    def test_rfc850_and_asctime_forms(self):
        # RFC 850：Sunday, 19-Oct-25 03:27:40 GMT
        self.assertAlmostEqual(
            parse_retry_after("Sunday, 19-Oct-25 03:27:40 GMT", now=NOW), 30.0, delta=0.01
        )
        # asctime：Sun Oct 19 03:27:40 2025（无时区，按 UTC 处理）
        self.assertAlmostEqual(
            parse_retry_after("Sun Oct 19 03:27:40 2025", now=NOW), 30.0, delta=0.01
        )

    def test_default_now_uses_wall_clock(self):
        raw = format_datetime(datetime.now(tz=UTC) + timedelta(seconds=60), usegmt=True)
        value = parse_retry_after(raw)
        assert value is not None
        self.assertGreater(value, 50.0)
        self.assertLessEqual(value, 60.1)

    def test_garbage_returns_none(self):
        for raw in ["hello world", "30s", "", None, "Wed, 99 Foo 9999 99:99:99 GMT"]:
            self.assertIsNone(parse_retry_after(raw, now=NOW), raw)


class TestClientUsesHttpDate(unittest.IsolatedAsyncioTestCase):
    async def test_429_with_http_date_sets_retry_after_s(self):
        raw = format_datetime(datetime.now(tz=UTC) + timedelta(seconds=30), usegmt=True)

        def transport(url, headers, payload, timeout):
            return 429, b'{"error":"rate limited"}', raw

        client = OpenAICompatClient(api_key="k", model="m", transport=transport)
        with self.assertRaises(RetryableError) as ctx:
            await client.complete([{"role": "user", "content": "hi"}])
        retry_after = ctx.exception.retry_after_s
        assert retry_after is not None
        self.assertGreater(retry_after, 20.0)
        self.assertLessEqual(retry_after, 31.0)


if __name__ == "__main__":
    unittest.main()