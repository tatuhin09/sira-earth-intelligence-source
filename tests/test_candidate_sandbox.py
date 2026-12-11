from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sira.candidate_sandbox import SYSTEM_PYTHON, find_sandbox, sandbox_command
from sira.engineering_verification import run_isolated_candidate
from sira.improvement import SubprocessExperimentRunner


class CandidateSandboxTests(unittest.TestCase):
    def test_mount_plan_shares_only_system_tools_and_candidate(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder).resolve()
            command = sandbox_command(
                workspace, [SYSTEM_PYTHON, "-V"],
                bubblewrap="/usr/bin/bwrap", environment={},
            )
        self.assertIn("--unshare-all", command)
        self.assertIn("--new-session", command)
        self.assertIn("--clearenv", command)
        self.assertNotIn("/", command)
        self.assertNotIn("/home", command)
        self.assertNotIn("/usr/local", command)
        self.assertNotIn("/etc", command)
        mount = command.index("--bind")
        self.assertEqual(command[mount:mount + 3], ["--bind", str(workspace), "/work"])

    def test_legacy_runner_fails_closed_without_backend(self):
        with patch("sira.improvement.find_sandbox", return_value=None):
            result = SubprocessExperimentRunner().evaluate(ROOT, None)
        self.assertFalse(result["overall_passed"])
        self.assertFalse(result["tests"]["passed"])

    def test_legacy_runner_uses_a_separate_copy_without_private_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "src").mkdir()
            (root / "src/module.py").write_text("VALUE = 1\n")
            (root / "src/.env").write_text("AUDIT_MARKER=fixture\n")

            def record(candidate, argv, *, bubblewrap, timeout_seconds):
                self.assertNotEqual(candidate, root)
                self.assertEqual(argv[0], SYSTEM_PYTHON)
                self.assertFalse((candidate / "src/.env").exists())
                (candidate / "src/module.py").write_text("VALUE = 2\n")
                return {"status": "passed", "timed_out": False, "_diagnostic_text": "Ran 1 test"}

            with patch("sira.improvement.find_sandbox", return_value="/usr/bin/bwrap"), patch(
                "sira.improvement.run_isolated_candidate", side_effect=record
            ):
                result = SubprocessExperimentRunner().evaluate(root, None)
            self.assertTrue(result["overall_passed"])
            self.assertEqual((root / "src/module.py").read_text(), "VALUE = 1\n")

    @unittest.skipUnless(os.environ.get("SIRA_REQUIRE_SANDBOX") == "1", "requires a Linux namespace runner")
    def test_live_sandbox_exposes_only_candidate_and_private_scratch(self):
        bubblewrap = find_sandbox()
        self.assertIsNotNone(bubblewrap)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            candidate = root / "candidate"
            candidate.mkdir()
            sentinel = root / "outside.txt"
            sentinel.write_text("outside workspace\n")
            network_namespace = os.readlink("/proc/self/ns/net")
            probe = (
                "import os, sys\n"
                "from pathlib import Path\n"
                "assert not Path(sys.argv[1]).exists()\n"
                "assert os.readlink('/proc/self/ns/net') != sys.argv[2]\n"
                "assert 'SIRA_SANDBOX_PARENT_MARKER' not in os.environ\n"
                "Path('/work/check.txt').write_text('ok')\n"
                "Path('/tmp/check.txt').write_text('ok')\n"
            )
            with patch.dict(os.environ, {"SIRA_SANDBOX_PARENT_MARKER": "fixture"}):
                result = run_isolated_candidate(
                    candidate, [SYSTEM_PYTHON, "-I", "-B", "-c", probe, str(sentinel), network_namespace],
                    bubblewrap=bubblewrap, timeout_seconds=10,
                )
            self.assertEqual(result["status"], "passed", result["_diagnostic_text"])
            self.assertEqual((candidate / "check.txt").read_text(), "ok")
            self.assertEqual(sentinel.read_text(), "outside workspace\n")


if __name__ == "__main__":
    unittest.main()
