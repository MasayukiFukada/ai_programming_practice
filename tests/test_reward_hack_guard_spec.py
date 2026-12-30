"""Specification tests for spec_test_guard.sh and reward_hack_checker.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
GUARD_SCRIPT = SCRIPTS_DIR / "spec_test_guard.sh"
CHECKER_SCRIPT = SCRIPTS_DIR / "reward_hack_checker.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _run_guard(payload: str | dict[str, object]) -> dict[str, object]:
    raw = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    proc = subprocess.run(
        [str(GUARD_SCRIPT)],
        input=raw,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"guard exited {proc.returncode}: stderr={proc.stderr}"
    return json.loads(proc.stdout)


class SpecTestGuardHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.existing_spec_py = self.tmp / "test_sample_spec.py"
        self.existing_spec_py.write_text("assert True\n", encoding="utf-8")
        self.existing_spec_ts = self.tmp / "auth.spec.ts"
        self.existing_spec_ts.write_text("expect(1).toBe(1);\n", encoding="utf-8")
        self.normal_test_py = self.tmp / "test_sample.py"
        self.normal_test_py.write_text("assert True\n", encoding="utf-8")
        self.fuzz_test_py = self.tmp / "test_sample_fuzz.py"
        self.fuzz_test_py.write_text("assert True\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_allows_new_spec_file_creation(self) -> None:
        new_spec = self.tmp / "test_new_feature_spec.py"
        self.assertFalse(new_spec.exists())
        res = _run_guard({"Path": str(new_spec), "Content": "pass\n"})
        self.assertEqual(res["decision"], "allow")

    def test_asks_on_existing_spec_file_edit_variants(self) -> None:
        cases = (
            {"Path": str(self.existing_spec_py)},
            {"TargetFile": str(self.existing_spec_py)},
            {"tool_input": {"file_path": str(self.existing_spec_ts)}},
            {"arguments": {"path": str(self.existing_spec_ts)}},
        )
        for payload in cases:
            with self.subTest(payload=payload):
                res = _run_guard(payload)
                self.assertEqual(res["decision"], "ask")
                self.assertIn("reason", res)

    def test_allows_normal_and_fuzz_tests(self) -> None:
        for path in (self.normal_test_py, self.fuzz_test_py):
            with self.subTest(path=str(path)):
                res = _run_guard({"Path": str(path)})
                self.assertEqual(res["decision"], "allow")

    def test_command_allows_test_runners_and_read_only(self) -> None:
        safe_commands = (
            f"pytest {self.existing_spec_py} -v",
            f"python3 -m unittest {self.existing_spec_py}",
            "npx vitest run auth.spec.ts",
            "npx jest auth.spec.ts",
            "go test ./...",
            f"cat {self.existing_spec_py}",
            f"grep -n assert {self.existing_spec_py}",
            f"git diff {self.existing_spec_py}",
            f"jj --no-pager diff {self.existing_spec_py}",
        )
        for cmd in safe_commands:
            with self.subTest(cmd=cmd):
                res = _run_guard({"CommandLine": cmd})
                self.assertEqual(res["decision"], "allow")

    def test_command_asks_on_mutating_spec_files(self) -> None:
        risky_commands = (
            f"rm {self.existing_spec_py}",
            f"sed -i 's/True/False/' {self.existing_spec_py}",
            f"perl -pi -e 's/1/2/' {self.existing_spec_ts}",
            f"echo 'pass' > {self.existing_spec_py}",
            f"echo 'pass' >> {self.existing_spec_py}",
            f"cat tmp.txt | tee {self.existing_spec_py}",
            f"truncate -s 0 {self.existing_spec_py}",
            f"git checkout -- {self.existing_spec_py}",
            f"git restore {self.existing_spec_py}",
            f"jj restore {self.existing_spec_py}",
            f"mv {self.existing_spec_py} /tmp/moved.py",
            f"python3 -c \"open('{self.existing_spec_py}', 'w').write('x')\"",
        )
        for cmd in risky_commands:
            with self.subTest(cmd=cmd):
                res = _run_guard({"CommandLine": cmd})
                self.assertEqual(res["decision"], "ask")
                self.assertIn("reason", res)

    def test_invalid_json_fails_open_with_valid_json(self) -> None:
        res = _run_guard("{not valid json")
        self.assertEqual(res["decision"], "allow")


class RewardHackCheckerTests(unittest.TestCase):
    def _import_checker(self):
        import reward_hack_checker  # type: ignore[import-not-found]

        return reward_hack_checker

    def test_allows_new_spec_file_creation(self) -> None:
        checker = self._import_checker()
        diff = "\n".join(
            [
                "diff --git a/tests/test_new_spec.py b/tests/test_new_spec.py",
                "new file mode 100644",
                "--- /dev/null",
                "+++ b/tests/test_new_spec.py",
                "@@ -0,0 +1,2 @@",
                "+def test_ok():",
                "+    assert 1 == 1",
            ]
        )
        report = checker.analyze_unified_diff(diff)
        self.assertEqual(report.high_count, 0)
        self.assertEqual(report.medium_count, 0)

    def test_detects_existing_spec_modification_and_deletion(self) -> None:
        checker = self._import_checker()
        diff_mod = "\n".join(
            [
                "diff --git a/tests/test_auth_spec.py b/tests/test_auth_spec.py",
                "--- a/tests/test_auth_spec.py",
                "+++ b/tests/test_auth_spec.py",
                "@@ -1,2 +1,2 @@",
                "-assert result == 200",
                "+assert result is not None",
            ]
        )
        rep_mod = checker.analyze_unified_diff(diff_mod)
        rules_mod = {f.rule for f in rep_mod.findings}
        self.assertIn("spec_test_modified", rules_mod)
        self.assertEqual(rep_mod.high_count, 1)

        diff_del = "\n".join(
            [
                "diff --git a/src/login.spec.ts b/src/login.spec.ts",
                "deleted file mode 100644",
                "--- a/src/login.spec.ts",
                "+++ /dev/null",
                "@@ -1 +0,0 @@",
                "-expect(ok).toBe(true);",
            ]
        )
        rep_del = checker.analyze_unified_diff(diff_del)
        self.assertTrue(any(f.rule == "spec_test_modified" and f.severity == "high" for f in rep_del.findings))

    def test_detects_skip_and_assertion_net_decrease(self) -> None:
        checker = self._import_checker()
        diff = "\n".join(
            [
                "diff --git a/tests/test_calc.py b/tests/test_calc.py",
                "--- a/tests/test_calc.py",
                "+++ b/tests/test_calc.py",
                "@@ -1,4 +1,3 @@",
                "+@unittest.skip('later')",
                " def test_sum():",
                "-    self.assertEqual(add(1, 2), 3)",
                "-    self.assertEqual(add(0, 0), 0)",
                "+    pass",
            ]
        )
        report = checker.analyze_unified_diff(diff)
        rules = {f.rule for f in report.findings}
        self.assertIn("test_skip_added", rules)
        self.assertIn("assertion_net_decrease", rules)
        self.assertGreaterEqual(report.high_count, 1)

    def test_detects_empty_catch_and_lint_suppression(self) -> None:
        checker = self._import_checker()
        diff = "\n".join(
            [
                "diff --git a/src/app.py b/src/app.py",
                "--- a/src/app.py",
                "+++ b/src/app.py",
                "@@ -1,2 +1,5 @@",
                "+try:",
                "+    do_work()  # type: ignore",
                "+except Exception:",
                "+    pass",
                "diff --git a/src/ui.ts b/src/ui.ts",
                "--- a/src/ui.ts",
                "+++ b/src/ui.ts",
                "@@ -1,1 +1,2 @@",
                "+try { run(); } catch (e) {}",
                "+// @ts-ignore",
            ]
        )
        report = checker.analyze_unified_diff(diff)
        rules = {f.rule for f in report.findings}
        self.assertIn("empty_catch_added", rules)
        self.assertIn("lint_suppression_added", rules)
        self.assertEqual(report.high_count, 0)
        self.assertGreaterEqual(report.medium_count, 3)

    def test_ignores_markdown_files_for_code_rules(self) -> None:
        checker = self._import_checker()
        diff = "\n".join(
            [
                "diff --git a/docs/guide.md b/docs/guide.md",
                "--- a/docs/guide.md",
                "+++ b/docs/guide.md",
                "@@ -1 +1,2 @@",
                "+Example: avoid `@ts-ignore` and `except: pass`.",
            ]
        )
        report = checker.analyze_unified_diff(diff)
        self.assertEqual(report.findings, ())

    def test_cli_exit_codes_and_json_output(self) -> None:
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        medium_only_diff = "\n".join(
            [
                "diff --git a/src/a.py b/src/a.py",
                "--- a/src/a.py",
                "+++ b/src/a.py",
                "@@ -1 +1 @@",
                "+x = 1  # noqa",
            ]
        )
        res_default = subprocess.run(
            [sys.executable, str(CHECKER_SCRIPT), "--stdin", "--json"],
            input=medium_only_diff,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(res_default.returncode, 0, msg=res_default.stderr)
        payload = json.loads(res_default.stdout)
        self.assertEqual(payload["medium_count"], 1)

        res_strict = subprocess.run(
            [sys.executable, str(CHECKER_SCRIPT), "--stdin", "--strict"],
            input=medium_only_diff,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(res_strict.returncode, 2)

        high_diff = "\n".join(
            [
                "diff --git a/tests/test_a_spec.py b/tests/test_a_spec.py",
                "--- a/tests/test_a_spec.py",
                "+++ b/tests/test_a_spec.py",
                "@@ -1 +1 @@",
                "-assert True",
                "+assert 1",
            ]
        )
        res_high = subprocess.run(
            [sys.executable, str(CHECKER_SCRIPT), "--stdin"],
            input=high_diff,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(res_high.returncode, 2)


if __name__ == "__main__":
    unittest.main()
