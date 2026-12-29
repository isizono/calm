# トラブルシューティング

[← README](../README.md)

## 動作確認

### 初回起動が重い理由

前提条件は[前述](../README.md#前提条件)のuv・Claude Codeバージョン・Python 3.12の3点です。embeddingサーバーの起動先（`CALM_PROJECT_ROOT`）はMCPサーバー起動時にClaude Codeが渡す`CLAUDE_PLUGIN_ROOT`から自動設定されるため、gitリポジトリでの利用は前提になりません（詳細は[設定](setup.md#設定)の`CALM_PROJECT_ROOT`項を参照）。

初回起動が重いのは主に2つの理由によります。

1. 初回の`uv run`で依存関係（sentence-transformers等）を解決・インストールする
2. 初回のembedding呼び出し時に、埋め込みモデル`cl-nagoya/ruri-v3-70m`（本体約270MB、トークナイザー等を含め合計約290MB）をHugging Face Hubから取得し`~/.cache/huggingface`にキャッシュする

いずれもネットワーク接続が必要で、2回目以降はキャッシュ済みのため高速です。embeddingサーバーはMCPサーバー起動と同時には立ち上がらず、検索やcheck-in等で最初にembeddingが必要になったタイミングで遅延起動します。

### 正常に動いているかの確認

1. Claude Codeで`/mcp`を実行し、calmサーバーがconnected状態であることを確認する
2. `/man`を実行し、使い方の案内が返ってくることを確認する（MCPツール呼び出しの疎通確認を兼ねる）
3. `~/.claude/rules/cc-memory-habits.md`が生成されていることを確認する（投影の確認。サーバーの起動だけでは作られず、セッションの最初のcheck_inか振る舞いの追加・更新で作られる）
4. embeddingサーバーの疎通: 検索やcheck-in等を一度実行した後、`curl http://localhost:52836/health`が`{"status": "ok"}`を返すか確認する（一度もembeddingを呼んでいない場合は未起動なので接続不可が正常）

## よくある詰まり

| 症状 | 対処 |
|------|------|
| プラグイン更新後もコードの変更や新しいツールが反映されない | `/restart`でMCPサーバーを強制再起動する |
| 決定事項・アクティビティ等の記録が急に減った・消えたように見える | `/db-recovery`でスナップショットからの復旧を検討する |
| 検索が過去の記録を拾わない／精度が低い | embeddingサーバーが未起動か古い可能性がある。`/restart`で再起動する（embeddingサーバーも一緒に入れ替わる）（`search`応答の`degraded: true`はベクトル検索が利用不可だったことを示す） |
| MCPツールが使えない・CALMサーバーに接続できない | `/mcp`から再接続する。直らなければ`/restart` |
| 記録ナッジやcheck_inで届く通知の一部が理由もなく出なくなった | hookがfail-openで例外を握っている可能性がある。[hookが黙って失敗したときに気づく](#hookが黙って失敗したときに気づく)を参照 |

## hookが黙って失敗したときに気づく

embeddingサーバー起動失敗・検索の`degraded`については[よくある詰まり](#よくある詰まり)を参照してください。ここではその表に無い、hookのfail-open沈黙について書きます。

CALMのhookはfail-open設計であり、1つのhookが例外を投げてもClaude Codeの他の操作（tool呼び出し・セッション開始等）を止めない。この設計自体は意図的だが、失敗は既定では標準エラー出力にしか残らず、記録ナッジやcheck_inで届く通知の一部が黙って消えても「何も起きていない」ように見える。

以下のhookは、hook本体のコードが実行された後に起きた例外を`signal_events`テーブルへ`kind: machine_error`として記録する。`get_signals`ツールで確認できるほか、1件でもあればcheck_inの`env.notices`の「未トリアージのシグナル」行にも件数が現れる。サーバー側のcheck_inの一覧・通知の各節が失敗した場合（`checkin:section:<節名>`）も同じく記録される。

- SessionStart hook本体が失敗した場合（`hook:session_start`）
- Stop hookの記録ナッジ（`logs_sparse`判定）が失敗した場合（`hook:stop:logs_sparse`）
- Stop hookの、人の前の答えとの照らし合わせが失敗した場合（`hook:stop:past_answer`）
- Stop hook本体が失敗した場合（`hook:stop`）
- UserPromptSubmit hookが失敗した場合（`hook:user_prompt_submit`）
- PreToolUseの内部IDリークブロックhookが失敗した場合（`hook:preblock`）
- PreToolUseのbg起動拒否hookが失敗した場合（`hook:deny_nested_bg`）
- 質問の道具の直前に人の前の答えと照らすhookが失敗した場合（`hook:ask_recheck`）
- 調べものの要点を残すよう促すhookが失敗した場合（`hook:research_nudge`）

venvの破損や依存パッケージの欠落でhookがimport時点で落ちた場合は、この記録自体が動かず標準エラー出力のみに残る（記録機構自体がDB層のimportに依存するため）。表示専用hook・transcript sanitize系hookも現状この記録の対象外。頻発する場合は`get_signals`で`source`（`hook:section:<セクション名>`等）を確認し、原因を調査する。

上記はhook自身が壊れた場合の記録。これとは別に、PreToolUseの内部IDリークブロックhookとbg入れ子起動ブロックhookは、正常に動作して呼び出しをdeny（拒否）したときに`kind: guard_block`として記録する。人が前に答えた問いを止めたとき（`hook:stop:past_answer`・`hook:ask_recheck`）も同じ。同じhook・同じ規則の拒否は1行に畳まれるため、`get_signals(kind="guard_block")`で誤検知・検知漏れの傾向を件数で確認できる。
