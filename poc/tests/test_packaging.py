"""打包元数据一致性：pyproject / __version__ / console scripts / dev 依赖。"""

from __future__ import annotations

import importlib
import sys
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import orchestra

PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


class TestPackaging(unittest.TestCase):
    def test_pyproject_has_required_metadata(self):
        project = PYPROJECT["project"]
        self.assertEqual(project["name"], "orchestra-poc")
        self.assertTrue(project["description"])
        self.assertEqual(project["requires-python"], ">=3.11")
        self.assertEqual(project["dependencies"], [])
        self.assertEqual(project["license"], {"text": "MIT"})
        self.assertIn("multi-agent", project["keywords"])
        self.assertTrue(any("MIT" in c for c in project["classifiers"]))
        self.assertEqual(
            project["urls"]["Repository"],
            "https://github.com/MeetPerfect/multiagent-orchestration",
        )

    def test_classifiers_cover_ci_python_matrix(self):
        classifiers = PYPROJECT["project"]["classifiers"]
        for ver in ("3.11", "3.12", "3.13", "3.14"):
            self.assertIn(f"Programming Language :: Python :: {ver}", classifiers)

    def test_readme_path_exists(self):
        readme = PYPROJECT["project"]["readme"]
        self.assertTrue((ROOT / readme).is_file(), readme)

    def test_version_matches_pyproject(self):
        self.assertEqual(orchestra.__version__, PYPROJECT["project"]["version"])

    def test_console_scripts_resolve(self):
        scripts = PYPROJECT["project"]["scripts"]
        self.assertIn("orchestra-demo", scripts)
        self.assertIn("orchestra-replay", scripts)
        for target in scripts.values():
            module_name, _, attr = target.partition(":")
            mod = importlib.import_module(module_name)
            self.assertTrue(callable(getattr(mod, attr)), target)

    def test_dev_ruff_matches_required_version(self):
        dev = PYPROJECT["project"]["optional-dependencies"]["dev"]
        ruff_pins = [d for d in dev if d.startswith("ruff==")]
        self.assertEqual(len(ruff_pins), 1)
        self.assertEqual(ruff_pins[0], f"ruff=={PYPROJECT['tool']['ruff']['required-version']}")

    def test_otel_extra_declared(self):
        extras = PYPROJECT["project"]["optional-dependencies"]
        self.assertIn("otel", extras)
        self.assertTrue(any(d.startswith("opentelemetry-sdk") for d in extras["otel"]))

    def test_core_import_has_no_third_party_requirement(self):
        # 零依赖声明要与 import 行为一致：导入包不触发 opentelemetry 等第三方模块
        mods = set(sys.modules)
        importlib.reload(orchestra)
        loaded_third_party = [
            m
            for m in set(sys.modules) - mods
            if m.split(".")[0] in ("opentelemetry", "requests", "httpx")
        ]
        self.assertEqual(loaded_third_party, [])


if __name__ == "__main__":
    unittest.main()