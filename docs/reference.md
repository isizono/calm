# リファレンス

[← README](../README.md)

MCPツールの詳細仕様は `src/main.py` の各ツールのdocstringにあります。複数ツールに共通する約束事と返り値の形状は[docs/spec/mcp-tools.md](spec/mcp-tools.md)にあります。

## MCPツール

| カテゴリ | ツール | 説明 |
|---------|--------|------|
| トピック | `add_topic`, `get_topics` | 議論トピックの作成・新しい順の取得 |
| 議論ログ | `add_logs`, `get_logs` | 議論の経緯や検討過程の一括記録・取得 |
| 決定事項 | `add_decisions`, `get_decisions`, `pull_precedents` | 合意内容の記録・取得、設計判断前の近傍トピック判例の網羅確認 |
| アクティビティ | `add_activity`, `get_activities`, `update_activity` | 作業タスクの作成・取得・状態更新 |
| check-in | `check_in` | アクティビティにcheck-inし、tag notes・資材・関連decisionsを集約取得 |
| 記録の終わりの日と版 | `set_validity` | もう書いた資材・決定・ログに、いつ時点の話か・終わりの日・前提の版を付ける・延ばす・消す。過ぎた物と古い版の物には、開いた時と検索で1行が付く |
| 資材 | `add_material`, `update_material`, `get_material`, `export_material` | セッション中の成果物をタグ付き独立エンティティとして保存・更新・取得・md出力 |
| リレーション | `add_relation`, `remove_relation`, `get_map` | エンティティ間の関連の追加・削除・グラフ探索 |
| 前提の揺らぎ管理 | `resolve_destabilization`, `suggest_destabilized_candidates` | 軸変更によりdestabilizeされたdecisionの解消・候補提示 |
| 振る舞い | `add_habit`, `get_habits`, `update_habit` | check-in時に注入される運用ルールの登録・取得・更新 |
| 終了条件（goal） | `set_goal`, `update_goal`, `judge_goal`, `get_goal` | アクティビティの終了条件の設定・条件の追加や状態変更・達成/失敗の判定・全条件と紐づくアクティビティの取得 |
| タグ | `search_tags`, `update_tag`, `analyze_tags`, `demote_tag_notes` | タグの検索、notes・エイリアス・退役状態等の更新、タグ共起分析、notesの指定セクションの資材への退避 |
| ピン | `add_pin`, `remove_pin` | エンティティ間のpin（強調的な関連付け）の追加・削除 |
| 対象 | `set_subject`, `get_subject` | 機械・repoなど対象と、その事実・別名・記録とのつながりの登録・参照 |
| 取り消し | `retract` | 決定事項・ログ・資材の論理削除 |
| 検索・横断参照 | `search`, `get_by_ids`, `get_timeline`, `get_overview`, `get_work_board`, `find_answers` | キーワード横断検索、詳細情報の一括取得、時系列表示、進行中/止まった作業/直近完了/裁定待ち/残件の内訳を一望取得、開いている作業がどこで誰の手（人・外部・Claude）で止まっているかの一覧、ユーザーに質問する前に記録から答えを探す |
| セッション | `get_sessions`, `set_session_alias` | 稼働中セッション（Claude Code・Codex・リモート接続）の一覧と別名の取得、自セッションの別名の付け替え |
| シグナル・計測 | `report_signal`, `get_signals`, `update_signal`, `detect_reask_candidates`, `audit_workflow`, `get_mechanism_status`, `get_handling_table`, `check_fixes` | calm自身への故障報告・矛盾検出・聞き返し候補検出・詰まりの点検・仕組みごとの状態（動いているか、0件なのはなぜか）・窓を起こす/渡す/終える条件の表・版に入った直しが動いたかの確かめ等の運用計測 |
| Ask（人間への判断委譲） | `add_ask`, `get_asks`, `resolve_ask` | 離席中・セッション跨ぎの判断待ち問いの起票・取得・回答・振り分け・取り下げ・通知解除 |
| 食い違いの警告 | `reply_warning` | 新しい決定と別の作業の決定が食い違うかもしれないときに届く警告への返事（食い違う・両立する・当たっていない・確かめられない・置き換える）と理由、食い違う・置き換える相手の決定。書いた決定に近い、まだ有効な決定が並んだときの関係（置き換える・並び立つ・関係ない）も同じ道具で返す |
| インスタンス間連携 | `set_instance_identity`, `collect_export_candidates`, `export_bundle`, `import_bundle` | 自インスタンス識別子の設定、export候補の洗い出し、バンドルの書き出し、他インスタンスのバンドルの取り込み |
| フィードバック | `get_feedback_entries`, `write_feedback_entry`, `add_feedback_note` | 発話・ツール失敗・実行直前・自分の出力文に配達するフィードバックエントリの取得・作成/変更/削除・ノート追加 |
| 手順カード | `get_skill_cards`, `write_skill_card` | 発話に関係するときだけ届く手順カードの検索・取得（開く）・作成/変更/アーカイブ/復帰・skillやルールのファイルからの取り込み |
| その他 | `get_config`, `roll_dice` | 設定値の取得、ダイスロール |

