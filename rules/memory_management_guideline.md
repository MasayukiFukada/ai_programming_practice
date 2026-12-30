# 長期記憶（SQLite）管理ガイドライン

本ガイドラインは、静的ルール（Markdown・Git/jj 管理）と動的長期記憶（ローカル SQLite + 軽量インデックス Markdown）を分離して運用するための規約を定めます。

---

## 1. 役割分担と保存先

| 情報種別 | 保存形式 | Git 管理 | 用途 |
| :--- | :--- | :--- | :--- |
| 静的ルール・スキル・ペルソナ定義 | `rules/*.md`, `skills/*/SKILL.md` | 対象 | 人間がレビュー・編集する規約と役割分担 |
| プロジェクト準静的仕様・作業ログ | `LOCAL_CONTEXT.md`, `LOCAL_LOG.md` | 対象外 | 特定プロジェクトの設計概要と末尾追記ログ |
| 動的長期記憶（横断・キャラ別教訓） | `~/.local/share/ai-programming-practice/memory.sqlite`（`AGY_MEMORY_DB` で上書き可） | 対象外 | ユーザーの好み、設計決定、踏んだ地雷、検証済み教訓 |
| 軽量インデックス | `MEMORY_INDEX.md`（自動生成） | 対象外 | 件数・上位タグ・重要見出しのみ（本文・秒単位時刻なし） |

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
- マシン固有の絶対パス（`/home/<user>/...`, `/Users/<user>/...`, `C:\Users\<user>\...`）※ `export` 時にデフォルトでブロック

---

## 4. 読み込み隔離モード（バイアス防止）

| モード | 対象 `owner` | 対象 `kind` | 用途 |
| :--- | :--- | :--- | :--- |
| `--mode normal` | `shared` + 指定 `--persona` | 全種類 | 通常の実装・設計・ドキュメント作業 |
| `--mode goldfish` | `shared` のみ | `pitfall`, `decision` | サヨの金魚レビュー。個人メモや `observation`・会話経緯を隔離 |
| `--mode research` | `shared`, `nayuta` | `preference`, `pitfall` | ナユタのコード探索。古い `fact` / `observation` による推測を遮断 |
| `--mode all` | 全員 | 全種類 | 保守・棚卸し・エクスポート確認用 |

---

## 5. 別マシン移行・同期ルール

SQLite 本体（`.sqlite`, `.sqlite-wal`, `.sqlite-shm`）はバイナリ衝突とロック破損を防ぐため Git 管理しません。別マシンへの移行・バックアップは決定的ソート済み JSONL（`id` 昇順・キー昇順・`hit_count` / `last_accessed_at` 除外）を経由します。

1. 書き出し（秘密情報・ローカルパス検知時はファイルを作らず終了コード `2` で停止）:
   ```bash
   python3 scripts/memory_cli.py export --output memory_export.jsonl
   ```
   特定スコープの除外・指定も可能です:
   ```bash
   python3 scripts/memory_cli.py export --exclude-scope project:private_work --output memory_export.jsonl
   ```
2. 取り込み（冪等・2パス外部キー解決・競合退避）:
   ```bash
   python3 scripts/memory_cli.py import --input memory_export.jsonl --dry-run
   python3 scripts/memory_cli.py import --input memory_export.jsonl --strategy strict --conflicts-out conflicts.jsonl
   ```
   - `strict`（既定）: `updated_at` が新しい側を採用し、同一時刻かつ異内容の場合のみ競合として退避します。
   - `skip`: 既存レコードと内容が異なる場合はすべて競合として退避し、既存値を維持します。
   - `overwrite`: 取り込み側で強制上書きします。

---

## 6. 主要 CLI コマンド例

```bash
# DB 初期化
python3 scripts/memory_cli.py init

# レコード追加（指摘元付き教訓）
python3 scripts/memory_cli.py add \
  --owner reika --from-persona sayo \
  --scope project:demo --kind pitfall \
  --title "境界チェック抜けに注意" \
  --content "空配列の入力で先頭要素へアクセスしないこと。" \
  --tags boundary,validation \
  --evidence "src/core.py:42"

# 検索（通常 / 金魚レビュー隔離 / 探索隔離）
python3 scripts/memory_cli.py search "境界" --persona reika --mode normal
python3 scripts/memory_cli.py search "境界" --persona sayo --mode goldfish
python3 scripts/memory_cli.py search "境界" --persona nayuta --mode research

# 既存レコードの原子的置換・アーカイブ
python3 scripts/memory_cli.py supersede <old_id> --title "新方針" --content "更新後の内容"
python3 scripts/memory_cli.py archive <memory_id>

# 軽量インデックス生成（秒単位タイムスタンプなし）
python3 scripts/memory_cli.py render-index --output MEMORY_INDEX.md
```
