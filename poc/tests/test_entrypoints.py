"""console script 入口的回归测试。

入口必须指向同步函数：若把 async main 直接注册成 console script，
生成的包装拿到的是 coroutine 对象，demo 根本不会跑。
"""

from __future__ import annotations

import inspect
import sys
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra import cli, replay


class TestEntrypoints(unittest.TestCase):
    def test_entrypoint_functions_are_sync(self):
        self.assertFalse(inspect.iscoroutinefunction(cli.cli))
        self.assertFalse(inspect.iscoroutinefunction(replay.cli))

    def test_pyproject_scripts_point_at_sync_wrappers(self):
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        with pyproject.open("rb") as f:
            scripts = tomllib.load(f)["project"]["scripts"]
        self.assertEqual(
            scripts,
            {
                "orchestra-demo": "orchestra.cli:cli",
                "orchestra-replay": "orchestra.replay:cli",
            },
        )


if __name__ == "__main__":
    unittest.main()
