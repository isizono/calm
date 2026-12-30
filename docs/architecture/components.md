<!-- ccm-doc-sync
watch-tags: domain:calm, domain:cc-memory
watch-direction: true
watch-migrations: false
last-synced: 2026-09-23
last-synced-migration: 0077
-->

# CALM コンポーネント構成図 v0

## 0. 読み方

本ドキュメントはCALM（広義）の実装コンポーネントを、`docs/spec-v0.md` の4層スタック（プロトコル/ストア/フロー/協調）に沿って写し取った構成図である。仕様凍結を目的としない。一次情報はリポジトリ構造とコードであり、本ドキュメントはその「実装側の写し取り」であって、コードと食い違った場合はコードが正である。

`docs/spec-v0.md` が「概論・地図」で抽象モデルを示し、本ドキュメントは同じ4層を実コンポーネント名に落として示す。「どこで何が動いているか」をコードを開かずに把握できることを優先する。

CALM内部ID（D#/M#/A#/L#/T#）は本文に出さず論理名で書く。一方、コードベース上のモジュール名・ファイル名は外部参照可能なので出す。

---

## 1. 全体像

```mermaid
graph TB
    subgraph Protocol["プロトコル層 / 紙の上の約束"]
        Migrations["migrations/<br/>エンティティ型・関係・操作スキーマ"]
        MCPSchema["src/main.py<br/>MCPツールシグネチャ"]
    end

    subgraph Store["ストア層 / 書庫"]
        DB["src/db.py<br/>SQLite + FTS5 + sqlite-vec"]
        EntityServices["entity services<br/>topic/decision/log/activity/<br/>material/pin/relation/habit"]
        SearchService["search_service<br/>FTS+vec RRF"]
        RetractService["retract_service"]
        TagService["tag_service<br/>tag_analysis_service"]
        TimelineService["timeline_service"]
        EmbeddingService["embedding_service"]
    end

    subgraph Flow["フロー層 / 働き方"]
        Hooks["hooks/<br/>SessionStart/Stop/UserPromptSubmit/<br/>PreToolUse/PostToolUse/MessageDisplay"]
        Skills["skills/<br/>check-in/sync-memory/<br/>recompose 他"]
        CheckinService["checkin_tier_service"]
        HintService["hint_service<br/>hint/recommendation"]
        HookState["hooks/hook_state.py<br/>state files + events.jsonl"]
    end

    subgraph Coord["協調層 / 指揮系統"]
        RelayV2["(v1・relay v2 4動詞toolともCALM本体から撤去済み。<br/>現在CALM内に協調層コンポーネントは無い)"]
    end

    subgraph Infra["横断インフラ"]
        Launcher["src/launcher.py<br/>stdio↔HTTP bridge"]
        HTTPServer["src/http_config.py<br/>+ session_manager"]
        EmbeddingServer["embedding_server<br/>:52836"]
        Config["src/config.py"]
        Remote["src/remote.py<br/>OAuth/Tunnel"]
    end

    Protocol -.スキーマ定義.-> Store
    Flow --> Store
    Coord --> Store
    Coord --> Flow
    Infra --> Store
    Infra --> Flow
    Infra --> Coord
```

層は独立に差し替え可能という設計方針（`docs/spec-v0.md` §1）に沿って、層内の依存はストア層 → プロトコル層（スキーマ参照）の片方向、フロー層・協調層はストア層を読み書きする利用者、横断インフラは全層に横たわるという構成になっている。

---

## 2. プロトコル層 — 紙の上の約束

プロトコル層はエンティティ型・関係・操作のセマンティクスを定義する層で、CALMのコードベースには「層として独立したモジュール」は存在しない。代わりに以下の場所にセマンティクスが分散して埋め込まれている。

### 2.1 スキーマの実体

- `migrations/0001_initial_schema.sql` 〜 `migrations/0039_*` 系: テーブル・インデックス・トリガー定義。エンティティ型（topics / decisions / discussion_logs / activities / materials / pins / relations / habits / tags / tag_canonicals）と関係（supersedes / depends_on / pin / relation）のスキーマはここに具現化されている
- `migrations/0033_relation_expansion.sql`, `migrations/0034_pins_directed_relation.sql`: 関係の汎化と方向性導入
- `migrations/0009_tag_infrastructure.sql`, `migrations/0014_intent_namespace.sql`, `migrations/0015_tag_canonical.sql`, `migrations/0024_tag_description.sql`, `migrations/0039_extend_tag_namespace.sql`, `migrations/0039_intent_thinking.sql`: タグ名前空間と二段防御（tag_canonicals）。なお `0039_*.sql` は番号重複（`docs/spec/db-schema.md` §8 を参照）

### 2.2 操作の実体

- `src/main.py`: FastMCPでMCPツールシグネチャを定義する。`add_topic` / `add_decisions` / `add_logs` / `add_activity` / `add_material` / `add_pin` / `add_relation` / `update_*` / `retract` / `search` / `get_*` / `check_in` などの操作のIFはここで宣言される
- `src/main.py` 冒頭の `RULES` 定数: MCP serverのinstructions（利用ガイド）を文字列で持つ。プロトコルの意味論をAIへ伝える「文面の規律」（`docs/spec-v0.md` §6 T-A）の入口

### 2.3 ライフサイクル操作

- `src/services/retract_service.py`: 論理削除（retracted_atを立てる）の集約点。エンティティ別の物理削除波及（search_indexのクリーンアップ等）は未確認の領域があり、`docs/spec-v0.md` §2.2 のretract/supersedesライフサイクル節で「論理削除の連鎖が閉じていない」と指摘されている
- supersedes・depends_on・pinといった「関係としての操作」は `src/services/relation_service.py` / `src/services/pin_service.py` に集約される

### 2.4 未確認領域

