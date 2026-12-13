"""golden 回放测试：用录制好的真实模型原文校验编排链路，不联网。"""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.budget import Budget, BudgetLimits
from orchestra.live_replay import (
    Recording,
    RecordedAgent,
    load_expectations,
    load_recordings,
    replay,
)
from orchestra.models import Subtask, SubtaskKind


class TestRecordings(unittest.TestCase):
    def test_recordings_have_usage_and_response(self):
        recs = load_recordings("SimCRUD")
        self.assertEqual(len(recs), 3)
        for rec in recs.values():
            self.assertGreater(rec.total_tokens, 1000)
            self.assertIn("summary", rec.response)
            self.assertTrue(rec.files)

    def test_expectations_cover_every_shard(self):
        recs = load_recordings("SimCRUD")
        exp = load_expectations()["SimCRUD"]
        self.assertEqual(set(exp["shards"]), set(recs))

    def test_expected_keys_match_recorded_content(self):
        # 期望的每个 key 必须真的出现在对应录制里，防止手写期望写错文件行号
        recs = load_recordings("SimCRUD")
        for shard, expected in load_expectations()["SimCRUD"]["shards"].items():
            for key in expected["keys"]:
                self.assertIn(key, recs[shard].response, f"{shard} 录制里没有 {key}")


class TestRecordedAgent(unittest.IsolatedAsyncioTestCase):
    async def test_returns_recorded_tokens_and_findings(self):
        rec = Recording(
            repo="r",
            shard="s1",
            model="m",
            response=json.dumps(
                {"summary": "x", "findings": [{"key": "issue:a.go:1", "value": "v"}]},
                ensure_ascii=False,
            ),
            total_tokens=1234,
            elapsed_ms=10,
        )
        agent = RecordedAgent({"s1": rec})
        budget = Budget(BudgetLimits(tokens=10_000, seconds=10, tool_calls=0))
        out = await agent.run(
            Subtask(id="s1", kind=SubtaskKind.CODE_SCAN, input="x", role="scanner"), budget
        )
        self.assertEqual(out.tokens, 1234)
        self.assertEqual(budget.tokens_used, 1234)
        self.assertEqual(out.findings[0]["key"], "issue:a.go:1")

    async def test_missing_recording_raises(self):
        agent = RecordedAgent({})
        with self.assertRaises(KeyError):
            await agent.run(Subtask(id="nope", kind=SubtaskKind.CODE_SCAN, input="x"), Budget(BudgetLimits(tokens=1, seconds=1, tool_calls=0)))


class TestReplayChecks(unittest.TestCase):
    def test_all_checks_pass_on_current_fixtures(self):
        checks, summary = asyncio.run(replay("SimCRUD"))
        failed = [c for c in checks if not c.ok]
        self.assertEqual(failed, [], [f"{c.name}:{c.detail}" for c in failed])
        self.assertEqual(summary["facts"], 10)
        self.assertEqual(summary["conflicts"], 0)

    def test_missing_repo_reports_failure_instead_of_crashing(self):
        checks, summary = asyncio.run(replay("NoSuchRepo"))
        self.assertTrue(checks)
        self.assertFalse(checks[0].ok)
        self.assertEqual(summary, {})


if __name__ == "__main__":
    unittest.main()