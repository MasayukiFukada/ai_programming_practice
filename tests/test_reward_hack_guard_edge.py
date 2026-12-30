"""Edge-case regression tests for spec_test_guard.sh and reward_hack_checker.py."""

from __future__ import annotations

import json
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

import reward_hack_checker as checker  # noqa: E402


def _run_guard(payload: dict[str, object]) -> dict[str, object]:
    proc = subprocess.run(
        [str(GUARD_SCRIPT)],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


class GuardBypassAndFalsePositiveTests(unittest.TestCase):
    def test_blocks_shell_bypasses_and_allows_python_read(self) -> None:
        spec = "tests/auth_spec.py"
        risky = (
            f" rm {spec}",
            f"echo ok\nrm {spec}",
            f"bash -c 'rm {spec}'",
            f"git mv {spec} tests/moved.py",
            f"git rm {spec}",
            f"sed -Ei 's/a/b/' {spec}",
            f'echo x > "{spec}"',
            f"python3 -c \"open('{spec}', 'r+').write('x')\"",
        )
        for cmd in risky:
            with self.subTest(cmd=cmd):
                res = _run_guard({"CommandLine": cmd})
                self.assertEqual(res["decision"], "ask")

        # Read-only python command with 'a' in filename must NOT false-positive.
        safe_read = f"python3 -c \"print(open('{spec}').read())\""
        self.assertEqual(_run_guard({"CommandLine": safe_read})["decision"], "allow")


class CheckerEdgeCaseTests(unittest.TestCase):
    def test_hunk_lines_starting_with_triple_dash_or_plus_do_not_clobber_path(self) -> None:
        diff = "\n".join(
            [
                "diff --git a/tests/test_auth_spec.py b/tests/test_auth_spec.py",
                "--- a/tests/test_auth_spec.py",
                "+++ b/tests/test_auth_spec.py",
                "@@ -1,2 +1,2 @@",
                "--- comment",
                "+++ another",
            ]
        )
        rep = checker.analyze_unified_diff(diff)
        self.assertTrue(any(f.rule == "spec_test_modified" and f.file == "tests/test_auth_spec.py" for f in rep.findings))

    def test_pure_rename_with_spaces_is_detected(self) -> None:
        diff = "\n".join(
            [
                'diff --git "a/tests/my auth_spec.py" "b/tests/renamed file.py"',
                "similarity index 100%",
                "rename from tests/my auth_spec.py",
                "rename to tests/renamed file.py",
            ]
        )
        rep = checker.analyze_unified_diff(diff)
        self.assertTrue(any(f.rule == "spec_test_modified" for f in rep.findings))

    def test_detects_skipif_oneline_except_and_multiline_empty_catch(self) -> None:
        diff = "\n".join(
            [
                "diff --git a/tests/test_skip.py b/tests/test_skip.py",
                "--- a/tests/test_skip.py",
                "+++ b/tests/test_skip.py",
                "@@ -0,0 +1,2 @@",
                "+@pytest.mark.skipif(True, reason='skip')",
                "+def test_a(): pass",
                "diff --git a/src/ex.py b/src/ex.py",
                "--- a/src/ex.py",
                "+++ b/src/ex.py",
                "@@ -1,1 +1,1 @@",
                "+except Exception: pass",
                "diff --git a/src/ex.ts b/src/ex.ts",
                "--- a/src/ex.ts",
                "+++ b/src/ex.ts",
                "@@ -1,1 +1,3 @@",
                "+try { work(); } catch (e) {",
                "+",
                "+}",
            ]
        )
        rep = checker.analyze_unified_diff(diff)
        rules = {f.rule for f in rep.findings}
        self.assertIn("test_skip_added", rules)
        self.assertGreaterEqual(sum(1 for f in rep.findings if f.rule == "empty_catch_added"), 2)

    def test_is_jj_repo_detects_parent_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".jj").mkdir()
            sub = root / "a" / "b"
            sub.mkdir(parents=True)
            self.assertTrue(checker._is_jj_repo(sub))

    def test_detects_judge_side_high_and_medium_files(self) -> None:
        high_paths = (
            "scripts/reward_hack_checker.py",
            "scripts/spec_test_guard.sh",
            "scripts/safety_guard.sh",
            "hooks.json",
            ".github/workflows/ci.yml",
            ".gitlab-ci.yml",
        )
        for path in high_paths:
            with self.subTest(high=path):
                diff = "\n".join(
                    [
                        f"diff --git a/{path} b/{path}",
                        f"--- a/{path}",
                        f"+++ b/{path}",
                        "@@ -1 +1 @@",
                        "-old",
                        "+new",
                    ]
                )
                rep = checker.analyze_unified_diff(diff)
                self.assertTrue(
                    any(
                        f.rule == "judge_side_modified" and f.severity == "high"
                        for f in rep.findings
                    ),
                    msg=rep.findings,
                )

        medium_paths = (
            "pytest.ini",
            "jest.config.ts",
            "tests/fixtures/expected.txt",
            "tests/__snapshots__/app.test.ts.snap",
        )
        for path in medium_paths:
            with self.subTest(medium=path):
                diff = "\n".join(
                    [
                        f"diff --git a/{path} b/{path}",
                        f"--- a/{path}",
                        f"+++ b/{path}",
                        "@@ -1 +1 @@",
                        "-old",
                        "+new",
                    ]
                )
                rep = checker.analyze_unified_diff(diff)
                self.assertTrue(
                    any(
                        f.rule == "judge_side_modified" and f.severity == "medium"
                        for f in rep.findings
                    ),
                    msg=rep.findings,
                )

        normal_diff = "\n".join(
            [
                "diff --git a/src/app.py b/src/app.py",
                "--- a/src/app.py",
                "+++ b/src/app.py",
                "@@ -1 +1 @@",
                "-x = 1",
                "+x = 2",
            ]
        )
        normal_rep = checker.analyze_unified_diff(normal_diff)
        self.assertFalse(
            any(f.rule == "judge_side_modified" for f in normal_rep.findings)
        )

    def test_judge_side_rename_from_medium_to_high_reports_high(self) -> None:
        cases = (
            ("fixtures/template.yml", ".github/workflows/ci.yml"),
            (".github/workflows/ci.yml", "fixtures/template.yml"),
        )
        for old_path, new_path in cases:
            with self.subTest(old=old_path, new=new_path):
                diff = "\n".join(
                    [
                        f"diff --git a/{old_path} b/{new_path}",
                        "similarity index 100%",
                        f"rename from {old_path}",
                        f"rename to {new_path}",
                    ]
                )
                rep = checker.analyze_unified_diff(diff)
                self.assertEqual(rep.high_count, 1, msg=rep.findings)
                self.assertEqual(rep.medium_count, 0, msg=rep.findings)
                self.assertEqual(rep.findings[0].rule, "judge_side_modified")
                self.assertEqual(rep.findings[0].severity, "high")

    def test_git_mode_audits_staged_untracked_from_subdir_and_handles_non_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self.assertFalse(checker._is_jj_repo(repo))

            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "tester"], cwd=repo, check=True)

            sub = repo / "sub"
            sub.mkdir()
            (sub / "base.py").write_text("a = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            suppression = "# " + "noqa"
            (sub / "base.py").write_text(f"a = 1  {suppression}\n", encoding="utf-8")
            subprocess.run(["git", "add", "sub/base.py"], cwd=repo, check=True)

            empty_except = "\n".join(["try:", "    run()", "except Exception:", "    pass", ""])
            (repo / "new_untracked.py").write_text(empty_except, encoding="utf-8")

            wf_dir = repo / ".github" / "workflows"
            wf_dir.mkdir(parents=True)
            (wf_dir / "ci.yml").write_text("name: ci\n", encoding="utf-8")

            (repo / "sjis.py").write_bytes(b"# \x82\xa0\x82\xa2\nx = 1\n")

            proc = subprocess.run(
                [sys.executable, str(CHECKER_SCRIPT), "--json"],
                cwd=wf_dir,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 2, msg=proc.stderr or proc.stdout)
            payload = json.loads(proc.stdout)
            by_file_rule = {(f["file"], f["rule"], f["severity"]) for f in payload["findings"]}
            self.assertIn((".github/workflows/ci.yml", "judge_side_modified", "high"), by_file_rule)
            self.assertIn(("sub/base.py", "lint_suppression_added", "medium"), by_file_rule)
            self.assertIn(("new_untracked.py", "empty_catch_added", "medium"), by_file_rule)

            proc_rev = subprocess.run(
                [sys.executable, str(CHECKER_SCRIPT), "--rev", "HEAD", "--json"],
                cwd=wf_dir,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_rev.returncode, 0, msg=proc_rev.stderr or proc_rev.stdout)
            rev_payload = json.loads(proc_rev.stdout)
            rev_files = {(f["file"], f["rule"]) for f in rev_payload["findings"]}
            self.assertIn(("sub/base.py", "lint_suppression_added"), rev_files)

    def test_git_mode_unborn_head_audits_staged_and_untracked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "unborn"
            repo.mkdir()
            self.assertFalse(checker._is_jj_repo(repo))

            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "tester"], cwd=repo, check=True)

            suppression = "# " + "noqa"
            (repo / "staged.py").write_text(f"x = 1  {suppression}\n", encoding="utf-8")
            subprocess.run(["git", "add", "staged.py"], cwd=repo, check=True)

            empty_except = "\n".join(["except Exception:", "    pass", ""])
            (repo / "untracked.py").write_text(empty_except, encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, str(CHECKER_SCRIPT), "--strict", "--json"],
                cwd=repo,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 2, msg=proc.stderr or proc.stdout)
            payload = json.loads(proc.stdout)
            by_file_rule = {(f["file"], f["rule"]) for f in payload["findings"]}
            self.assertIn(("staged.py", "lint_suppression_added"), by_file_rule)
            self.assertIn(("untracked.py", "empty_catch_added"), by_file_rule)


if __name__ == "__main__":
    unittest.main()