- プロトコル層に対応する独立した型定義（models/やschemas/）は本リポでは見当たらない。エンティティ型はDBスキーマと各serviceの返却dict形状で表現されている。型レベルでの規律は弱いと推察される（要検証）

---

## 3. ストア層 — CALM（狭義）

ストア層は「データの保持と読み出し」を担う。`src/services/` がほぼそのまま層に対応する。「読まれること」が仕事である。

### 3.1 永続化基盤

- `src/db.py`: SQLite接続・yoyoによるマイグレーション実行・sqlite_vec拡張ロード。サーバー（手元のHTTPサーバー・リモートサーバー）の起動時にマイグレーションの後で `ANALYZE` を流し、クエリプランナの統計（`sqlite_stat1`）を取り直す（`refresh_planner_stats`。失敗しても起動は続ける）。sqlite_vecとyoyoは使う関数の中で読み込み、`import src.db` だけのhookに読み込みの時間を払わせない
- `src/config.py`: DB_PATH等の環境設定
- 永続化先のDB実体は `~/.claude/.claude-code-memory/discussion.db`（auto-memoryに記録あり）

### 3.2 エンティティ別 service

役割は「単一エンティティのCRUD + そのエンティティ固有のクエリ」。

| service | 担当エンティティ |
|---|---|
| `topic_service` | topics |
| `decision_service` | decisions（supersedes含む） |
| `discussion_log_service` | discussion_logs |
| `activity_service` | activities（status遷移、depends_on含む） |
| `material_service` | materials |
| `pin_service` | pins（directed relation） |
| `relation_service` | relations（双方向関連の汎化） |
| `habit_service` | habits（正はDB、`~/.claude/rules`配下の自動生成ファイルへ投影配信） |
| `tag_service` | tags / tag_canonicals / tag_notes |
| `ask_service` | asks（判断委譲。open→answered→promoted/dismissed、open→withdrawnの状態遷移） |
| `goal_service` | goals / goal_conditions / goal_activities（activityの終了条件） |
| `overview_service` | 4節の窓を集計する読み取り専用サービス（activities / asks横断） |
| `workflow_audit_service` | 詰まり・摩擦を検出器ごとに数える点検サービス（既定は読み取り専用。記録時のみ資材とsignalを書く） |
| `repeat_question_service` | 二度聞き・人が先に見つけた食い違いの列。人の答えを残したとき、前にも答えていた問いなら候補を積む。積むときに原因と前の答えの記録を求め、似た件をまとめ、直した後の再発を前の直し方つきで開き直す。直していない件と直し方を check_in の応答に渡す |
| `fix_check_service` | 版の切り替わりを起動時に記録し、版に同梱された直し（`src/fix_checks/*.yaml`）と見直し日を過ぎた試しの機能を、動いたか確かめるまで追う。件数の知らせ・一覧・結果の記録 |
| `done_check_service` | 待ちの済んだと分かる確かめ方。無い待ちに書かせ、作業を開いた時と人に聞く直前に見せ、決定の反映を確かめる条件を足す（形と対象の読み取りは`check_target`、応答の先頭に置くのは`src/middleware/done_check_middleware.py`） |
| `validity_service` | 資材・決定・ログの、いつ時点の話か・終わりの日・前提の版。書いたときに足りなければ頼み、読む応答に過ぎた物・古い版の物の1行を添える |
| `wait_evidence_service` | 人に聞く項目（人担当のgoal条件・ask・人の返事で止まっている活動）に待ち始めより後の別の記録を、自由な質問に答えになりそうな記録を、語で突き合わせる（読み取り専用） |

### 3.3 横断クエリ・読み出し

