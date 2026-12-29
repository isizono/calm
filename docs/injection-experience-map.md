# 注入体験マップ

## 0. 読み方

本ドキュメントはAIエージェントへの自動注入面（`check_in`応答、MCP instructions、SessionStart hook）ごとに、予算（字数上限の目安）と保証種別を一覧化したものである。仕様凍結を目的とせず、注入量の膨張を検知・議論するための作業用ドキュメントとして扱う。

一次情報は各注入面を実装するコード（`src/services/checkin_notices_service.py`、`src/services/dashboard_service.py`、`src/services/checkin_tier_service.py`、`src/main.py` の instructions 組み立て、`hooks/session_start_hook.py`）であり、本ドキュメントと食い違った場合はコードが正である。

### 保証種別の凡例

- **complete**: 対象データを全件配信する。省略・切り詰めは発生しない
- **selected+remainder**: 上限件数まで選抜して配信し、選抜から漏れた件数を機械算出して明示する。分母（選抜対象の母集団）は選抜規則と独立に定義される
- **truncated+count**: 予算超過時に本文を切り詰め、欠損件数を明示する

## 1. SessionStart hook

`source == "compact"` のときだけ、check-in中のアクティビティの題名・状態・goalのlabelと次の一手、人が言ってまだ記録に結ばれていない言葉（ベータ機能`human-words`、最大5件）、transcript pathを出す（check-inが無ければtranscript pathだけ）。Claude Codeでは、それ以外のsourceは何も出さない。

Codexは`~/.claude/rules`を読まないため、どのsourceでも常時の振る舞いの全文（予算による打ち切りなし）を出し、それ以外の振る舞いは題の一覧を出す（9,000バイトを超えるときは件数だけ）。compactではこの後ろに上の立ち位置の表示が続く。一覧・askなどcheck_inの応答に添えるものは出さない。リモート接続（`CALM_URL`）では手元のDBを開かず、振る舞いはinstructionsに入る分だけが届く。

### check_in応答に添える一覧と通知

check_inを呼ばないセッションには、一覧とDB異常の警告は届かない（instructionsだけが届く）。

`env.dashboard`・`env.notices`は同じ呼び出し元の最初のcheck_inにだけ付き（呼び出し元を特定できなければ毎回、サブエージェントには付けない）、`env.nearby_sessions`は該当があれば毎回、`env.alerts`はDB異常が続く間は毎回付く（ヘルスチェックを走らせるのは、サーバー起動時、呼び出し元を特定できるときはその最初のcheck_in、前回が異常だったとき、定期スナップショットの取得間隔を過ぎたとき）。いずれも`check_in`の全体予算の外である。

