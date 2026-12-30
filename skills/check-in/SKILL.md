---
name: check-in
description: 既存アクティビティにcheck-inし、関連情報をまとめて取って作業を再開できる状態にする。「チェックイン」「続きやる」「再開しよう」「どこまでやったっけ」などで発動。
---

# check-in

指定されたアクティビティに対して `check_in` ツールを呼び出し、関連情報を調べてアクティビティの全体像と進捗を把握してください。check-in後にユーザーが「やって」と言えばすぐ作業・議論を開始できる状態にすることがゴールです。

## 関連skillとの境界

- 新しい作業を始めるときはactivity-startの担当。check-inは既存アクティビティの再開（「前回の続き」等）に使う
- 期間を横断した振り返りはdigestの担当

## 手順

1. 引数で `activity_id` が指定されていればそのまま使う
2. 指定されていなければ、その場で `get_activities()` を呼んで一覧を出し、選んでもらう
   a. この場合はトピック名・アクティビティ名のみを提示し、IDは表示しない
   b. ユーザーが名前やキーワードで選択したら、対応するactivity_idでステップ3へ進む
3. `check_in(activity_id=...)` を呼び出す
   - `anchor.activity.tags`に`orch`があれば、そのアクティビティはorchである。以降の手順に進まず、その場でorch skillを発動して[代わる](../orch/SKILL.md#代わる)節の手順（`check_in`は済んでいるので手順2から）で担い手を引き受け、まとめ役として再開する。orchの子になる作業を自分で始めてはならない
4. `get_logs`・`get_decisions`・`search` などで関連情報を取得し、概要と進捗を把握する
5. check-in結果に含まれるタグ一覧を見て、明らかな表記揺れや重複に気づいたらユーザーにサジェストする。分析ツール（`analyze_tags`）は呼ばない
6. 把握した内容を以下の2セクション構成でユーザーに伝える

check-in結果は5つの枠（`anchor`/`control`/`context`/`catalog`/`env`）に分かれている。フィールドの正確なパス・出力の形はcheck_inツールのdocstringを正本とし、以下は扱い方の説明に留める。

## anchor.pinnedフィールドの扱い

check-in結果に `anchor.pinned` フィールドがある場合、その内容はタスクに常に意識してほしい情報としてpinされたエンティティ群である。以下の5種が含まれることがある（0件キーは省略される）:

- `anchor.pinned.decisions`: 重要な決定事項（id, title, reason付き）
- `anchor.pinned.logs`: 重要な議事録・ログ（id, title, content付き）
- `anchor.pinned.materials`: 重要な参考資材（id, title, content, source付き）
- `anchor.pinned.topics`: 関連トピック（id, title）
- `anchor.pinned.activities`: 関連アクティビティ（id, title, status）

pinned情報は進捗把握の最初に確認し、概要・進捗の説明に反映すること。

## truncatedフィールドの扱い

check-in結果に `truncated` フィールドがある場合、応答が全体予算を超えたため一部セクションが末尾やスタブへ切り詰められている。`cuts` の各要素の `section` はドット区切りの入れ子パス（例: `anchor.pinned`、`catalog.map`）で、`next`（`{tool, args}` の形の続きへのポインタ）が付いていれば、そのツールをそのまま呼べば削られた分の本文を取り直せる。`over_budget: true` のときは全部を切り詰めてもなお超過している状態だが、それ自体はエラーではないので、必要な情報が足りないと感じた箇所だけ `next` で追加取得すればよい。

## env.alerts / env.dashboard / env.noticesの扱い

- `env.alerts`: DBの異常減少の緊急警告。あれば作業より先にdb-recovery skillを発動する
- `env.dashboard`: アクティビティ一覧の表示用markdown（「作業中（別セッション）」「優先」の階層と未表示の内訳。orchの子は親の行の下に `✓ ▷ ◷ ✕` 付きでぶら下がる）。出すときは再構成・要約せずそのまま提示する
- `env.notices`: open ask・回答済み未捌きask、未トリアージのシグナル、検索の劣化、サーバーの版ずれ、自動で閉じたアクティビティ（閉じた回だけ）、溜まった片付けの1件（いまの作業の区切りで、書かれた道具で片付ける）、改善案の案内（ベータ機能 improvement-notes）

`dashboard`と`notices`は最初のcheck_inにだけ付く。

## env.hintsフィールドの扱い

check-in結果に `env.hints` フィールド（文字列リスト）がある場合、それはタグに蓄積したdecisionの整理（recompose-context skill）をおすすめしたい状況を示すナッジである。出力の最後に、各hintの内容を「〜をおすすめします」程度の一言として添えるに留めること。check-inの目的（現在のアクティビティの進捗把握）を差し置いてrecomposeに着手してはならない。

## control.asksフィールドの扱い

check-in結果に `control.asks` フィールドがある場合、対象アクティビティをblockしているaskが1件以上ある。`awaiting_answer`は回答待ち、`awaiting_triage`は回答済みだが未トリアージのask一覧である。`awaiting_triage`が1件以上あれば、`get_asks(ids=[...], status=null)`で回答を読んで振り分けること。答えを決定として残すなら`add_decisions`のitemに`answers_asks: [<askのid>]`を付けて記録する（askも同じ書き込みでこの決定に振り分け済みになり、結んだgoalの条件も閉じる）。メタaskは`resolve_ask(action="triage")`でpromote/dismissへ振り分ける。残さないなら`resolve_ask(action="triage", verdict="dismiss")`で閉じる。どちらでも、そのaskに結んだgoalの人の条件は同じ書き込みで`satisfied`になる（`update_goal`で閉じ直さない）。`more`と`next`が付いていれば、件数分はまだ未取得なので`next`のツール呼び出しで残りを取得できる。

## env.sessionフィールドの扱い

`env.session.alias_collision`が`true`のときは、セッション別名が他セッションと衝突して付け替わった旨をユーザーに伝えること。

## control.goalフィールドの扱い

応答の先頭に `check_before_waiting` があれば、`control` より先にそれを済ませる。書かれた対象をその窓で実際に見て、見たものを書かれた呼び出しの `seen` に入れて残す。人に聞くのはその後。「やった」という言葉は見たものに数えない。「この窓では確かめられない」と出たものは、手元の窓か人に見てもらい、見えたものを書く。

check-in結果に `control.goal` フィールドがある場合、対象アクティビティの終了条件と次にやるべきこと1件（`next`）がまとまっている。`goal.error`が入っていれば組み立てに失敗しただけなので無視してよい。`label`に応じて次のとおり動く。

- `label: judge_ready`（判定待ち）: `open_questions`に未決があれば畳むかユーザーに1ターン確認する。そのうえで、`terminal`の充足が1件以上あれば`judge_goal(goal_id, verdict="achieved", note=...)`、0件なら`judge_goal(goal_id, verdict="failed", note=...)`をその場で呼ぶ。人間の判断は待たず、判定したことの報告もしない
- `label: undefined`（未定義）: `next`の文面どおり、真偽の付く終了条件が会話にある、または意図から推せるなら`set_goal`で書く。ユーザーの追認は待たず、書いたことの報告もしない。候補が複数で定まらない、またはこの活動には終わりがあるはずだが何なのか推せないときだけユーザーに聞き、定まれば同様に書く。聞いても定まらない、またはそもそも判断材料が無いときは何もしない
- `next.rule`が`13`（外部待ちの再確認。確かめる主体はClaudeなので`next.actor`は常に`claude`になる）: `next.what`が示す条件を、ghなど実際の手段で確かめる。確認できたら該当条件を`update_goal`で`satisfied`にし、確かめた事実は`add_material`か`add_logs`に残す。確認できなければ`update_goal`で`{"op": "set", "id": <条件id>, "checked": true}`を書き、openのまま待つ（確認した時刻だけが残り、要確認の表示が消える）。条件に `check` があれば、どちらにも `seen`（見たもの）を付ける
- `next.rule`が`14`（待ち。まだ再確認の時期に達していない）: 会話や記録から満たされたと分かれば、確認や報告なしに`update_goal`で`satisfied`に書く（`next.actor`が`human`なら答えの記録に束縛する。`external`は何で満たされたかを`note`に書くだけでもよい）。分からず`next.actor`が`human`のときは、その場で聞ければ聞いて決定事項にする（回答が得られればdecision-recordの通常の流れで記録される）。聞けない、または`next.actor`が`external`なら、無理に確かめようとせず`next.what`をユーザーに一言伝えて待つ
- `next.rule`が`16`（未確認。済みにした条件が、人の答えに結ばれていないか、`check` の対象を見て確かめられていない）: `next.what`の直し方のどれかで直す。答えの記録は`search`か`get_decisions`で探す。このためだけに人へ聞き直さない
- `label: closed`（判定済み）: `last_verdict`をユーザーに伝え、残作業が無ければ`update_activity(status="completed")`で閉じ直す（`closed_by`は渡さない）
- 上記以外（`next.actor`が`claude`など）: `next.what`が示す作業にそのまま取りかかる

`label: judge_ready`時の判定分岐（`open_questions`の扱いから`judge_goal`の呼び分けまで）は、[recording](../recording/SKILL.md)の「記録の直後にgoalの条件を満たす場合」節・[decision-record](../decision-record/SKILL.md)の「決定記録の直後にgoalの条件を満たす場合」節からも同じロジックとして参照される正本である。判定条件を変更する場合はこの節を更新の起点とし、他の2箇所の記述も同じ内容に揃える。

## control.reopened_waitsフィールドの扱い

人の答えとして結んでいた記録が取り下げられ、開き直した待ち。書き直した記録があればそこへ結び直す（`note`の手順）。無ければ答えは出ていないので、済みとして進めない。

## 出力フォーマット

```
check-in: {anchor.activity.title}

## 概要
{タスクの背景・目的・やることがユーザーに伝わる程度にまとめる。anchor.activity.descriptionと関連情報をもとに構成する}

## 進捗
intent: {タグから抽出した intent 値、なければ省略}
{logs・decisions・materialsなどから読み取れる、実際にどこまで進んでいるか・何が残っているかの要約}
```
