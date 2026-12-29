# セットアップ

[← README](../README.md)

## インストールすると何が起きるか

CALMは`$HOME`配下にいくつかのファイルを生成し、hookを全イベントに登録します。

**書き込み先**

| 種別 | パス | 内容 |
|------|------|------|
| データベース | `~/.claude/.claude-code-memory/discussion.db` | トピック・決定事項・ログ・アクティビティ等 |
| スナップショット | `~/.claude/.claude-code-memory/snapshots/` | 既定12時間毎・最大5世代の定期バックアップ |
| 送り直し待ちの記録 | `~/.claude/.claude-code-memory/held-writes/` | 書き込みの途中で接続が切れた記録の中身（本人だけが読める権限）。送り直せたら消える。入らなかった物は`rejected/`に30日残る |
| 振る舞い（habits）投影 | `~/.claude/rules/cc-memory-habits.md` | habits DBから自動生成。**手編集は次回同期で上書きされて失われます** |
| サーバーログ | `~/.claude/.claude-code-memory/logs/` | `server.log`（通常ログ）と`server.stderr.log`（起動直後の致命的失敗用。起動のたびに上書き）。`CALM_DB_PATH`を変えている場合はそのDBと同じ階層の`logs/` |
| hook発火ログ・状態ファイル | `~/.cc-memory/`, `~/.cache/cc-memory/` | 内部IDブロック時のログ、embeddingサーバーのログ、セッション別名対応表、ask通知ファイル等 |

**hooksの登録内容とコスト**

SessionStart(4スクリプト。立ち位置の表示はcompact時のみ。Codexは振る舞いの全文を毎回出す)・Stop・UserPromptSubmit・MessageDisplayに加え、PreToolUse・PostToolUse・PostToolUseFailureは`matcher: "*"`で登録されており、**ツール呼び出し1回ごとに`uv run python`で新規プロセスが起動します**。初回の`uv run`は依存関係の解決・インストールが走るため重く、2回目以降はvenvがキャッシュされるため起動コストは小さくなります。PreToolUseの内部IDリーク防止hookは、cwd上方の`pyproject.toml`の`[project].name`がCALM自身のプロジェクト名と一致する場合のみ実際にブロック判定を行うため、通常のユーザープロジェクトでは判定自体は常にno-opで通過します（プロセス起動自体は発生します）。

**無効化スイッチ**

