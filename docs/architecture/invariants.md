# CALM 不変条件一覧

CALMの実装が前提とするデータ不変条件を列挙する。一次情報はコードであり、本ドキュメントと食い違った場合はコードが正である。

各項目には検証根拠（`ファイル:行` またはmigrationファイル名）を付す。

---

## タグ namespace

- タグの namespace は `VALID_NAMESPACES`（`src/services/tag_service.py`）に列挙された値のいずれかである: `''`（素タグ）, `domain`, `intent`, `glossary`, `layer`
- DB側にCHECK制約は無く、検証はPython層のみで行う（`migrations/0039_extend_tag_namespace.sql` でDB側のCHECK制約は撤去済み）。namespace追加にmigrationは不要
- `layer` namespaceの値は当面 `direction` のみ運用する（`layer:direction`）。他の値（例: `layer:precedent`）は未定義。判例＝direction以外の全decisionであり、デフォルト側にタグは不要（タグは例外側にだけ付ける）
- `layer:direction` は decision に直付けされたときのみ方向性decisionとして扱われる（`decision_tags` への直接紐付けが判定条件。topic経由の継承タグでは`direction_service.get_direction_decisions`の対象にならない。継承はdomain絞り込みの条件としてのみ使われる）
- 素タグ `board`（namespace=''）は、差分通知のスコープ拡張の起点として特別な意味を持つ（`delta_service.derive_scope`）。activityと同じ線（goalの親子でつながる木）の終わっていない作業から1段の関連にあるtopicに加えて、それらのtopicに関連する`board`タグ付きtopicもスコープに含まれる（2段目まで。`board`同士がさらに連鎖しても3段目には広がらない）。`board`を別のタグのエイリアスにした場合は、付け替わった先のタグが同じ役割を引き継ぐ。複数セッションが同じ議論に後から合流する運用（掲示板的な使い方）を想定したタグで、topic作成側が意図的に付ける

---

## 方向性decision（layer:direction）

- 方向性decisionはtitleが必須（`decision_service.add_decisions`のitemバリデーション。省略・空文字はエラー）
- 方向性decisionのハードキャップ（挿入拒否）は無い。件数超過は`direction_overflow` hintでの注意喚起に留める（判定不能を事前goに倒す原則。人間裁定の記録が機械にブロックされる事故を避けるため）

---

## 人待ちの数え方

- 人待ちの正本は goal の人の条件（`goal_conditions` の `actor='human'`）。未判定の goal の open の人の条件を、1件で1つの人待ちとして数える（`src/services/wait_evidence_service.py` の `HUMAN_WAIT_CONDITION_WHERE`）。ただし回答済み（`status='answered'`）で振り分け前の ask に束縛された条件は数えない。人はもう答えていて、残りは AI の振り分けだから
- ask は条件に束縛された問いかけ役。人待ちの条件に束縛された open の ask は、ask としては数えない（`ask_bound_to_human_wait_sql`）。条件に束縛されていない open の ask（メタ ask、goal の無い作業の ask）だけを ask として数える
- `get_overview` の `awaiting_human`（`items` と `goal_human_waiting`・`goal_human_stale`）、`audit_workflow` の `human_wait_age`、待ちの定期の突き合わせ（`scan_open_waits`）は、どれもこの同じ集合を使う。同じ待ちを ask と条件で二度数えない
- ask を閉じると、束縛された条件も同じ書き込みで閉じる（下の「自動で状態が変わるもの」の 9b）。回答済みで未振り分けの ask に束縛された条件は、振り分けまで open のまま残るが、人待ちには数えない

---

## 自動で状態が変わるもの

呼び出した本人が明示的に指定した変更のほかに、サーバー（とhook・保守スクリプト）が自分で状態を変える箇所の一覧。新しく足すときはこの表にも行を足す。

