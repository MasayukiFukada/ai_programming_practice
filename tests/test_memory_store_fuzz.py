"""Adversarial fuzz and security regression tests for the SQLite memory store."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from memory_store.core import (  # noqa: E402
    build_search_plan,
    compute_sync_diff,
    detect_sensitive_findings,
    format_fts_query,
    parse_import_line,
    plan_import_merge,
    render_memory_index,
    sanitize_remote_url,
    serialize_export_line,
)
from memory_store.db import MemoryStore, write_text_atomic  # noqa: E402
from memory_store.models import (  # noqa: E402
    MemoryRecord,
    MemoryValidationError,
    SensitiveDataError,
)


def _record(**overrides: object) -> MemoryRecord:
    base: dict[str, object] = {
        "id": "01940000-0000-7000-8000-000000000001",
        "owner": "shared",
        "from_persona": "sayo",
        "scope": "global",
        "kind": "pitfall",
        "title": "fuzz baseline title",
        "content": "fuzz baseline content",
        "tags": ("fuzz", "security"),
        "evidence": "tests/test_memory_store_fuzz.py:1",
        "status": "active",
        "superseded_by": None,
        "confidence": 0.8,
        "hit_count": 0,
        "created_at": "2026-12-01T10:00:00+00:00",
        "updated_at": "2026-12-01T10:00:00+00:00",
        "last_accessed_at": None,
    }
    base.update(overrides)
    return MemoryRecord(**base)  # type: ignore[arg-type]


def _row_dict(**overrides: object) -> dict[str, object]:
    rec = _record()
    payload: dict[str, object] = {
        "schema_version": 1,
        "id": rec.id,
        "owner": rec.owner,
        "from_persona": rec.from_persona,
        "scope": rec.scope,
        "kind": rec.kind,
        "title": rec.title,
        "content": rec.content,
        "tags": list(rec.tags),
        "evidence": rec.evidence,
        "status": rec.status,
        "superseded_by": rec.superseded_by,
        "confidence": rec.confidence,
        "created_at": rec.created_at,
        "updated_at": rec.updated_at,
    }
    payload.update(overrides)
    return payload


def _run_cli(
    db_path: Path,
    *args: str,
    extra_env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "memory_cli.py"), "--db", str(db_path), *args],
        input=input_bytes,
        capture_output=True,
        env=env,
        check=False,
    )


class SanitizeRemoteUrlFuzzTests(unittest.TestCase):
    def test_standard_queries_fragments_ipv6_and_ports(self) -> None:
        self.assertEqual(
            sanitize_remote_url(
                "https://user:sec@github.com/org/repo.git?token=abc&x=1#secret=xyz"
            ),
            "https://github.com/org/repo.git",
        )
        self.assertEqual(
            sanitize_remote_url("ssh://git:sec@github.com:22/org/repo.git?k=v#frag"),
            "ssh://git@github.com:22/org/repo.git",
        )
        self.assertEqual(
            sanitize_remote_url("https://user:sec@[::1]:8443/org/repo.git?token=1#s=2"),
            "https://[::1]:8443/org/repo.git",
        )
        self.assertEqual(
            sanitize_remote_url("ssh://git:sec@[2001:db8::1]:2222/org/repo.git"),
            "ssh://git@[2001:db8::1]:2222/org/repo.git",
        )
        self.assertEqual(
            sanitize_remote_url("https://github.com:65535/org/repo.git"),
            "https://github.com:65535/org/repo.git",
        )

    def test_multiple_at_and_encoded_credentials(self) -> None:
        res_multi_https = sanitize_remote_url(
            "https://user@org:p@ssword@github.com/org/repo.git"
        )
        self.assertEqual(res_multi_https, "https://github.com/org/repo.git")

        res_enc_https = sanitize_remote_url(
            "https://user%3Asecret%40corp@github.com/org/repo.git"
        )
        self.assertEqual(res_enc_https, "https://github.com/org/repo.git")

        res_enc_ssh = sanitize_remote_url(
            "ssh://git%3Asecret%40extra@github.com:22/org/repo.git"
        )
        self.assertEqual(res_enc_ssh, "ssh://git@github.com:22/org/repo.git")

        res_empty_ssh_user = sanitize_remote_url("ssh://%3Asecret@github.com/org/repo.git")
        self.assertEqual(res_empty_ssh_user, "ssh://github.com/org/repo.git")

    def test_scp_multiple_at_ipv6_empty_user_and_query(self) -> None:
        self.assertEqual(
            sanitize_remote_url("git:secret@github.com:org/repo.git"),
            "git@github.com:org/repo.git",
        )
        vectors = (
            ("git:p@ssword@github.com:org/repo.git", ("ssword", "p@ssword")),
            ("git:secret@[::1]:org/repo.git", ("secret",)),
            (":secret@github.com:org/repo.git", ("secret",)),
            ("git:secret@github.com:org/repo.git?token=abc#frag=xyz", ("secret", "token=abc", "frag=xyz")),
            ("git@github.com:org/repo.git?token=abc#secret=xyz", ("token=abc", "secret=xyz")),
            ("git:secret@github.com/org/repo.git", ("secret",)),
        )
        for raw, forbidden in vectors:
            with self.subTest(raw=raw):
                try:
                    sanitized = sanitize_remote_url(raw)
                except MemoryValidationError:
                    continue
                for leaked in forbidden:
                    self.assertNotIn(leaked, sanitized)

    def test_percent_encoded_control_chars_in_ssh_username(self) -> None:
        vectors = (
            ("ssh://user%0Ainjected:secret@github.com/org/repo.git", "\n"),
            ("ssh://user%0D%0Ainjected:secret@github.com/org/repo.git", "\r"),
            ("ssh://user%00injected:secret@github.com/org/repo.git", "\x00"),
            ("ssh://user%1binjected:secret@github.com/org/repo.git", "\x1b"),
        )
        for raw, forbidden_char in vectors:
            with self.subTest(raw=raw):
                try:
                    sanitized = sanitize_remote_url(raw)
                except MemoryValidationError:
                    continue
                self.assertNotIn(forbidden_char, sanitized)
                self.assertNotIn("secret", sanitized)

    def test_invalid_ports_empty_hosts_and_control_chars(self) -> None:
        bad_urls = (
            "",
            "   ",
            "https:///org/repo.git",
            "https://user:secret@:8443/org/repo.git",
            "ssh://git:secret@/org/repo.git",
            "file:///tmp/repo.git",
            "https://github.com:65536/org/repo.git",
            "https://github.com:99999999/org/repo.git",
            "https://github.com:-1/org/repo.git",
            "https://github.com:abc/org/repo.git",
            "https://github.com:80abc/org/repo.git",
            "https://github.com/org/repo.git\x00",
            "https://github.com/org/repo.git\n",
            "https://github.com/org/repo.git\r",
            "https://github.com/org/repo.git\x1b",
            "https://github.com/org/repo.git\x7f",
            "\ufeffhttps://user:secret@github.com/org/repo.git",
            "\u200bhttps://user:secret@github.com/org/repo.git",
        )
        for raw in bad_urls:
            with self.subTest(raw=raw):
                with self.assertRaises(MemoryValidationError):
                    sanitize_remote_url(raw)

    def test_bom_and_zwsp_with_scp_remotes(self) -> None:
        for prefix in ("\ufeff", "\u200b"):
            with self.subTest(prefix=repr(prefix)):
                raw = f"{prefix}git:supersecret@github.com:org/repo.git"
                try:
                    sanitized = sanitize_remote_url(raw)
                except MemoryValidationError:
                    continue
                self.assertNotIn("supersecret", sanitized)

    def test_huge_remote_url_does_not_leak_or_hang(self) -> None:
        huge_https = "https://user:" + ("s" * 120_000) + "@github.com/org/repo.git"
        start = time.perf_counter()
        res_https = sanitize_remote_url(huge_https)
        self.assertLess(time.perf_counter() - start, 1.0)
        self.assertEqual(res_https, "https://github.com/org/repo.git")

        huge_scp = "git:" + ("s" * 120_000) + "@github.com:org/repo.git"
        start = time.perf_counter()
        res_scp = sanitize_remote_url(huge_scp)
        self.assertLess(time.perf_counter() - start, 1.0)
        self.assertEqual(res_scp, "git@github.com:org/repo.git")

        huge_plain = "a" * 120_000
        start = time.perf_counter()
        self.assertEqual(sanitize_remote_url(huge_plain), huge_plain)
        self.assertLess(time.perf_counter() - start, 1.0)


class ImportAndSyncFuzzTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "mem.sqlite"
        self.store = MemoryStore(self.db_path)
        self.store.init_schema()

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_invalid_utf8_and_bom_files_do_not_crash(self) -> None:
        bad_file = self.tmp / "bad_utf8.jsonl"
        bad_file.write_bytes(b"\xff\xfe\x80\x81\n")

        # CLI import --input must fail cleanly without a Python traceback.
        with self.subTest(vector="cli_import_file_invalid_utf8"):
            cli_res = _run_cli(self.db_path, "import", "--input", str(bad_file))
            self.assertNotEqual(cli_res.returncode, 0)
            stderr_text = cli_res.stderr.decode("utf-8", errors="replace")
            self.assertNotIn("Traceback (most recent call last)", stderr_text)

        # CLI import via stdin with invalid UTF-8 bytes must also fail cleanly.
        with self.subTest(vector="cli_import_stdin_invalid_utf8"):
            stdin_res = _run_cli(self.db_path, "import", input_bytes=b"\xff\xfe\x80\x81\n")
            self.assertNotEqual(stdin_res.returncode, 0)
            stdin_err = stdin_res.stderr.decode("utf-8", errors="replace")
            self.assertNotIn("Traceback (most recent call last)", stdin_err)

        # sync_status must raise MemoryValidationError, not uncaught UnicodeDecodeError.
        with self.subTest(vector="sync_status_invalid_utf8"):
            with self.assertRaises(MemoryValidationError):
                self.store.sync_status(bad_file)

        # BOM-prefixed JSONL file must either import cleanly or fail cleanly without traceback.
        with self.subTest(vector="cli_import_bom_utf8"):
            rec, _ = self.store.add_memory(
                owner="shared", scope="global", kind="fact", title="bom test", content="ok"
            )
            bom_file = self.tmp / "bom.jsonl"
            bom_file.write_bytes(b"\xef\xbb\xbf" + (serialize_export_line(rec) + "\n").encode("utf-8"))
            bom_db = self.tmp / "bom.sqlite"
            bom_cli = _run_cli(bom_db, "import", "--input", str(bom_file))
            bom_stderr = bom_cli.stderr.decode("utf-8", errors="replace")
            self.assertNotIn("Traceback (most recent call last)", bom_stderr)
            if bom_cli.returncode == 0:
                with MemoryStore(bom_db) as check_store:
                    self.assertEqual(check_store.get_memory(rec.id).title, "bom test")
            else:
                self.assertEqual(bom_cli.returncode, 1)

    def test_unicode_line_separators_roundtrip_jsonl(self) -> None:
        # RFC 8259 permits unescaped U+2028/U+2029; json.dumps(ensure_ascii=False) emits them literally.
        rec, _ = self.store.add_memory(
            owner="shared",
            scope="global",
            kind="fact",
            title="line separator test",
            content="before\u2028middle\u2029end",
            evidence="ev\u0085line",
        )
        mirror = self.tmp / "ls_mirror.jsonl"
        self.store.export_jsonl(mirror)

        status = self.store.sync_status(mirror)
        self.assertTrue(status.is_in_sync)

        other_db = self.tmp / "ls_other.sqlite"
        imp_res = _run_cli(other_db, "import", "--input", str(mirror))
        self.assertEqual(imp_res.returncode, 0, msg=imp_res.stderr.decode("utf-8", errors="replace"))
        with MemoryStore(other_db) as other:
            self.assertEqual(other.get_memory(rec.id).content, "before\u2028middle\u2029end")

    def test_deeply_nested_json_raises_validation_error(self) -> None:
        deep_cases = (
            "[" * 1000 + "]" * 1000,
            '{"a":' * 1000 + "1" + "}" * 1000,
            json.dumps(_row_dict())[:-1] + ',"extra":' + ("[" * 600) + ("]" * 600) + "}",
        )
        for line in deep_cases:
            with self.subTest(prefix=line[:24], length=len(line)):
                with self.assertRaises(MemoryValidationError):
                    parse_import_line(line, 1)

    def test_oversized_payload_rejected_quickly(self) -> None:
        huge_lines = (
            json.dumps(_row_dict(content="x" * 1_000_000)),
            json.dumps(_row_dict(title="t" * 100_000)),
            json.dumps(_row_dict(evidence="e" * 100_000)),
            json.dumps(_row_dict(tags=["a" * 100_000])),
            "x" * 1_000_000,
        )
        for line in huge_lines:
            with self.subTest(length=len(line)):
                start = time.perf_counter()
                with self.assertRaises(MemoryValidationError):
                    parse_import_line(line, 1)
                self.assertLess(time.perf_counter() - start, 1.0)

    def test_type_mismatches_special_floats_and_proto_keys(self) -> None:
        invalid_overrides = (
            {"tags": {"a": 1}},
            {"tags": "not-a-list"},
            {"tags": [1, 2]},
            {"tags": [None]},
            {"confidence": "0.5"},
            {"confidence": True},
            {"confidence": False},
            {"confidence": None},
            {"confidence": float("nan")},
            {"confidence": float("inf")},
            {"confidence": float("-inf")},
            {"schema_version": True},
            {"schema_version": 1.0},
            {"schema_version": "1"},
            {"schema_version": 2},
            {"id": 123},
            {"id": "a" * 65},
            {"id": "has space"},
            {"id": "has\x00nul"},
            {"superseded_by": 123},
            {"superseded_by": ["x"]},
            {"superseded_by": ""},
            {"owner": ["shared"]},
            {"from_persona": 999},
            {"scope": {"a": 1}},
            {"title": 123},
            {"content": False},
            {"evidence": []},
            {"created_at": 1700000000},
            {"updated_at": None},
        )
        for override in invalid_overrides:
            with self.subTest(override=override):
                raw_json = json.dumps(_row_dict(**override), allow_nan=True)
                with self.assertRaises(MemoryValidationError):
                    parse_import_line(raw_json, 1)

        # Raw non-standard JSON tokens (NaN / Infinity) in confidence
        base_str = json.dumps(_row_dict())
        for tok in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(tok=tok):
                raw = base_str.replace('"confidence": 0.8', f'"confidence": {tok}')
                with self.assertRaises(MemoryValidationError):
                    parse_import_line(raw, 1)

        # -0.0 should normalize cleanly and match +0.0 without sync drift
        neg_zero_row = parse_import_line(json.dumps(_row_dict(confidence=-0.0)), 1)
        pos_zero_rec = _record(confidence=0.0)
        self.assertEqual(plan_import_merge(pos_zero_rec, neg_zero_row, "strict").action, "skip_same")
        self.assertEqual(
            compute_sync_diff([pos_zero_rec], [neg_zero_row], jsonl_exists=True).in_sync_count,
            1,
        )

        # Prototype-pollution-like keys must be ignored safely
        proto_obj = _row_dict()
        proto_obj["__proto__"] = {"polluted": True}
        proto_obj["constructor"] = {"prototype": {"polluted": True}}
        parsed_proto = parse_import_line(json.dumps(proto_obj), 1)
        self.assertNotIn("__proto__", parsed_proto)
        self.assertNotIn("constructor", parsed_proto)

    def test_extreme_timezones_and_created_at_utc_normalization(self) -> None:
        base_rec = _record(
            created_at="2026-12-01T10:00:00+00:00",
            updated_at="2026-12-01T10:00:00+00:00",
        )
        # All represent 2026-12-01T10:00:00Z
        equivalent_created = (
            "2026-12-01T10:00:00Z",
            "2026-12-01T10:00:00+00:00",
            "2026-12-01T10:00:00-00:00",
            "2026-12-01T19:00:00+09:00",
            "2026-12-02T09:59:00+23:59",
            "2026-11-30T10:01:00-23:59",
        )
        for ts in equivalent_created:
            with self.subTest(created_at=ts):
                incoming = parse_import_line(json.dumps(_row_dict(created_at=ts)), 1)
                self.assertEqual(
                    plan_import_merge(base_rec, incoming, "strict").action, "skip_same"
                )
                diff = compute_sync_diff([base_rec], [incoming], jsonl_exists=True)
                self.assertTrue(diff.is_in_sync)
                self.assertEqual(diff.in_sync_count, 1)

        # Microsecond distinction must be preserved
        micro_rec = _record(created_at="2026-12-01T10:00:00.123456+00:00")
        micro_same = parse_import_line(
            json.dumps(_row_dict(created_at="2026-12-01T10:00:00.123456Z")), 1
        )
        micro_diff = parse_import_line(
            json.dumps(_row_dict(created_at="2026-12-01T10:00:00.123457Z")), 1
        )
        self.assertEqual(plan_import_merge(micro_rec, micro_same, "strict").action, "skip_same")
        self.assertEqual(plan_import_merge(micro_rec, micro_diff, "strict").action, "conflict")

        # Extreme updated_at ordering: 2026-12-01T23:59:00+23:59 (00:00Z) < 2026-11-30T00:02:00-23:59 (00:01Z)
        older_rec = _record(updated_at="2026-12-01T23:59:00+23:59")
        newer_row = parse_import_line(
            json.dumps(_row_dict(content="updated", updated_at="2026-11-30T00:02:00-23:59")), 1
        )
        self.assertEqual(plan_import_merge(older_rec, newer_row, "strict").action, "update_incoming")
        self.assertEqual(
            compute_sync_diff([older_rec], [newer_row], jsonl_exists=True).jsonl_newer_ids,
            (older_rec.id,),
        )

        # Out-of-range offsets must fail
        for bad_ts in (
            "2026-12-01T10:00:00+24:00",
            "2026-12-01T10:00:00-24:00",
            "2026-12-01T10:00:00+99:99",
            "2026-12-01T10:00:00",
        ):
            with self.subTest(bad_ts=bad_ts):
                with self.assertRaises(MemoryValidationError):
                    parse_import_line(json.dumps(_row_dict(updated_at=bad_ts)), 1)

    def test_cycles_duplicate_ids_self_reference_and_scope_closure(self) -> None:
        id_a = "01940000-0000-7000-8000-0000000000a1"
        id_b = "01940000-0000-7000-8000-0000000000b2"
        id_c = "01940000-0000-7000-8000-0000000000c3"

        # Self-reference is rejected
        with self.assertRaises(MemoryValidationError):
            parse_import_line(json.dumps(_row_dict(id=id_a, superseded_by=id_a)), 1)

        # Duplicate IDs in compute_sync_diff standalone (DB side and JSONL side)
        rec_a = _record(id=id_a)
        row_a = parse_import_line(json.dumps(_row_dict(id=id_a)), 1)
        with self.assertRaises(MemoryValidationError):
            compute_sync_diff([rec_a, rec_a], [], jsonl_exists=True)
        with self.assertRaises(MemoryValidationError):
            compute_sync_diff([], [row_a, row_a], jsonl_exists=True)

        # Duplicate IDs inside import_jsonl batch
        with self.assertRaises(MemoryValidationError):
            self.store.import_jsonl([json.dumps(_row_dict(id=id_a)), json.dumps(_row_dict(id=id_a))])

        # 2-node cycle A -> B -> A must terminate cleanly on export/sync_status if accepted,
        # or raise MemoryValidationError on import.
        cycle_lines = [
            json.dumps(_row_dict(id=id_a, status="superseded", superseded_by=id_b)),
            json.dumps(_row_dict(id=id_b, status="superseded", superseded_by=id_a)),
        ]
        try:
            self.store.import_jsonl(cycle_lines)
        except MemoryValidationError:
            pass
        else:
            # Verify export and sync_status terminate without infinite recursion/loop.
            exported, count, _ = self.store.export_jsonl(None)
            self.assertEqual(count, 2)
            mirror = self.tmp / "cycle.jsonl"
            mirror.write_text(exported, encoding="utf-8")
            self.assertTrue(self.store.sync_status(mirror).is_in_sync)

        # exclude_scopes closure guard across DB and JSONL sides:
        # A(global, active) -> B(project:secret, active, secret) -> C(global, archived)
        closure_db = self.tmp / "closure_guard.sqlite"
        with MemoryStore(closure_db) as cstore:
            cstore.init_schema()
            chain = [
                json.dumps(_row_dict(id=id_a, scope="global", status="superseded", superseded_by=id_b, content="public a")),
                json.dumps(_row_dict(id=id_b, scope="project:secret", status="superseded", superseded_by=id_c, content="sk-abcdefghijklmnopqrstuvwxyz1234")),
                json.dumps(_row_dict(id=id_c, scope="global", status="archived", superseded_by=None, content="archived c")),
            ]
            cstore.import_jsonl(chain)

            # Exporting with exclude_scopes must not pull in B or transitively C, nor trigger B's secret.
            ex_text, ex_count, _ = cstore.export_jsonl(None, exclude_scopes=("project:secret",))
            self.assertEqual(ex_count, 1)
            self.assertNotIn(id_b, ex_text)
            self.assertNotIn(id_c, ex_text)
            self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz1234", ex_text)
            parsed_a = json.loads(ex_text.strip())
            self.assertIsNone(parsed_a["superseded_by"])

            # Full JSONL mirror containing B and C still compares in_sync with the same exclude_scopes filter.
            full_mirror = self.tmp / "full_chain.jsonl"
            full_text, _, _ = cstore.export_jsonl(full_mirror, force=True, include_archived=True)
            self.assertIn(id_b, full_text)
            st = cstore.sync_status(full_mirror, exclude_scopes=("project:secret",))
            self.assertTrue(st.is_in_sync)
            self.assertEqual(st.jsonl_only_ids, ())
            self.assertEqual(st.export_blocker_ids, ())


class SearchFuzzTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MemoryStore(":memory:")
        self.store.init_schema()
        self.store.add_memory(
            owner="shared",
            scope="global",
            kind="decision",
            title="SQLite設計 メモ",
            content="境界値の確認と100%_a\\bのエスケープを行う。👨‍👩‍👧‍👦テスト",
            tags=("sqlite", "境界"),
        )

    def tearDown(self) -> None:
        self.store.close()

    def test_sqli_payloads_do_not_bypass_or_corrupt(self) -> None:
        payloads = (
            "' OR '1'='1",
            '"; DROP TABLE memories;--',
            "') UNION SELECT * FROM memories --",
            "1' AND 1=1 --",
        )
        for q in payloads:
            with self.subTest(query=q):
                res = self.store.search_memories(q, mode="all")
                self.assertEqual(res, [])
        self.assertEqual(len(self.store.list_memories(status="all")), 1)

    def test_fts5_operator_bombs_do_not_error(self) -> None:
        bombs = (
            "NEAR/5",
            "foo NEAR/5 bar",
            "NOT",
            "NOT foo",
            "^",
            "^foo",
            "*",
            "foo*",
            '""',
            '""""""',
            "((((",
            "))))",
            "foo AND (bar",
            "title:secret",
            ":::::",
            "OR",
            "AND",
            "NEAR(a b, 10)",
            "a + b - c",
            '"a" "b" "c"',
        )
        for q in bombs:
            with self.subTest(query=q):
                plan, tokens = build_search_plan(q)
                if plan == "fts":
                    self.assertTrue(format_fts_query(tokens).startswith('"'))
                res = self.store.search_memories(q, mode="all")
                self.assertIsInstance(res, list)

    def test_emoji_zwsp_cjk_and_massive_like_wildcards(self) -> None:
        queries = (
            "👨‍👩‍👧‍👦",
            "🇯🇵",
            "e\u0301",
            "\u200b",
            "\u200b\u200b\u200b",
            "テ\u200bス\u200bト",
            "型",
            "境界",
            "境界値",
            "境界確認",
            "設計 メ",
            "API設計 a",
            "あいうえお",
            "\u202eテスト",
            "%" * 5000,
            "_" * 5000,
            "\\" * 5000,
            "%_\\" * 1000,
            "あ" * 10_000,
            "abc " * 300,
        )
        for q in queries:
            with self.subTest(query=q[:20], length=len(q)):
                start = time.perf_counter()
                res = self.store.search_memories(q, mode="all")
                self.assertLess(time.perf_counter() - start, 2.0)
                self.assertIsInstance(res, list)

        # Literal wildcard match must succeed, while non-matching wildcard string returns empty.
        self.assertEqual(len(self.store.search_memories("100%_a\\b", mode="all")), 1)
        self.assertEqual(self.store.search_memories("100%%", mode="all"), [])

        # Control/NUL query rejection
        with self.assertRaises(MemoryValidationError):
            self.store.search_memories("abc\x00def", mode="all")


class SensitiveDetectionFuzzTests(unittest.TestCase):
    def test_redos_resistance_under_long_repetitive_inputs(self) -> None:
        vectors = (
            "sk-" + "a" * 50_000,
            "sk-" * 20_000,
            "password=" + "a" * 50_000 + "!",
            "password" + " " * 50_000,
            "password " * 5_000,
            "api_key:" + " " * 20_000 + "x" * 20_000,
            "/home/" * 20_000,
            "/home/" + "a" * 50_000 + "/",
            "Bearer " * 20_000,
            "Bearer " + "a" * 50_000,
            "-----BEGIN " * 5_000,
            "-----BEGIN " + "A" * 50_000,
            "ghp_" + "a" * 50_000,
            "C:\\Users\\" + "a" * 50_000,
            "'password'=" * 5_000,
        )
        for text in vectors:
            with self.subTest(prefix=text[:20], length=len(text)):
                start = time.perf_counter()
                findings = detect_sensitive_findings({"content": text})
                elapsed = time.perf_counter() - start
                self.assertLess(elapsed, 1.0, msg=f"ReDoS suspected: {elapsed:.3f}s")
                self.assertIsInstance(findings, list)

    def test_case_mixing_and_raw_tag_detection(self) -> None:
        samples = (
            ("SK-ABCDEFGHIJ0123456789", "secret"),
            ("GHP_ABCDEFGHIJKLMNOPQRST", "secret"),
            ("GITHUB_PAT_ABCDEFGHIJKLMNOPQRSTU", "secret"),
            ("aiza" + "A" * 32, "secret"),
            ("akia" + "0" * 16, "secret"),
            ("XOXB-1234567890-abc", "secret"),
            ("-----begin private key-----", "secret"),
            ("bEaReR abcdefghijklmnopqrstuvwxyz", "secret"),
            ("PaSsWoRd = 'MySecret123'", "secret"),
            ("/HOME/UserOne/secret", "local_path"),
            (r"c:\uSeRs\Bob\file", "local_path"),
        )
        for text, severity in samples:
            with self.subTest(text=text):
                findings = detect_sensitive_findings({"content": text})
                self.assertTrue(any(f.severity == severity for f in findings))
                for f in findings:
                    self.assertNotIn(text, f.snippet)

        with MemoryStore(":memory:") as store:
            store.init_schema()
            with self.assertRaises(SensitiveDataError):
                store.add_memory(
                    owner="shared",
                    scope="global",
                    kind="fact",
                    title="raw tag secret",
                    content="clean",
                    tags=("  SK-ABCDEFGHIJ0123456789  ",),
                )
            rec, warnings = store.add_memory(
                owner="shared",
                scope="global",
                kind="fact",
                title="raw tag path",
                content="clean",
                tags=("/HOME/alice/cfg",),
            )
            self.assertTrue(any(w.severity == "local_path" for w in warnings))
            with self.assertRaises(SensitiveDataError):
                store.supersede_memory(
                    old_id=rec.id,
                    title="raw tag supersede",
                    content="clean",
                    tags=("  PASSWORD=supersecret  ",),
                )


class RenderCliAndAtomicWriteFuzzTests(unittest.TestCase):
    def test_render_memory_index_shell_quoting_is_safe(self) -> None:
        rec = _record()
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = tmp
            paths = (
                "~/$(echo INJECTED).jsonl",
                "~/`echo INJECTED`.jsonl",
                "~/a'b\"c$HOME\\d.jsonl",
                "~/My Drive/$(echo INJECTED) `echo INJECTED`.jsonl",
                "~/a\\\"$(echo INJECTED).jsonl",
                f"{tmp}/$(echo INJECTED) `echo INJECTED` 'q' \"dq\" \\.jsonl",
            )
            for display_path in paths:
                with self.subTest(display_path=display_path):
                    md = render_memory_index(
                        [rec],
                        generated_date="2026-12-30",
                        sync_jsonl_display=display_path,
                    )
                    cmd_lines = [
                        line
                        for line in md.splitlines()
                        if line.startswith("python3 scripts/memory_cli.py import --input ")
                    ]
                    self.assertTrue(cmd_lines)
                    dry_line = cmd_lines[0]
                    # Extract exact shell token between "--input " and " --dry-run"
                    quoted = dry_line.split("--input ", 1)[1].rsplit(" --dry-run", 1)[0]
                    expected = (
                        fake_home + display_path[1:]
                        if display_path.startswith("~/")
                        else display_path
                    )
                    proc = subprocess.run(
                        ["/bin/sh", "-c", f"printf '%s' {quoted}"],
                        env={"HOME": fake_home, "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    self.assertEqual(proc.stdout, expected)

    def test_render_memory_index_markdown_injection_vectors(self) -> None:
        # Newlines/control chars in title/tags are rejected during add_memory.
        with MemoryStore(":memory:") as store:
            store.init_schema()
            for bad_title in ("ok\n## Injected", "ok\r## Injected", "ok\x1b[31m"):
                with self.subTest(bad_title=repr(bad_title)):
                    with self.assertRaises(MemoryValidationError):
                        store.add_memory(
                            owner="shared",
                            scope="global",
                            kind="fact",
                            title=bad_title,
                            content="c",
                        )
            for bad_tag in ("a\nb", "a\rb", "a\x1bb"):
                with self.subTest(bad_tag=repr(bad_tag)):
                    with self.assertRaises(MemoryValidationError):
                        store.add_memory(
                            owner="shared",
                            scope="global",
                            kind="fact",
                            title="t",
                            content="c",
                            tags=(bad_tag,),
                        )

        # Backticks inside tags must not break inline code spans, and newlines inside
        # sync_jsonl_display must not break out of Markdown bullets or fenced code blocks.
        with self.subTest(vector="tag_backtick_breakout"):
            evil_tag_rec = _record(tags=("safe`injected",))
            md_tag = render_memory_index([evil_tag_rec], generated_date="2026-12-30")
            self.assertNotIn("`safe`injected`", md_tag)

        with self.subTest(vector="sync_path_markdown_fence_breakout"):
            md_path = render_memory_index(
                [_record()],
                generated_date="2026-12-30",
                sync_jsonl_display="/tmp/evil\n```\n## Injected\n.jsonl",
            )
            self.assertNotIn("\n## Injected\n", md_path)

    def test_auto_mirror_failure_preserves_db_json_stdout_and_exit_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "mem.sqlite"
            self.assertEqual(_run_cli(db_path, "init").returncode, 0)

            dir_target = tmp_path / "mirror_is_dir"
            dir_target.mkdir()
            link_to_dir = tmp_path / "link_to_dir.jsonl"
            link_to_dir.symlink_to(dir_target)

            cases = (
                (
                    "invalid_exclude_scopes",
                    {
                        "AGY_MEMORY_SYNC_JSONL": str(tmp_path / "ok.jsonl"),
                        "AGY_MEMORY_SYNC_EXCLUDE_SCOPES": "invalid scope",
                    },
                ),
                (
                    "nul_or_traversal_exclude_scope",
                    {
                        "AGY_MEMORY_SYNC_JSONL": str(tmp_path / "ok.jsonl"),
                        "AGY_MEMORY_SYNC_EXCLUDE_SCOPES": "project:../evil",
                    },
                ),
                (
                    "directory_target",
                    {"AGY_MEMORY_SYNC_JSONL": str(dir_target)},
                ),
                (
                    "symlink_to_directory",
                    {"AGY_MEMORY_SYNC_JSONL": str(link_to_dir)},
                ),
            )

            created_ids: list[str] = []
            for label, env in cases:
                with self.subTest(case=label):
                    res = _run_cli(
                        db_path,
                        "add",
                        "--owner",
                        "shared",
                        "--scope",
                        "global",
                        "--kind",
                        "fact",
                        "--title",
                        f"resilience {label}",
                        "--content",
                        "db write must survive mirror failure",
                        "--json",
                        extra_env=env,
                    )
                    self.assertEqual(
                        res.returncode, 0, msg=res.stderr.decode("utf-8", errors="replace")
                    )
                    stderr = res.stderr.decode("utf-8", errors="replace")
                    self.assertIn("auto-mirror skipped", stderr)
                    payload = json.loads(res.stdout.decode("utf-8"))
                    self.assertEqual(len(payload), 1)
                    created_ids.append(payload[0]["id"])

            # Verify no leftover temp files remain in tmp_path or dir_target.
            self.assertEqual(list(tmp_path.glob("*.tmp")), [])
            self.assertEqual(list(dir_target.glob("*.tmp")), [])
            self.assertTrue(link_to_dir.is_symlink())

            with MemoryStore(db_path) as store:
                for mem_id in created_ids:
                    self.assertEqual(store.get_memory(mem_id).status, "active")

    def test_write_text_atomic_fsync_cleanup_symlink_and_cli_unification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            real = tmp_path / "real.txt"
            link = tmp_path / "link.txt"
            real.write_text("old", encoding="utf-8")
            link.symlink_to(real)

            with mock.patch("memory_store.db.os.fsync", wraps=os.fsync) as fsync_mock:
                write_text_atomic(link, "new-content")
                fsync_mock.assert_called_once()
            self.assertTrue(link.is_symlink())
            self.assertEqual(real.read_text(encoding="utf-8"), "new-content")

            # Simulated os.replace failure cleans up temp file and preserves original content.
            with mock.patch("memory_store.db.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    write_text_atomic(real, "should-not-stick")
            self.assertEqual(real.read_text(encoding="utf-8"), "new-content")
            self.assertEqual(list(tmp_path.glob("*.tmp")), [])

            # CLI export --output, render-index --output, and import --conflicts-out preserve symlinks.
            db_path = tmp_path / "cli_atomic.sqlite"
            self.assertEqual(_run_cli(db_path, "init").returncode, 0)
            self.assertEqual(
                _run_cli(
                    db_path, "add", "--kind", "fact", "--title", "t1", "--content", "c1"
                ).returncode,
                0,
            )

            exp_real = tmp_path / "exp_real.jsonl"
            exp_link = tmp_path / "exp_link.jsonl"
            exp_real.write_text("", encoding="utf-8")
            exp_link.symlink_to(exp_real)
            self.assertEqual(
                _run_cli(db_path, "export", "--output", str(exp_link)).returncode, 0
            )
            self.assertTrue(exp_link.is_symlink())

            idx_real = tmp_path / "idx_real.md"
            idx_link = tmp_path / "idx_link.md"
            idx_real.write_text("", encoding="utf-8")
            idx_link.symlink_to(idx_real)
            self.assertEqual(
                _run_cli(db_path, "render-index", "--output", str(idx_link)).returncode, 0
            )
            self.assertTrue(idx_link.is_symlink())

            conflict_in = tmp_path / "conflict_in.jsonl"
            obj = json.loads(exp_real.read_text(encoding="utf-8").splitlines()[0])
            obj["content"] = "conflicting content"
            conflict_in.write_text(json.dumps(obj) + "\n", encoding="utf-8")

            c_real = tmp_path / "c_real.jsonl"
            c_link = tmp_path / "c_link.jsonl"
            c_real.write_text("", encoding="utf-8")
            c_link.symlink_to(c_real)
            imp_res = _run_cli(
                db_path,
                "import",
                "--input",
                str(conflict_in),
                "--strategy",
                "strict",
                "--conflicts-out",
                str(c_link),
            )
            self.assertEqual(imp_res.returncode, 0)
            self.assertTrue(c_link.is_symlink())
            self.assertIn("conflicting content", c_real.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