| 節 | 予算（字） | 保証種別 | 備考 |
|---|---:|---|---|
| env.alerts（DB異常減少の警告） | 上限なし（異常時のみ） | complete | 正常時は無し |
| near_activities（近い作業と相手の窓） | 近い作業2件＋同じ作業1件、窓は作業ごとに2つ（`near_activity_service.MAX_ACTIVITIES`・`MAX_WINDOWS`） | selected | check_inと`add_activity`の応答の最初のキー。題と説明の近い作業を最後に動いた時刻つきで出し、生きた窓がいれば名前・話しかけ方・どちらが先に入ったかを添える。窓がいるときは段取りの決め方の案内も付く。無ければ非表示。check_inではサブエージェントに付けない |
| env.nearby_sessions（近くにいる他のセッション） | 最大5件（`session_roster_service.NEARBY_MAX`） | selected | check_inのたびに付く（サブエージェントには付けない）。セッション台帳で生きている他のセッションを、同じ作業→近いトピック→最後に動いた順に並べ、ランタイム・機械・作業の題・別名・最後に動いてからの分を出す。いなければ非表示 |
| 応答の末尾の「共有意識」（同じものを触っている別のセッション） | 1回の応答に最大2件（`session_notes_service.PER_RESPONSE_MAX`）、急ぎを除いて1セッション1日5件（`PER_DAY_MAX`） | selected | 全ツールの応答。check_in・目印の変化の後に応答の外で突き合わせ、強い一致があるときだけ、次のツール呼び出しに1件1〜2行で付く（サブエージェントには付けない）。障害の対応が重なった急ぎは両方のセッションに付き、どちらが続けるかを相手と決めるよう促す。無ければ非表示 |
| env.notices: 自動クローズ | 0（閉じたものがあるときだけ ≤400、`config.INJECTION_BUDGET_ONEOFF_AUTOCLOSE_CHARS`） | selected+remainder | 14日（`config.ONEOFF_AUTOCLOSE_DAYS`、0で無効）以上動きの無い一回きりの相談・調査、30日（`config.STALE_AUTOCLOSE_DAYS`、0で無効）以上動きの無い止まった作業（続いているプロジェクトでないdomainのもの）、60日（`config.PROJECT_STALE_DAYS`、0で無効）以上動きの無い開発の作業（続いているプロジェクトのdomainのもの）を一覧の前に閉じ（いまcheck_inしているアクティビティと、`config.AUTOCLOSE_KEEP_DOMAINS`のdomainの作業は除く）、題名と閉じ方（completed/shelved）を閉じた回にだけ出す。予算に収まらない分は「他N件」に畳む |
| env.notices: 自動の束ね | 0（束ねた・閉じた束があるときだけ ≤400、`config.INJECTION_BUDGET_AUTO_BUNDLE_CHARS`） | selected+remainder | 自動クローズの後に、子が全部閉じた自動の束を閉じ、同じ記録を共有する・依存でつながる作業の群に、束の無い頂点が`config.AUTO_BUNDLE_MIN`件以上（依存のある2件でもよい）あれば「[統合]」に束ねる（`config.AUTO_BUNDLE`、0で無効）。作った・足した束と子の件数、束ねた理由（40字まで）、閉じた束を、した回にだけ出す。予算に収まらない分は「他N件」に畳む |
| env.dashboard（一覧+未表示+固定ナビ） | ≤4,000（`config.INJECTION_BUDGET_ACTIVITIES_CHARS`） | selected+remainder | 階層1（別セッション作業中）は全件表示。階層2（優先）は in_progress かつ7日以内、または pinned（60日decay）の中から上位N件（`config.TIER2_MAX_ITEMS`、既定5）を表示。行は `#id タイトル` の形式。goal条件がactivity束縛の親には、未完了の子を `\|` `├-` `└-` で行の下にぶら下げ、行末尾に子の内訳（✓達成 ▷着手できる ◷待ち ✕失敗）を付ける。子は階層1・2の候補プールから除外し（親の下にのみ出す）、末尾の『未表示』節にdomain別の件数と直近更新2件の例示を出す（親の下に出た子は数えない）。未表示のいるdomainが5個以上のときは、件数上位3 domainのみ例示し、残りは名前と件数だけの1行に畳む。active な activity が1件も無いときは固定ナビのみ返す |
| env.notices: 版ずれ | ≤300（`config.INJECTION_BUDGET_VERSION_CHECK_CHARS`） | complete | 稼働中サーバー自身の版と、インストール版（`installed_plugins.json`から解決）が異なる場合のみ1行。インストール版に入っていてまだ動いていない直しの件数を添える。解決できない場合（gitのチェックアウト）は、起動後に同じ場所へ直しが入ったときだけ出す |
| env.notices: 動いたか確かめる直し | 0（番の来ているものがあるときだけ ≤400、`config.INJECTION_BUDGET_FIX_CHECKS_CHARS`） | complete | 件数だけを1行（1つの窓が確かめるのは3件まで）。新しく入った直しは1つの窓に1回、結果が残らないまま14日たったものと見直し日を過ぎた試しの機能（使っているときだけ）は1日1回。サブエージェントとheadlessの窓には出さない。中身は`check_fixes`で引く |
| env.notices: 検索の劣化 | ≤300（`config.INJECTION_BUDGET_SEARCH_HEALTH_CHARS`） | complete | 閾値超過時のみ1行。signal_eventsにも記録する。全文索引の照合は定期スナップショットと同じ間隔で行い、前回不整合があった間は毎回行う |
| env.notices: 未トリアージのシグナル | ≤500（`config.INJECTION_BUDGET_SIGNALS_CHARS`） | complete | 件数をkind内訳付きで1行。ツール引数の渡し間違いは数えない（傾向は`audit_workflow`で見る）。0件時は非表示 |
| env.notices: open ask + 回答済み未捌き | ≤1,200（見出し・meta行・meta向けCTA・全体CTAが必須要素だけでこれを超える極端な場合は例外） | meta: 必須要素として常時complete（ただしmeta本文の合計が概ね1,000字前後（実績値：meta10件×約100字）を超えると、見出し・meta向けCTA・全体CTA分（2バケットで約70〜100字）を含めた必須要素合計がbudget_chars（1,200字）を超え、injection_compositorの機械的な末尾切り詰めに委ねる。件数の明示はしない）/ 非メタ: selected+remainder | open ask（status='open'）と回答済み未捌き（status='answered' AND triage未了）をバケットごとにタイトル表示。open askの非メタは重要な順に`config.ASK_SHOW_LIMIT`件（`CALM_ASK_SHOW_LIMIT`、既定3）、`CALM_ASK_RECEIVER=orchestrator`では件数と注記だけ。回答済み未捌きの非メタは5件。見出し・meta行・meta向けCTA・全体CTAを必須要素として先に確定し、非メタ本文と「他N件」の残り件数行はその残り予算内でのみ追加する（kind='meta'のaskは各バケットの表示上限に関わらず常時全件表示、非メタは表示上限または残り予算を超えたら「他N件」に縮退）。両バケットとも0件時は非表示。回答済み未捌きのうち拾い手のいないもの（質問した窓も、止めている作業とその上の統合の作業の窓も残っていない）には「［拾い手なし］」の目印と、引き取る手順の1行（目印の付いた行を出すときだけバケットの末尾に置き、予算から先に取り置く。サブエージェントとheadlessの窓には出さない）を足す |
| env.notices: 改善案の案内 | ≤300（`config.INJECTION_BUDGET_IMPROVEMENT_NOTES_CHARS`） | complete | ベータ機能 improvement-notes が有効なときだけ出す |