振る舞い投影は環境変数`CALM_HABITS_RULES_EXPORT=0`で止められます（既存の投影済みファイルはプレースホルダで上書きされたまま更新されなくなります）。他の環境変数は[設定](#設定)を参照してください。

**アンインストール後の残置物**

`claude plugin uninstall`はプラグイン本体を削除しますが、上記の`$HOME`配下への書き込み（DB・スナップショット・rules投影ファイル・ログ）と、埋め込みモデルのダウンロードキャッシュ（`~/.cache/huggingface`、詳しくは[初回起動が重い理由](troubleshooting.md#初回起動が重い理由)を参照）は自動削除されません。不要になった場合は手動で削除してください。

## 設定

`~/.claude/settings.json`の`env`フィールドで以下の環境変数を設定すると、デフォルト値をオーバーライドできます（`/calm:setup`から設定変更を選ぶと、一覧の表示と書き込みをAIが手伝います）。設定を変えたら、MCPサーバーの再起動が必要です。`/calm:restart`（プラグイン更新と再起動を行う）はClaudeが自分で実行しますが、ユーザーが打ってもかまいません。未設定の項目はデフォルト値で動作するため、ゼロコンフィグで使用可能です。ここに載せているのは利用者が調整する機会が多いものの抜粋です。挙動の内部調整用に他にも環境変数がありますが、必要になったら`/man`でAIに聞いてください。

| 環境変数名 | デフォルト | 説明 |
|-----------|-----------|------|
| `CALM_DB_PATH` | `~/.claude/.claude-code-memory/discussion.db` | データベースファイルのパス |
| `CALM_ABSENT_ASK_MINUTES` | `10` | 応答の最後に依頼欄を書いたまま人の返事がこの分数無ければ、依頼欄をaskにする。0で無効。ベータ機能 absent-ask を有効にしたときだけ効く |
| `CALM_ASK_RECEIVER` | `auto` | 人に回すaskを誰が人に見せるか。`auto`はオーケストレーター（Duetのメインのチャット、/orchのセッション）がいればそこ、いなければ受け箱（askボード）。check_inで届く一覧は`CALM_ASK_SHOW_LIMIT`件ぶん中身を出す。`orchestrator`はオーケストレーターだけが出し、check_inで届く一覧は件数だけにする。`inbox`は受け箱だけが出し、オーケストレーターは件数だけ伝える。CALMサーバーが読む（check_inで届く一覧と`get_config`の`ask_presentation`）ため、変更はサーバーの再起動後に効く。サーバーを別に起動しているならその環境に置く |
| `CALM_ASK_SHOW_LIMIT` | `3` | オーケストレーターとcheck_inで届く一覧が一度に人に見せるaskの件数（期限の近いもの・多くの作業を止めているものから。`get_asks`の先頭）。残りは件数だけ。askボードは全件を並べる。0〜10。置き場所は`CALM_ASK_RECEIVER`と同じ |
| `CALM_HEARTBEAT_TIMEOUT` | `20` | ホットアクティビティ判定の閾値（分） |
| `CALM_GOAL_RECHECK_HOURS` | `6` | goalの担い手human/external条件で要確認フラグを立てるまでの経過時間（時間） |
| `CALM_UNATTENDED_PICKUP` | `1` | 回答済みのaskと掲示板の返事が15分たっても片づいていないとき、CALMサーバーが記録だけをするClaude（`claude -p`、モデルは`sonnet`）を起動して記録する。Claudeの利用枠を使う（24時間に30件まで）。0で無効。CALMサーバーが読むため、変更はサーバーの再起動後に効く |
| `CALM_IDLE_SWEEP_MINUTES` | `30` | 人の発話が途絶えてこの分数経ったら、セッションを起こしてsync-memory（最小形・無言）で取りこぼしを掃かせる。記録だけして文章は出さない。同じ発話には1回だけ。記録役が付いているセッションでは、記録役が書いた分は書き直さず、記録役が退避した決定事項の候補を閉じさせる。Claudeのサブスクリプションではメインの会話のキャッシュが1時間持つため、50分くらいまでなら起こしたときの読み直しがキャッシュから安く済む（起こすのは指定より少し遅れる。APIキー利用では5分で切れるので、値によらず読み直しは同じ費用。キャッシュの持ちはClaude Code側の仕様で変わりうる）。0で無効。ベータ機能 idle-sweep を有効にしたときだけ効く。hookが読むため`~/.claude/settings.json`の`env`で設定する |
| `CALM_ONEOFF_AUTOCLOSE_DAYS` | `14` | 一回きりの相談・調査（intentがdiscuss・investigate・research・相談だけのin_progressアクティビティ）を、動きの無い日数がこの値に達したら自動で閉じる。日数は、仕事が進んだ時刻（窓の動き・結んだ記録・答え・条件の充足など）から数え、説明やタグの書き直しでは戻らない（ただし7日以内に触られた作業と、作業者が止まっているわけを書いてからこの日数がたっていない作業は閉じない。下の2つも同じ）。0で無効。CALMサーバーが読むため、変更はサーバーの再起動後に効く |
| `CALM_STALE_AUTOCLOSE_DAYS` | `30` | 止まった作業（続いているプロジェクトでないdomainのin_progress・pending・期限切れsnoozedアクティビティ。intentは問わない）を、動きの無い日数がこの値に達したら最初のcheck_inで自動で閉じ、閉じたものをその応答に一度だけ出す。askボードに出ている作業、pinされた作業、未判定goalの作業（自動の束は除く）、未完了の作業と繋がっている作業は残す。閉じたものは `check_in` で再開できる。0で無効。CALMサーバーが読むため、変更はサーバーの再起動後に効く |
| `CALM_PROJECT_STALE_DAYS` | `60` | 続いているプロジェクト（作る仕事のintentが4分の1以上のdomain）の止まった作業を、動きの無い日数がこの値に達したら自動で閉じる。残す条件は `CALM_STALE_AUTOCLOSE_DAYS` と同じ。0で無効。CALMサーバーが読むため、変更はサーバーの再起動後に効く |
| `CALM_AUTOCLOSE_KEEP_DOMAINS` | （空） | 止まった作業の自動クローズ（`CALM_STALE_AUTOCLOSE_DAYS`・`CALM_PROJECT_STALE_DAYS`）で閉じないdomain。カンマ区切りで、`domain:` は付けない（例: `calm`）。一回きりの相談・調査の自動クローズには効かない |
| `CALM_TIDY` | `1` | 作業を開いた応答に、溜まった片付けを1件だけ添え、開いた窓に片付けさせる。添えるのは、条件が全部済んで判定だけが残ったgoal、人の確認だけが残ったgoal、返事の無い人待ち、食い違ったままの決定、止まっているのに自動では閉じられない作業のどれか。判定・取り下げ・棚上げは窓が道具で行い、サーバーは勝手に変えない。0で切る。CALMサーバーが読むため、変更はサーバーの再起動後に効く |
| `CALM_WAIT_RECHECK_DAYS` | `30` | 返事の無い人待ちを、まだ要るか確かめ直すまでの日数。過ぎたものは片付けの1件として窓に渡り、大事なものだけ人に「まだ要る・済んだ・やめる」で聞き、ほかは聞かずに閉じる。0で人待ちを片付けに出さない。CALMサーバーが読むため、変更はサーバーの再起動後に効く |
| `CALM_AUTO_BUNDLE` | `1` | check_inのたびに、未完了の作業同士のつながりを読み、束ねる親が要るところに「[統合] <共有している記録の題>」の作業とgoalを作り、子ごとの条件で束ねる。つながりは、同じ記録（決定・資材・ログ・閉じた作業）を2件以上共有する（topicは半分に数え、開いている作業の6件以上から参照される記録は数えない）か、依存（depends_on）がある組で、30日以上動いていない作業は入れない。goalの条件で親子になっている作業は、木の頂点としてまとめて数える。つながった群に、どのgoalの条件にも入っていない頂点が `CALM_AUTO_BUNDLE_MIN` 件以上（依存のある2件でもよい）あれば束ねる（1回に新しく作る束は2つまで）。群に自動の束が1つあればそこへ足し、人が立てた「[統合]」や束が2つ以上ある群には触らない。各条件のnoteに束ねた理由を残す。子が全部閉じた束は自分で閉じ、どの子も完了しないまま開いた子が1つになった束は、その子を放して閉じる。違う子は条件をwaivedにすれば外れ、束を棚上げにすれば子は放される。0で無効 |
| `CALM_AUTO_BUNDLE_MIN` | `3` | 自動で束ねるのに要る作業の数（つながった群の、どの束にも入っていない頂点の数）。依存でつながった2件はこの数に満たなくても束ねる。2未満は2として扱う |
| `CALM_AUTO_BUNDLE_RECENT_DAYS` | `14` | つながった群のどれかが、動きの無い日数がこの値未満のときだけ新しく束ねる |
| `CALM_TIER2_MAX_AGE_DAYS` | `7` | アクティビティ一覧の階層2にin_progressアクティビティを載せるupdated_at上限（日） |
| `CALM_TIER2_MAX_ITEMS` | `5` | アクティビティ一覧の『優先』に出す件数の上限。一覧はCALMサーバーが組むため、変更はサーバーの再起動後に効く。増やすときは`CALM_INJECTION_BUDGET_ACTIVITIES`も上げる（`CALM_TOTAL_INJECTION_BUDGET_CHARS`（既定12000）を超える値にすると一覧が出なくなる） |
| `CALM_PIN_SURFACE_DECAY_DAYS` | `60` | pinnedアクティビティが階層2表示を維持できるupdated_at上限（日） |
| `CALM_RECENCY_DECAY_RATE` | `0.0119` | 検索の時間減衰率 |
| `CALM_PRECEDENT_BUDGET_CHARS` | `24000` | `pull_precedents`が本文展開（decision＋reason）に使う文字数予算 |
| `CALM_SYNC_DISABLE_RETROSPECTIVE` | `false` | `/sync-memory`のふりかえりセクションを非表示にする |
| `CALM_SNAPSHOT_INTERVAL` | `12` | スナップショット取得間隔（時間） |
| `CALM_SNAPSHOT_MAX_COUNT` | `5` | スナップショット最大保持数 |
| `CALM_SNAPSHOT_ANOMALY_THRESHOLD` | `100` | 行数減少の異常検知閾値（件） |
| `CALM_TELEMETRY` | `false` | 検索語・取得した記録・添付の提示・宛先候補・判例の引き当ての記録を、手元のDBに残すか（`true`か`1`で残す）。外部へは送らない。無効だと下の検索縮退・クエリ拡張停止の検知は、記録が足りず常に健全扱いになる（全文索引の不整合の検知は効く）。MCPサーバーが読むため、サーバーを別に起動しているならその環境にも置く |
| `CALM_SHARED_AWARENESS_EXCLUDE_REPOS` | 未設定（全部記録する） | セッションが今触っているもの（リポジトリ・ブランチ・変更中のファイル）を記録しないリポジトリ。`owner/name`をカンマ区切りで並べる（例: `myorg/private-repo`）。ログから拾うエラーと外部リソースの記録は止めない（launcherとMCPサーバーの両方が読むため、サーバーを別に起動しているならその環境にも置く） |
| `CALM_SEARCH_HEALTH_WINDOW_DAYS` | `7` | 検索縮退・クエリ拡張停止検知の集計対象ウィンドウ（日） |
| `CALM_SEARCH_HEALTH_MAX_SAMPLE` | `100` | 同集計で見る最大件数（timestamp降順） |
| `CALM_SEARCH_HEALTH_MIN_SAMPLE` | `20` | 同集計の判定に必要な最小サンプル数（未満なら常に健全扱い） |
| `CALM_SEARCH_HEALTH_DEGRADED_RATIO` | `0.2` | 検索の縮退率がこの値以上なら異常とみなす閾値 |
| `CALM_SEARCH_HEALTH_QE_FIRE_FLOOR` | `0.0` | クエリ拡張の発火率がこの値以下なら異常とみなす閾値 |
| `CALM_PROJECTION_MANIFEST_MAX_ITEMS` | `30` | intelligently habitsマニフェストの掲載件数上限 |
| `CALM_PROJECT_ROOT` | 自動解決（`CLAUDE_PLUGIN_ROOT` → `git rev-parse --git-common-dir`） | `embedding_server`を起動するプロジェクトルート。優先順位は 明示設定 → プラグイン実行時は`CLAUDE_PLUGIN_ROOT`の値から自動設定 → `embedding_server`自身の`git rev-parse --git-common-dir`解決 → いずれも失敗した場合はRuntimeError。加えて`/calm:restart`（強制再起動）実行時は、上記のいずれでも未設定であれば`restart_service`自身も同じgit-common-dir解決（gitリポジトリでなければ再起動に使うプロジェクトルート）で先回りして設定する。通常は自動解決されるため設定不要だが、いずれの自動解決にも失敗する環境（gitリポジトリ外かつ`CLAUDE_PLUGIN_ROOT`も未設定）では明示設定が必要 |

環境変数は `CALM_` 接頭辞に統一されている。旧名（`CCM_` / `CC_MEMORY_`）も当面はフォールバックとして読まれるが、新名が設定されていればそちらが優先される。

### ベータ機能

まだ固まっていない機能は、main に入っていても既定では動かない。使うときは `~/.claude/settings.json` の `env` に `CALM_BETA` を書き、有効にする機能の名前をカンマ区切りで並べる（例: `"CALM_BETA": "absent-ask,panes"`）。未設定ならすべて無効。hook と、Claude が Bash で動かすスクリプトはセッションの環境を受け継ぐので、書いたら新しく開いたセッションから効く（Claudeに渡す指示文はベータ機能の有無で変えないので、MCPサーバーの再起動は要らない）。一覧に無い名前は何も有効にせず、セッション開始時とサーバー起動時のログに、近い機能名を添えて知らせる。

機能ごとに見直し日（`src/beta.py` の `BETA_REVIEW_ON`）があり、過ぎると、その機能を有効にしている人の check_in に知らせが1行出て、Claude が使われているかを確かめる。

フラグは `src/beta.py` の `is_enabled` で読む。機能の一覧は同じファイルの `BETA_FEATURES` が正で、下の表はそれと揃える。

| 機能名 | 中身 |
|---|---|
| `absent-ask` | 応答の最後の依頼欄（`## 依頼`）に人の返事が無いまましばらく経つと、依頼欄を自動でaskにして受け箱へ回し、回答が来たらセッションを起こす。応答の末尾の欄が `宛先: Claude` のようにClaudeだけを指す行で始まるひとかたまりの頼みなら積まない（宛先の無いもの、空行や小見出しで続きがあるもの、人が出てくるものは人宛て）。待ち時間は `CALM_ABSENT_ASK_MINUTES`。無効なら依頼欄は会話の中に残るだけで、askは作られない。作り済みの自動askは、無効にした後も人がそのセッションに戻れば（発話でも `/clear` でも）取り下げられる。人が戻った・新しい依頼に置き換わったことで取り下げても答えは確かめていないので、goalのある作業では待ち（goalの人の条件）が残る。残った待ちは次の発話で Claude に知らせ（`/clear` で下げた分は知らせない）、`check_in` のgoalにも出る |
| `idle-sweep` | 人の発話が途絶えてしばらく経ったら、セッションを起こして記録の取りこぼしを無言で掃かせる。待ち時間は `CALM_IDLE_SWEEP_MINUTES` |
| `recorder` | 記録役（別セッションで記録だけをする補助）を `scripts/recorder.py start` で付けられるようにする。記録は話しているセッションがその場で書くのが本筋で、記録役は長い作業を引き継ぐときだけ明示的に付ける。自動では付かない |
| `panes` | 子セッション・相談役を `scripts/spawn_pane.py` で tmux の新しいウィンドウに対話セッションとして起こせるようにする（窓口が tmux の中で動いているときだけ）。ペインの子は報告のあとも残り、続きを頼める。無効なら子は bg（`claude --bg`）の単発で振り、報告したら終わる |
| `improvement-notes` | 最初のcheck_inの応答に、使っていて気づいた改善案を作業を止めずに `report_signal(kind="friction")` へ残すよう一言添える。リモート接続でも出る。残した案は定期の改善スキャンが拾う |
| `skill-cards` | 手順カード（手順・ワークフロー・長めのルール）を、発話に関係するときだけそのターンに届ける（`hooks/skill_card_hook.py`）。当たったカードの見出し（短いものは本文ごと）が出て、何も当たらなければ何も出ない。sync-memory が、その場で通った手順をカードに書く。カードを書く・開く・アーカイブするツール（`write_skill_card` / `get_skill_cards`）はフラグに関係なく使える |
| `human-words` | 人の発言を手元のDBに原文で控え（`human_words`）、決定か対象の事実に引用で結ばれるまで残す。名前・値・状態を言ったのに結ばれていない発言は、次の発話か次のCALMの応答で1行確かめる。結ばれないまま窓が閉じた分は、次に同じ作業を開いた窓と、人に聞く前の`find_answers`に出る。人が決めた決定には元の言葉の引用（`ask.answer`）が要るようになる。人のいない窓（`claude -p`・`claude --bg`・ペインで起こした子）の依頼文は控えない。控えは別の機械からの接続やコネクタには渡さない。鍵やパスワードらしい部分は伏せ、結ばれた発言の本文は1日、結ばれない発言は30日で消える |
