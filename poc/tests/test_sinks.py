"""SQL / shell sink：模型输出只能当值、当不了语法。"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.sinks import UnsafeSinkError, query, run_command, sql_ident


class TestSqlSink(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE findings (id INTEGER PRIMARY KEY, key TEXT, value TEXT)")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_sql_ident_accepts_valid_name(self):
        self.assertEqual(sql_ident("findings"), '"findings"')
        self.assertEqual(sql_ident("col_1", allowed=["col_1"]), '"col_1"')

    def test_sql_ident_rejects_injection_shapes(self):
        for bad in [
            "findings; DROP TABLE findings",
            "findings --",
            '"; DROP TABLE findings; --',
            "a b",
            "1col",
            "",
            "x" * 65,
            "表名",
        ]:
            with self.subTest(bad=bad), self.assertRaises(UnsafeSinkError):
                sql_ident(bad)

    def test_sql_ident_rejects_not_in_allowed(self):
        with self.assertRaises(UnsafeSinkError):
            sql_ident("findings", allowed=["users"])

    def test_model_value_roundtrips_through_binding(self):
        payload = "x'); DROP TABLE findings; --"
        query(
            self.conn,
            'INSERT INTO findings(key, value) VALUES (:k, :v)',
            {"k": payload, "v": "''; DELETE FROM findings"},
        )
        rows = query(self.conn, "SELECT key, value FROM findings")
        self.assertEqual(rows, [(payload, "''; DELETE FROM findings")])
        # 表和表里的行都还在
        self.assertEqual(len(query(self.conn, "SELECT id FROM findings")), 1)

    def test_table_ident_from_model_goes_through_whitelist(self):
        table = sql_ident("findings", allowed=["findings", "reports"])
        rows = query(self.conn, f"SELECT COUNT(*) FROM {table}")  # 标识符已白名单校验
        self.assertEqual(rows, [(0,)])
        with self.assertRaises(UnsafeSinkError):
            sql_ident("findings; DROP TABLE findings", allowed=["findings", "reports"])

    def test_query_rejects_multi_statement(self):
        with self.assertRaises(UnsafeSinkError):
            query(self.conn, "SELECT 1; SELECT 2")
        with self.assertRaises(UnsafeSinkError):
            query(self.conn, "   ")

    def test_query_without_params(self):
        self.assertEqual(query(self.conn, "SELECT 1 + 1"), [(2,)])


class TestShellSink(unittest.TestCase):
    def test_allowed_command_runs_without_shell(self):
        r = run_command(["echo", "hello"], allowed=["echo"])
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "hello")

    def test_meta_chars_in_args_are_not_interpreted(self):
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "pwned"
            payload = f"; touch {marker} && $(touch {marker}) `touch {marker}` | touch {marker}"
            r = run_command(["echo", payload], allowed=["echo"])
            self.assertEqual(r.stdout.strip(), payload)
            self.assertFalse(marker.exists())

    def test_command_outside_whitelist_rejected(self):
        with self.assertRaises(UnsafeSinkError):
            run_command(["rm", "-rf", "/tmp/does-not-matter"], allowed=["echo"])
        with self.assertRaises(UnsafeSinkError):
            run_command(["/bin/rm", "-rf", "/tmp/does-not-matter"], allowed=["echo"])

    def test_basename_is_what_matches_whitelist(self):
        r = run_command(["/bin/echo", "ok"], allowed=["echo"])
        self.assertEqual(r.stdout.strip(), "ok")

    def test_empty_argv_rejected(self):
        with self.assertRaises(UnsafeSinkError):
            run_command([], allowed=["echo"])

    def test_timeout_propagates(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            run_command(["sleep", "1"], allowed=["sleep"], timeout_s=0.05)

    def test_nonzero_exit_returned_not_raised(self):
        r = run_command(["ls", "/definitely-not-exists-xyz"], allowed=["ls"])
        self.assertNotEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()