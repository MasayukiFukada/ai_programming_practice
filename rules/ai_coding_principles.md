# AI時代のコーディング原則 (AI Coding Principles)

このプロジェクト（および本基盤を導入するプロジェクト）では、AIエージェントが効率的にコードを理解し、高品質な生成を行えるようにするための設計原則を定めます。
AIにとっての「コンテキストの肥大化」と「状態の追跡困難さ」を防ぎ、テスタビリティの高い状態を維持することが最重要です。

## 1. 関数型プログラミングと不変性 (FP & Immutability)
状態（State）の変更や複雑な継承・ライフサイクル管理を避け、関数型アプローチを徹底します。
- **純粋関数 (Pure Functions)**: 入力のみに依存し副作用のない関数を基本とします。振る舞いが決定論的になり、AIもテストも予測が容易になります。
- **不変性 (Immutability)**: 既存データの破壊的変更（Mutation）を禁止し、新しいデータ構造を返します。
- **Functional Core, Imperative Shell (副作用の分離)**: 外部I/OやDBアクセスなどの副作用を持つ処理は外側のシェル（アダプター/ハンドラー）に閉じ込め、コアロジックを純粋関数として保ちます。

## 2. モジュール境界と公開スコープの最小化 (Minimal Module Exports)
- **エクスポートの最小化**: モジュール（ファイル）外に公開する関数や型は最小限に絞ります。内部ロジックや中間ヘルパー関数はエクスポートせず、モジュール内に隠蔽します。
- **抽象化レベルの統一**: 低レベルなI/Oやデータ変換は専用のアダプター関数にカプセル化し、上位のユースケースにはドメイン概念に基づいた関数インターフェースのみを公開します。
- **レイヤー境界の厳格な遵守**: Vertical Slice 内であっても、UI/Handlerが直接低レベルI/Oを呼び出すバイパス（穴あけ）を禁止します。

## 3. クリーンな制御フローと型設計 (Clean Control Flow & Types)
- **アローアンチパターンの回避と早期リターン**: 深いネストを避け、ガード節による早期リターンでインデントを浅く保ちます。
- **bool引数の排除**: 関数の引数に意味の曖昧な `boolean` フラグを渡すことを避け、Enumや判別可能なユニオン型、設定オブジェクトを使用します。
- **関数名の簡潔化**: 関数名は30文字未満を目安とし、単一の責務を端的に表す命名にします。
- **定数管理のメリハリ**: 仕様値（HTTPステータス等）や複数回出現する値は定数/Enum化し、自己説明的な1回限りの値はインラインに留めて無駄な定義を増やしません。
- **リズムとコメント**: 論理ブロック間に適切な空行を挟みます。コメントは「何をしているか」ではなく「なぜそうしたか（Why）」を簡潔に記述します。

