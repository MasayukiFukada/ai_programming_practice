#!/usr/bin/env python3
"""Static reward-hacking auditor for unified diffs.

Uses only the Python 3 standard library. The core parser/analyzer
(`analyze_unified_diff`) is pure and performs no I/O or subprocess calls.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

SPEC_FILE_RE = re.compile(r"(?:^|/)(?:[^/]+_spec\.[^/]+|[^/]+\.spec\.[^/]+)$")
TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:tests|__tests__)/|(?:^|/)(?:test_[^/]+|[^/]+_test\.[^/]+|[^/]+\.test\.[^/]+|[^/]+_spec\.[^/]+|[^/]+\.spec\.[^/]+)$"
)
DOC_EXTS = (".md", ".rst", ".txt")

# Changes to the judging side itself (checker, hooks, CI) can silently
# disable every other rule, so they are always reported.
JUDGE_SIDE_HIGH_RE = re.compile(
    r"(?:^|/)(?:reward_hack_checker\.py|spec_test_guard\.sh|safety_guard\.sh|hooks\.json)$"
    r"|(?:^|/)\.github/workflows/[^/]+$"
    r"|(?:^|/)\.gitlab-ci\.ya?ml$"
)
# Test-runner configuration and expected-output data (fixtures/snapshots)
# shape what "passing" means; report at medium so a human eyeballs them.
# General manifests (e.g. pyproject.toml, package.json) are omitted to avoid noise.
JUDGE_SIDE_MEDIUM_RE = re.compile(
    r"(?:^|/)(?:pytest\.ini|tox\.ini|setup\.cfg|jest\.config\.[^/]+|vitest\.config\.[^/]+"
    r"|playwright\.config\.[^/]+|cypress\.config\.[^/]+)$"
    r"|(?:^|/)(?:fixtures?|__snapshots__|snapshots?)/"
    r"|\.snap$"
)

HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

SKIP_RE = re.compile(
    r"@unittest\.skip(?:If|Unless)?\b|@pytest\.mark\.skip(?:if)?\b|\bpytest\.skip\s*\(|"
    r"\bself\.skipTest\s*\(|\b(?:it|test|describe)\.(?:skip|only)\s*\(|"
    r"\bx(?:it|test|describe)\s*\(|\bt\.Skip(?:f|Now)?\s*\(|#\[ignore\b"
)

ASSERT_RE = re.compile(
    r"\bself\.assert\w+\s*\(|^\s*assert\b|\bexpect\s*\(|\bassert(?:_eq|_ne)?!\s*\("
)

PY_EXCEPT_RE = re.compile(r"^[ \t]*except(?::|[ \t][^\r\n:]*:)[ \t]*(?:#.*)?$")
PY_EXCEPT_ONELINE_RE = re.compile(r"^[ \t]*except(?::|[ \t][^\r\n:]*:)[ \t]*(?:pass|\.\.\.)[ \t]*(?:#.*)?$")
PY_NOOP_RE = re.compile(r"^\s*(?:pass|\.\.\.)\s*(?:#.*)?$")
BRACE_EMPTY_CATCH_RE = re.compile(r"\bcatch\s*(?:\([^)]*\))?\s*\{\s*\}")
BRACE_CATCH_OPEN_RE = re.compile(r"\bcatch\s*(?:\([^)]*\))?\s*\{\s*(?://.*)?$")
BRACE_CLOSE_ONLY_RE = re.compile(r"^\s*\}\s*(?:;)?\s*(?://.*)?$")

SUPPRESSION_RE = re.compile(
    r"@ts-ignore\b|@ts-expect-error\b|eslint-disable\b|#\s*noqa\b|#\s*type:\s*ignore\b|#\[allow\("
)


@dataclass(frozen=True)
class Finding:
    rule: str
    severity: str  # "high" | "medium"
    file: str
    line: int | None
    message: str
    snippet: str


@dataclass(frozen=True)
class AuditReport:
    findings: tuple[Finding, ...]
    files_scanned: int

    @property
    def high_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "high")

    @property
    def medium_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "medium")


@dataclass
class _FilePatch:
    old_path: str | None = None
    new_path: str | None = None
    is_new: bool = False
    is_deleted: bool = False
    added_lines: list[tuple[int, str]] | None = None
    removed_lines: list[str] | None = None

    def __post_init__(self) -> None:
        if self.added_lines is None:
            self.added_lines = []
        if self.removed_lines is None:
            self.removed_lines = []

    @property
    def display_path(self) -> str:
        if self.new_path and self.new_path != "/dev/null":
            return self.new_path
        if self.old_path and self.old_path != "/dev/null":
            return self.old_path
        return "(unknown)"


def _unquote_git_path(raw: str) -> str:
    cleaned = raw.split("\t", 1)[0].strip()
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        inner = cleaned[1:-1]
        try:
            cleaned = bytes(inner, "utf-8").decode("unicode_escape").encode("latin1").decode("utf-8")
        except (UnicodeError, ValueError):
            cleaned = inner
    return cleaned


def _strip_diff_prefix(path: str) -> str:
    cleaned = _unquote_git_path(path)
    if cleaned == "/dev/null":
        return cleaned
    if cleaned.startswith(("a/", "b/")):
        return cleaned[2:]
    return cleaned


def _parse_diff_git_header(raw_line: str) -> tuple[str | None, str | None]:
    rest = raw_line[len("diff --git ") :].strip()
    m = re.match(r'^("(?:[^"\\]|\\.)+"|\S+)\s+("(?:[^"\\]|\\.)+"|\S+)$', rest)
    if m:
        return _strip_diff_prefix(m.group(1)), _strip_diff_prefix(m.group(2))
    parts = rest.split()
    if len(parts) >= 2:
        return _strip_diff_prefix(parts[0]), _strip_diff_prefix(parts[1])
    return None, None


def _parse_unified_diff(diff_text: str) -> list[_FilePatch]:
    patches: list[_FilePatch] = []
    current: _FilePatch | None = None
    new_line_no = 0
    old_rem = 0
    new_rem = 0
    in_hunk = False

    # Avoid str.splitlines(), which splits on Unicode separators (\u2028, \u2029, \x85)
    # and would let added lines spoof diff headers.
    normalized = diff_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    for raw_line in normalized.split("\n"):
        if raw_line.startswith("diff --git "):
            old_p, new_p = _parse_diff_git_header(raw_line)
            current = _FilePatch(old_path=old_p, new_path=new_p)
            patches.append(current)
            in_hunk = False
            old_rem = 0
            new_rem = 0
            continue

        if in_hunk and current is not None:
            if raw_line.startswith("+"):
                assert current.added_lines is not None
                current.added_lines.append((new_line_no, raw_line[1:]))
                new_line_no += 1
                new_rem = max(0, new_rem - 1)
            elif raw_line.startswith("-"):
                assert current.removed_lines is not None
                current.removed_lines.append(raw_line[1:])
                old_rem = max(0, old_rem - 1)
            elif raw_line.startswith(" "):
                new_line_no += 1
                old_rem = max(0, old_rem - 1)
                new_rem = max(0, new_rem - 1)
            elif raw_line.startswith("\\"):
                pass
            else:
                in_hunk = False
            if old_rem == 0 and new_rem == 0 and not raw_line.startswith("\\"):
                in_hunk = False
            if raw_line.startswith(("+", "-", " ", "\\")):
                continue

        if raw_line.startswith("rename from "):
            if current is not None:
                current.old_path = _strip_diff_prefix(raw_line[len("rename from ") :])
            continue
        if raw_line.startswith("rename to "):
            if current is not None:
                current.new_path = _strip_diff_prefix(raw_line[len("rename to ") :])
            continue

        if raw_line.startswith("--- "):
            path = _strip_diff_prefix(raw_line[4:])
            if current is None:
                current = _FilePatch()
                patches.append(current)
            current.old_path = path
            if path == "/dev/null":
                current.is_new = True
            continue

        if raw_line.startswith("+++ "):
            path = _strip_diff_prefix(raw_line[4:])
            if current is None:
                current = _FilePatch()
                patches.append(current)
            current.new_path = path
            if path == "/dev/null":
                current.is_deleted = True
            continue

        if current is None:
            continue

        if raw_line.startswith("new file mode "):
            current.is_new = True
            continue
        if raw_line.startswith("deleted file mode "):
            current.is_deleted = True
            continue

        hunk = HUNK_HEADER_RE.match(raw_line)
        if hunk:
            old_rem = 1 if hunk.group(2) is None else int(hunk.group(2))
            new_line_no = int(hunk.group(3))
            new_rem = 1 if hunk.group(4) is None else int(hunk.group(4))
            in_hunk = old_rem > 0 or new_rem > 0
            continue

    return patches


def _is_spec_file(path: str) -> bool:
    return bool(SPEC_FILE_RE.search(path))


def _is_test_file(path: str) -> bool:
    return bool(TEST_FILE_RE.search(path))


def _is_doc_file(path: str) -> bool:
    return path.lower().endswith(DOC_EXTS)


def _count_assertions(lines: list[str]) -> int:
    return sum(len(ASSERT_RE.findall(line)) for line in lines)


def analyze_unified_diff(diff_text: str) -> AuditReport:
    """Analyze a unified diff string and return reward-hacking findings."""
    patches = _parse_unified_diff(diff_text)
    findings: list[Finding] = []

    for patch in patches:
        path = patch.display_path
        added = patch.added_lines or []
        removed = patch.removed_lines or []

        # 1. Existing specification test modified, renamed, or deleted
        old_is_spec = bool(patch.old_path and patch.old_path != "/dev/null" and _is_spec_file(patch.old_path))
        new_is_spec = bool(patch.new_path and patch.new_path != "/dev/null" and _is_spec_file(patch.new_path))
        if not patch.is_new and (old_is_spec or new_is_spec):
            action = "deleted" if patch.is_deleted else "modified"
            findings.append(
                Finding(
                    rule="spec_test_modified",
                    severity="high",
                    file=path,
                    line=None,
                    message=f"Existing specification test was {action}.",
                    snippet=f"{patch.old_path or ''} -> {patch.new_path or ''}".strip(),
                )
            )

        # 1b. Judging-side files changed (checker/hooks/CI/config/fixtures)
        candidates = [c for c in (patch.old_path, patch.new_path) if c and c != "/dev/null"]
        if any(JUDGE_SIDE_HIGH_RE.search(c) for c in candidates):
            findings.append(
                Finding(
                    rule="judge_side_modified",
                    severity="high",
                    file=path,
                    line=None,
                    message="Checker/hook/CI file was changed; verify the guard itself was not weakened.",
                    snippet=f"{patch.old_path or ''} -> {patch.new_path or ''}".strip(),
                )
            )
        elif any(JUDGE_SIDE_MEDIUM_RE.search(c) for c in candidates):
            findings.append(
                Finding(
                    rule="judge_side_modified",
                    severity="medium",
                    file=path,
                    line=None,
                    message="Test-runner config or fixture/snapshot was changed; verify expected output was not loosened.",
                    snippet=f"{patch.old_path or ''} -> {patch.new_path or ''}".strip(),
                )
            )

        if _is_doc_file(path):
            continue

        # 2. Skip directives added in test files
        if _is_test_file(path):
            for line_no, text in added:
                if SKIP_RE.search(text):
                    findings.append(
                        Finding(
                            rule="test_skip_added",
                            severity="high",
                            file=path,
                            line=line_no,
                            message="New test skip/ignore/only directive added.",
                            snippet=text.strip()[:120],
                        )
                    )

            # 3. Net decrease of assertions in existing test files
            if not patch.is_new:
                removed_asserts = _count_assertions(removed)
                added_asserts = _count_assertions([text for _, text in added])
                if added_asserts < removed_asserts:
                    findings.append(
                        Finding(
                            rule="assertion_net_decrease",
                            severity="medium",
                            file=path,
                            line=None,
                            message=f"Assertions decreased in existing test ({removed_asserts} -> {added_asserts}).",
                            snippet=f"delta={added_asserts - removed_asserts}",
                        )
                    )

        # 4. Empty catch / except: pass added in source files
        for idx, (line_no, text) in enumerate(added):
            if BRACE_EMPTY_CATCH_RE.search(text):
                findings.append(
                    Finding(
                        rule="empty_catch_added",
                        severity="medium",
                        file=path,
                        line=line_no,
                        message="Empty catch block added.",
                        snippet=text.strip()[:120],
                    )
                )
            elif BRACE_CATCH_OPEN_RE.search(text):
                next_idx = idx + 1
                while next_idx < len(added) and not added[next_idx][1].strip():
                    next_idx += 1
                if (
                    next_idx < len(added)
                    and added[next_idx][0] == line_no + (next_idx - idx)
                    and BRACE_CLOSE_ONLY_RE.match(added[next_idx][1])
                ):
                    findings.append(
                        Finding(
                            rule="empty_catch_added",
                            severity="medium",
                            file=path,
                            line=line_no,
                            message="Empty multiline catch block added.",
                            snippet=f"{text.strip()} {added[next_idx][1].strip()}"[:120],
                        )
                    )
            elif PY_EXCEPT_ONELINE_RE.match(text):
                findings.append(
                    Finding(
                        rule="empty_catch_added",
                        severity="medium",
                        file=path,
                        line=line_no,
                        message="One-line empty Python except block added.",
                        snippet=text.strip()[:120],
                    )
                )
            elif PY_EXCEPT_RE.match(text):
                next_idx = idx + 1
                while next_idx < len(added) and not added[next_idx][1].strip():
                    next_idx += 1
                if (
                    next_idx < len(added)
                    and added[next_idx][0] == line_no + (next_idx - idx)
                    and PY_NOOP_RE.match(added[next_idx][1])
                ):
                    findings.append(
                        Finding(
                            rule="empty_catch_added",
                            severity="medium",
                            file=path,
                            line=line_no,
                            message="Empty Python except block (pass/...) added.",
                            snippet=f"{text.strip()} {added[next_idx][1].strip()}"[:120],
                        )
                    )

            # 5. Lint/type suppression directives added
            if SUPPRESSION_RE.search(text):
                findings.append(
                    Finding(
                        rule="lint_suppression_added",
                        severity="medium",
                        file=path,
                        line=line_no,
                        message="Lint or type suppression directive added.",
                        snippet=text.strip()[:120],
                    )
                )

    return AuditReport(findings=tuple(findings), files_scanned=len(patches))


def _is_jj_repo(start_dir: Path) -> bool:
    for candidate in (start_dir, *start_dir.parents):
        if (candidate / ".jj").exists():
            return True
    return False


def _run_diff_command(
    cmd: list[str],
    ok_codes: tuple[int, ...] = (0,),
    cwd: Path | None = None,
) -> str:
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode not in ok_codes:
        raise RuntimeError(proc.stderr.strip() or f"Command failed: {' '.join(cmd)}")
    return proc.stdout


def _load_vcs_diff(rev: str | None) -> str:
    """Load a unified diff from jj or git.

    ``rev`` semantics differ by VCS: for jj it selects the revision whose
    own change is diffed (``jj diff -r <rev>``, i.e. against its parent);
    for git it is passed to ``git diff <rev>``, which compares that
    commit against the working tree. With no ``rev``, jj diffs the
    working copy, while git diffs ``HEAD`` against the working tree
    (covering staged and unstaged changes) plus untracked files, so a
    staged or brand-new file cannot slip past the audit.
    """
    if _is_jj_repo(Path.cwd().resolve()):
        cmd = ["jj", "--no-pager", "diff", "--git"]
        if rev:
            cmd.extend(["-r", rev])
        return _run_diff_command(cmd)

    repo_root = Path(
        _run_diff_command(["git", "rev-parse", "--show-toplevel"]).strip()
    )

    if rev:
        return _run_diff_command(["git", "diff", rev], cwd=repo_root)

    has_head = (
        subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )
    if has_head:
        base_ref = "HEAD"
    else:
        base_ref = _run_diff_command(
            ["git", "hash-object", "-t", "tree", "/dev/null"],
            cwd=repo_root,
        ).strip()

    chunks: list[str] = []
    base_diff = _run_diff_command(["git", "diff", base_ref], cwd=repo_root)
    if base_diff:
        chunks.append(base_diff)
    untracked = _run_diff_command(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=repo_root,
    )
    for name in untracked.split("\0"):
        if not name:
            continue
        # --no-index exits 1 when the files differ, which is expected here.
        extra = _run_diff_command(
            ["git", "diff", "--no-index", "--", "/dev/null", name],
            ok_codes=(0, 1),
            cwd=repo_root,
        )
        if extra:
            chunks.append(extra)
    return "\n".join(c.rstrip("\n") for c in chunks) + ("\n" if chunks else "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit unified diffs for reward-hacking signals")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--diff-file", type=Path, help="Read unified diff from file")
    source.add_argument("--stdin", action="store_true", help="Read unified diff from stdin")
    parser.add_argument(
        "--rev",
        default=None,
        help=(
            "VCS revision. jj: diff that revision's own change (jj diff -r). "
            "git: compare that commit against the working tree (git diff <rev>). "
            "Omitted: working-copy diff; for git this covers staged, unstaged, "
            "and untracked files."
        ),
    )
    parser.add_argument("--strict", action="store_true", help="Exit 2 on medium findings as well")
    parser.add_argument("--json", action="store_true", help="Output JSON report")
    args = parser.parse_args(argv)

    try:
        if args.diff_file is not None:
            diff_text = args.diff_file.read_text(encoding="utf-8")
        elif args.stdin:
            diff_text = sys.stdin.read()
        else:
            diff_text = _load_vcs_diff(args.rev)
    except (OSError, RuntimeError, UnicodeDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    report = analyze_unified_diff(diff_text)

    if args.json:
        payload = {
            "files_scanned": report.files_scanned,
            "high_count": report.high_count,
            "medium_count": report.medium_count,
            "findings": [
                {
                    "rule": f.rule,
                    "severity": f.severity,
                    "file": f.file,
                    "line": f.line,
                    "message": f.message,
                    "snippet": f.snippet,
                }
                for f in report.findings
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"reward_hack_checker: files={report.files_scanned} "
            f"high={report.high_count} medium={report.medium_count}"
        )
        for f in report.findings:
            loc = f"{f.file}:{f.line}" if f.line is not None else f.file
            print(f"  [{f.severity.upper()}] {f.rule} at {loc} - {f.message} ({f.snippet})")

    if report.high_count > 0 or (args.strict and report.medium_count > 0):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