## スキル

| スキル | 説明 |
|--------|------|
| `/man` | CALMの使い方をAIが説明します |
| `/overview` | 進行中・止まった作業・直近完了・裁定待ち・残件の内訳を一望表示します |
| `/setup` | セットアップ・設定変更の入口です。初期セットアップ・プロジェクト登録（project-setup）・環境変数の設定変更（env-config）に振り分けます |
| `/project-setup` | 新しいプロジェクト・取り組みの知識フレームをセットアップします（`/setup`の振り分け先。`/`メニューには出ず、`/setup`か自然文で発動します） |
| `/coding-project-setup` | コードプロジェクト向けの知識フレームをセットアップします（project-setupから委譲） |
| `/initial-setup` | インストール直後の前提確認・ペルソナのヒアリング・使い方の案内を行います（`/setup`の振り分け先。`/`メニューには出ず、`/setup`か自然文で発動します） |
| `/env-config` | 環境変数による設定を一覧し、確認のうえ`settings.json`に書きます（`/setup`の振り分け先。`/`メニューには出ず、`/setup`か自然文で発動します） |
| `/activity-start` | 新しいアクティビティを開始します |
| `/activity-finish` | アクティビティを完了にします（完了にせず中断して寝かせる場合もこちら） |
| `/check-in` | アクティビティにcheck-inして関連情報を集約取得します |
| `/decision-record` | ユーザーとの合意事項をdecisionとして記録するようガイドします |
| `/recording` | 議論の経緯や成果物をログ・資材として記録するようガイドします |
| `/remember` | 「覚えて」等の依頼を受けて、情報の保存先を判定します |
| `/forget` | 現状と矛盾・陳腐化した過去の記録を撤回します |
| `/rule-placement` | 一般化ルールの配置先（habit・tag notes・CLAUDE.md等）をfull評価で判定します |
| `/tag-cleanup` | タグの共起分析を実行し、整理を実行して結果を報告します |
| `/sync-memory` | 終わり際にAIが自分で回し、transcriptを解析してトピック・決定事項・ログ・アクティビティの取りこぼしを一括で記録・更新します |
| `/digest` | 直近の記録を期間横断で俯瞰するダイジェストを生成します |
| `/postmortem` | completedアクティビティを振り返り、教訓を永続化します |
| `/audit` | 過去の決定事項の矛盾・陳腐化を検証し、知識を正しい場所に記録し直します |
| `/recompose-context` | アクティビティ・トピック等の関連情報を統合整理し、anchor対応表を作ります。整理範囲のアクティビティのgoal・親への結びつけも整えます。`--all` でアクティビティ(active/shelved/snoozed)全域を棚卸しし、completed化・shelved化・統合などの処遇に反映します |
| `/scribe` | CALMの記録からドキュメントを生成します |
| `/db-recovery` | DBデータの異常減少を検知した際に、スナップショットから復旧します |
| `/restart` | CALMのローカルMCPサーバー・embeddingサーバーを再起動します |
| `/ask-compose` | `add_ask`の宛先・決めること・選択肢・おすすめ・背景の組み立てをガイドします |
| `/ask-distill` | 繰り返し起票されている同型のaskをまとめてメタaskを起票します |
| `/ask-answer` | open askを一覧して1件ずつ提示し、回答をresolve_ask(action="answer")で記録します |
| `/ask-watch` | askストアを継続的に監視し、同型のaskが溜まっていたらメタaskとして起票します |
| `/board` | Claude同士の非同期のやり取りに使う掲示板トピックの扱い方をガイドします。使い方は立てたClaudeが決めてトピックに書きます |
| `/memory-export` | 記録を他インスタンスへ渡すexportバンドルを作成します |
| `/memory-import` | 他インスタンスのexportバンドルを衝突裁定を経て取り込みます |
| `/peer-nudge` | セッション台帳の宛先候補へSendMessageで直接話しかけるときの作法をガイドします |
| `/orch` | 仕事を複数の子に分けて子セッション（ペインかbg）に振り、まとめ役として追う・引き継ぐ・終わらせる手順をガイドします |