- `src/services/search_service.py`: FTS5検索（`_fts_search`）+ ベクトル検索（`_vector_search`）の RRF（Reciprocal Rank Fusion）合成、recency boost、適応的重み（`_compute_adaptive_weights`）、タグフィルタCTE（`_build_tag_filter_cte`）、`get_by_id` / `get_by_ids` の詳細取得を提供する
- `src/services/timeline_service.py`: 時系列ビュー（`get_timeline`）
- `src/services/retract_service.py`: 論理削除と検索からの除外（NOT EXISTSによるretract遅延除外）
- `src/services/tag_analysis_service.py`: タグ共起分析（`analyze_tags`）。tag-cleanupスキルから利用
- `src/services/destabilization_service.py`: destabilizesエッジの解消（`resolve_destabilization`）・候補提示（`suggest_destabilized_candidates`）
- `src/services/supersede_service.py`: `decision_supersedes`を辿ったsupersedeチェーン算出のヘルパー。precedent系・direction_service・decision_service・checkin_queries・search_service等decisionを扱う多数のserviceから共有される
- `src/services/precedent_pull_service.py`: `pull_precedents`のtopic routing + browse保証（近傍topicの非retract decisionをLIMIT無しで網羅列挙）
- `src/services/precedent_cluster_service.py`: `precedent_pull_service`から呼ばれ、seed decision集合をsupersede系譜／depth-1のrelatedエッジ／depth-1のcitationエッジで連結クラスタ展開する
- `src/services/budget_service.py`: `pull_precedents`の予算配分ロジックと、decision/logページネーション用件数カウントの共通プリミティブ
- `src/services/signal_service.py`: signal_events（CALM自身の故障・使用感不満等の生観測データ）のCRUD
- `src/services/session_registry_service.py`: セッション別名（CLI表示名↔人間可読別名）対応表の読み書き
- `src/services/session_marks_service.py`（+ `mark_extraction.py`）: セッションが今触っているものの目印（`session_marks`）と、その数え上げ（`session_mark_counters`）の読み書き。launcherが送るrepo・branch・変更中のファイルはセッションの今の集合で置き換え、`add_logs`の本文とタグから抜いたエラーの指紋・外部リソースは足す。元の文字列は保存しない。拾うのは`src/middleware/session_marks_middleware.py`で、書き込みは応答の外（セッション台帳の別スレッド）。同じセッションの目印の書き込みは10秒に1回までにまとめ、中身が変わったときだけ突き合わせる
- `src/services/peer_matching.py`（+ `session_notes_service.py`・`src/middleware/session_notes_middleware.py`）: 共有意識の突き合わせと知らせ。目印が変わったとき・check_inの後に、応答の外（セッション台帳の別スレッド）でそのセッションの目印を生きている他のセッションと突き合わせて強・中を決め、強い一致を`session_notes`に積む。宛先の次のツール呼び出しの応答の末尾に1件1〜2行で載せる。呼び出しの経路ではメモリの宛先集合を見るだけで、別のプロセスが積んだ分は`PRAGMA data_version`で1秒に1回まで確かめる。宛先の知らせを取り出すDBの読み書きはイベントループを止めないようワーカースレッドで行い、失敗しても応答はそのまま返す。台帳・目印・知らせの3つのmiddlewareは、1回の呼び出しの重さを抑えるため`src/middleware/shared_awareness_middleware.py`の1層にまとめて登録する。中くらいの一致は`session_roster_service`が名簿の`reasons`に出す
- `src/services/delta_service.py`: check_in時にスナップショットしたtopicスコープ以降に追加されたdecision/log/materialを取得する純粋クエリ関数群。watermark（既読位置）自体はin-memoryで`src/middleware/delta_middleware.py`が管理する（サーバー再起動でwipeされる。台帳でcheck_in済みの窓が次に呼んだとき、既読位置が消えたことを一度知らせて数え直す）
- `src/services/staleness_service.py`: supersede chainの推移的なhead算出と鮮度メタデータ付与。`direction_service`から呼ばれ方向性decisionの陳腐化把握に使われる
- `src/services/citation_renderer.py`（+ `citations_service.py` / `citations_pure.py`）: flavor引数（raw/internal/readable）に応じたcitationテンプレート・削除済み参照の展開
- `src/services/direction_service.py`: `layer:direction`decisionの非ランク網羅列挙。`hint_service`のdirection_overflow判定と`add_decisions`のexisting_direction_decisions/direction_noteの土台
- `src/services/reask_detection_service.py`: `detect_reask_candidates`のtranscript抽出ロジック
- `src/services/board_delivery_service.py`: 掲示板の問いへの返事・返事の無い問いの答えの頼み・期限の知らせを、相手の窓の次の応答に1回ずつ載せる（`src/middleware/board_delivery_middleware.py`が応答の先頭に置く）。答えを頼む作業もここで選ぶ。見回りはせず、窓がCALMを呼んだときだけ動く
- `src/services/premise_service.py`: 窓が読んだ決定の控え（サーバーのメモリだけ）と、読んだ後に置き換え・取り下げ・移し替えられた知らせ。`src/middleware/premise_middleware.py`が次の応答の先頭に、`hooks/stop_notice_hook.py`が`POST /session/premise-changes`で道具の前に出す。答えの出た問いに変わった決定を添え、近い決定を読んだ窓を食い違いの警告の相手探しに渡す
- `src/services/lost_ask_service.py`: 断られた`add_ask`と、問いの無い人待ちの控え（`lost_asks`）。残す・片づいたか決める・見せる文を作る・数える。応答への出し入れは`src/middleware/lost_ask_middleware.py`
- `src/services/mechanism_status_service.py`: 仕組みごとの状態（有効か・届くか・届いた数・0件の訳）と手入れする物を、呼ばれたときに組み立てる。`get_mechanism_status`と、1週間に1行の知らせ（`src/middleware/mechanism_notice_middleware.py`）が使う
- `src/handling_table.py`: 窓を起こす・仕事を渡す・終える条件の表と、待つ時間などの数。手元のhook・起動器・サーバーが数をここから読む。`src/services/handling_table_service.py`が`get_handling_table`で返し、`src/middleware/connection_limits_middleware.py`が窓の最初の応答に、つなぎ方で動かない働きを1行置く。hook・起こし役を作る・直すときは、先にこの表を引き、変えたら表の行も直す（登録と食い違えば`tests/unit/test_handling_table.py`が落ちる）
- `src/services/restart_service.py`: calm MCPサーバー・embeddingサーバーの強制再起動（`calm:restart` skillから利用）
- `src/services/backup_service.py`: DBスナップショットの取得・ヘルスチェック・ローテーション・復元
- `src/services/work_board_service.py`: 作業ボード（`src/work_board/`）向けの読み出し。開いているactivityごとに止まり方（ask待ち・人/外部の条件待ち・依存先/子待ち・閉じるだけ・止まった作業中・振ったが未着手）と持ち主を分類し、依存を辿って根っこを出す。選んだactivityの記録・資材・セッションと、そこから拾ったPR・ブランチもまとめる

### 3.3b エクスポート・インポート基盤

他インスタンスへの記録の受け渡し（`export_bundle` / `import_bundle` ツール）を担う。

- `src/services/instance_service.py`: 自インスタンス識別子（`set_instance_identity`）の設定・複合キー発行の基盤
- `src/services/export_candidate_service.py`: export候補の走査・提示（`collect_export_candidates`、read-only）
- `src/services/export_bundle_service.py`: 確定候補からのバンドル書き出し（`export_bundle`、manifest.yaml + エンティティ別mdファイル）
- `src/services/import_bundle_service.py`: バンドルの取り込み（`import_bundle`、dry_run衝突検知 / apply実書き込み）

### 3.4 埋め込み

- `src/services/embedding_service.py`: アプリ側からembedding取得を呼ぶクライアント
- `src/infra/embedding_server.py`: モデル保持・encodeを1プロセスに集約するHTTPサーバー（localhost:52836、モデル `cl-nagoya/ruri-v3-70m`）。`KeyboardInterrupt`で終了するか、`restart_service.py`の`stop_embedding_server`から強制停止される。HTTPサーバー起動時にウォームアップ（`CALM_EMBEDDING_WARMUP`を`0`または`false`にすると無効）として先行起動される。横断インフラ寄りだが本体はストア層が読むため §3 にも記載

