"""Unit, integration, and CLI E2E tests for the SQLite long-term memory store."""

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
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from memory_store.core import (  # noqa: E402
    build_search_plan,
    compute_sync_diff,
    detect_sensitive_findings,
    escape_like_pattern,
    format_display_path,
    format_fts_query,
    generate_uuidv7,
    normalize_tags,
    parse_import_line,
    plan_import_merge,
    render_memory_index,
    resolve_retrieval_policy,
    sanitize_remote_url,
    serialize_export_line,
    validate_memory_fields,
    validate_scope,
)
from memory_store.db import MemoryStore, detect_remote_url  # noqa: E402
from memory_store.models import (  # noqa: E402
    MemoryNotFoundError,
    MemoryRecord,
    MemoryValidationError,
    SensitiveDataError,
)


def _sample_record(**overrides: object) -> MemoryRecord:
    base: dict[str, object] = {
        "id": "01940000-0000-7000-8000-000000000001",
        "owner": "shared",
        "from_persona": "sayo",
        "scope": "project:demo",
        "kind": "pitfall",
        "title": "境界チェック抜けに注意",
        "content": "空配列の入力で先頭要素へアクセスしないこと。",
        "tags": ("boundary", "validation"),
        "evidence": "tests/test_sample.py:12",
        "status": "active",
        "superseded_by": None,
        "confidence": 0.9,
        "hit_count": 3,
        "created_at": "2026-12-01T10:00:00+00:00",
        "updated_at": "2026-12-01T10:00:00+00:00",
        "last_accessed_at": "2026-12-10T10:00:00+00:00",
    }
    base.update(overrides)
    return MemoryRecord(**base)  # type: ignore[arg-type]