- 「誰が」は書き込んでいる関数（`ファイル` の関数名）。行番号は動くので書かない
- 「戻し方」は、変わった状態を元に戻す手段。「戻らない」は戻す手段が無いもの
- 「主体の記録」は、自動で変わったことと、誰の操作が引き金かが記録に残るか。「無い」は、手で変えた行と区別できないもの
- 4・4b・4c の日数は、仕事が進んだ時刻（起票・開始や再開・窓の生存印・結んだ記録の作成・止めていた問いへの答え・goal の条件の充足のうち一番新しいもの）から数える。説明・題・タグの書き直しや関連の整理では戻らない。ただし行が7日以内に触られたもの、作業者が止まっているわけ（`stop_reason`）を書いてからその日数がたっていないもの、進みで測る前（0141より前）から開いていて最後に触った時刻（`idle_floor_at`）からその日数がたっていないものは、進んでいなくても閉じない
- 溜まった片付けを窓に1件渡す仕組み（`src/services/tidy_service.py`）は、渡した記録（`tidy_handouts`）と結果を書くだけで、作業・問い・goal・決定の状態は変えない。変えるのは渡された窓の道具の呼び出し
- 書いてあるのは今のコードの事実。閉じた主体の語彙（`closed_by` の値の集合など）は変わる予定があるが、ここには今の値だけを書く

### activity の status

| # | 誰が | 何を | きっかけ | 戻し方 | 主体の記録 |
|---|---|---|---|---|---|
| 1 | `src/services/activity_service.py` の `get_activities` | 期限切れ（`SNOOZE_DURATION_DAYS` 日、既定3日）の snoozed を pending にし、`updated_at` を今にする | 読み取りの `get_activities` を誰かが呼んだとき（どの絞り込みでも、全件に対して） | `update_activity(status='snoozed')` で戻せる。元の `updated_at` は残らない | 無い（`updated_at` が動くだけ） |
| 2 | `src/services/activity_service.py` の `update_activity` | snoozed の activity を pending にする | `update_activity` で `status` を渡さず、ほかの欄だけを更新したとき | `update_activity(status='snoozed')` で戻せる | 無い |
| 3 | `src/services/checkin_tier_service.py` の `_transition_status` | in_progress 以外の activity（completed・shelved・snoozed を含む）を in_progress にし、生存印（`last_heartbeat_at`・`last_heartbeat_session_id`）を今にする | `check_in` | `update_activity` で status を指定し直せば戻るが、前の status は残らない。`check_in` 自体が失敗したときは、check_in の前の status・`updated_at`・生存印に書き戻す | 無い。`closed_at`・`closed_by`・`closed_reason` は閉じたときの値のまま残る |
| 4 | `src/services/oneoff_autoclose_service.py` の `close_stale_oneoffs_with_conn`（`src/services/checkin_notices_service.py` が呼ぶ） | 一回きりの相談・調査（intent が `ONEOFF_INTENTS` だけ）で、`CALM_ONEOFF_AUTOCLOSE_DAYS` 日（既定14日）仕事の進んでいない in_progress を、completed か shelved にする | 呼び出し元の最初の check_in の通知の組み立て（特定できない呼び出し元では毎回。check_in 中のものは閉じない） | `check_in` で in_progress に戻る。閉じる前の `updated_at` は残らない | `closed_by='auto'`。`closed_reason` に日数と根拠。閉じた回ごとに `auto_closes` に1行残り、開き直されたらその行の `reopened_at` に時刻が入る |
| 4b | `src/services/oneoff_autoclose_service.py` の `close_stale_work_with_conn`（`src/services/checkin_notices_service.py` が、`CALM_STALE_AUTOCLOSE_DAYS` が0でなければ呼ぶ） | 続いているプロジェクトでない domain（作る仕事の intent の割合が `PROJECT_DOMAIN_SHARE` 未満）の in_progress・pending・期限切れ snoozed で、`CALM_STALE_AUTOCLOSE_DAYS` 日（既定30日）仕事の進んでいないものを、intent を問わず completed か shelved にする。open または未捌きの ask に止められているもの、pin されたもの、未判定 goal に紐づくもの、未判定 goal の条件に結ばれているもの（自動の束の条件は除く）、未完了の作業と依存・後から作られた関連で繋がるもの、`CALM_AUTOCLOSE_KEEP_DOMAINS` の domain のものは残す | 呼び出し元の最初の check_in の通知の組み立て（特定できない呼び出し元では毎回。check_in 中のものは閉じない） | `check_in` で in_progress に戻る。閉じる前の status（pending・in_progress・snoozed のどれか）と `updated_at` は残らない | `closed_by='auto'`。`closed_reason` に日数と根拠。閉じた回ごとに `auto_closes` に1行残り、開き直されたらその行の `reopened_at` に時刻が入る |
| 4c | `src/services/oneoff_autoclose_service.py` の `close_project_stale_work_with_conn`（`src/services/checkin_notices_service.py` が、`CALM_PROJECT_STALE_DAYS` が0でなければ 4b の後に呼ぶ） | 続いているプロジェクトの domain の作業を、`CALM_PROJECT_STALE_DAYS` 日（既定60日）仕事が進んでいなければ、4b と同じ残す条件で completed か shelved にする | 4b と同じ | 4b と同じ | 4b と同じ |
| 4d | `src/services/auto_bundle_service.py` の `settle_with_conn`（`src/services/checkin_notices_service.py` が、`CALM_AUTO_BUNDLE` が有効なら 4b・4c の後に呼ぶ） | 自動の束（handle が `auto-bundle-` で始まる goal に紐づく「[統合]」の activity）の子がどれも閉じたら、束を閉じる。1つでも完了した子があれば goal を achieved で判定して completed（5 と同じ）、どれも完了していなければ goal を failed で判定したうえで shelved にする | 4b と同じ（check_in 中の束は閉じない） | `check_in` で in_progress に戻る。goal は閉じたまま | completed は `closed_by='goal_judge'`、shelved は `closed_by='auto'`。`closed_reason` に自動で閉じた旨 |
| 5 | `src/services/goal_service.py` の `judge_goal_with_conn` | 紐づく activity のうち completed でないもの（shelved・snoozed・別セッションが作業中のものを含む）を completed にする | `judge_goal` | `update_goal(reopen_reason=...)` で pending に戻る（下の 7）。元の status（shelved 等）には戻らない | `closed_by='goal_judge'`。`closed_reason` は判定の note |
| 6 | `src/services/activity_service.py` の `update_activity` | `closed_by` を `'goal_judge'` と推して書き、`closed_reason` が無ければ判定の note を書く | `update_activity(status='completed')` で `closed_by` を省き、紐づく goal が判定済みのとき | — | 値そのものが推したもの |