## 2. check_in応答

下表の保証種別は、各フィールドをその場で組み立てる時点でのものである。組み立て後、
`response_budget`（応答dictと方針だけを入力に取る独立モジュール）が応答全体10,000字の
予算を適用する。次の4つの枠はこの10,000字に数えない。

- `control`（goal/asks/dependencies等）: 3,000字の天井を持つが、超えても`truncated.control_over`を立てるだけで畳まない（字数の天井は実質無く、件数の上限だけが効く）
- `env.tag_notes`: 6,000字の天井。超えると大きいnotesからポインタへ畳む
- `env.subjects`: 2,000字の天井。超えると事実→対象の順に畳み、件数を`more_facts`・`more`に出す
- `anchor.pinned`: 字数の天井を持たず、本文ごと出す件数の上限（10件、`config.CHECKIN_PINNED_MAX_ITEMS`）だけを持つ

予算に数える枠の超過分は「削る」ではなく「件数と続きへのポインタに畳む」形で縮退する
ため、下表の complete/selected+remainder は「予算内に収まっている限りの」保証と読む。
応答全体の実質の上限は「10,000字＋control＋tag_notes 6,000字＋subjects 2,000字＋pinned」
で、最後の防波堤として応答全体を32,000字（`config.CHECKIN_HARD_MAX_CHARS`、クライアントが
受け取れる応答の大きさから決めた実用上限）に抑える。この上限は`truncated`を付けた後の
応答全体で測り、予算の後に足されるもの（宛先候補のmiddleware、add_activityの外側のキー）
の分として2,000字（と外側のキーの実測分）を空けておく。これを超えたときだけ、まずpinnedを
縮め、それでも超えれば削る枠を超過分だけ狭めた予算でもう一度削り、なお超えれば
`anchor.activity.description`を切る。削った枠のポインタに並べるtopicは先頭5件まで。

