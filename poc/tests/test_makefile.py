"""根目录 Makefile：本地校验入口与 CI 同口径（lint / test / replay / check）。"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MAKEFILE = ROOT / "Makefile"


def _targets_with_recipes(text: str) -> dict[str, list[str]]:
    """解析顶层 target -> 配方行（够用即可的极简 make 解析）。"""
    out: dict[str, list[str]] = {}
    current: list[str] = []
    for raw in text.splitlines():
        if raw.startswith("\t"):
            for name in current:
                out.setdefault(name, []).append(raw.strip())
            continue
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            current = []
            continue
        m = re.match(r"^([A-Za-z0-9_.-]+(?:\s+[A-Za-z0-9_.-]+)*)\s*:(.*)$", line)
        if m:
            current = m.group(1).split()
            for name in current:
                out.setdefault(name, [])
        else:
            current = []
    return out


class TestMakefile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = MAKEFILE.read_text(encoding="utf-8")
        cls.targets = _targets_with_recipes(cls.text)

    def test_exists_and_phony_declared(self):
        self.assertTrue(MAKEFILE.exists())
        m = re.search(r"^\.PHONY:\s*(.+)$", self.text, flags=re.MULTILINE)
        assert m is not None
        phony = set(m.group(1).split())
        for name in ("install", "test", "lint", "replay", "check"):
            self.assertIn(name, phony)

    def test_check_depends_on_lint_test_replay(self):
        stripped = [line.split("#", 1)[0].strip() for line in self.text.splitlines()]
        self.assertIn("check: lint test replay", stripped)

    def test_lint_uses_pinned_ruff_check(self):
        recipe = "\n".join(self.targets["lint"])
        self.assertIn("$(RUFF) check .", recipe)
        self.assertIn("cd $(POC)", recipe)

    def test_test_and_replay_use_poc_pythonpath(self):
        test_recipe = "\n".join(self.targets["test"])
        self.assertIn("cd $(POC) && PYTHONPATH=src $(PY) -m unittest discover -s tests", test_recipe)
        replay_recipe = "\n".join(self.targets["replay"])
        self.assertIn("cd $(POC) && PYTHONPATH=src $(PY) -m orchestra.replay", replay_recipe)


if __name__ == "__main__":
    unittest.main()