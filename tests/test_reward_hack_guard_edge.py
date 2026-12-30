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


if __name__ == "__main__":
    unittest.main()