| フィールド | 保証種別 | 備考 |
|---|---|---|
| control.previous_windows | selected | 前に同じactivityへ入ったセッションの生死と、最後の記録の後の書き換え。生きているもの・終わったものを各3件、ファイルは5件（残りは件数）まで。activityへ新しく入ったときと、終わったセッションの記録の無い書き換えが残っている間だけ付く |
| context.decisions | selected+remainder | 関連topic横断で新しい順に上位15件（`DECISIONS_FULL_LIMIT`）。`env.coverage.decisions` に "選抜件数/総件数" を明示。全体予算超過時はさらに末尾から削られ、分子も削った後の件数へ書き換わる |
| context.materials | selected+remainder | リレーション経由のカタログ形式。`env.coverage.materials` に総件数を明示。全体予算超過時はさらに末尾から削られ、分子も削った後の件数へ書き換わる |
| catalog.logs / context.latest_log | selected+remainder | 最新1件（`context.latest_log`）はcontent付き、残り（`catalog.logs`）はid+titleのカタログ。`env.coverage.logs` に総件数を明示。全体予算超過時はまずcatalog.logsが末尾から削られ、それでも収まらなければ最新1件がスタブ化される（このときのみ分子が0になる） |
| anchor.pinned | selected+remainder | activity自身とそのタグにpinされた対象をcontent付きで返す。全体予算10,000字には数えず、字数では縮めない。本文を持つ種類（decision・log・material）を合わせて10件（`config.CHECKIN_PINNED_MAX_ITEMS`）まで全文で出し、超えた分はid+title+字数+ポインタのスタブにする（decisions→logs→materialsの順、同じ種類の中は新しくpinした順に数える）。topic・activityのpinは数えずにそのまま出す。応答全体が実用上限（32,000字）を超えたときだけ、種別をまたいだ小さい順に丸ごと残し、枠をまたぐ1件は先頭を残して切りポインタを付け、残りはスタブになる（スタブの方が大きくなる小さな要素はそのまま残す） |
| env.subjects | selected+remainder（2,000字の天井付き） | この作業につながった機械・repoとタグが対応する対象の現行の事実。全体予算10,000字には数えない。天井を超えると、事実の多い対象の末尾から事実を`more_facts`へ、事実が尽きたら末尾の対象を`more`へ畳む（`truncated.subjects_over: true`） |
| env.tag_notes | complete（6,000字の天井付き） | セッション内初回遭遇時のタグのみ（`intent:`は毎回）。対象タグのnotesは全文。合計が天井を超えると大きいnotesから順に、天井超過を示す1行ポインタ（decayとは別の文言）へ縮退する（全体予算10,000字には数えない）。縮退したタグは配信済みにならず、天井の無い書き込み応答、または天井に収まる次のcheck_inで全文が届く。天井を超える状況が続くcheck_inでは全文が届かず、ポインタも1回出したあとは項目ごと出さない（`intent:`は毎回ポインタを出す）。項目ごと出さなくなったあとも`truncated.tag_notes_over: true`は立ったままになる（意図した挙動）。ポインタは同じセッション（サブエージェントは別枠）で1回だけ出る |
| catalog.map | selected+remainder | `get_map` によるリレーショングラフ（depth 1-2）。全体予算超過時に最初に削られる対象で、末尾から間引かれる |

## 3. RULES（MCP instructions）

