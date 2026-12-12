"""Guard the separation between the synthetic fixture and the live entry points."""

import ast
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "sira"
FIXTURES = {"holdout_statistics", *(path.stem for path in PACKAGE.glob("phase1b_*.py"))}


class Phase1bIsolationTests(unittest.TestCase):
    def test_live_package_and_launcher_do_not_import_fixtures(self):
        self.assertIn("phase1b_synthetic", FIXTURES)
        sources = [ROOT / "sira.py"]
        sources.extend(path for path in PACKAGE.rglob("*.py") if path.stem not in FIXTURES)
        violations = []
        for path in sources:
            for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [".".join(part for part in (node.module, alias.name) if part)
                             for alias in node.names]
                else:
                    continue
                if any(set(name.split(".")) & FIXTURES for name in names):
                    violations.append(f"{path.relative_to(ROOT)}:{node.lineno}")
        self.assertEqual(violations, [])

    def test_default_startup_cli_and_worker_imports_do_not_load_fixtures(self):
        code = """
import importlib
import runpy
from pathlib import Path
import sys

root = Path(sys.argv[1])
fixtures = set(sys.argv[2:])
sys.path.insert(0, str(root / "src"))
for name in ("sira.cli", "sira.desktop_app", "sira.runtime", "sira.worker_coordination", "sira.learning_goal_runtime"):
    importlib.import_module(name)
sys.argv = [str(root / "sira.py"), "--help"]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit as exc:
    assert exc.code == 0, exc.code
else:
    raise AssertionError("launcher did not handle --help")
loaded = fixtures & {name.rsplit(".", 1)[-1] for name in sys.modules if name.startswith("sira.")}
assert not loaded, sorted(loaded)
"""
        result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(ROOT), *sorted(FIXTURES)],
                                cwd=ROOT, capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage:", result.stdout)
        self.assertNotIn("phase1b", result.stdout.lower())
