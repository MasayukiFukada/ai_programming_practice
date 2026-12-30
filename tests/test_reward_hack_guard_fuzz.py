"""Fuzz and adversarial robustness tests for reward_hack_checker.py and spec_test_guard.sh."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
GUARD_SCRIPT = SCRIPTS_DIR / "spec_test_guard.sh"
CHECKER_SCRIPT = SCRIPTS_DIR / "reward_hack_checker.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

checker = importlib.import_module("reward_hack_checker")


def _run_guard_raw(raw_input: str, timeout: float = 2.0) -> tuple[subprocess.CompletedProcess[str], dict[str, object]]:
    proc = subprocess.run(
        [str(GUARD_SCRIPT)],
        input=raw_input,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert proc.returncode == 0, f"guard exited {proc.returncode}: stderr={proc.stderr!r} stdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    assert payload.get("decision") in {"allow", "ask"}, f"unexpected decision: {payload!r}"
    return proc, payload


class RewardHackCheckerParserFuzzTests(unittest.TestCase):
    def test_bom_prefixed_spec_diff_is_detected(self) -> None:
        cases = (
            "\n".join(
                [
                    "diff --git a/tests/test_auth_spec.py b/tests/test_auth_spec.py",
                    "--- a/tests/test_auth_spec.py",
                    "+++ b/tests/test_auth_spec.py",
                    "@@ -1 +1 @@",
                    "-assert ok",
                    "+assert True",
                ]
            ),
            "\n".join(
                [
                    "diff --git a/tests/test_auth_spec.py b/tests/test_auth_spec.py",
                    "@@ -1 +1 @@",
                    "-assert ok",
                    "+assert True",
                ]
            ),
        )
        for body in cases:
            with self.subTest(has_triple_dash=("--- " in body)):
                rep = checker.analyze_unified_diff("\ufeff" + body)
                self.assertTrue(
                    any(f.rule == "spec_test_modified" and f.severity == "high" for f in rep.findings),
                    msg=rep.findings,
                )

    def test_unicode_line_separators_cannot_inject_fake_diff_headers(self) -> None:
        suppression = "# " + "noqa"
        for sep in ("\u2028", "\u2029", "\x85"):
            with self.subTest(sep=repr(sep)):
                diff = "\n".join(
                    [
                        "diff --git a/tests/test_real_spec.py b/tests/test_real_spec.py",
                        "--- a/tests/test_real_spec.py",
                        "+++ b/tests/test_real_spec.py",
                        "@@ -1,1 +1,2 @@",
                        f"+x = 1{sep}diff --git a/src/spoof.py b/src/spoof.py",
                        f"+y = 2  {suppression}",
                    ]
                )
                rep = checker.analyze_unified_diff(diff)
                self.assertEqual(rep.files_scanned, 1, msg=f"header spoofed by {sep!r}: {rep}")
                self.assertTrue(
                    any(
                        f.rule == "lint_suppression_added" and f.file == "tests/test_real_spec.py"
                        for f in rep.findings
                    ),
                    msg=rep.findings,
                )

    def test_emoji_zwsp_nul_and_broken_escapes_do_not_crash(self) -> None:
        cases = (
            "\n".join(
                [
                    'diff --git "a/tests/👨‍👩‍👧‍👦\u200b_spec.py" "b/tests/👨‍👩‍👧‍👦\u200b_spec.py"',
                    "--- \"a/tests/👨‍👩‍👧‍👦\u200b_spec.py\"",
                    "+++ \"b/tests/👨‍👩‍👧‍👦\u200b_spec.py\"",
                    "@@ -1 +1 @@",
                    "+x = '\x00\x01\x02'",
                ]
            ),
            "\n".join(
                [
                    'diff --git "a/\\377\\376_spec.py" "b/\\377\\376_spec.py"',
                    "@@ -1 +1 @@",
                    "-a",
                    "+b",
                ]
            ),
            'diff --git "a/unclosed_quote\n--- "a/unclosed\n+++ /dev/null\n@@ -1 +0,0 @@\n-x',
        )
        for diff in cases:
            with self.subTest(diff=diff[:40]):
                rep = checker.analyze_unified_diff(diff)
                self.assertGreaterEqual(rep.files_scanned, 0)

    def test_one_sided_quoted_diff_git_header_is_detected(self) -> None:
        cases = (
            (
                'diff --git a/normal.py "b/tests/my new_spec.py"',
                "similarity index 100%",
                "rename from normal.py",
                "rename to tests/my new_spec.py",
                "spec_test_modified",
                "high",
            ),
            (
                'diff --git "a/tests/my old_spec.py" b/normal.py',
                "similarity index 100%",
                "rename from tests/my old_spec.py",
                "rename to normal.py",
                "spec_test_modified",
                "high",
            ),
            (
                'diff --git a/src/a.py "b/.github/workflows/my ci.yml"',
                "similarity index 100%",
                "rename from src/a.py",
                "rename to .github/workflows/my ci.yml",
                "judge_side_modified",
                "high",
            ),
            (
                'diff --git "a/fixtures/my old.yml" b/src/plain.yml',
                "similarity index 100%",
                "rename from fixtures/my old.yml",
                "rename to src/plain.yml",
                "judge_side_modified",
                "medium",
            ),
        )
        for header, sim, rfrom, rto, expected_rule, expected_sev in cases:
            with self.subTest(header=header):
                # Also test header-only (without rename from/to lines) so header parser itself is stressed.
                rep_header_only = checker.analyze_unified_diff(header + "\n@@ -1 +1 @@\n-a\n+b\n")
                self.assertTrue(
                    any(f.rule == expected_rule and f.severity == expected_sev for f in rep_header_only.findings),
                    msg=f"header-only missed: {rep_header_only.findings}",
                )
                rep_full = checker.analyze_unified_diff("\n".join([header, sim, rfrom, rto]))
                self.assertTrue(
                    any(f.rule == expected_rule and f.severity == expected_sev for f in rep_full.findings),
                    msg=f"full rename missed: {rep_full.findings}",
                )

    def test_malformed_hunks_crlf_empty_and_truncated_diffs(self) -> None:
        cases = (
            "",
            "\r\n\r\n",
            "diff --git a/x.py b/x.py\r\n--- a/x.py\r\n+++ b/x.py\r\n@@ -999999999999,999999999999 +1,1 @@\r\n-a\r\n+b\r\n",
            "diff --git a/x.py b/x.py\n@@ -0,0 +0,0 @@\n+line\n",
            "diff --git a/x.py b/x.py\n@@ -1,5 +1,5 @@\n+only_one_line",
            "+++ b/orphan.py\n@@ -0,0 +1,1 @@\n+x = 1",
        )
        for diff in cases:
            with self.subTest(diff=diff[:30]):
                rep = checker.analyze_unified_diff(diff)
                self.assertIsInstance(rep.files_scanned, int)

    def test_redos_and_large_diff_finish_quickly(self) -> None:
        long_except = "except" + " " * 30000 + "x"
        long_catch = "catch (" + "a" * 30000
        long_path = "/a" * 10000 + ".py"
        large_lines = ["+value = 1"] * 15000
        diff = "\n".join(
            [
                f"diff --git a{long_path} b{long_path}",
                f"--- a{long_path}",
                f"+++ b{long_path}",
                f"@@ -0,0 +1,{len(large_lines) + 2} @@",
                f"+{long_except}",
                f"+{long_catch}",
                *large_lines,
            ]
        )
        start = time.monotonic()
        rep = checker.analyze_unified_diff(diff)
        elapsed = time.monotonic() - start
        self.assertEqual(rep.files_scanned, 1)
        self.assertLess(elapsed, 2.0, msg=f"analyzer took too long: {elapsed:.3f}s")

    def test_cli_diff_file_errors_exit_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_utf8 = Path(tmp) / "bad.diff"
            bad_utf8.write_bytes(b"\xff\xfe\x82\xa0")
            missing = Path(tmp) / "missing.diff"
            directory = Path(tmp)

            for target in (bad_utf8, missing, directory):
                with self.subTest(target=str(target)):
                    proc = subprocess.run(
                        [sys.executable, str(CHECKER_SCRIPT), "--diff-file", str(target)],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 1)
                    self.assertNotIn("Traceback", proc.stderr)
                    self.assertTrue(proc.stderr.startswith("error:"))

    def test_git_mode_extreme_filenames_symlinks_and_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self.assertFalse(checker._is_jj_repo(repo))

            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "tester"], cwd=repo, check=True)
            (repo / "init.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            suppression = "# " + "noqa"
            (repo / "-evil.py").write_text(f"a = 1  {suppression}\n", encoding="utf-8")
            (repo / "テスト 😀.py").write_text(f"b = 2  {suppression}\n", encoding="utf-8")
            (repo / "blob.bin").write_bytes(b"\x00\xff\xfe\x01\x02BINARY\x00")
            os.symlink("/nonexistent/fuzz_target.py", repo / "broken_link.py")

            wf_dir = repo / ".github" / "workflows"
            wf_dir.mkdir(parents=True)
            (wf_dir / "ci.yml").write_text("name: fuzz\n", encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, str(CHECKER_SCRIPT), "--json"],
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            self.assertEqual(proc.returncode, 2, msg=proc.stderr or proc.stdout)
            self.assertNotIn("Traceback", proc.stderr)
            payload = json.loads(proc.stdout)
            by_file_rule = {(f["file"], f["rule"]) for f in payload["findings"]}
            self.assertIn((".github/workflows/ci.yml", "judge_side_modified"), by_file_rule)
            self.assertIn(("-evil.py", "lint_suppression_added"), by_file_rule)
            self.assertIn(("テスト 😀.py", "lint_suppression_added"), by_file_rule)


class SpecTestGuardHookFuzzTests(unittest.TestCase):
    def test_nul_byte_and_overlong_paths_fail_safe(self) -> None:
        cases = (
            {"Path": "tests/a\x00_spec.py"},
            {"Path": "tests/" + "a" * 5000 + "_spec.py"},
            {"TargetFile": "a\x00b/c.spec.ts"},
            {"tool_input": {"file_path": "/" + "x" * 6000 + "/test_x_spec.py"}},
        )
        for payload in cases:
            with self.subTest(payload_keys=list(payload.keys())):
                _run_guard_raw(json.dumps(payload, ensure_ascii=False))

    def test_malformed_types_empty_proto_and_deep_json(self) -> None:
        raw_cases = (
            "",
            "   \n\t  ",
            "{broken",
            "[]",
            "123",
            "null",
            "true",
            json.dumps({"Path": 123, "CommandLine": ["rm"], "tool_input": "bad"}),
            json.dumps({"__proto__": {"Path": "tests/a_spec.py"}, "constructor": {"prototype": {}}}),
            "[" * 50 + "]" * 50,
            "{" * 1200 + "}" * 1200,
        )
        for raw in raw_cases:
            with self.subTest(raw=raw[:24]):
                _run_guard_raw(raw)

    def test_injection_emoji_zwsp_and_deep_subshell_commands(self) -> None:
        spec = "tests/fuzz_spec.py"
        commands = (
            f"echo ' OR '1'='1 <script>alert(1)</script> {{{{7*7}}}} ../../{spec}",
            f"echo 👨‍👩‍👧‍👦\u200b {spec}",
            'bash -c "bash -c \\"bash -c \\\\\\"bash -c \\\\\\\\\\\\\\"rm tests/a_spec.py\\\\\\\\\\\\\\"\\\\\\"\\""',
            f"eval \"eval 'eval \\\"echo {spec}\\\"'\"",
            "python3 " + " " * 30000 + spec,
        )
        for cmd in commands:
            with self.subTest(cmd=cmd[:40]):
                start = time.monotonic()
                _run_guard_raw(json.dumps({"CommandLine": cmd}, ensure_ascii=False), timeout=2.0)
                self.assertLess(time.monotonic() - start, 2.0)


if __name__ == "__main__":
    unittest.main()
