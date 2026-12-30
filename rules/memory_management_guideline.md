# 長期記憶（SQLite）管理ガイドライン

基準日: 2026-12-30

本ガイドラインは、静的ルール（Markdown・Git/jj 管理）と動的長期記憶（ローカル SQLite + 軽量インデックス Markdown）を分離して運用するための規約を定めます。
設計背景やアーキテクチャ図は [`../docs/memory_architecture.md`](../docs/memory_architecture.md) を参照してください。

---

## 1. 役割分担と保存先

| 情報種別 | 保存形式 | Git 管理 | 用途 |
| :--- | :--- | :--- | :--- |
| 静的ルール・スキル・ペルソナ定義 | `rules/*.md`, `skills/*/SKILL.md` | 対象 | 人間がレビュー・編集する規約と役割分担 |
| プロジェクト準静的仕様・作業ログ | `LOCAL_CONTEXT.md`, `LOCAL_LOG.md` | 対象外 | 特定プロジェクトの設計概要と末尾追記ログ |
| 動的長期記憶（横断・キャラ別教訓） | `~/.local/share/ai-programming-practice/memory.sqlite`（`AGY_MEMORY_DB` で上書き可） | 対象外 | ユーザーの好み、設計決定、踏んだ地雷、検証済み教訓 |
| 同期用テキストミラー | 個人用プライベートリポ内の JSONL（`AGY_MEMORY_SYNC_JSONL`） | 個人リポ側で対象 | 差分可視化・バックアップ・別マシン移行 |
| 軽量インデックス | `MEMORY_INDEX.md`（自動生成） | 対象外 | 件数・上位タグ・重要見出し・同期先リモート URL |

---

## 2. 2スコープ設計と `from_persona`（指摘元教訓）

記憶レコードは `owner` と `from_persona` で管理します。

- `owner = 'shared'`（共有ホワイトボード）: 確定した設計決定、ユーザーの好み、プロジェクト共通の制約・地雷。全メンバーが参照します。
- `owner = 'ageha' | 'reika' | 'sayo' | 'kohaku' | 'nayuta'`（個人メモ帳）: 各キャラクターの職能目線での再発防止教訓や傾向。
- `from_persona`: その記憶の根拠となった指摘元（`user` または5キャラクターのいずれか）。例として、レビューで指摘された境界チェック抜けを `owner='reika'`, `from_persona='sayo'`, `kind='pitfall'` として記録することで、実装前に事実ベースの再発防止として参照できます。

口調や性格そのものを記憶で上書きしてはなりません。口調ルールは静的 Markdown（`rules/character_personas.md` / `rules/personas/<name>.md`）に固定します。

---

## 3. 書き込みゲート（保存してよいもの／禁止）

保存してよいもの:
- ユーザーから明示的に訂正・指定された好みや制約（`preference`）
- 確定した設計判断（`decision`）
- 実際に発生・指摘され検証済みの不具合パターンや再発防止策（`pitfall`）
- 環境やツールの確認済み事実（`fact`）

保存禁止:
- 未検証の仮説、途中の迷走ログ、実装側の言い訳
- API キー、アクセストークン、秘密鍵、パスワード等の秘密情報（CLI が終了コード `2` でブロック）
- マシン固有の絶対パス（`/home/<user>/...`, `/Users/<user>/...`, `C:\Users\<user>\...`）※ `export` / 自動ミラー時にデフォルトでブロック

---

## 4. 読み込み隔離モード（バイアス防止）

| モード | 対象 `owner` | 対象 `kind` | 用途 |
| :--- | :--- | :--- | :--- |
| `--mode normal` | `shared` + 指定 `--persona` | 全種類 | 通常の実装・設計・ドキュメント作業 |
| `--mode goldfish` | `shared` のみ | `pitfall`, `decision` | サヨの金魚レビュー。個人メモや `observation`・会話経緯を隔離 |
| `--mode research` | `shared`, `nayuta` | `preference`, `pitfall` | ナユタのコード探索。古い `fact` / `observation` による推測を遮断 |
| `--mode all` | 全員 | 全種類 | 保守・棚卸し・エクスポート確認用 |

---

## 5. 自動 JSONL ミラー・差分検知・別マシン移行ルール

SQLite 本体（`.sqlite`, `.sqlite-wal`, `.sqlite-shm`）はバイナリ衝突とロック破損を防ぐため Git 管理およびクラウド同期の対象にしません。共通基盤リポジトリではなく、個人用プライベートリポジトリ（dotfiles 等）に置いた JSONL ミラーを経由します。