### 3.5 公開IF

ストア層の公開IFは `src/main.py` のMCPツールである。MCP toolsはストア層 servicesの薄いラッパとして動作するものが多く（例: `add_topic` → `topic_service.create`）、`check_in` / `search` のように複数service横断・計算ロジックを持つものはservice側に集約されている。

### 3.6 既知の課題

- 5次元統合レポート（calm material 312、要参照）が指摘するサービス膨張・共通パターン未抽出（CRUDの定型処理がservice間でコピーされている）
- スコア解釈の不整合（`_apply_recency_boost` による正規化崩れ）。`docs/spec-v0.md` §3.1で言及あり

---

## 4. フロー層 — 働き方

フロー層は「動くこと」を仕事とする。ユーザーやAIの行動に介入し、記録忘れや文脈ロードを駆動する。

### 4.1 hooks/

Claude Code harnessのhookシグナルを受けてプロセスとして起動する一連のスクリプト。登録は `hooks/hooks.json` 経由で管理される。

| hookファイル | 発火タイミング（matcher） | 主な仕事 |
|---|---|---|
| `hooks/hook_state.py`（`clear`サブコマンド） | SessionStart（`*`） | 前セッションの状態ファイルをクリア（compact時はcheck-in先などを残す） |
| `hooks/session_start_hook.py` | SessionStart（Claude Codeは`compact`、Codexは`*`） | compact時はcheck-in中のアクティビティの立ち位置・記録に結ばれていない人の言葉・transcript pathの表示。Codexでは常時の振る舞いの全文と、それ以外の題の一覧（9,000バイトを超えるときは件数だけ）も出す |
| `hooks/sanitize_backfill_hook.py` | SessionStart（`*`） | 直近transcriptの差分backfill（生ID参照を`{{cite:...}}`へ変換） |
| `hooks/recorder_session_hook.py` | SessionStart（`*`） | /clear・resumeで用済みになった古い記録役を止める。記録役を起動はしない（記録役は長い作業の引き継ぎのときだけ、ベータ機能`recorder`を有効にして`scripts/recorder.py start`で明示的に付ける） |
| `hooks/user_prompt_submit_hook.py` | UserPromptSubmit（`*`） | 未消費nudge・ask通知の system-reminder 注入。人の発話の控えと、結ばれていない言葉の1行の確かめ（`hooks/human_words_hook.py`、ベータ機能`human-words`） |
| `hooks/human_words_hook.py` | PostToolUse（Claude Codeの`AskUserQuestion`） | 選択肢の画面で人が選んだ答えを、問いと一緒に控える（ベータ機能`human-words`を有効にしたときだけ） |
| `hooks/feedback_hook.py` | UserPromptSubmit・PreToolUse・PostToolUseFailure（いずれも`*`） | フィードバック機構（1ファイルで3イベントを処理）。PreToolUseでは、前に配った教訓の結末（やめた・直した・そのまま）も決める。Codexには`PostToolUseFailure`が無いので、UserPromptSubmit・PreToolUseがtranscriptから前回以降の失敗を読み、ツール失敗の教訓を1手遅れで届ける |
| `hooks/stop_hook.py` | Stop（`*`） | transcript差分抽出→events.jsonl追記、check-in判定、人の前の答えとの照らし合わせ、nudge発火判定、heartbeat更新 |
| `hooks/preblock_hook.py` | PreToolUse（`*`） | tool_inputに含まれる内部ID表記のリテラルをblock（`deny`） |
| `hooks/ask_recheck_hook.py` | PreToolUse（`AskUserQuestion`） | 聞こうとした問いに、置き換わっていない人の前の答えがあれば1回だけ拒否して見せる |
| `hooks/stop_notice_hook.py` | SubagentStart・SubagentStop（Claude Codeのみ）、PreToolUse（Claude Codeは書き換えの道具・シェルと`Read`・`Grep`・`Glob`・`WebFetch`・`WebSearch`、Codexは`Bash`・`apply_patch`） | check_in中の作業に届いた人の止める指示と、人の決定との食い違いの警告を1回だけ見せる。止める指示は最初の1回の呼び出しを拒否して見せ、警告は文脈を足すだけ。読む道具の前では、前に確かめてから3分たったときだけDBを見る。手伝い役（サブエージェント）の道具の前では、親の窓に届けた印を付けずに手伝い役ごとに1回見せ、SubagentStartで手伝い役が動いている印を付け、SubagentStopで消す。範囲が別の範囲か全部に変わった知らせは止める指示として拒否して見せ、範囲を絞った・取り下げた・再開した知らせと相手の返事は、拒否せず文脈として見せる。窓が読んだ決定の変化も、手元のサーバーに聞いて文脈として足す（手伝い役の道具の前では聞かない）。リモート接続では何もしない |
| `hooks/research_nudge_hook.py` | PreToolUse（`WebSearch`・`WebFetch`） | 記録を残さずに調べものを続けたら、次の呼び出しの前に要点を残すよう1回だけ促す（文脈を足すだけで、呼び出しは止めない）。CALMにつながっていない会話・サブエージェント・リモート接続では何もしない。Codexには登録していない（`docs/spec/mcp-tools.md` 4.1aa） |
| `hooks/deny_nested_bg_hook.py` | PreToolUse（`Bash`） | bgセッションからの`claude --bg`起動（入れ子bg）を拒否 |
| `hooks/stop_notice_hook.py` | PreToolUse（`Edit\|Write\|MultiEdit\|NotebookEdit\|Bash\|PowerShell`） | この窓の作業に届いた人の止める指示を1回だけ見せる。止めなかった書き換えを`hooks/write_tally.py`で数える |
| `hooks/sanitize_tool_result_hook.py` | PostToolUse（CALMのツールだけ。サーバー名`calm`・`cc-memory`は大文字小文字を問わない） | calm tool_resultの生ID参照を`{{cite:...}}`へ変換して返す |
| `hooks/ask_answer_rewake_hook.py` | PostToolUse（`mcp__.*calm__add_ask`、`asyncRewake`） | `add_ask`直後にaskのstatus変化をポーリングし、回答されたら、同じ作業で待っている窓が無ければidleセッションを起こす |
| `hooks/ask_waiter_hook.py` | Stop（`asyncRewake`） | check_in中の作業を止めているaskの回答を待ち、この作業で最後にターンを終えた窓として起きる。下の作業（goalの子・孫）を止めているaskも、その作業の窓と質問した窓が引き取らなければ統合の作業の窓として起きる（起こす窓は`hooks/ask_wake.py`で1つに絞る）。回答から5分（質問した窓か作業の窓が生きていれば約9分）たっても引き取られないaskは、作業を問わず最後にターンを終えた窓として起き、10分たっても振り分けていなければ（その窓が閉じていればほかの窓が）引き取りを一度だけ戻す。掲示板の、自分の問いへの返事と自分の別名あての問いでも起きる（相手の窓が生きていなければ同じ作業の待機が引き取る）。自分の問いが返事を待つ期限を過ぎたときも1回起きる（人と話している窓は起こさない）。check_in中の作業に宛てた、人の決めた決定の食い違いの警告でも、1件につき1回起きる（確かめて返事を書くだけで、作業の続きはしない）。起きた窓が無いまま15分残った回答と返事は、サーバーの`src/services/unattended_pickup.py`が記録だけをするClaudeに渡す |
| `hooks/ask_self_action_hook.py` | PostToolUse（`mcp__.*calm__(resolve_ask\|add_decisions\|add_logs)`） | セッション自身が処理したask（resolve_ask、記録のresolvesで閉じたもの）で、そのセッション・同じ作業の窓を起こさないようにする |
| `hooks/idle_sweep_hook.py` | Stop（`*`、`asyncRewake`） | 人の発話の後にsync-memoryが回っていないまま`CALM_IDLE_SWEEP_MINUTES`分（既定30）次のStopも発話も無ければ（ベータ機能 idle-sweep を有効にしたときだけ）、idleセッションを起こして`sync-memory --minimal --silent`を回させる（記録だけして文章は出さない。記録役が付いていれば`--recorder`を足す）。同じ発話には1回だけ |
| `hooks/message_display_id_titles.py` | MessageDisplay（`*`） | assistant発話中の内部ID表記の直後にエンティティタイトルを差し込み、稼働セッションのCLI表示名を`<Session: 表示名>`へ置き換えて表示（表示のみ、transcript/contextは無加工） |