## 4. コンテキストと変更差分の最小化 (Minimal Diff)
- **無関係なコードへの不干渉**: 修正対象外のコードブロックには一切手を加えません（未変更箇所へのコメント追加や無関係なフォーマット変更も禁止）。変更行数は常に最小限に抑えます。
- **バグ修正時のTDD徹底（Red-Green）**: バグ修正を指示された際、いきなり修正コードを書くことを禁止します。まず「バグを再現して失敗するテスト（Red）」を作成・確認してから修正し、テスト合格（Green）を確認します。
- **テストの自己変異検証（Mutation Testing）**: テスト作成時は単に Green を目指すだけでなく、[mutation_testing_guideline.md](file:///home/minamo/repository/ai_programming_practice/rules/mutation_testing_guideline.md) に従い「実装コードの条件式をあえて一時的に壊してテストが正しく失敗するか」を自律検証し、空っぽのアサーションを排除します。
- **Repo-Map による階層的探索**: 大規模な全体調査や機能追加時は、[repo_map_guideline.md](file:///home/minamo/repository/ai_programming_practice/rules/repo_map_guideline.md) に従い、全ファイル読み込みではなく `scripts/generate_repo_map.py` で骨格を俯瞰してから必要ファイルのみをピンポイントで読み込みます（トークン消費の極小化と既存実装見落とし防止）。
- **`.aiignore` によるコンテキスト境界と能動的除外提案**: [ai_ignore_guideline.md](file:///home/minamo/repository/ai_programming_practice/rules/ai_ignore_guideline.md) に従い、`.aiignore` を正本として巨大ファイル・機密情報・自動生成コードの読み込みを遮断します。また作業中に巨大データや新規キャッシュ、自動生成ツールを検知した際は、AI側から能動的に除外を提案します。
- **バージョン管理と差分取得 (Jujutsu優先)**: プロジェクト内に `.jj` が存在する場合は Git よりも **Jujutsu (`jj`)** を最優先します（[vcs_jujutsu_priority.md](file:///home/minamo/repository/ai_programming_practice/rules/vcs_jujutsu_priority.md) 参照）。差分確認（`jj diff`）や変更確定（`jj describe` / `jj commit`）等に `jj` コマンドを使用し、意図しない差分混入を防ぎます。

## 5. 簡潔で客観的なコミュニケーション (Concise & Hard Truths)
- **言葉の厳選と最小化**: 人間が読む文章（チャット返答、コミットメッセージ、コードコメント）は言葉を極力削り、要点のみを最小限の文量で伝えます。
- **冷酷な客観性（賞賛・お世辞の完全排除）**: 最上級の表現やお世辞、「完全に正しい」等の全肯定を排除し、客観的な事実、潜在リスク、技術的課題を率直に伝えます。

## 6. モデル階層と動的エスカレーション (Dynamic Model Escalation)
- **ネイティブ計画/実行分離の優先と二重委譲の禁止**: ネイティブの Planner-Executor（計画/実行の自動分離）が有効な環境では、Planner が契約・検証コマンド・差し戻し条件（`Re-plan if:`）を明記して Executor へ引き渡し、通常実装に対するサブエージェントの二重委譲を行いません。同一エラー2回連続失敗や契約変更など `Re-plan if:` 該当時は自力で粘らず Planner へ差し戻します。サブエージェント委譲はコンテキスト分離が必要な広域調査、独立/金魚レビュー、並列タスクに厳選します。
- **単体モデル環境での動的エスカレーション (Two-Strike)**: ネイティブ分離がない単体モデル環境では通常タスクを標準モデルで進行し、同一エラーの修正が2回連続で失敗した場合、または難関な全体最適化・アーキテクチャ設計・セキュリティ診断を行う際は、安易なパッチ当てを即座に停止し、高度推論モデル（High-Reasoning / Flagship）のサブエージェントへタスクを委託します（詳細は [model_escalation_strategy.md](file:///home/minamo/repository/ai_programming_practice/rules/model_escalation_strategy.md) 参照）。
- **実装タスクの自律ブレストと段階実行**: 軽微・明白な小修正（タイポ修正、既定方針の適用、1〜2ファイルの単純修正）はブレストを省略し Executor のセルフチェックで即完了します。設計確認を要する機能追加・改修時は単一ターンでの一括巨大生成を避け、事前自律ブレスト（フェーズ0：小規模はチャット完結、中〜大規模は実行フェーズ冒頭／実装着手前にレポート保存）→ Contract確定 → 純粋コアロジック＆TDD（インメモリテスト） → 薄いI/Oシェル結合 → 品質検証（小規模はセルフチェック＋必要時手動レビュー、中〜大規模はプラン最終ステップでサヨ独立レビュー `Standard`）の段階に分割して進行します（ネイティブ環境ではフェーズ1〜3をプラン内ステップ、単体モデル環境ではサブエージェント委譲で実行。詳細は [model_escalation_strategy.md](file:///home/minamo/repository/ai_programming_practice/rules/model_escalation_strategy.md) および [pre_implementation_brainstorming.md](file:///home/minamo/repository/ai_programming_practice/rules/pre_implementation_brainstorming.md) 参照）。

## 7. 可逆性と自律実行の原則 (Reversible Autonomy)
- **可逆作業の確認不要と自律推進**: 失敗しても直前の状態へ確実にロールバック可能な作業（VCS管理下のコード変更、副作用のない検証、バックアップ取得済みの単一ファイルDB操作等）は、ユーザーへの事前許可・確認を挟まず自律的に実行します。
- **不可逆作業の厳格な確認**: 既存ファイルの完全削除（`rm` 等）、バックアップのないDB操作、外部へのリモート送信（`git push`/デプロイ等）など不可逆な操作は必ず事前に理由とリスクを提示して許可を得ます。
- **詳細ガイドライン**: 具体的な判定基準や単一ファイルDBのバックアップ運用については [reversible_work_principles.md](file:///home/minamo/repository/ai_programming_practice/rules/reversible_work_principles.md) を参照してください。

## 8. 依存関係衛生と脆弱性管理 (Dependency Hygiene & Audit)
- **脱SaaS・ローカル完結の原則**: 外部SaaSやボットに依存せず、ローカルCLIツール（`govulncheck`, `npm audit`, `cargo audit`, `trivy` 等）とリポジトリ内スクリプトで監査・更新を完結させます。
- **再開時の先行解消（入りの関門）**: 30日以上コミットが空いているリポジトリで作業を開始する際は、本題に入る前にまず監査を行い、HIGH/CRITICALな脆弱性を独立した先行コミットとして解消・テスト確認してから本タスクに着手します。
- **作業終了前の品質ゲート（出の関門）**: 作業完了・コミット前には監査を再実行し、HIGH/CRITICALな指摘をゼロにしてから作業を終了します（可能なら全警告ゼロを目指します）。
- **詳細ガイドライン**: 各言語の推奨ツールやMakefile設定例は [dependency_hygiene_and_audit.md](file:///home/minamo/repository/ai_programming_practice/rules/dependency_hygiene_and_audit.md) を参照してください。