### goal と ask

| # | 誰が | 何を | きっかけ | 戻し方 | 主体の記録 |
|---|---|---|---|---|---|
| 7 | `src/services/goal_service.py` の `update_goal_with_conn`（ask の条件は `src/services/ask_service.py` の `close_conditions_of_closed_asks_with_conn`） | 判定済みの goal を未判定に戻し、判定時に自動で見送った条件を open に戻して（見送ったときの `checked_at`・`checked_by` は消す）、`closed_by='goal_judge'` で閉じた activity を pending に戻す。戻した条件のうち、束縛先の ask が判定済みの間に閉じていたものは、その時に閉じていたら 9b がしたのと同じ形で閉じる（promoted は satisfied にして束縛を昇格した決定へ、dismissed は satisfied、withdrawn は 9 で足した条件を waived・`condition_ids` で結んだ条件は束縛を外して open のまま。ただし不在時の自動 ask を人の発話や置き換えで下げた分は、足した条件も open のまま）。判定中に開き直した ask は、残した同じ文の条件と結び直す。答えも取り下げも済んだ問いを人待ちに戻さないため | `update_goal(reopen_reason=...)` | 判定し直す | signal `goal_rollback`（理由と、戻す前の判定）。activity の `closed_by` は `'goal_judge'` のまま。ask の状態に合わせて閉じた条件は `note` の頭の目印（`goalの差し戻しで` で始まる）、`checked_at`、`checked_by='claude'` |
| 8 | `src/services/goal_service.py` の `_auto_waive_open_conditions` | 残っている open の条件を waived にする | `judge_goal`。判定より前から残っていたものは保守スクリプト `scripts/waive_closed_goal_leftovers.py --apply` | 差し戻し（上の 7）で open に戻る | `note` の頭の目印（判定時と保守スクリプトで別の目印）、`checked_at`、`checked_by`（判定時は判定者が session なら claude、human なら human。保守スクリプトは claude） |
| 9 | `src/services/ask_service.py` の `_link_goal_conditions_with_conn` | blocks の作業が紐づく未判定の goal に、問いを文にした open の人の条件を足し、その ask に束縛する（同じ問いの再投稿では足さない） | `condition_ids` を渡さない `add_ask` | `update_goal` でその条件を waived にする（条件を消す操作は無い） | `note` の印（`askの起票で自動で足した`）。印の有無で、下の 9b の取り下げが見送るか束縛を外すだけかが決まる |
| 9b | `src/services/ask_service.py` の `close_ask_conditions_with_conn`（`triage_ask_with_conn`・`withdraw_ask_with_conn`・`settle_by_record_with_conn` から呼ぶ） | ask に束縛された、未判定の goal の open の条件を閉じる。triage の promote は satisfied にして束縛を昇格した決定へ、dismiss は satisfied、withdraw は 9 で足した条件を waived・`condition_ids` で結んだ既存の条件は束縛を外して open のまま（不在時の自動 ask を人の発話や置き換えで下げるときは、足した条件も束縛を外して open のまま）、`resolves` は同じ ask に結ばれたほかの goal の条件を satisfied にして束縛をその記録へ | ask を閉じたとき（`resolve_ask` の triage・withdraw、`resolves` での振り分け） | `update_goal` で open に戻す | `note` の頭の目印（どの経路で閉じたかと理由）、`checked_at`、`checked_by='claude'` |
| 10 | `src/services/ask_service.py` の `settle_by_record_with_conn`（`src/services/condition_resolution.py` から呼ぶ） | ask に束縛された条件を閉じた記録で、その ask を answered にし、続けて promoted（決定の記録）か dismissed（ログの記録）にする。回答済みで未振り分けの ask も同じく閉じる | `add_decisions` / `add_logs` の `resolves` が、ask に束縛された条件を閉じたとき（束縛先が振り分け前のメタ ask なら、条件ごと item をエラーにして閉じない） | ask の状態は戻らない（ask の訂正は新しい行という作りのため）。答えを直すときは同じ問いを `add_ask` で起票し直し、条件は `update_goal` で open に戻す | `answered_session_id`・`triaged_session_id`（呼び出したセッション）、回答本文と `triage_reason`（promote でも書く）の「resolvesで閉じた」の文（記録の題を書く） |
| 11 | `src/services/ask_service.py` の `add_ask_with_conn` | open の同じ問い（同じ fingerprint）の `occurrence_count` を足し、`context` を新しい値で上書きする。`add_ask` ツールの問いでは、問いの文・選択肢・おすすめ・型と、9 で足した条件の文も新しい値に替える | 同じ問いの再投稿、`same_as` での合流 | 前の値は戻らない | `last_seen_session_id`・`last_seen_at` |
| 11b | `src/services/ask_lines.py` の `settle_with_conn`（`src/services/ask_service.py` の `add_ask_with_conn` から呼ぶ） | 積んだばかりの ask を、人に聞かずおすすめで answered にする。goal の人の条件は足さない | `add_ask` の `ask_type` が聞かなくてよい型で、`risks=[]`・`recommended` があり、すでに人が待たれていないとき（`mcp-tools.md` §4.1r） | 人が決めた決定で、その問いの決定を `supersedes` で置き換える。その型は人に聞く側に戻る | `settled_by_line=1`・`decided_by='claude'`・回答本文の「聞かずにおすすめで進めた」・`answered_session_id` |
| 11c | `src/services/ask_lines.py` の `record_correction_with_conn`（`src/services/decision_service.py` の `add_decisions`、`src/services/ask_service.py` の `settle_with_decision`、置き換えの辺を張る `src/services/relation_service.py` から呼ぶ） | 11b で進めた ask の `answer_signal` を `overrode` に書き換える | 人が決めた決定（`ask.decided_by="human"`）が、その ask の決定を置き換えたか、その ask におすすめと違う答えを出した・その ask の振り分け先になったとき | 戻す操作は無い。その型の答え方が新しく5件揃えば線の数え方から外れる | `answer_signal`・`signal_at`。応答の `asking_again` |
| 12 | `src/services/ask_service.py` の `withdraw_ask_with_conn` | その ask の `ask_blocks`（止めている作業とのつながり）を消す。消す前の作業の id は `withdrawn_blocks` に控える | `resolve_ask` の withdraw（もう要らないと判断して閉じたときは `obsolete=True`） | `resolve_ask` の reopen（`reopen_ask_with_conn`）で open に戻し、控えた作業との結びと、9 で足してその取り下げで waived にした条件（未判定の goal のものだけ）を戻し、不在時の自動 ask の取り下げで束縛を外して残した同じ文の条件は結び直す。束縛だけ外した既存の条件は戻らない | `withdrawn_session_id`・`withdraw_reason`・`withdraw_kind`（要らないと判断した印）（ask の側）。reopen ではこれらを空に戻し、打ち消した取り下げを `reopened_from` に、開き直した日時とセッションを `reopened_at`・`reopened_session_id` に残す。戻した条件の `note` の頭に目印を足す |
| 12b | `src/services/auto_bundle_service.py` の `bundle_with_conn`（`src/services/checkin_notices_service.py` が、`CALM_AUTO_BUNDLE` が有効なら 4d の後に呼ぶ） | 未完了の作業の組のつながりを数える（同じ決定・資材・ログ・閉じた作業の共有1件ごとに1、同じ topic は0.5、作業同士の直接の関連は1、依存は2。開いている作業の6件以上から参照される記録は数えない。30日以上動いていない作業は入れない）。2以上の組を辺にし、goal の条件で親子になった作業は木の頂点にまとめて、つながった頂点の群を作る。群に、どの goal の条件にも結ばれていない（`orch`・`auto-bundle` の付いていない）頂点が `CALM_AUTO_BUNDLE_MIN` 件（既定3）以上、または依存でつながった2件あり、群のどれかが `CALM_AUTO_BUNDLE_RECENT_DAYS` 日以内に動いていれば、「[統合] <最も共有された記録の題>」の activity（タグ `auto-bundle` 付き、`orch` は付けない）と goal（handle `auto-bundle-<activity id>`）を作り、子ごとに open の Claude の条件（note に束ねた理由）を足して子に結ぶ。群に開いた自動の束が1つあれば、新しく作らずにそこへ条件を足す。人が立てた「[統合]」のある群、束が2つ以上ある群には触らない。1回に新しく作る束は2つまで | 4b と同じ | 違う子は `update_goal` でその条件を waived にすれば外れ、二度と束ねられない。束が要らなければ束の activity を shelved にすれば、次の 12c で子が放される | 束の activity のタグ `auto-bundle` と goal の handle |
| 12c | `src/services/auto_bundle_service.py` の `settle_with_conn`（4d と同じ呼び出し） | 自動の束の open の条件を、子が completed なら satisfied、shelved なら waived にする。どの子も完了しないまま開いた子が1つになった束は、その子の条件を waived にして放す（放した子は別の群にまた束ねられる）。束の activity が閉じられていれば、残りの open の条件を waived にし、goal を failed で閉じる（束の activity の status は変えない） | 4b と同じ | `update_goal` で条件を open に戻す。閉じた goal は `update_goal(reopen_reason=...)` | 条件の `note`（waived のとき）、`checked_at`、`checked_by='claude'`。goal の `judge_note` |