| 項目 | 予算（字） | 保証種別 | 備考 |
|---|---:|---|---|
| MCP指示文の全文（RULES＋足した節） | ≤2,048（安全マージン1,900） | complete | MCPクライアント側で2,048字を超えると切り詰められる実態があるため、クライアントに届く指示文の全体（`build_instructions()` の戻り値。RULESの後ろに節を足す場合はその節も含み、リモートサーバー向けに頼み方の注記を足した版も含む）がこのハードリミット以内に収まることを回帰テストで保証する。RULESだけでも安全マージン1,900字以内を保つ。RULESの後ろに常時の振る舞いを並べる節を足すなら、使えるのは2,048字からRULESを引いた残りだけで、常時の振る舞いのうち上位だけに絞る。先頭に記録の目的、頼まれたときの順番（検索・アクティビティ・decision・log/material）、記録の決まり（トピック・タグ・find_answers・フィードバック）を置き、末尾に `calm:man` skillへの導線1行を置く |
| always層のhabit | 利用ガイドと合わせて≤2,048（`main.INSTRUCTIONS_MAX_CHARS`） | truncated+count | サーバー起動時とhabitの更新時に、1件1行で利用ガイドの後ろへ足す。入らない分は「他N件 → get_habits」 |

Codexのローカル接続には、上の指示文の代わりに短い利用ガイド（`src/launcher.py` の `CODEX_INSTRUCTIONS`）が届き、always層のhabitは指示文に含まれずSessionStart hookで届く。

## 4. UserPromptSubmit hook

