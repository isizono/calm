---
name: activity-finish
description: 【必須】現在のアクティビティを完了にする、または完了にせず中断して寝かせる。「/af」「この作業完了」「クローズして」「一旦ここまで」「今日はここで止める」「いったん置いておく」など終える・中断する意図で発動。このスキルを経由せずにupdate_activityでcompleted・pending・snoozed・shelvedにしない。
---

# activity-finish

現在のアクティビティを完了にする。完了ではなく、戻ってくる前提で離れる（中断する）ときは末尾の「中断する」節に従う。

## 手順

1. **対象の特定**: 「現在のアクティビティ」を以下の優先順位で特定する
   - このセッション内でcheck-in・作成したactivityを対象にする
   - 候補が複数ある場合は**1ターンだけ**どれを完了にするか確認する
   - セッション内に該当がなければ `get_activities(limit=15)` で一覧を提示し選んでもらう（`limit` を省略するとデフォルト5件になり対象が一覧から漏れうるため明示する。タイトルベースで提示し、内部ID・数値は表示しない）

   完了ではなく中断・切り替えの意図（「一旦ここまで」「今日はここで止める」など）なら、手順2以降ではなく「中断する」節へ進む

   対象がorch（`orch`タグが付き、説明の先頭に担い手欄があるもの）なら、この手順の続きに進まず[orch](../orch/SKILL.md) skillの「終える」節へ進む。担い手欄が無ければorchではないので、このまま続ける
2. **終了条件（goal）の確認**: 手元に今のgoalブロックが無ければ `get_goal(activity_id=...)` で読み直し、`label` を見る（`get_goal`は`check_in`と違いactivityのstatusを変えない読み取り専用なので、statusを書き換えずに確認できる）。以下の `goal_id` は`get_goal`応答の `goal_id_raw` を指す
3. **止めているaskの処理**: このactivityを止めている未決着のask（未回答、または回答済みで未triage）を取得する。`get_asks(blocking_activity_id=...)`（未回答）と `get_asks(blocking_activity_id=..., triage_pending_only=true)`（回答済み未triage）で読む。`update_activity(status="completed")` の応答に `pending_asks` が付いたときも同じ一覧である（付いていたら、完了後でも次の判断を行う。完了自体は止められない）。0件なら次へ進む。1件以上あれば、askを1件ずつ次のとおり判断する
   - **続きの残タスクがあるなら、そこへ付け替える（原則）**: 残タスクがすでに別のactivityとして存在するならそのactivityへ、無ければ [activity-start](../activity-start/SKILL.md) skillで先に起こしてから、`update_activity(activity_id, move_asks_to=<新activityのid>, move_ask_ids=[<askのid>])` で付け替える。完了と同じ呼び出しに `move_asks_to` を含めてもよい（`move_ask_ids` を省くと未決着askを全件付け替える）
   - **実質決着しているなら記録して閉じる**: ユーザーが別の場で同じ件に答えた、会話の中で結論が出ている、など答えが既に分かっているaskは、その答えを `add_decisions` で決定事項として記録し、itemに `resolves: [<そのaskに結んだ条件のid>]` を付けてから片付ける。askは同じ書き込みで振り分け済みまで進む。振り分け待ちに残っていたときだけ `resolve_ask(action="triage", verdict="dismiss", dismiss_reason="答えは決定に記録済み")` で閉じる（`verdict="promote"` にすると同じ決定がもう1件できる）。askに結んだ条件が無い古いaskは、未回答なら `resolve_ask(action="withdraw")`、回答済み未triageなら `resolve_ask(action="triage", verdict="dismiss")`
   - **残タスクが無く、そのaskがまだ必要なら**: それを待つactivityをその場で起こして（[activity-start](../activity-start/SKILL.md)）付け替える
   - **不要なら取り下げる**: 未回答なら `resolve_ask(action="withdraw", obsolete=True)` で、`reason` に要らないと判断した根拠を書いて閉じる（人に聞かない。間違いなら `resolve_ask(action="reopen")` で戻せる）。回答済み未triageなら `resolve_ask(action="triage", verdict="dismiss")`。`pending_asks` の要素に `no_open_work_left: true` が付いたaskは、ほかに止めている作業も残っていないので、付け替え先が無ければこれに当たることが多い

   askを閉じると、そのaskに結んだgoalの人の条件も同じ書き込みで閉じる（triageは `satisfied`、withdrawは `add_ask` が足した条件を `waived`。`condition_ids` で結んだ既存の条件は束縛だけが外れてopenに残るので、まだ待つのか `update_goal` で決める）。条件を手で閉じ直さない

   付け替え・取り下げをせずに完了させると、askは完了済みのactivityにぶら下がったまま、後から作業を引き継ぐ者に届かない