### 記録のつながり

| # | 誰が | 何を | きっかけ | 戻し方 | 主体の記録 |
|---|---|---|---|---|---|
| 13 | `src/services/subject_service.py` の `autolink_in_write_with_conn` | 新しく書いた記録と対象（`set_subject` で登録した機械・repo）を `about` でつなぐ | `add_activity` / `add_decisions` / `add_logs` / `add_material` で、本文に対象の自動リンク用の別名が出たとき | `set_subject` の unlink | 無い（手で張ったつながりと区別できない） |
| 14 | `src/services/destabilization_service.py` の `resolve_destabilization` | 改訂先の決定から元の決定へ置き換え（`replaces`）の辺を張る | `resolve_destabilization(resolution='revised')` | `remove_relation` | 解決の行（`resolution='revised'`・`revised_to_decision_id`） |
| 15 | `src/services/relation_service.py` の `supersede_decisions_with_conn`（`src/services/pin_service.py` の `_transfer_pins_with_conn`） | 置き換えられた決定に付いていたピンを、置き換えた決定へ移す | 置き換えの辺を張ったとき（`add_relation(supersedes)`、`add_decisions` の `supersedes`、上の 14）。置き換える側が取り下げ済みなら辺もピンの移動も起きない（`VALIDATION_ERROR`） | `remove_relation` ではピンは戻らない。`add_pin`・`remove_pin` で付け直す | 無い（移したピンは元のピンの `created_at` を引き継ぐ）。**方針（戻せて、自動と分かる記録が残る）の例外**。移したピンを記録する場所が今の表に無く、直すには置き換えの辺の表を作り直す必要がある |