| 項目 | 予算（字） | 保証種別 | 備考 |
|---|---:|---|---|
| 未check-inの一言 | 約415（固定文。Claude CodeではToolSearchの1文を含む。Codexでは最初の一手の1文を抜いて約315。system-reminderのタグは数えない） | complete | アクティビティにcheck-inしていないセッションの、人の発言の1〜3回目だけ出す（Stopのcheck-in催促の猶予ターンと同じ数）。人の発言でないターン・`agent_type`付きの入力では出さない。既存の知らせや記録の促しと同じ1回の出力にまとめる。直近24時間に積まれ、まだ別の窓へ返していない破れがあれば、その作業の題（3件まで）とcheck_inを促す1文を足す |
| 破れの合図 | 約310〜650（固定文。種類ごとに1つ） | complete | 人の発言が「前にも言った」「昨日答えたでしょ」「何度も答えさせないで」「勝手に決めないで」「前と逆」などの言い回しに当たったとき（「前に伝えたとおり直して」「勝手に進めて」のような頼みや許しには当てない）、窓に report_signal で聞き返しの台帳へ積むよう頼む（原因・前の答えの記録・種類を添えて）。発話の本文は保存しない。人の発言でないターン・`agent_type`付きの入力・記録係の作業場所では出さない。自分のaskの回答の知らせ・未check-inの一言と同じ1回の出力にまとめる |
| 直していない二度聞き | 1件あたり約250〜600＋説明の固定文約220（3件まで） | complete | check_in（作業を作った直後を含む）の応答の `control.repeat_questions`。同じリポジトリの、原因をまだ直していない二度聞き・人が先に見つけた食い違いを、原因ごとの直し方と閉じる呼び出しを添えて、直して閉じるまで毎回出す。サブエージェント・headlessの呼び出しには出さない |
| 返事に近い問い | 1件あたり約100＋固定文約220（3件まで、残りは件数） | complete+count | 人の発言のターンに、答えになっていそうな開いた問いを出す。人が戻ったので下げたばかりの自動ask、発言と珍しい語を2つ以上共有する問い（別の窓の問いを含む。1問につき一度）、このセッションが積んだ未通知のask、置き換えた依頼の残った待ちの順。答えが出たものだけを窓が結び、出ていないものは聞き直さない。`agent_type`付きの入力では出さない |
| 開き直した人の待ち | 1件あたり約150＋固定文約130（3件まで、残りは件数） | complete+count | check_inの応答の `control.reopened_waits`。答えとして結んでいた記録が取り下げられて開き直した待ちを、結び直すか見送るまで毎回出す。リモート接続でも出る |
| 待ちの確かめ方 | 1件あたり約250〜500＋固定文約80（3件まで、残りは件数） | complete+count | check_in・find_answers・add_askの応答の先頭の `check_before_waiting`。見る対象・済んだ印・前に見た結果・後の記録・書く呼び出しを出し、人に聞く前に見て書かせる（check_inの全体予算の外） |
| 二度聞きの候補 | 約700〜900 | complete | 人の答えを決定に残した応答の `repeat_question`。その問いに人が前にも答えていたときだけ、前の答え・原因の見立て・直し方を添える。リモート接続でも出る |
| 人の声の合図 | 約200〜530（固定文。2種） | complete | 人の発言が「〜ことにした」「決めた」「やめる」「〜じゃないと」「に聞いたら」などの言い回しに当たったとき、人の言葉を add_decisions に誰が決めたかの印と問いを付けて組で残すよう頼む。それに当たらず「〜を足して」「〜にして」「〜に分けて」「〜形で実装」など作りの形を指定する頼みの言い回しに当たったときは、人が言った部分だけを人の決定として残し、記録から引いた人の答え・値は確定として使って依頼の欄の選択肢や「変えたければ」の一言に入れず、人にしか分からない値（実在するコード・宛先・名前など）は作らず引数に逃がして済ませずに値そのものを依頼の欄で聞き、値の段階・数字の向き・既定値・引数名・書式のようにClaudeが選べる細部は聞かずに決めて decided_by="claude" で残し、あとから依頼の欄や「逆なら言って」の一言で確かめ直さないよう頼む。作業の依頼だけなら決定は要らない（記録の手順は変わらない）と添える。未check-inの一言と同時に出るときは、未check-inの一言を先に置く。出さない条件と1回の出力へのまとめ方は破れの合図と同じで、両方当たれば1つのsystem-reminderに続けて書く |
| 確かめ中の決定の返事待ち | 1件あたり約200〜300＋決め方の固定文約400 | complete | 窓が返事を書くべき食い違いの警告（check_in先の作業に宛てた人の声の決定と、自分が書いた決定の欄）があれば、どのツールの応答でも先頭に置く。返事を書くまで毎回出す。サブエージェントの呼び出しには出さない。返事を書かないままターンを終えると、Stop hookが返らない警告として台帳に数える（画面には何も出さない） |
| 食い違いの決着（結果の1行・直していない分の促し） | 1件あたり約150〜300 | complete | 食い違うと返った決定の組について、後から書いた窓の判定を先に書いた側の作業の窓へ1回だけ（返事は求めない）、直す側の窓には直さずにターンを終えた次の呼び出しで1回ずつ、応答の先頭（返事待ちがあればその下）に出す。人への問いは受け箱にだけ置き、ここには出さない。サブエージェントには出さない |
| 近い決定との関係の返事待ち | 初回は1件あたり約250（6件まで）＋返し方の固定文約350。次からは1件あたり約100＋固定文約130 | complete | 決定を書いた窓に、同じ話題か同じ領域の近い、まだ有効な決定が並ぶ。書いた応答の先頭から、関係を返すまで毎回出す（1時間まで。返さずにターンを終えたら次のターンで一度だけ出し直してやめる）。食い違いの警告もあればその下に続ける。窓の識別が無い接続には、書いた応答の `near_decisions.note` に1回だけ同じ文が入る |
| 既読位置が消えた知らせ | 約120（固定文） | complete | 台帳ではcheck_in済みなのにサーバーの既読位置が無い窓（サーバーが起動し直した）に、次の呼び出しで一度だけ、check_inし直して読み直すよう頼む |
| 書き換わった決まりの行 | 約3,000（見出しは別） | truncated+count | 利用ガイド・常時の振る舞い・全文を渡したタグの注意書きが書き換わった後の、起動器を通る窓の次の呼び出しで、変わった行だけを一度、応答の先頭に出す。サブエージェントには出さない。起動器を通らない接続には、`check_in`の先頭に今の版と14日以内の変更（1つにつき200字まで）を1行で毎回出す |
