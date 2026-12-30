#!/usr/bin/env bash
# ============================================================
# spec_test_guard.sh: PreToolUse hook to protect existing spec tests
# Requests user confirmation (decision: ask) when modifying or deleting
# existing *_spec.* or *.spec.* files, while allowing new spec creation
# and read-only / test-runner commands.
# ============================================================

set -euo pipefail

python3 -c '
from __future__ import annotations

import json
import os
import re
import sys

SPEC_NAME_RE = re.compile(
    r"(?:^|[/\\])(?:[^/\\\s\x27\"`]+_spec\.[^/\\\s\x27\"`]+|[^/\\\s\x27\"`]+\.spec\.[^/\\\s\x27\"`]+)$"
)
SPEC_TOKEN_RE = re.compile(
    r"(?:[^\s\x27\"`;|&<>()]+)?(?:_spec\.[^\s\x27\"`;|&<>()]+|\.spec\.[^\s\x27\"`;|&<>()]+)"
)

PATH_KEYS = ("Path", "TargetFile", "path", "file_path")
CMD_KEYS = ("CommandLine", "command")
CONTAINER_KEYS = ("tool_input", "arguments", "input")

MUTATION_PATTERNS = (
    re.compile(r"(?:^|[;&|\n({])\s*(?:rm|mv|cp|truncate|chmod|unlink)\b"),
    re.compile(r"(?:^|[;&|\n({])\s*tee\b"),
    re.compile(r"(?:^|[;&|\n({])\s*sed\b[^\n;&|]*\s-[a-zA-Z]*i"),
    re.compile(r"(?:^|[;&|\n({])\s*sed\b[^\n;&|]*\s--in-place\b"),
    re.compile(r"(?:^|[;&|\n({])\s*perl\b[^\n;&|]*\s-[a-zA-Z]*i"),
    re.compile(r"(?:^|[;&|\n({])\s*git\s+(?:checkout|restore|mv|rm)\b"),
    re.compile(r"(?:^|[;&|\n({])\s*jj\s+(?:--no-pager\s+)?restore\b"),
    re.compile(r">>?\s*[\x27\"]?(?:[^\s\x27\"`;|&<>()]+)?(?:_spec\.|\.spec\.)"),
    re.compile(
        r"\b(?:python3?|node|ruby)\b[^\n]*(?:open\s*\([^,)]*,\s*(?:mode\s*=\s*)?[\x27\"](?:[wax]|r\+|rb\+|w\+|a\+)|write_text|write_bytes|writeFile|unlink|os\.remove|os\.replace|shutil\.move)"
    ),
)

SUBSHELL_RE = re.compile(r"\b(?:bash|sh|zsh|dash)\b[^\n]*?-c\s+(?:[\x27\"]([^\x27\"]+)[\x27\"]|([^\s]+))")
EVAL_RE = re.compile(r"(?:^|[;&|\n({])\s*eval\s+(?:[\x27\"]([^\x27\"]+)[\x27\"]|([^\n;&|]+))")


def allow() -> None:
    print(json.dumps({"decision": "allow"}))


def ask(reason: str) -> None:
    print(json.dumps({"decision": "ask", "reason": reason}, ensure_ascii=False))


def iter_candidate_dicts(obj: object) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    if isinstance(obj, dict):
        out.append(obj)
        for key in CONTAINER_KEYS:
            nested = obj.get(key)
            if isinstance(nested, dict):
                out.append(nested)
    return out


def is_spec_path(path_str: str) -> bool:
    return bool(SPEC_NAME_RE.search(path_str.strip()))


def find_mutating_spec(cmd: str, depth: int = 0) -> str | None:
    if depth > 3:
        return None
    matched_specs = SPEC_TOKEN_RE.findall(cmd)
    if matched_specs and any(pat.search(cmd) for pat in MUTATION_PATTERNS):
        return matched_specs[0]
    for pat in (SUBSHELL_RE, EVAL_RE):
        for m in pat.finditer(cmd):
            inner = m.group(1) or m.group(2) or ""
            found = find_mutating_spec(inner, depth + 1)
            if found:
                return found
    return None


def main() -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        allow()
        return 0
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        allow()
        return 0

    candidates = iter_candidate_dicts(data)

    for mapping in candidates:
        for key in PATH_KEYS:
            val = mapping.get(key)
            if not isinstance(val, str) or not val.strip():
                continue
            if is_spec_path(val) and os.path.exists(val):
                ask(
                    f"Existing specification test modification detected: {val}. "
                    "To prevent reward hacking, confirm before editing an existing *_spec.* / *.spec.* file."
                )
                return 0

    for mapping in candidates:
        for key in CMD_KEYS:
            cmd = mapping.get(key)
            if not isinstance(cmd, str) or not cmd.strip():
                continue
            target_preview = find_mutating_spec(cmd)
            if target_preview:
                ask(
                    f"Potentially mutating command targeting specification test detected: {target_preview}. "
                    "Confirm before modifying, restoring, or deleting *_spec.* / *.spec.* files via shell."
                )
                return 0

    allow()
    return 0


raise SystemExit(main())
'