### セッション

| # | 誰が | 何を | きっかけ | 戻し方 | 主体の記録 |
|---|---|---|---|---|---|
| 16 | `src/infra/session_manager.py` の liveness reaper → `src/services/session_ledger_service.py` の `mark_ended` | 台帳（`sessions`）の行を閉じる | 生存の申告（heartbeat）が `CALM_SESSION_LIVENESS_TIMEOUT_SEC` 秒（既定300秒）途絶えたとき | 同じ session_id の heartbeat が届けば生き返る。閉じている間に同じ CLI 会話の新しい世代の行が立っていれば戻らない | `ended_reason='ttl'` |
| 17 | `src/services/session_ledger_service.py` の `close_stale_sessions` | 生存の申告が途絶えている台帳の行を閉じる | サーバーの起動時（1回） | 次の heartbeat で生き返る | `ended_reason='stale_on_startup'` |
| 18 | `src/services/session_ledger_service.py` の `register` | 同じ harness・同じ CLI 会話の、閉じていない別の行を閉じる（世代交代） | 新しい launcher の登録 | 戻らない（意図どおり） | `ended_reason='superseded'` |
| 19 | `src/services/session_registry_service.py` の `_gc`・`register_checkin` | セッションの対応表（`~/.cc-memory/session_aliases.json`）から、生存していない行・7日を超えた行を消す。別の activity へ `check_in` すると、手で付けた別名を捨てて自動の別名に戻す | `check_in`・`get_sessions`・`set_session_alias` | 戻らない | 無い（DB の外のファイル） |
| 19b | `src/services/rule_update_service.py` の `prune` | 終わったセッションに渡した決まりの版と、動かない働きの1行を出した印（`session_rules`）と、もう比べる相手のいない古い版（`rule_versions`）を消す | サーバーの起動時（1回）。渡してから30日を過ぎ、台帳で終わって30日たった（または台帳に無い）もの | 戻らない | 無い |
| 19c | `src/services/session_handover_service.py` の `prune` | 終わったセッションに引き継ぎを渡した印（`session_handovers`）を消す | サーバーの起動時（1回）。渡してから30日を過ぎ、台帳で終わって30日たった（または台帳に無い）もの | 戻らない | 無い |
| 19w | `src/launcher.py` の `_resend_loop` → `src/main.py` の `/session/resend-write` | 接続が切れて返事の無かった記録の書き込みを、呼び出し元の窓に代わって送り直す。番号の控え（`write_receipts`）があれば書かない | 起動器がサーバーにつながったとき、預かりがある、または閉じた窓の預かりが残っているとき | 作った記録を `retract` する | `write_receipts` の行（`mcp-tools.md` §4.1af） |
| 19d | `src/services/fix_check_service.py` の `claim_notice` | 確かめの済んでいない直し（`fix_checks`）を次に知らせる時刻（`notify_at`）を先へ送る。受け取った窓が確かめないまま閉じても、14日後（過ぎていれば翌日）まで出ない | 件数を知らせた最初のcheck_in | 戻さない（時刻が来ればまた出る。一覧の`check_fixes`には出続ける） | 無い |
| 19e | `src/services/lost_ask_service.py` の `settle` | 受け箱に入らなかった問いの控え（`lost_asks`）を閉じ、引数の控えを消す | 控えが残っている間のツール呼び出しと、数を読んだとき。問いが積まれた・待ちが消えた・14日たった、のどれか | 戻らない（積まれた問いは`asks`にある） | `settled_how` |
| 19f | `src/services/human_words_service.py` の `prune` | 人の発言の控え（`human_words`）を消す。記録に結ばれた発言は1日後に本文だけを空にする | 発言を控えるとき・作業を開いた応答を組むとき・サーバーの起動時。発言から30日 | 戻らない（引用は `human_word_links` に残る） | 無い |
| 20 | `src/services/session_marks_service.py` の `apply_launcher_marks`（`src/middleware/session_marks_middleware.py` が応答の外で呼ぶ） | そのセッションの目印（`session_marks`）の repo・branch・file を、launcherが送った今の集合で置き換える（無くなったものは消す）。目印を出さないリポジトリなら全部消す。台帳（`sessions`）の行の空いている `harness`・`host` を埋める | launcherの `X-Calm-Marks` ヘッダーが前回と違うツール呼び出し（同じセッションでは10秒に1回まで。間に来た変更は次の書き込みで最新のものになる） | 次のヘッダーで置き換わる。埋めた `harness`・`host` は戻らない | 無い（`updated_at` が動くだけ） |
| 21 | `src/services/session_marks_service.py` の `add_log_marks`（同上） | ログの本文とタグから抜いたエラー・外部リソースの目印を足す | `add_logs` で書けたログ | 戻らない（下の 22 で消える） | 無い |
| 22 | `src/services/session_marks_service.py` の `cleanup_stale_marks` | 7日書かれていない error・resource の目印と、終わったセッションの repo・branch・file の目印を消す | 目印の書き込みのついで（1時間に1回まで） | 戻らない | 無い |
| 23 | `src/services/session_notes_service.py` の `match_and_queue`（目印の書き込みの後と check_in の後に、応答の外で） | 強い一致を知らせ（`session_notes`）として積む。急ぎなら相手のセッション宛てにも積む。人の受け箱（ask）には積まない | 目印が変わった・check_in した（サブエージェントの check_in は除く） | 知らせは届けるか上限で閉じるだけで消さない（下の 25 で消える） | 知らせの行（宛先・相手・強さ・目印・`urgent`） |
| 24 | `src/services/session_notes_service.py` の `deliver`・`takeover_remote_notes`・`takeover_expired_remote_notes` | 届けた知らせに `delivered_at`、1日の上限を超えた・24時間届かなかった知らせに `capped_at` を書く。期限切れのリモートの行宛ての未配達の知らせを、同じ作業にcheck_inした同じランタイム・同じ機械の新しいリモートの行へ付け替える（知らせの相手その人には渡さない） | 宛先のツール呼び出し / リモートの行の同じ作業への check_in / 台帳の見回り（古い行が1時間で期限切れになった後） | 戻らない | `delivered_at`・`capped_at`・`recipient_session_id` |
| 25 | `src/services/session_notes_service.py` の `cleanup_old_notes` | 積んでから30日を過ぎた知らせを消す | 突き合わせのついで（1時間に1回まで） | 戻らない（同じ組を積み直せるようになる） | 無い |
| 26 | `src/services/previous_window_service.py` の `close_unrecorded` | 最後の記録の後の書き換えの行（`unrecorded_writes`）を閉じる。書いたセッションの分と、そのセッションが入る前に終わったセッションの分。最後の書き換えから30日たった行は消す | `add_logs`・`add_decisions`・`add_material`・`update_material`・`description`を渡した`update_activity`の成功 | 戻らない | `closed_by`（`self` / `successor`） |
