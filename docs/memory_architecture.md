# 長期記憶＆ペルソナ2層アーキテクチャ設計

基準日: 2026-12-30  
対象読者: 本リポジトリの保守者および別マシンへ環境移行を行う利用者

本ドキュメントは、静的ルール（Markdown・Git/jj 管理）と動的長期記憶（ローカル SQLite + 同期用 JSONL ミラー + 軽量インデックス Markdown）を分離した設計背景、構成、同期・移行フローをまとめたものです。
日常の運用コマンドと規約は [`../rules/memory_management_guideline.md`](../rules/memory_management_guideline.md) を参照してください。

---

## 1. 背景と設計判断（不採用とした案を含む）

長期記憶とキャラクター設定の設計では、次の要件を同時に満たす必要がありました。

1. **Prefix Caching とコンテキスト分離**: 共通ルールは同一バイト列として先頭に固定し、個別キャラクターの規範や記憶による他ロールへの混濁を抑える。
2. **VCS 互換性と編集体験**: 人間がレビュー・編集する規約はテキストのまま `jj diff` / `git diff` で追跡できるようにする。
3. **記憶のライフサイクル管理**: 増え続ける教訓や設計判断は、上書き・置換履歴（`superseded_by`）・全文検索・バイアス隔離を構造化して扱う。
4. **別マシン移行時の漏れ防止**: SQLite 本体はバイナリで差分が見えにくいため、テキストミラーとリモート URL の可視化で更新漏れを防ぐ。

### 採用方針と不採用案

| 案 | 内容 | 判断 | 理由 |
| :--- | :--- | :--- | :--- |
| 設定ごと SQLite 正本化 | `rules/` や `skills/` も DB レコード化 | 不採用 | `jj diff` / PR レビューが困難になり、プラグイン自動発見・Prefix Caching・Markdown 編集体験が悪化するため |
| SQLite 本体を Git / クラウド同期 | `.sqlite` ファイルを直接同期 | 不採用 | バイナリ衝突と WAL（`-wal` / `-shm`）の破損リスクが高いため |
| 静的＝Markdown、動的＝SQLite＋JSONL ミラー | ルールは Markdown（2層分割）、記憶は SQLite、`add`/`supersede`/`archive` 後に決定的 JSONL へ自動書き出し | 採用 | VCS 差分・キャッシュ効率・構造化検索・別マシン移行の安全性を両立できるため |

---

## 2. 全体アーキテクチャ

```mermaid
flowchart LR
  subgraph Static["静的層 (Git/jj 管理 Markdown)"]
    Core["global_core.md (ホワイトボード層)"]
    Persona["rules/personas/<name>.md (個人ノート層)"]
    Skills["skills/*/SKILL.md"]
  end

  subgraph Local["ローカル記憶層 (Git 管理外)"]
    DB["memory.sqlite (WAL + FTS5 trigram)"]
    Index["MEMORY_INDEX.md (見出し・リモート URL)"]
  end

  subgraph Sync["個人用プライベートリポ (dotfiles 等)"]
    JSONL["memory.jsonl (決定的ソート済み)"]
    Remote["Git / jj Remote URL"]
  end

  CLI["scripts/memory_cli.py"]
  CLI -->|"add / supersede / archive"| DB
  CLI -->|"自動ミラー (原子的置換)"| JSONL
  CLI -->|"sync-status / export / import"| JSONL
  CLI -->|"render-index"| Index
  JSONL -->|"push / clone"| Remote
```

### コンポーネント構成
- [`scripts/memory_store/models.py`](../scripts/memory_store/models.py): データモデル（`MemoryRecord`, `SyncStatus` 等）・定数・例外定義
- [`scripts/memory_store/core.py`](../scripts/memory_store/core.py): 純粋関数層（I/O・時刻・乱数・subprocess なし）。UUIDv7 生成、入力検証、隔離ポリシー、秘密情報・ローカルパス検知、FTS/LIKE 切替、UTC タイムスタンプ比較、リモート URL サニタイズ、JSONL 直列化、`MEMORY_INDEX.md` 生成
- [`scripts/memory_store/db.py`](../scripts/memory_store/db.py): Imperative Shell 層。SQLite 永続化、2パス外部キー解決、閉包エクスポート、原子的ファイル置換、`git` / `jj` リモート URL 自動検出
- [`scripts/memory_cli.py`](../scripts/memory_cli.py): `argparse` ベースの実行可能 CLI
- [`tests/test_memory_store.py`](../tests/test_memory_store.py): 単体・統合・CLI E2E テスト
- [`tests/test_memory_store_fuzz.py`](../tests/test_memory_store_fuzz.py): ファズ・境界値・セキュリティ耐性テスト

---

## 3. 2スコープ設計・`from_persona`・隔離ポリシー

記憶レコードは「所有者（`owner`）」と「指摘元（`from_persona`）」を分離します。