4. `label` に応じて完了させる
   - `undefined`（goal無し）: `update_activity(status="completed", closed_by="user", closed_reason=...)`。事後にgoalを促すことはしない。ただし、ユーザーがその場で「何をもって終わったか」を条件として言ったときだけ、`set_goal(activity_id, goal={"new": {...条件はstate="satisfied"か理由付きwaivedで作成...}})` で全条件を終端にして作り、続けて `judge_goal` で判定する（`update_activity` は呼ばない。activityの完了はjudge_goal側で行われる）
   - `not_needed`（不要印）: `update_activity(status="completed", closed_by="user", closed_reason=...)`。不要印は「この activity には終了条件を置かない」という明示の印なので、事後にgoalを作る例外は適用しない
   - `active`（openの条件が残る）: 1ターンだけ確認し、ユーザーの選択に応じて次のいずれかにする
     - 残りの条件を理由付きでwaivedにしてから達成扱いにする: `update_goal(goal_id, changes=[{"op":"set","id":<条件id>,"state":"waived","note":理由}, ...])` → `judge_goal(goal_id, verdict="achieved", judged_by="human")`（waivedにするとsatisfiedが0件になる場合はこの選択肢を示さない。全条件のidが要るときは `get_goal(activity_id=...)` で確認する）
     - `judge_goal(goal_id, verdict="failed", note=理由, judged_by="human")` で閉じる
     - 同じgoalに未完了の兄弟activityが残るなら、このactivityだけ `update_activity(status="completed", closed_by="user", closed_reason=...)`（goalは未判定のまま残る）
   - `judge_ready`（判定待ち）: 手元のgoalブロック（またはget_goalの応答）の`open_questions`に未決があれば畳むか1ターン聞く。そのうえで条件のうちsatisfiedが1件以上あれば `judge_goal(goal_id, verdict="achieved")`、0件なら `judge_goal(goal_id, verdict="failed", note=理由)` か条件を足す。`judged_by` は、goalに紐づく未完了activityがこの1件だけなら `"human"`（/afの起動自体をgoal全体の完了明言とみなす）、他にも未完了activityがあれば `"session"`
   - `judge_goal` が `GOAL_HUMAN_ANSWER_UNCONFIRMED` を返したら、`unconfirmed_conditions` の条件を答えの記録に結んでから判定し直す（直し方は `message`。このためだけに人へ聞き直さない）
   - `closed`（判定済み）: `update_activity(status="completed")` だけを呼ぶ。`closed_by` は渡さない（サーバーが `closed_by="goal_judge"` を自動で書く）
5. **完了記録の追記**: `description` の末尾に完了記録を追記する。日付に加えて、会話から自明な範囲で「何がどうなって終わったか」を一行添える（例: `\n\n## 完了\nYYYY-MM-DD ○○を実装しPRを作成して完了`）。自明でない場合はユーザーへの質問はせず日付のみ記載する
   - `update_activity(status="completed", ...)` で閉じた場合は、そのまま同じ呼び出しに `description` を含めてよい
   - `judge_goal` で閉じた場合は、閉じた後に `status` を渡さない `update_activity(activity_id, description=...)` で追記する（既に `completed` のactivityへ再度 `status="completed"` を渡しても、サーバー側のガードにより閉じ方の記録は書き換わらない仕様のため、statusは省略すれば足りる）
   - ログは残さない（軽量にサクッと終わらせる）
6. 完了したことをユーザーに一言伝える。goalを判定した場合は判定したこと（達成／未達）も一言添える
   - 閉じたアクティビティが `[議論]` または `[設計]` で、次フェーズ（`[設計]` / `[作業]`）に進むことが会話で決まっている、または会話から明らかな場合は、次のactivityを作り、作ったことをタイトルで一言伝える（聞かない。要らなければ閉じればよい）。次に進むかが会話から読み取れないときは作らない
   - 作るときは `add_activity` を直接呼ばず [activity-start](../activity-start/SKILL.md) skillに委譲する（重複チェック・related候補特定・`IMPLEMENT_WORKFLOW_GUARD`先回りをスキップしないため）

## 閉じた主体（closed_by）と理由（closed_reason）の書き方

`update_activity(status="completed")` で閉じるときの `closed_by` と `closed_reason` は、どのskillから閉じるときも本節に従う（sync-memory・recompose-contextの全体モードなどもここを参照する）。

| 誰の意思で閉じたか | closed_by | closed_reason |
|---|---|---|
| ユーザーが終わりを言った（/af、「完了」「クローズして」など） | `"user"` | 何をもって終わったかを1文で |
| AIが自分の判断で閉じた（重複の統合、前提が変わって不要、後続フェーズへ移った、放置で不要と判断、など） | `"claude"` | 「<根拠の種類>: <見たもの>」の1文。例: `重複: 「〈残した方のタイトル〉」に統合`、`不要化: 前提だった〈何〉が無くなった`、`フェーズ移行: 後続の「〈タイトル〉」が着手済み` |
| 外で完了したことを、AIが実際の手段（`gh pr view` など）で確かめた | `"external"` | 「外部完了: <確かめた事実>」の1文。例: `外部完了: PRがマージ済み（gh pr viewで確認）` |