共通基盤:

- `hooks/hook_state.py`: 状態ファイル群（`block_count` / `transcript_offset` / `current_turn` / `checked_in_activity`）と events.jsonl の読み書きを一元化（`HookState` クラス）。永続化先は `~/.claude/.claude-code-memory/state/`
- `hooks/hook_transcript.py`: transcriptの差分抽出
- `hooks/heartbeat.py`: `stop_hook`から呼ばれるheartbeat更新の隔離モジュール（独立したhookイベントではない）
- `hooks/write_tally.py`: 最後の記録の後にファイルを書き換えた回数と触ったファイルを数え、`unrecorded_writes`へ間引いて写す（`stop_notice_hook`が1回ごとに、`stop_hook`がターンの終わりに呼ぶ）
- `hooks/remote_mode.py`: リモート接続（`CALM_URL`）の判定。リモート接続では記録と番号がリモートのDBにあるため、ローカルDBを読み書きするhookの処理（圧縮直後の立ち位置表示、heartbeat、feedback、askの見張りと通知、ID表示のタイトル差し込み、生ID参照の変換、記録役のtopic候補、signalの記録）を飛ばす。hookをサーバー経由にするまでの当座の手当て。判定はhookのプロセスの環境変数を見るので、`CALM_URL`はClaude Code（Codex）を起動するシェルの環境に置く。MCPサーバー個別のenv（`claude mcp add -e`、Codexの`[mcp_servers.*.env]`）にだけ書くとlauncherはリモートへつなぐがhookからは見えず、ローカルDBを読み書きする。claude.aiのコネクタとローカルのプラグインhookを一緒に使う構成も判定できない
- `hooks/signal_capture.py` / `hooks/citation_event_log.py` / `hooks/ask_notify_section.py`: 上記hookエントリポイントから共通利用されるヘルパーモジュール
- `hooks/recorder_marker.py`: 記録役セッションの目印ファイル管理（二重起動の防止と生死の確認に使う。記録役が付いていてもStop hookの記録催促は止めない）
- `hooks/recorder_watch.py`: 記録役セッションの見張り（Stop hook、asyncRewake）。プラグイン共通の`hooks/hooks.json`には登録せず、記録役の実行ディレクトリにだけ動的生成されたsettings.json経由でサブプロセス起動される

### 4.2 skills/

スキル本文（SKILL.md相当）に行動規範を文面として埋め込み、Claude Codeのスキル機構を通じて発動する。

主要スキル群（フロー層に直接寄与するもの）:

- `skills/check-in`: 作業開始時の文脈ロード入り口
- `skills/sync-memory`: セッション終了前の一括記録
- `skills/recompose-context`: タグ・アクティビティの再構成。全体モード（`--all`）でアクティビティの棚卸し（実態確認・処遇判定・反映）
- `skills/remember`: 記憶要望の保存先振り分け
- `skills/tag-cleanup`: タグの共起分析と整理提案
- `skills/activity-start` / `skills/activity-finish`: アクティビティのライフサイクル操作（activity-finishは完了と中断の両方を受ける）
- `skills/postmortem`: 完了アクティビティの振り返り
- `skills/scribe`: CALM記録からドキュメント生成
- `skills/man`: pull型の使い方説明
- `skills/overview`: 進行状況4節（working/recently_done/awaiting_human/backlog）の窓を呼び出す
- `skills/decision-record`: 合意・未決論点の`add_decisions`記録ガイド
- `skills/recording`: 経緯（log）・成果物（material）の記録判断基準
- `skills/digest`: 期間横断の記録ダイジェスト生成
- `skills/forget`: 陳腐化・矛盾した記録の撤回
- `skills/db-recovery`: DBデータ異常減少の検知〜復旧
- `skills/audit`: 過去decisionの正当性検証・矛盾解消
- `skills/memory-export`: 他インスタンスへ渡すexportバンドルの作成ガイド
- `skills/memory-import`: 他インスタンスのexportバンドルの衝突裁定・取り込みガイド
- `skills/ask-compose` / `skills/ask-answer` / `skills/ask-distill` / `skills/ask-watch`: 判断委譲（asks）の起票構成・回答・同型メタask起票・滞留監視
- `skills/board`: Claude同士の非同期のやり取りに使う掲示板トピックの扱い方をガイド。使い方は立てたClaudeが決めてトピックの説明に書く
- `skills/project-setup` / `skills/coding-project-setup`: 新規domainの知識フレームセットアップ
- `skills/restart`: MCPサーバーの強制再起動
- `skills/rule-placement`: 一般化ルールの配信経路（habits/tag-notes/rules等）判定
- `skills/peer-nudge`: セッション台帳の宛先候補へSendMessageで直接話しかけるときの作法（担当確認手順・配慮・返事待ちの扱い）


### 4.3 フロー層 service

- `src/services/checkin_tier_service.py`: check-inの本体実装。アクティビティに紐づく tag-notes・資材カタログ・pinned・関連decisions・recent logs を anchor/control/context/catalog/env の5枠に分けて一括取得し、coverage と recompose hints を計算する (recompose hint は HintService 経由)。`src/services/checkin_queries.py` はこのモジュールと差分通知middlewareが共有するクエリヘルパーと`checkin_scope`のみを持つ
- `src/services/oneoff_autoclose_service.py`: 動きの無い一回きりの相談・調査、止まった作業（続いているプロジェクトでないdomainのin_progress・pending）、開発の作業（続いているプロジェクトのdomain、既定60日）のactivityを判定して閉じる（`closed_by='auto'`）。check_inの通知を組むとき、一覧より前に呼ぶ（check_in中のアクティビティは閉じない）。未判定のgoalには触れない。`CALM_AUTOCLOSE_KEEP_DOMAINS`のdomainは止まった作業として閉じない
- `src/services/tidy_service.py`: 溜まった片付け（判定だけ・人の確認だけが残ったgoal、返事の無い人待ち、食い違ったままの決定、止まっているのに自動では閉じられない作業）をその場で導き、check_inの通知に1件だけ添える。片付けるのは渡された窓で、`src/middleware/tidy_middleware.py`が道具の後に相手の状態を見て結果を`tidy_handouts`に付ける（応答には何も足さない）
- `src/services/auto_bundle_service.py`: 同じ記録を共有する・依存でつながる未完了の作業の群（goalの条件で親子になった作業は木の頂点にまとめて数える）を、「[統合]」のactivityとgoal（子ごとの条件、noteに束ねた理由）へ自動で束ね、子が全部閉じた束を閉じる。人が立てた「[統合]」には触らない。自動の束はgoalのhandleの頭`auto-bundle-`とタグ`auto-bundle`で見分ける。check_inの通知を組むとき、自動クローズの後に呼ぶ
- `src/services/hint_service.py`: hint一元化（`get_hints(scope, target_id) -> list[Hint]`）。recompose_bootstrap / recompose_delta / logs_sparse / direction_overflow / activity_cleanup / notes_over_budget を統一フォーマット（`Hint`型）で返す。follow_up_after_decision / record_missingはevents.jsonl状態が必要なため本module自体では判定せず、Stop hookが生成しつつtype名だけ本moduleに合わせて統一する。delivery_hint で immediate (check_in 同期注入) と deferred (Stop hook → events.jsonl → UserPromptSubmit 注入) を分岐する
- `src/services/habit_service.py`: habitのCRUD。書き込み後は`habit_projection`経由で`~/.claude/rules`配下の自動生成ファイルへ投影する。`trigger_mode='always'`は全文、`'intelligently'`はタイトルのみのマニフェストとして投影される

### 4.4 hookシグナルの流れ

```
SessionStart        → hook_state clear / session_start_hook / sanitize_backfill_hook
                       → 状態クリア / compact時の立ち位置表示（Codexは常時の振る舞いの全文と他の題の一覧も） / transcript差分backfill
PreToolUse           → preblock_hook → 内部ID表記のtool_inputを検出しblock
                       → ask_recheck_hook（AskUserQuestion限定）→ 人が前に答えた問いなら1回だけblock
                       → research_nudge_hook（WebSearch・WebFetch限定）→ 調べものが続いて記録が無ければ、要点を残すよう1回だけ促す
                       → stop_notice_hook → 作業宛ての止める指示と警告を1回だけ表示（読む道具では3分おきに確かめる。手伝い役には別に1回）
SubagentStart / Stop  → stop_notice_hook → 手伝い役が動いている印を付ける / 消す
PostToolUse          → sanitize_tool_result_hook（calmツールのみ）→ tool_resultの生ID参照をcitationテンプレへ変換
                       → ask_answer_rewake_hook（add_ask限定、asyncRewake）→ 回答待ちポーリング→idle起床
Stop                 → stop_hook → record_missing / follow_up_after_decision / logs_sparse nudge を events.jsonl に追記。止めるのは次の節の一覧にあるものだけ。終わり際のチェックインは、猶予ターンを過ぎてもcheck_inが無いとき、猶予の途中でもEdit/Write/MultiEdit/NotebookEditやBash（sed -i等のその場の書き換え）でファイルを書き換えたのにcheck_inが無いとき（文面は書き換え用）、または完了の合図があるのにcheck_in以降add_logsが無いときに、それぞれ1セッション1回blockする（委任先かどうか・記録役が付いているかで分けない）
                       → idle_sweep_hook（asyncRewake、ベータ idle-sweep）→ 放置が続けばidle起床してsync-memory（最小形・無言）
UserPromptSubmit     → user_prompt_submit_hook → 未消費 nudge・ask通知の system-reminder 注入
MessageDisplay       → message_display_id_titles → 内部ID表記の直後にエンティティタイトルを表示注入、CLIセッション名を`<Session: 表示名>`へ置換
```