- `owner = 'shared'`: 全メンバーが共有する確定判断・好み・地雷。
- `owner = '<character>'`: 担当キャラクターの職能視点における再発防止教訓。
- `from_persona`: 根拠となった指摘元（例: レビュー指摘を `owner='reika'`, `from_persona='sayo'`, `kind='pitfall'` として記録）。

| 検索モード | 対象 `owner` | 対象 `kind` | 意図 |
| :--- | :--- | :--- | :--- |
| `normal` | `shared` + 指定 `persona` | 全種類 | 通常の設計・実装・ドキュメント作業 |
| `goldfish` | `shared` のみ | `pitfall`, `decision` | サヨの独立レビュー時に、実装側の経緯や `observation` によるバイアスを遮断 |
| `research` | `shared`, `nayuta` | `preference`, `pitfall` | ナユタの調査時に、古い `fact` / `observation` に基づく推測を遮断 |
| `all` | 全員 | 全種類 | 棚卸し・保守用 |

---

## 4. データスキーマと日本語検索方式

`PRAGMA user_version = 1` でスキーマバージョンを管理し、以下のテーブルを持ちます。

- `memories`: `id`（UUIDv7 文字列・PK）、`owner`, `from_persona`, `scope`, `kind`, `title`, `content`, `tags`（JSON 配列）、`evidence`, `status`（`active` / `superseded` / `archived`）、`superseded_by`（自己参照 FK）、`confidence`, `hit_count`, `created_at`, `updated_at`, `last_accessed_at`
- `memories_fts`: FTS5 仮想テーブル（`tokenize='trigram'`）

SQLite の `trigram` トークナイザは 3 文字未満の検索語でヒットしないため、`build_search_plan` で以下のとおり切り替えます。
- 全トークンが 3 文字以上: FTS5 `MATCH`（各トークンを二重引用符エスケープして `AND` 結合）
- 1 つでも 3 文字未満のトークンを含む: `LIKE ... ESCAPE '\'` へフォールバック（`\`, `%`, `_` をリテラル化）

---

## 5. 別マシン同期・引っ越しフロー

```mermaid
sequenceDiagram
  participant User as 利用者
  participant CLI as memory_cli.py
  participant DB as memory.sqlite
  participant Dotfiles as memory.jsonl (dotfiles)
  participant Remote as Git/jj Remote

  User->>CLI: add / supersede / archive
  CLI->>DB: トランザクション更新
  CLI->>Dotfiles: 原子的 JSONL 自動書き出し (秘密検知時はスキップ警告)
  User->>CLI: sync-status --check
  CLI-->>User: 同期状態と remote URL (認証情報除去済み)
  User->>Dotfiles: diff 確認・commit・push
  Dotfiles->>Remote: 反映
  Note over Remote,User: 別マシンへの引っ越し時
  Remote->>Dotfiles: clone (remote URL は MEMORY_INDEX.md 等から確認)
  User->>CLI: import --input memory.jsonl --dry-run
  User->>CLI: import --input memory.jsonl --strategy strict
```

同期時の不変条件（Invariants）:
1. JSONL は `id` 昇順・キー昇順で出力し、`hit_count` / `last_accessed_at` などの揮発統計値は除外する。
2. `export` 時は `superseded_by` 参照閉包を自動で同梱し、`import` 時は 2 パス（Pass 1: `superseded_by=NULL` で upsert、Pass 2: 参照存在確認＋更新）で外部キー整合性を保証する。
3. タイムスタンプ比較はタイムゾーン必須 ISO-8601 を UTC `datetime` に正規化して行う。
4. リモート URL の表示・記録時は `sanitize_remote_url` により HTTPS/SSH のパスワードやアクセストークンを除去し、表示パスも `~/` に短縮する。
5. 自動ミラーで秘密情報やローカルパスが検知された場合は、DB 更新を妨げずミラー書き込みのみをスキップし、`sync-status` の `export_blockers` で気付けるようにする。

---

## 6. 既知の制限

- マルチプロセスによる高頻度な同時書き込みは WAL + `busy_timeout=5000` に依存しており、大規模並行利用を想定していません。
- `render_index_markdown` の集計対象は現在 `list_memories(status="active", limit=1000)` の上限内です。
- JSONL ミラーの自動 commit / push は行いません（意図しない情報流出を防ぐため、差分確認とコミットは利用者が実施します）。
- 現行スキーマ（`user_version = 1`）には見直し期限（`review_at` 相当）の列が未導入であり、古いレコードは `updated_at` を確認しつつ運用します（将来的な列追加を検討中）。
- 自動ミラーは秘密情報・ローカルパス検知時に終了コード `0` のままスキップされるため、DB と JSONL の静かな乖離を防ぐ目的で定期的に `sync-status --check` を実行する運用を前提としています。