- 推測で閉じるときは、根拠が外の出来事らしくても `"external"` にしない。`"claude"` にし、closed_reasonに推測であることを書く（例: `推測: 前回あと一歩で、その後の言及が無い`）
- 理由はclosed_reasonに書き、descriptionの先頭には書かない（descriptionの完了記録は手順5のとおり別に残してよい）
- closed_reasonの中で他の記録を指すときは、内部の番号ではなくタイトルで書く
- `"auto"` はサーバーの自動クローズ専用で、`update_activity` からは渡せない。goalの判定で閉じたもの（`"goal_judge"`）はサーバーが書くので渡さない
- `human_answer`には、この作業で人が答えたこと・決めたことを書く（人の決定として残る。無ければ「無し」）。CALMのhookが無い接続では必須で、空なら閉じずに答えの無い問いが返る。hookのある環境で、答えをすでに決定として残していれば渡さない

## 中断する

進行中のアクティビティを完了にせず、再開しやすい状態にして寝かせる。対象は手順1と同じ方法で特定する（対象が0件ならその旨を伝えて終了する）。

1. **再開メモの追記**
   - `update_activity`の`description`引数は全文置換（既存内容とのマージはない）のため、既存`description`の全文に中断メモを連結した全文を渡す
   - `get_activities`の一覧プレビューは`description`の先頭200文字のみを返す。中断メモを末尾に追記すると一覧上で隠れてしまうため、中断メモは既存内容より**前**に挿入する
   - `get_activities`で選んだ対象の`description`は200字に切り詰められている。そのまま連結のベースにせず、`get_by_ids`で全文を取得してから連結する
   - 挿入形式（既存description全文の直前に置く）:
     ```
     ## 中断メモ (YYYY-MM-DD)
     - どこまで: ...
     - 次にやること: ...
     - ブロッカー: ...（あれば）

     ---
     (既存descriptionの全文)
     ```
   - 内容は会話から自明な範囲で埋める。不明な項目があれば**1ターンだけ**聞いてよい
   - 中断→再開→再中断を繰り返すと中断メモが積み重なり、descriptionが肥大化する（`update_activity`はdescription変更のたびにembeddingを再生成する）。過去の中断メモが複数溜まってきたら、直近以外を要約・削減することを検討する

2. **ブロッカーが人間の判断の場合の紐づけ**
   - 手順1で書いたブロッカーが人間の判断待ちなら、[ask-compose](../ask-compose/SKILL.md) skillでaskを起票し、同skillの「askは必ずgoalの人の条件に結ぶ」節のとおり対象アクティビティのgoalの人の条件に結ぶ（結び付けは `add_ask` が行う。既にある人の条件で待つならその条件を指定し、goalが無ければ作る。不要印のアクティビティは同節の扱いに従う）
   - ブロッカーが人や外の手作業（マージ・審査・機械の操作など）なら、待ちの条件に `check`（`{"target": 見る対象, "done": 済んだ印}`）を付ける。`stop_reason` に書くなら `stop_check` に同じ形で渡す。次に開いた窓が、人に聞かずに済んだかを見て確かめられる
   - openの条件がそのまま再開条件になるため、これ以外に再開条件を別立てで書く必要はない

3. **statusの変更**
   - 近く（同じ日〜数日以内）に再開する見込み: `status="pending"`に戻す
   - 明確な再開時期が読めずしばらく寝かせる: `status="snoozed"`にする。snoozedは既定3日（環境変数で変更可）経過後、次に`get_activities`が呼ばれたタイミングで`pending`へ復活する（バックグラウンドタイマーではなく呼び出し時にまとめて反映されるため、`get_activities`が呼ばれるまでは3日経過後も`snoozed`のままになりうる）
   - 期限を決めず長期棚上げする: `status="shelved"`にする。shelvedは自動復活せず、明示的にstatusを変更するまで`active`一覧に出てこない
   - 判断に迷う場合は`snoozed`にする（期限が来れば自動でpendingに戻るので、寝かせすぎにならない）。どれにしたかは手順4で伝える
   - 手順1の`description`更新とこのstatus変更は、`update_activity`の同一呼び出しにまとめて渡す（snoozed状態のアクティビティはstatusを指定せず他フィールドのみ更新すると自動的に`pending`へ復活するため、呼び出しを分けると意図しないstatus遷移が起きうる）

4. 中断したこと（どのstatusにしたか）と、再開は`check-in`から行える旨を一言伝える

中断ではgoalに触れない（手順2のask束縛を除く）。ログも残さない。

## 注意

- `/af`が呼ばれたこと自体が「終わった」の根拠。goal無し・不要印のactivityでは、エージェント側で「本当に終わった？」等の判定ロジックは入れない
- goal付きのactivityでも完了は拒否されない。判定を挟むのは上記の分岐に従うときだけで、goalが未判定のまま `update_activity(completed)` を呼んでも通る（応答に付く `goal_hint` は知らせであり、拒否ではない）
- sync-memory的な記録の棚卸しはしない。あくまで軽量な完了操作
- 完了と中断の境界: 作業が終わったなら完了、戻ってくる前提で離れるなら中断。セッション全体の一括記録の意図（sync-memory）では発動しない