class CorePureFunctionTests(unittest.TestCase):
    def test_generate_uuidv7_format_and_monotonic_order(self) -> None:
        id_early = generate_uuidv7(1_700_000_000_000, b"\x01" * 10)
        id_later = generate_uuidv7(1_700_000_000_001, b"\x01" * 10)
        self.assertEqual(len(id_early), 36)
        self.assertEqual(id_early[14], "7")
        self.assertIn(id_early[19], "89ab")
        self.assertLess(id_early, id_later)

    def test_generate_uuidv7_rejects_invalid_inputs(self) -> None:
        with self.assertRaises(MemoryValidationError):
            generate_uuidv7(-1, b"\x00" * 10)
        with self.assertRaises(MemoryValidationError):
            generate_uuidv7(100, b"\x00" * 9)

    def test_normalize_tags_and_limits(self) -> None:
        self.assertEqual(
            normalize_tags([" Python ", "db", "python", "", "  "]),
            ("db", "python"),
        )
        with self.assertRaises(MemoryValidationError):
            normalize_tags([f"t{i}" for i in range(21)])
        with self.assertRaises(MemoryValidationError):
            normalize_tags(["a" * 51])

    def test_validate_scope(self) -> None:
        self.assertEqual(validate_scope("global"), "global")
        self.assertEqual(validate_scope("project:ai_practice-1.0"), "project:ai_practice-1.0")
        for bad in ("", "project:", "project:bad/path", "local", "project:../evil", "global\x00"):
            with self.subTest(bad=bad):
                with self.assertRaises(MemoryValidationError):
                    validate_scope(bad)

    def test_validate_memory_fields_rejects_bad_values(self) -> None:
        with self.assertRaises(MemoryValidationError):
            validate_memory_fields(
                owner="unknown",
                from_persona=None,
                scope="global",
                kind="pitfall",
                status="active",
                title="t",
                content="c",
                evidence="",
                confidence=0.5,
                tags=(),
            )
        with self.assertRaises(MemoryValidationError):
            validate_memory_fields(
                owner="shared",
                from_persona="user",
                scope="global",
                kind="pitfall",
                status="active",
                title="   ",
                content="c",
                evidence="",
                confidence=0.5,
                tags=(),
            )
        with self.assertRaises(MemoryValidationError):
            validate_memory_fields(
                owner="shared",
                from_persona="user",
                scope="global",
                kind="pitfall",
                status="active",
                title="ok",
                content="bad\x00text",
                evidence="",
                confidence=0.5,
                tags=(),
            )
        for bad_conf in (-0.1, 1.1, float("nan"), float("inf"), True, False):
            with self.subTest(bad_conf=bad_conf):
                with self.assertRaises(MemoryValidationError):
                    validate_memory_fields(
                        owner="shared",
                        from_persona="user",
                        scope="global",
                        kind="pitfall",
                        status="active",
                        title="ok",
                        content="ok",
                        evidence="",
                        confidence=bad_conf,  # type: ignore[arg-type]
                        tags=(),
                    )
        # Boundary values 0.0 and 1.0 are valid
        for ok_conf in (0.0, 1.0):
            res = validate_memory_fields(
                owner="shared",
                from_persona="user",
                scope="global",
                kind="pitfall",
                status="active",
                title="ok",
                content="ok",
                evidence="",
                confidence=ok_conf,
                tags=(),
            )
            self.assertEqual(res[8], ok_conf)

        # Control characters / newlines in title and tags are rejected
        with self.assertRaises(MemoryValidationError):
            validate_memory_fields(
                owner="shared",
                from_persona="user",
                scope="global",
                kind="pitfall",
                status="active",
                title="line1\n# injected",
                content="ok",
                evidence="",
                confidence=0.5,
                tags=(),
            )
        with self.assertRaises(MemoryValidationError):
            normalize_tags(["good", "bad\ntag"])

    def test_resolve_retrieval_policy_modes(self) -> None:
        p_default = resolve_retrieval_policy(None, "normal")
        self.assertEqual(p_default.owners, ("shared",))
        self.assertIsNone(p_default.kinds)

        p_reika = resolve_retrieval_policy("reika", "normal")
        self.assertEqual(p_reika.owners, ("shared", "reika"))
        self.assertIsNone(p_reika.kinds)

        p_goldfish = resolve_retrieval_policy("sayo", "goldfish")
        self.assertEqual(p_goldfish.owners, ("shared",))
        self.assertEqual(p_goldfish.kinds, ("pitfall", "decision"))

        p_research = resolve_retrieval_policy("nayuta", "research")
        self.assertEqual(p_research.owners, ("shared", "nayuta"))
        self.assertEqual(p_research.kinds, ("preference", "pitfall"))

        p_all = resolve_retrieval_policy(None, "all")
        self.assertIsNone(p_all.owners)
        self.assertIsNone(p_all.kinds)

        with self.assertRaises(MemoryValidationError):
            resolve_retrieval_policy("invalid", "normal")
        with self.assertRaises(MemoryValidationError):
            resolve_retrieval_policy(None, "invalid_mode")

    def test_detect_sensitive_findings_secrets_and_paths(self) -> None:
        samples = [
            ("sk-abcdefghijklmnopqrstuvwxyz1234", "secret"),
            ("ghp_1234567890abcdefghijklmnopqrst", "secret"),
            ("-----BEGIN RSA PRIVATE KEY-----", "secret"),
            ("Bearer abcdefghijklmnopqrstuvwxyz0123", "secret"),
            ("api_key=super_secret_value_123", "secret"),
            ('"password": "super_secret_value_123"', "secret"),
            ("/home/alice/project/file.py", "local_path"),
            ("/home/alice", "local_path"),
            ("/Users/bob/work/app.ts", "local_path"),
            (r"C:\Users\carol\repo\main.py", "local_path"),
            (r"c:\users\carol\secret", "local_path"),
            ("aiza" + "x" * 32, "secret"),
        ]
        for text, expected_severity in samples:
            with self.subTest(text=text):
                findings = detect_sensitive_findings({"content": text})
                self.assertTrue(any(f.severity == expected_severity for f in findings))
                for f in findings:
                    self.assertNotIn(text, f.snippet)

        self.assertEqual(detect_sensitive_findings({"content": "通常の設計メモです。"}), [])

    def test_search_plan_and_escaping(self) -> None:
        self.assertEqual(build_search_plan("   "), ("none", []))
        self.assertEqual(build_search_plan("境界"), ("like", ["境界"]))
        self.assertEqual(build_search_plan("境界チェック"), ("fts", ["境界チェック"]))
        self.assertEqual(build_search_plan("boundary 境界"), ("like", ["boundary", "境界"]))

        self.assertEqual(format_fts_query(['foo"bar', "baz"]), '"foo""bar" AND "baz"')
        self.assertEqual(escape_like_pattern(r"100%_a\b"), r"%100\%\_a\\b%")

    def test_export_import_roundtrip_and_merge_decisions(self) -> None:
        record = _sample_record()
        line = serialize_export_line(record)
        parsed_json = json.loads(line)
        self.assertNotIn("hit_count", parsed_json)
        self.assertNotIn("last_accessed_at", parsed_json)
        self.assertEqual(parsed_json["schema_version"], 1)

        incoming = parse_import_line(line, 1)
        self.assertEqual(plan_import_merge(None, incoming, "strict").action, "insert")
        self.assertEqual(plan_import_merge(record, incoming, "strict").action, "skip_same")

        newer = dict(incoming, content="更新後", updated_at="2026-12-02T10:00:00+00:00")
        self.assertEqual(plan_import_merge(record, newer, "strict").action, "update_incoming")
        self.assertEqual(plan_import_merge(record, newer, "skip").action, "conflict")
        self.assertEqual(plan_import_merge(record, newer, "overwrite").action, "update_incoming")

        older = dict(incoming, content="古い内容", updated_at="2026-11-30T10:00:00+00:00")
        self.assertEqual(plan_import_merge(record, older, "strict").action, "keep_existing")
        self.assertEqual(plan_import_merge(record, older, "overwrite").action, "update_incoming")

        same_ts = dict(incoming, content="同時刻の別内容")
        self.assertEqual(plan_import_merge(record, same_ts, "strict").action, "conflict")

        # Timezone-aware UTC comparison: 10:00+09:00 (01:00Z) is older than 10:00+00:00 (10:00Z)
        jst_older = dict(incoming, content="古いJST", updated_at="2026-12-01T10:00:00+09:00")
        self.assertEqual(plan_import_merge(record, jst_older, "strict").action, "keep_existing")

        jst_newer = dict(incoming, content="新しいJST", updated_at="2026-12-01T20:00:00+09:00")
        self.assertEqual(plan_import_merge(record, jst_newer, "strict").action, "update_incoming")

        # Invalid timestamps and self-referencing superseded_by are rejected
        bad_ts_obj = json.loads(line)
        bad_ts_obj["updated_at"] = "zzzz"
        with self.assertRaises(MemoryValidationError):
            parse_import_line(json.dumps(bad_ts_obj), 1)

        naive_ts_obj = json.loads(line)
        naive_ts_obj["updated_at"] = "2026-12-01T10:00:00"
        with self.assertRaises(MemoryValidationError):
            parse_import_line(json.dumps(naive_ts_obj), 1)

        self_ref_obj = json.loads(line)
        self_ref_obj["superseded_by"] = self_ref_obj["id"]
        with self.assertRaises(MemoryValidationError):
            parse_import_line(json.dumps(self_ref_obj), 1)

    def test_render_memory_index_omits_body_and_seconds(self) -> None:
        active = _sample_record(content="本文のみの秘密フレーズXYZ")
        archived = _sample_record(
            id="01940000-0000-7000-8000-000000000002",
            status="archived",
            title="アーカイブ済み項目",
        )
        rendered = render_memory_index([active, archived], generated_date="2026-12-30")
        self.assertIn("2026-12-30", rendered)
        self.assertNotIn("2026-12-30T", rendered)
        self.assertIn("境界チェック抜けに注意", rendered)
        self.assertNotIn("本文のみの秘密フレーズXYZ", rendered)
        self.assertNotIn("アーカイブ済み項目", rendered)
        self.assertIn("--mode goldfish", rendered)

        rendered_sync = render_memory_index(
            [active],
            generated_date="2026-12-30",
            sync_jsonl_display="~/dotfiles/memory.jsonl",
            sync_remote_url="https://github.com/example/dotfiles.git",
        )
        self.assertIn("## Sync & Migration", rendered_sync)
        self.assertIn("https://github.com/example/dotfiles.git", rendered_sync)
        self.assertIn("~/dotfiles/memory.jsonl", rendered_sync)
        self.assertIn("import --input ~/dotfiles/memory.jsonl --dry-run", rendered_sync)

        rendered_spaces = render_memory_index(
            [active],
            generated_date="2026-12-30",
            sync_jsonl_display="~/My Drive/memory.jsonl",
        )
        self.assertIn('import --input "$HOME/My Drive/memory.jsonl" --dry-run', rendered_spaces)

    def test_sanitize_remote_url_and_display_path(self) -> None:
        self.assertEqual(
            sanitize_remote_url("https://user:ghp_secret123@github.com/org/repo.git"),
            "https://github.com/org/repo.git",
        )
        self.assertEqual(
            sanitize_remote_url("https://token_only@github.com:8443/org/repo.git"),
            "https://github.com:8443/org/repo.git",
        )
        self.assertEqual(
            sanitize_remote_url("git@github.com:org/repo.git"),
            "git@github.com:org/repo.git",
        )
        self.assertEqual(
            sanitize_remote_url("ssh://git:secret@github.com:22/org/repo.git"),
            "ssh://git@github.com:22/org/repo.git",
        )
        self.assertEqual(
            sanitize_remote_url("ssh://git@github.com/org/repo.git"),
            "ssh://git@github.com/org/repo.git",
        )
        with self.assertRaises(MemoryValidationError):
            sanitize_remote_url("https://github.com/org/repo.git\nevil")
        with self.assertRaises(MemoryValidationError):
            sanitize_remote_url("   ")

        # Query, fragment, SCP password, encoded SSH user:pass, empty host, invalid port
        self.assertEqual(
            sanitize_remote_url("https://example.com/user/repo.git?token=ghp_secret#frag"),
            "https://example.com/user/repo.git",
        )
        self.assertEqual(
            sanitize_remote_url("git:secret_pass@github.com:org/repo.git"),
            "git@github.com:org/repo.git",
        )
        self.assertEqual(
            sanitize_remote_url("ssh://git%3Asecret@github.com/org/repo.git"),
            "ssh://git@github.com/org/repo.git",
        )
        for bad_url in (
            "https://user:secret@:8080/repo.git",
            "https://user:secret@example.com:invalidport/repo.git",
            "https://user:secret@example.com:65536/repo.git",
            "https://user:secret@[::1/repo.git",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(MemoryValidationError):
                    sanitize_remote_url(bad_url)

        self.assertEqual(format_display_path("/home/alice/dotfiles/m.jsonl", "/home/alice"), "~/dotfiles/m.jsonl")
        self.assertEqual(format_display_path("/home/alice", "/home/alice"), "~")
        self.assertEqual(format_display_path("/opt/shared/m.jsonl", "/home/alice"), "/opt/shared/m.jsonl")

    def test_compute_sync_diff_all_states(self) -> None:
        base = _sample_record(id="id-1", updated_at="2026-12-10T10:00:00+00:00")
        db_only = _sample_record(id="id-2")
        db_newer = _sample_record(id="id-3", content="new", updated_at="2026-12-11T10:00:00+00:00")
        jsonl_newer = _sample_record(id="id-4", content="old", updated_at="2026-12-10T10:00:00+00:00")
        conflict = _sample_record(id="id-5", content="db", updated_at="2026-12-10T10:00:00+00:00")

        base_row = parse_import_line(serialize_export_line(base), 1)
        jsonl_only_row = parse_import_line(serialize_export_line(_sample_record(id="id-6")), 2)
        db_newer_row = parse_import_line(
            serialize_export_line(
                _sample_record(id="id-3", content="old", updated_at="2026-12-11T10:00:00+09:00")
            ),
            3,
        )  # 10:00+09:00 (01:00Z) < 10:00Z
        jsonl_newer_row = parse_import_line(
            serialize_export_line(
                _sample_record(id="id-4", content="new", updated_at="2026-12-10T20:00:00+09:00")
            ),
            4,
        )  # 20:00+09:00 (11:00Z) > 10:00Z
        conflict_row = parse_import_line(
            serialize_export_line(
                _sample_record(id="id-5", content="other", updated_at="2026-12-10T19:00:00+09:00")
            ),
            5,
        )  # same UTC instant (10:00Z)

        status = compute_sync_diff(
            [base, db_only, db_newer, jsonl_newer, conflict],
            [base_row, jsonl_only_row, db_newer_row, jsonl_newer_row, conflict_row],
            jsonl_exists=True,
            export_blocker_ids=["id-2"],
        )
        self.assertFalse(status.is_in_sync)
        self.assertEqual(status.in_sync_count, 1)
        self.assertEqual(status.db_only_ids, ("id-2",))
        self.assertEqual(status.jsonl_only_ids, ("id-6",))
        self.assertEqual(status.db_newer_ids, ("id-3",))
        self.assertEqual(status.jsonl_newer_ids, ("id-4",))
        self.assertEqual(status.conflict_ids, ("id-5",))
        self.assertEqual(status.export_blocker_ids, ("id-2",))

        missing = compute_sync_diff([base], [], jsonl_exists=False)
        self.assertFalse(missing.is_in_sync)
        self.assertEqual(missing.db_only_ids, ("id-1",))

        # Equivalent UTC instant formatting ('Z' vs '+00:00') in created_at/updated_at stays in_sync
        z_row = parse_import_line(
            serialize_export_line(
                _sample_record(
                    id="id-1",
                    created_at="2026-12-01T10:00:00Z",
                    updated_at="2026-12-10T10:00:00Z",
                )
            ),
            1,
        )
        z_status = compute_sync_diff([base], [z_row], jsonl_exists=True)
        self.assertTrue(z_status.is_in_sync)
        self.assertEqual(z_status.in_sync_count, 1)

        # Duplicate IDs are rejected even when calling compute_sync_diff directly
        with self.assertRaises(MemoryValidationError):
            compute_sync_diff([base, base], [], jsonl_exists=True)
        with self.assertRaises(MemoryValidationError):
            compute_sync_diff([], [base_row, base_row], jsonl_exists=True)


class MemoryStoreIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "memory.sqlite"
        self.store = MemoryStore(self.db_path)
        self.store.init_schema()

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_init_schema_sets_user_version_and_wal(self) -> None:
        with self.store._conn as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(version, 1)
        self.assertEqual(mode.lower(), "wal")

    def test_add_search_japanese_sqli_and_tag_exact_match(self) -> None:
        rec, warnings = self.store.add_memory(
            owner="reika",
            from_persona="sayo",
            scope="project:demo",
            kind="pitfall",
            title="境界チェック抜け",
            content="空配列入力をそのまま参照すると落ちる。",
            tags=("boundary", "sql"),
            evidence="src/core.py:42",
        )
        self.assertEqual(warnings, [])
        self.assertEqual(rec.from_persona, "sayo")

        # 2-char Japanese query uses LIKE fallback
        hits_short = self.store.search_memories("境界", persona="reika")
        self.assertEqual([r.id for r in hits_short], [rec.id])

        # 3+ char Japanese query uses FTS5 trigram
        hits_fts = self.store.search_memories("境界チェック", persona="reika")
        self.assertEqual([r.id for r in hits_fts], [rec.id])

        # SQLi-like payload must be treated safely as literal text
        hits_sqli = self.store.search_memories("' OR '1'='1", persona="reika")
        self.assertEqual(hits_sqli, [])

        # Tag exact match prevents substring false positive ("sql" != "sqlite")
        self.assertEqual(len(self.store.search_memories("", persona="reika", tag="sql")), 1)
        self.assertEqual(self.store.search_memories("", persona="reika", tag="sq"), [])

        # FTS5 operator/special-char queries (all tokens >= 3 chars) execute safely
        for fts_q in ('foo AND bar', 'title:foo', 'a"b', 'foo*bar', '(boundary)', '🚀🎉✨'):
            with self.subTest(fts_q=fts_q):
                self.assertEqual(self.store.search_memories(fts_q, persona="reika", touch=False), [])

        # LIKE wildcard characters (%, _, \) match literally
        wild, _ = self.store.add_memory(
            owner="reika", from_persona="user", scope="global", kind="fact",
            title="進捗100%_a\\bメモ", content="特殊記号の検証。",
        )
        plain, _ = self.store.add_memory(
            owner="reika", from_persona="user", scope="global", kind="fact",
            title="進捗1000Xabメモ", content="別レコード。",
        )
        self.assertEqual([r.id for r in self.store.search_memories("%_", persona="reika", touch=False)], [wild.id])
        self.assertNotIn(plain.id, [r.id for r in self.store.search_memories("\\b", persona="reika", touch=False)])

        # Hit count incremented across searches
        refreshed = self.store.get_memory(rec.id)
        self.assertGreaterEqual(refreshed.hit_count, 3)

        # Raw tag secret detection blocks before lowercasing
        with self.assertRaises(SensitiveDataError):
            self.store.add_memory(
                owner="shared", scope="global", kind="fact",
                title="tag secret", content="ok", tags=("AIza" + "B" * 32,),
            )

    def test_retrieval_isolation_modes(self) -> None:
        shared_pitfall, _ = self.store.add_memory(
            owner="shared", from_persona="sayo", scope="global", kind="pitfall",
            title="共有の地雷", content="NULバイトを拒否すること。",
        )
        shared_decision, _ = self.store.add_memory(
            owner="shared", from_persona="ageha", scope="global", kind="decision",
            title="共有の決定", content="SQLite FTS5を使う。",
        )
        shared_obs, _ = self.store.add_memory(
            owner="shared", from_persona="user", scope="global", kind="observation",
            title="共有の観察", content="作業中の仮メモ。",
        )
        shared_fact, _ = self.store.add_memory(
            owner="shared", from_persona="nayuta", scope="global", kind="fact",
            title="古い事実", content="以前の構成情報。",
        )
        reika_note, _ = self.store.add_memory(
            owner="reika", from_persona="sayo", scope="global", kind="pitfall",
            title="レイカ個人教訓", content="モックを最小限にする。",
        )
        nayuta_note, _ = self.store.add_memory(
            owner="nayuta", from_persona="user", scope="global", kind="pitfall",
            title="ナユタ個人教訓", content="計測条件を固定する。",
        )

        # Goldfish review: shared + (pitfall, decision) only (even if kind="fact" is requested)
        goldfish_ids = {r.id for r in self.store.search_memories("", persona="sayo", mode="goldfish", touch=False)}
        self.assertEqual(goldfish_ids, {shared_pitfall.id, shared_decision.id})
        self.assertEqual(
            self.store.search_memories("", persona="sayo", mode="goldfish", kind="fact", touch=False),
            [],
        )

        # Research mode: (shared, nayuta) + (preference, pitfall) only (even if kind="fact" is requested)
        research_ids = {r.id for r in self.store.search_memories("", persona="nayuta", mode="research", touch=False)}
        self.assertEqual(research_ids, {shared_pitfall.id, nayuta_note.id})
        self.assertEqual(
            self.store.search_memories("", persona="nayuta", mode="research", kind="fact", touch=False),
            [],
        )
        self.assertNotIn(shared_fact.id, research_ids)
        self.assertNotIn(shared_obs.id, research_ids)
        self.assertNotIn(reika_note.id, research_ids)

        # Normal mode for Reika: shared + reika
        reika_ids = {r.id for r in self.store.search_memories("", persona="reika", mode="normal", touch=False)}
        self.assertIn(reika_note.id, reika_ids)
        self.assertNotIn(nayuta_note.id, reika_ids)

    def test_supersede_and_archive(self) -> None:
        old, _ = self.store.add_memory(
            owner="shared", from_persona="ageha", scope="global", kind="decision",
            title="旧方針", content="旧ルール",
        )
        new, _ = self.store.supersede_memory(
            old_id=old.id,
            title="新方針",
            content="新ルール",
        )
        old_after = self.store.get_memory(old.id)
        self.assertEqual(old_after.status, "superseded")
        self.assertEqual(old_after.superseded_by, new.id)

        # Re-superseding an already superseded record is rejected
        with self.assertRaises(MemoryValidationError):
            self.store.supersede_memory(old_id=old.id, title="二重置換", content="禁止")

        active_ids = [r.id for r in self.store.search_memories("", mode="all", touch=False)]
        self.assertEqual(active_ids, [new.id])

        archived = self.store.archive_memory(new.id)
        self.assertEqual(archived.status, "archived")
        self.assertEqual(self.store.search_memories("", mode="all", touch=False), [])

        # Superseding an archived record is rejected
        with self.assertRaises(MemoryValidationError):
            self.store.supersede_memory(old_id=new.id, title="再置換", content="禁止")

        with self.assertRaises(MemoryNotFoundError):
            self.store.archive_memory("nonexistent-id")

    def test_export_blocks_sensitive_and_local_path_without_writing(self) -> None:
        rec, warnings = self.store.add_memory(
            owner="shared", from_persona="user", scope="global", kind="fact",
            title="パス付きメモ", content="設定は /home/minamo/secret.conf を参照。",
        )
        self.assertTrue(any(w.severity == "local_path" for w in warnings))
        out_path = Path(self.tmpdir.name) / "export.jsonl"
        with self.assertRaises(SensitiveDataError):
            self.store.export_jsonl(out_path)
        self.assertFalse(out_path.exists())

        # Forced export succeeds and is deterministic
        text, count, _ = self.store.export_jsonl(out_path, force=True)
        self.assertEqual(count, 1)
        self.assertTrue(out_path.exists())
        self.assertIn(rec.id, text)

    def test_import_idempotent_forward_fk_dry_run_and_rollback(self) -> None:
        old, _ = self.store.add_memory(
            owner="shared", from_persona="ageha", scope="project:a", kind="decision",
            title="旧決定", content="旧内容",
        )
        new, _ = self.store.supersede_memory(
            old_id=old.id,
            title="新決定",
            content="新内容",
        )
        exported, count, _ = self.store.export_jsonl(None, include_archived=True)
        self.assertEqual(count, 2)
        lines = exported.splitlines()

        other_path = Path(self.tmpdir.name) / "other.sqlite"
        with MemoryStore(other_path) as other:
            other.init_schema()
            dry_summary = other.import_jsonl(lines, dry_run=True)
            self.assertEqual(dry_summary.inserted, 2)
            self.assertEqual(other.list_memories(status="all"), [])

            summary1 = other.import_jsonl(lines)
            self.assertEqual(summary1.inserted, 2)
            self.assertEqual(other.get_memory(old.id).superseded_by, new.id)
            self.assertEqual(len(other.search_memories("新内容", mode="all")), 1)

            summary2 = other.import_jsonl(lines)
            self.assertEqual(summary2.skipped, 2)
            self.assertEqual(summary2.inserted, 0)

            # Conflict on same updated_at with different content
            conflict_obj = json.loads(lines[1])
            conflict_obj["content"] = "競合する別内容"
            conflict_line = json.dumps(conflict_obj, ensure_ascii=False)
            c_summary = other.import_jsonl([conflict_line], strategy="strict")
            self.assertEqual(c_summary.conflicts, 1)
            self.assertEqual(other.get_memory(new.id).content, "新内容")

            # Invalid line rolls back / writes nothing
            broken_line = '{"schema_version": 999}'
            with self.assertRaises(MemoryValidationError):
                other.import_jsonl([broken_line])

            # Empty input still validates strategy
            with self.assertRaises(MemoryValidationError):
                other.import_jsonl([], strategy="invalid")

            # Duplicate IDs inside a single import batch are rejected
            with self.assertRaises(MemoryValidationError):
                other.import_jsonl([lines[0], lines[0]])

            # Missing superseded_by fails even in dry_run and does not leave partial rows
            dangling = json.loads(lines[0])
            dangling["id"] = "01940000-0000-7000-8000-00000000ffff"
            dangling["superseded_by"] = "01940000-0000-7000-8000-00000000eeee"
            with self.assertRaises(MemoryValidationError):
                other.import_jsonl([json.dumps(dangling)], dry_run=True)
            with self.assertRaises(MemoryValidationError):
                other.import_jsonl([json.dumps(dangling)], dry_run=False)
            with self.assertRaises(MemoryNotFoundError):
                other.get_memory("01940000-0000-7000-8000-00000000ffff")

        # Default export (include_archived=False) still includes archived superseded_by target
        self.store.archive_memory(new.id)
        closure_text, closure_count, _ = self.store.export_jsonl(None, include_archived=False)
        self.assertEqual(closure_count, 2)
        with MemoryStore(Path(self.tmpdir.name) / "closure.sqlite") as closure_db:
            closure_db.init_schema()
            c_res = closure_db.import_jsonl(closure_text.splitlines())
            self.assertEqual(c_res.inserted, 2)
            self.assertEqual(closure_db.get_memory(old.id).superseded_by, new.id)

    def test_sync_status_and_detect_remote_url(self) -> None:
        rec, _ = self.store.add_memory(
            owner="shared", from_persona="user", scope="global", kind="decision",
            title="同期テスト", content="差分検知を確認する。",
        )
        mirror = Path(self.tmpdir.name) / "dotfiles" / "memory.jsonl"
        st_missing = self.store.sync_status(mirror)
        self.assertFalse(st_missing.jsonl_exists)
        self.assertEqual(st_missing.db_only_ids, (rec.id,))

        self.store.export_jsonl(mirror)
        st_ok = self.store.sync_status(mirror)
        self.assertTrue(st_ok.is_in_sync)
        self.assertEqual(st_ok.in_sync_count, 1)

        # Record containing local path appears in export_blocker_ids
        blocker, _ = self.store.add_memory(
            owner="shared", from_persona="user", scope="global", kind="fact",
            title="パス付き", content="詳細は /home/alice/note.txt",
        )
        st_blk = self.store.sync_status(mirror)
        self.assertFalse(st_blk.is_in_sync)
        self.assertEqual(st_blk.db_only_ids, (blocker.id,))
        self.assertEqual(st_blk.export_blocker_ids, (blocker.id,))

        # detect_remote_url strips HTTPS credentials
        repo_dir = Path(self.tmpdir.name) / "repo"
        repo_dir.mkdir()
        subprocess.run(["git", "init", str(repo_dir)], check=True, capture_output=True)
        subprocess.run(
            [
                "git", "-C", str(repo_dir), "remote", "add", "origin",
                "https://alice:ghp_supersecret@example.com/alice/dotfiles.git",
            ],
            check=True,
            capture_output=True,
        )
        self.assertEqual(
            detect_remote_url(repo_dir / "nested" / "memory.jsonl"),
            "https://example.com/alice/dotfiles.git",
        )

        # Archive the path-containing blocker before testing exclude_scopes closure guard
        self.store.archive_memory(blocker.id)

        # exclude_scopes must not leak excluded superseded_by targets via closure
        pub_rec, _ = self.store.add_memory(
            owner="shared", scope="global", kind="decision",
            title="公開方針", content="旧公開メモ。",
        )
        priv_rec, _ = self.store.supersede_memory(
            old_id=pub_rec.id,
            scope="project:private_work",
            title="社外秘方針",
            content="絶対にミラーへ出さない内容。",
        )
        ex_text, _, _ = self.store.export_jsonl(None, exclude_scopes=("project:private_work",))
        self.assertNotIn(priv_rec.id, ex_text)
        self.assertNotIn("絶対にミラーへ出さない内容", ex_text)
        pub_exported = [json.loads(line) for line in ex_text.splitlines() if pub_rec.id in line][0]
        self.assertIsNone(pub_exported["superseded_by"])

        # Filtered sync_status applies the same scope/owner boundary to JSONL rows
        full_mirror = Path(self.tmpdir.name) / "full.jsonl"
        self.store.export_jsonl(full_mirror)
        scoped_status = self.store.sync_status(full_mirror, scope="global")
        self.assertTrue(scoped_status.is_in_sync)
        self.assertEqual(scoped_status.jsonl_only_ids, ())

        # Symlink target is preserved by atomic write
        real_target = Path(self.tmpdir.name) / "real_mirror.jsonl"
        link_path = Path(self.tmpdir.name) / "link_mirror.jsonl"
        real_target.write_text("", encoding="utf-8")
        link_path.symlink_to(real_target)
        self.store.export_jsonl(link_path, scope="global")
        self.assertTrue(link_path.is_symlink())
        self.assertIn(pub_rec.id, real_target.read_text(encoding="utf-8"))


class MemoryCliE2ETests(unittest.TestCase):
    def _run_cli(
        self,
        db_path: Path,
        *args: str,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cli_path = SCRIPTS_DIR / "memory_cli.py"
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(cli_path), "--db", str(db_path), *args],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def test_cli_lifecycle_and_sensitive_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db1 = Path(tmp) / "db1.sqlite"
            db2 = Path(tmp) / "db2.sqlite"
            export_file = Path(tmp) / "out.jsonl"

            self.assertEqual(self._run_cli(db1, "init").returncode, 0)

            add_res = self._run_cli(
                db1,
                "add",
                "--owner", "reika",
                "--from-persona", "sayo",
                "--scope", "project:sample",
                "--kind", "pitfall",
                "--title", "例外を握りつぶさない",
                "--content", "空catchを使わず明示的に返す。",
                "--tags", "error,review",
            )
            self.assertEqual(add_res.returncode, 0, msg=add_res.stderr)

            search_res = self._run_cli(
                db1,
                "search",
                "例外",
                "--persona", "reika",
                "--json",
            )
            self.assertEqual(search_res.returncode, 0, msg=search_res.stderr)
            payload = json.loads(search_res.stdout)
            self.assertEqual(len(payload), 1)
            self.assertEqual(payload[0]["from_persona"], "sayo")

            idx_res = self._run_cli(db1, "render-index")
            self.assertEqual(idx_res.returncode, 0, msg=idx_res.stderr)
            self.assertIn("例外を握りつぶさない", idx_res.stdout)

            exp_res = self._run_cli(db1, "export", "--output", str(export_file))
            self.assertEqual(exp_res.returncode, 0, msg=exp_res.stderr)
            self.assertTrue(export_file.exists())

            imp_res = self._run_cli(db2, "import", "--input", str(export_file))
            self.assertEqual(imp_res.returncode, 0, msg=imp_res.stderr)
            search2 = self._run_cli(db2, "search", "握りつぶさない", "--persona", "reika", "--json")
            self.assertEqual(len(json.loads(search2.stdout)), 1)

            secret_res = self._run_cli(
                db1,
                "add",
                "--owner", "shared",
                "--scope", "global",
                "--kind", "fact",
                "--title", "秘密鍵メモ",
                "--content", "sk-abcdefghijklmnopqrstuvwxyz1234",
            )
            self.assertEqual(secret_res.returncode, 2)

            # --dry-run must not write --conflicts-out file
            conflict_obj = json.loads(export_file.read_text(encoding="utf-8").splitlines()[0])
            conflict_obj["content"] = "競合テスト内容"
            conflict_in = Path(tmp) / "conflict_in.jsonl"
            conflict_out = Path(tmp) / "conflict_out.jsonl"
            conflict_in.write_text(json.dumps(conflict_obj, ensure_ascii=False) + "\n", encoding="utf-8")
            dry_res = self._run_cli(
                db2, "import", "--input", str(conflict_in),
                "--strategy", "strict", "--dry-run", "--conflicts-out", str(conflict_out),
            )
            self.assertEqual(dry_res.returncode, 0, msg=dry_res.stderr)
            self.assertIn("conflicts=1", dry_res.stdout)
            self.assertFalse(conflict_out.exists())

    def test_cli_auto_mirror_sync_status_and_remote_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_dir = tmp_path / "dotfiles"
            repo_dir.mkdir()
            subprocess.run(["git", "init", str(repo_dir)], check=True, capture_output=True)
            subprocess.run(
                [
                    "git", "-C", str(repo_dir), "remote", "add", "origin",
                    "https://user:secret_tok@example.com/user/dotfiles.git",
                ],
                check=True,
                capture_output=True,
            )
            db_path = tmp_path / "mem.sqlite"
            mirror_path = repo_dir / "memory.jsonl"
            env = {"AGY_MEMORY_SYNC_JSONL": str(mirror_path)}

            self.assertEqual(self._run_cli(db_path, "init", extra_env=env).returncode, 0)

            # add auto-mirrors without polluting --json stdout
            add_res = self._run_cli(
                db_path,
                "add",
                "--owner", "shared",
                "--scope", "global",
                "--kind", "decision",
                "--title", "自動ミラー",
                "--content", "更新時に自動でJSONLへ書き出す。",
                "--json",
                extra_env=env,
            )
            self.assertEqual(add_res.returncode, 0, msg=add_res.stderr)
            created_id = json.loads(add_res.stdout)[0]["id"]
            self.assertTrue(mirror_path.exists())
            self.assertIn("synced:", add_res.stderr)

            # sync-status --check returns 0 and exposes sanitized remote URL
            ok_status = self._run_cli(db_path, "sync-status", "--check", "--json", extra_env=env)
            self.assertEqual(ok_status.returncode, 0, msg=ok_status.stderr)
            ok_payload = json.loads(ok_status.stdout)
            self.assertEqual(ok_payload["status"], "in_sync")
            self.assertEqual(ok_payload["sync_remote"], "https://example.com/user/dotfiles.git")

            # render-index includes Sync Remote section
            idx_res = self._run_cli(db_path, "render-index", extra_env=env)
            self.assertEqual(idx_res.returncode, 0, msg=idx_res.stderr)
            self.assertIn("https://example.com/user/dotfiles.git", idx_res.stdout)

            # --no-sync skips mirror update and sync-status --check exits 3
            no_sync_res = self._run_cli(
                db_path,
                "add",
                "--owner", "shared",
                "--scope", "global",
                "--kind", "fact",
                "--title", "未同期テスト",
                "--content", "手動確認用レコード。",
                "--no-sync",
                extra_env=env,
            )
            self.assertEqual(no_sync_res.returncode, 0, msg=no_sync_res.stderr)
            out_status = self._run_cli(db_path, "sync-status", "--check", extra_env=env)
            self.assertEqual(out_status.returncode, 3)
            self.assertIn("out_of_sync", out_status.stdout)

            # supersede and archive trigger mirror sync
            sup_res = self._run_cli(
                db_path, "supersede", created_id,
                "--title", "自動ミラーv2", "--content", "更新済み。",
                extra_env=env,
            )
            self.assertEqual(sup_res.returncode, 0, msg=sup_res.stderr)
            self.assertEqual(self._run_cli(db_path, "sync-status", "--check", extra_env=env).returncode, 0)

            # Local path triggers auto-mirror skip warning while DB write succeeds (exit 0)
            warn_res = self._run_cli(
                db_path,
                "add",
                "--owner", "shared",
                "--scope", "global",
                "--kind", "fact",
                "--title", "パス含有",
                "--content", "パスは /home/bob/local.cfg を参照。",
                extra_env=env,
            )
            self.assertEqual(warn_res.returncode, 0, msg=warn_res.stderr)
            self.assertIn("auto-mirror skipped", warn_res.stderr)
            blocker_status = self._run_cli(db_path, "sync-status", "--check", "--json", extra_env=env)
            self.assertEqual(blocker_status.returncode, 3)
            self.assertEqual(len(json.loads(blocker_status.stdout)["export_blocker_ids"]), 1)

            # Invalid AGY_MEMORY_SYNC_EXCLUDE_SCOPES skips mirror cleanly (exit 0 + valid JSON stdout)
            bad_env = {
                "AGY_MEMORY_SYNC_JSONL": str(mirror_path),
                "AGY_MEMORY_SYNC_EXCLUDE_SCOPES": "invalid scope",
            }
            bad_res = self._run_cli(
                db_path,
                "add",
                "--owner", "shared",
                "--scope", "global",
                "--kind", "fact",
                "--title", "環境変数ミス耐性",
                "--content", "DB保存は成功させる。",
                "--json",
                extra_env=bad_env,
            )
            self.assertEqual(bad_res.returncode, 0, msg=bad_res.stderr)
            self.assertIn("auto-mirror skipped", bad_res.stderr)
            self.assertEqual(len(json.loads(bad_res.stdout)), 1)


if __name__ == "__main__":
    unittest.main()