### 5-1. 環境変数
| 環境変数 | 用途 |
| :--- | :--- |
| `AGY_MEMORY_DB` | ローカル SQLite DB パス（未指定時は `~/.local/share/ai-programming-practice/memory.sqlite`） |
| `AGY_MEMORY_SYNC_JSONL` | 自動ミラー先の JSONL ファイルパス（設定時、`add` / `supersede` / `archive` 後に原子的に自動書き出し） |
| `AGY_MEMORY_SYNC_EXCLUDE_SCOPES` | 自動ミラーから除外するスコープ（カンマ区切り、例: `project:private_work`） |
| `AGY_MEMORY_SYNC_REMOTE` | 同期先リポジトリのリモート URL（未指定時は JSONL 親ディレクトリの `git` / `jj` から自動検出し、認証情報を除去して表示） |

自動ミラー時の安全動作:
- 一時ファイル書き込み後に `os.replace` で原子的に置換します。
- 秘密情報またはローカルパスが検知された場合、DB 更新自体は維持したまま**ミラー書き込みのみスキップ**し、`stderr` に警告を出します（終了コードは `0`）。
- 1 回だけミラーを抑止したい場合は `--no-sync` を指定します。

### 5-2. 別マシン引っ越しチェックリスト
1. **移行元で未同期差分を確認する**（`AGY_MEMORY_SYNC_JSONL` 未設定時は `--jsonl <path/to/memory.jsonl>` を併用。未同期時は `--check` が終了コード `3` を返します）:
   ```bash
   python3 scripts/memory_cli.py sync-status --check
   ```
   - `export_blockers` が表示された場合は該当レコードを修正または除外します。
   - `sync_remote` に表示されたリモート URL（認証情報除去済み）を控えます。
2. **同期先リポジトリ（dotfiles 等）で差分を確認・コミット・push する**。
3. **移行先で同期先リポジトリを clone し、dry-run 後に取り込む**:
   ```bash
   python3 scripts/memory_cli.py init
   python3 scripts/memory_cli.py import --input <path/to/memory.jsonl> --dry-run
   python3 scripts/memory_cli.py import --input <path/to/memory.jsonl> --strategy strict --conflicts-out conflicts.jsonl
   python3 scripts/memory_cli.py render-index --output MEMORY_INDEX.md
   ```
   - `strict`（既定）: UTC 正規化した `updated_at` が新しい側を採用し、同一時刻かつ異内容の場合のみ競合として退避します。
   - `skip`: 既存レコードと内容が異なる場合はすべて競合として退避し、既存値を維持します。
   - `overwrite`: 取り込み側で強制上書きします。

---

## 6. 主要 CLI コマンド例

```bash
# DB 初期化
python3 scripts/memory_cli.py init

# レコード追加（指摘元付き教訓。AGY_MEMORY_SYNC_JSONL 設定時は自動でミラー更新）
python3 scripts/memory_cli.py add \
  --owner reika --from-persona sayo \
  --scope project:demo --kind pitfall \
  --title "境界チェック抜けに注意" \
  --content "空配列の入力で先頭要素へアクセスしないこと。" \
  --tags boundary,validation \
  --evidence "src/core.py:42"

# 自動ミラーを今回のみスキップ
python3 scripts/memory_cli.py add \
  --owner shared --scope global --kind fact \
  --title "一時メモ" --content "ローカル検証用。" --no-sync

# 検索（通常 / 金魚レビュー隔離 / 探索隔離）
python3 scripts/memory_cli.py search "境界" --persona reika --mode normal
python3 scripts/memory_cli.py search "境界" --persona sayo --mode goldfish
python3 scripts/memory_cli.py search "境界" --persona nayuta --mode research

# 既存レコードの原子的置換・アーカイブ
python3 scripts/memory_cli.py supersede <old_id> --title "新方針" --content "更新後の内容"
python3 scripts/memory_cli.py archive <memory_id>

# 同期差分・リモート URL 確認（未同期時は --check で終了コード 3）
python3 scripts/memory_cli.py sync-status --jsonl <path/to/memory.jsonl> --check
python3 scripts/memory_cli.py sync-status --jsonl <path/to/memory.jsonl> --json

# 手動書き出し（秘密情報・ローカルパス検知時はファイルを作らず終了コード 2）
python3 scripts/memory_cli.py export --exclude-scope project:private_work --output memory_export.jsonl

# 軽量インデックス生成（秒単位タイムスタンプなし・同期先リモート URL を記載可）
python3 scripts/memory_cli.py render-index --sync-jsonl <path/to/memory.jsonl> --output MEMORY_INDEX.md
```

---

## 7. 見直し期限とミラー整合の定期確認（検討事項）

- 現行スキーマには見直し期限（`review_at` 相当）が無く、古い `fact` / `preference` が高い `confidence` のまま残り続ける可能性がある。棚卸しの合図（件数・時期）と合わせて、`review_at` 相当の列追加を検討すること。追加するまでは、検索結果の `updated_at` が古いレコードは鵜呑みにせず再確認する。
- 自動ミラーは秘密情報・ローカルパス検知時に終了コード `0` のままスキップされるため、DB と JSONL が静かに乖離し得る。定期的に `sync-status --check` で整合を確認し、未同期（終了コード `3`）があれば原因レコードを修正または除外してからミラーを更新すること。