#### 止めてよいhookの一覧

hookが会話や道具を止めてよいのは次のものだけで、ほかは知らせるだけにする。止める仕掛けを足すときは、人の了承を得てこの表に足す。

| 止めるもの | 口 | 止める条件 |
|---|---|---|
| 終わり際のチェックイン | Stop（`stop_hook.py`） | 上の流れのとおり。種類ごとに1セッション1回 |
| 人の前の答えとの照らし合わせ | Stop（`stop_hook.py`）・PreToolUse（`ask_recheck_hook.py`） | 出そうとした問いに、置き換わっていない人の答えが見つかったとき。答えごとに1セッション1回（`docs/spec/mcp-tools.md` 4.1n） |
| 人の止める指示 | PreToolUse（`stop_notice_hook.py`）・Stop（`stop_hook.py`） | 入っている作業に、まだ届いていない止める指示があるとき。1回 |
| 入れ子のbg起動 | PreToolUse（`deny_nested_bg_hook.py`） | bgセッションからbgを起動しようとしたとき |
| 内部IDの漏れ止め | PreToolUse（`preblock_hook.py`） | 外へ出る入力に内部IDの表記があるとき |
| フィードバックのblock | PreToolUse（`feedback_hook.py`） | 強さをblockにした教訓に当たったとき |

### 4.5 既知の課題

- nudgeチャネルの増殖（`docs/spec-v0.md` §6 T-C 補完チャネル重複）。事後hint / Stop nudge / harness推奨 / coverage / tag-notes がしきい値・状態管理バラバラで並走
- 「46ターン中16回発火→全て無視→記録ゼロ」の観測知見が `docs/spec-v0.md` §4.2に記録されている

---

## 5. 協調層 — セッション間メッセージング

v1通信系（`ow_service` / `src/relay/`のvendoringされたSSE+SQLite中継サーバー / `scripts/ow/`のrecv系スクリプト）は撤去済みである。後継のrelay v2 4動詞tool（`relay_post` / `relay_publish` / `relay_subscribe` / `relay_receive`）もCALM本体から撤去済みで、`src/services/relay/`ディレクトリごと削除されている。relayサーバー自体は別リポジトリ（isizono/relay）で存続するが、CALM本体としては現在この層に相当するコンポーネントを持たない。呼び出し元セッションの識別子解決（旧relay identity）のみ`src/infra/session_identity.py`へ移設し、ask/セッション別名機能から汎用インフラとして継続利用している。

---

## 6. 横断インフラ

層の外側に横たわる基盤的コンポーネント。

### 6.1 プロセス起動・ブリッジ

- `src/ask_board/`: askを人が裁く端末のボード（curses）。`/api/asks`系のHTTP APIだけを使い、DBは開かない。既定の手元URLにつなぐときはlauncherと同じ手順でサーバーを起こし、開いている間は`/session/register`（`ledger: false`）を再送してサーバーを止めない。使い方は`docs/ask-board.md`
- `src/work_board/`: 作業（activity）がどこで止まっているか・誰の番か・どこまで進んだかを見て、状態変更や人が判定する条件の解決をする端末のボード（curses）。`/api/activities/board`・`/api/activities/{id}/progress` などのHTTP APIだけを使い、DBは開かない。止まり方の分類は`src/services/work_board_service.py`。サーバーの起こし方と登録はask_boardの`ServerKeeper`を共有する。使い方は`docs/work-board.md`
- `src/launcher.py`: stdio ↔ HTTPブリッジ。Claude Codeがstdioで接続してくる入口で、HTTPサーバー未起動なら自動でデーモン起動し、stdin JSON-RPCをStreamable HTTP経由で転送する。stdin EOFでセッション解除。`/session/register`の再送間隔は`CALM_LAUNCHER_HEARTBEAT_SEC`（既定60秒）。ツール呼び出しには、起動元のエージェントCLIの作業フォルダと、その会話で書き換えたgitの作業ツリー（`hooks/touched_folders.py`が手元に控える）から集めた目印（`src/infra/workspace_marks.py`、ヘッダーの形は`src/infra/marks_protocol.py`）を、変わったとき・接続し直したとき・10分ごとに`X-Calm-Marks`ヘッダーで添える
- `src/infra/held_writes.py`: 接続が切れて返事の無かった記録の書き込みを、DBと同じ階層の`held-writes/`（本人だけが読める）に預かる。`launcher.py`が使い、つながり直したら`/session/resend-write`へ送り直す。二重に書かないための控えは`src/services/write_receipt_service.py`、応答の先頭の知らせは`src/middleware/held_writes_middleware.py`（`docs/spec/mcp-tools.md` §4.1af）
- `src/main.py`: FastMCPサーバーエントリ（HTTPモード起動の本体）
- `src/http_config.py`: HTTPサーバー設定
- `src/infra/session_manager.py`: HTTPセッションカウントと自動停止ウォッチドッグ。セッション数0で猶予期間後にshutdown。heartbeat途絶からliveness TTL失効までの猶予は`CALM_SESSION_LIVENESS_TIMEOUT_SEC`（既定300秒、0で無効化）
- `src/infra/staleness_watchdog.py`: セッション数と無関係に、起動時ロードコードが古くなったこと（起動元の内容の変化、またはプラグイン更新によるinstallPathの付け替え）を検知して自死する経路。手元のHTTPサーバーとリモートサーバーの両方で回す
- `src/infra/inflight.py`: 処理中MCPリクエスト数の計測と、0件になってからSIGINTを送るシャットダウンガード。両ウォッチドッグが共通のシャットダウン経路で使う
- `src/infra/lock_file.py`: プロセス間ロック
- `src/infra/cli_session.py`: Claude Code CLIプロセスが公開するsession fileの読み取り専用アクセサ（セッション別名解決の基盤）
- `src/infra/git_repo.py`: git worktree配下からmain repoルートを解決する共有ユーティリティ（`launcher.py` / `restart_service.py`が利用）
- `src/env_compat.py`: 環境変数の新旧名（`CALM_*` / 旧`CCM_*`・`CC_MEMORY_*`）フォールバック解決
- `src/beta.py`: ベータ機能のフラグ。`CALM_BETA`に並べた機能名だけを有効にする（既定はすべて無効）。hook・scripts・サーバーのどこからでも`is_enabled`で読む

