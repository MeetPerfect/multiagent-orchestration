"""包级公开 API：__all__ 里的每个名字都要能 import，且覆盖各轮新增的入口。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import orchestra


class TestPackageExports(unittest.TestCase):
    def test_all_names_resolve(self):
        for name in orchestra.__all__:
            self.assertTrue(hasattr(orchestra, name), name)

    def test_all_has_no_duplicates_and_is_sorted(self):
        self.assertEqual(len(orchestra.__all__), len(set(orchestra.__all__)))
        self.assertEqual(orchestra.__all__, sorted(orchestra.__all__))

    def test_recent_public_apis_are_exported(self):
        for name in [
            # 迭代 23–29 新增
            "ApprovalDesk",
            "ApprovalDeskServer",
            "WebhookApprovalGate",
            "LedgerConfig",
            "Reservation",
            "TokenLedger",
            "ledger_from_env",
            "Finding",
            "export_label_sheet",
            "load_recordings",
            "load_report",
            "render_report",
            "sample",
            "score",
            "UnsafeSinkError",
            "query",
            "run_command",
            "sql_ident",
        ]:
            self.assertIn(name, orchestra.__all__)

    def test_mq_and_otel_apis_exported(self):
        for name in [
            "DispatchConfig",
            "DispatchReport",
            "MQDispatcher",
            "Message",
            "SQLiteQueue",
            "Dashboard",
            "aggregate",
            "render",
            "to_prometheus",
            "build_payload",
            "export_otlp",
            "to_otlp_span",
            "load_audit",
        ]:
            self.assertIn(name, orchestra.__all__)
        q = orchestra.SQLiteQueue(":memory:")
        q.close()
        self.assertEqual(orchestra.DispatchConfig().task_topic, "scan")
        self.assertEqual(orchestra.Message(id=1, topic="t", payload={}).topic, "t")

    def test_exports_are_usable_objects(self):
        self.assertTrue(issubclass(orchestra.UnsafeSinkError, ValueError))
        self.assertIsNone(orchestra.ledger_from_env(":memory:", env={}))
        self.assertEqual(orchestra.sql_ident("t"), '"t"')
        self.assertEqual(orchestra.WebhookApprovalGate.__name__, "WebhookApprovalGate")


if __name__ == "__main__":
    unittest.main()