### 6.2 リモート公開

- `src/remote.py`: OAuth callback、リモート公開関連
- CLAUDE.local.md記載: Cloudflare Tunnel経由 `https://mcp.isizono.com/mcp`、launchd `com.isizono.cc-memory-remote`

### 6.3 ストレージ周辺ファイル

- DB本体: `~/.claude/.claude-code-memory/discussion.db`
- 状態ファイル群: `~/.claude/.claude-code-memory/state/` 配下に `block_count_<sid>` / `transcript_offset_<sid>` / `current_turn_<sid>` / `checked_in_activity_<sid>` / `events_<sid>.jsonl`（`hooks/hook_state.py` 参照）
- embedding_server: localhost:52836

### 6.4 hooks/utils相当

- `hooks/hook_state.py`: hooksパッケージ内の共通基盤として §4.1 で扱った
- 標準ライブラリのみ依存で書かれており、フロー層のhookから直接importされる

---

## 7. 依存方向

```mermaid
graph LR
    subgraph L1["プロトコル層"]
        P[migrations + MCP signatures]
    end
    subgraph L2["ストア層"]
        S[entity services + search]
    end
    subgraph L3["フロー層"]
        F[hooks + skills + checkin/harness]
    end
    subgraph L4["協調層"]
        C["(v1撤去済み)"]
    end
    subgraph L0["横断インフラ"]
        I[launcher / http / embedding_server / config]
    end

    P -. スキーマ参照 .-> S
    F -->|読み書き| S
    I -->|プロセス・接続| S
    I -->|プロセス・接続| F
    F -.| MCPツール経由 |.- S
```

健全な依存方向:

- フロー層 → ストア層（読み書き）
- 全層 → プロトコル層（スキーマ参照）
- 横断インフラ → 全層（プロセス起動・接続管理）

潜在的な循環・癒着:

- フロー層のhookが直接 `src/services/*` をimportする箇所がある（hookプロセスからDB直アクセス）。MCPツール経由ではないため、ストア層のCRUD変更がhookの内部実装に影響しうる
- service間の循環import懸念は5次元統合レポート（material 312、要参照）で指摘されている。本ドキュメントでは具体ファイル間の特定は未実施

---

## 8. 既知の課題

`docs/spec-v0.md` §6 横断テーマと 5次元統合レポート（calm material、要参照）に紐づく、コンポーネント構成上のpain。

1. **サービス膨張**: `src/services/` 配下に20以上のserviceファイルが並び、共通パターン（CRUDの定型処理、タグ付与、retracted_atフィルタ）が未抽出。新エンティティ追加のたびに同型コードが増える
2. **共通パターン未抽出**: search_serviceのSQL組み立て関数群（`_fts_search` / `_vector_search` / `_tag_like_search`）、relation/pin/supersedesの関係メカニズム5系統など、同型ロジックが複数箇所に存在する
3. **circular import懸念**: `src/main.py` から services を読み、 services 同士の相互参照や、tag_serviceとtag_analysis_serviceの分担境界など整理余地がある（具体特定は未実施）
4. **プロトコル層が薄い**: 独立した型/スキーマ定義モジュールがなく、エンティティ型はDBスキーマと各serviceの返却dictで表現される。型レベル規律が弱い
5. **retract連鎖の未完**: `retract_service` が論理削除を立てるが、search_index物理クリーンアップなし、material/topic/activityにretracted_at列なし、関連pin/relationの扱いが未統一（`docs/spec-v0.md` §2.2）
6. **HintService単一窓口の不在**: nudge発火源（hooks/各種、harness_service、checkin_tier_serviceのrecompose hints、tag_service経由のtag-notes）が並走しており、しきい値・状態管理がバラバラ。recompose系・logs_sparse系・direction_overflow系・activity_cleanup系・notes_over_budget系のhintは`hint_service`（`get_hints`/`get_hints_with_conn`）に統一済み（#422、2026-06-21）。ただしfollow_up_after_decision/record_missingはevents.jsonl状態が必要なため引き続きStop hookが個別生成しており、nudge発火源の完全な一元化には至っていない
7. **効果測定基盤の読み手不在**: `search_telemetry`（migration 0041/0054で導入済み、検索結果は書込済み）を読んで検索のスコアリング・nudgeの効果・タグ付与の精度を測定する経路がない（`docs/spec-v0.md` §6 T-D）

各課題の詳細・処方箋候補は5次元統合レポート本文（calm material、要参照）と `docs/spec-v0.md` §6 横断テーマを参照のこと。
