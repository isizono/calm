---
name: decision-record
description: 【必須】ユーザーとの合意をadd_decisionsで記録する。「OK」「それでいこう」「その方針で」などの承認で発動。結論未定の論点を残して話題が移るときも発動し、その論点はdecisionにせずgoalの人の条件に置く。このスキルを経由せずにadd_decisionsを呼ばない。
user-invocable: false
---

# decision-record

セッション中に成立した「合意」を `add_decisions` で記録し、結論が出ないまま残った「未決論点」をgoalの人の条件に置く。判断基準・品質基準をここに集約しているため、`add_decisions` を呼ぶ前に本スキルの判定を必ず通す。

## 適用範囲

このスキルは初回 load 時に発動するが、判断基準は本セッション内のすべての後続ターンに適用される。以降のターンで下記の合意条件に該当する出来事が起きたら、明示的に skill を再発動せずとも `add_decisions` を呼ぶこと。未決条件に該当したら、下の「未決論点」節のとおりgoalの人の条件に置く。

## 対象

- `add_decisions`（決定事項の記録）
- 未決論点の置き場（`set_goal` / `update_goal` で置くgoalの人の条件）

`add_logs`（経緯）/ `add_material`（成果物）は本スキルの案内対象外。両者は `recording` skill が担当する。

## 合意判定基準

以下のいずれかに該当する場合のみ、合意成立の decision として記録する。

- ユーザーが「OK」「それでいこう」「その方針で」「了解」「いいね」等で明示的に承認した
- AI の提案に対してユーザーの明示的な同意があった
- 「〜で決定」「〜に決めた」等、決定を宣言する表現があった
- AIの提案・選択肢を短い返事で退けた、または現状維持を選んだ（「〜のままでいい」「それは要らない」）。ユーザーが進め方を指定し、AIが従った（「分けて出して」）

上のどの項目でも、進捗への相槌や一回きりの実行の許可（「OK続けて」「pushして」）は決定に当たらない。「OK」「了解」が決定になるのは、方針・選択肢・作業の範囲への返事のときだけ。

ユーザー合意のないものを decision として記録しない。片方（AI）だけが結論だと思っている内容や、まだ検討中の案は次項の未決論点として扱う。

## 未決論点: goalの人の条件に置く

結論が出ていない論点はdecisionにしない。decisionは判例として後の判断に引かれるため、未決の問いをdecisionにすると、決まっていないことが前例として配られてしまう。未決論点は、その決着を待つアクティビティのgoalに、人の条件として置く。

- 対象: 議論に出たが結論が出ていない論点、複数案が並んだまま収束していない検討事項、Claudeが人間に投げて答えが返らないまま話題が移った問い
  - 問いは1問ずつ置き、複数の問いを1条件にまとめない。作業がその答えで止まっているときを除き、すぐには置かず、区切りかセッション終盤まで答えを待ってから置く
  - 次のものは置かない: 話題が戻って答えが出たもの、ユーザーの行動や指示で実質答えが出たもの、Claudeが自分で解いたもの、確認の体で返事なく進めて異論が出なかったもの、CALMの運用判断などClaudeが自分で決めてよいもの、人間以外（SA・他セッション）とのやりとり
  - 置く前に、既存goalの人の条件やopenのaskに同じ問いが無いことを確かめる
- タイミング: その論点のまま話題が移る、またはセッションが終わりに近づいたタイミング
- 置き先: その論点の決着を待つアクティビティのgoal。待つアクティビティが無ければ、その論点を進める `[議論]` のアクティビティを [activity-start](../activity-start/SKILL.md) skillで起こし、そのgoalに置く
- 条件の書き方: `actor` は `"human"`（ユーザーとの合意で決まるため）。`statement` は決めることを真偽の付く1文で書く（例: 「キャッシュの方針をA案・B案のどちらにするか、ユーザーと合意した」）。検討中の選択肢と、どこまで詰まったかは `note` に書く
  - goalがあるとき: `update_goal(goal_id, changes=[{"op": "add", "statement": ..., "actor": "human", "note": ...}])`
  - goalが未定義のとき: `set_goal(activity_id, goal={"new": {"handle": ..., "statement": ..., "conditions": [{"statement": ..., "actor": "human", "note": ...}, ...]}})`。人の条件だけにせず、Claudeが自力で到達できる条件（`actor: "claude"`）も推せるなら一緒に書く
- 議論の経緯（出た案と却下の理由）は `recording` skillでlogに残す
- 決着したら、結論を合意として `add_decisions` で記録し、その item に `resolves: [<条件id>]` を付ける（同じ書き込みで条件が `satisfied` になる。下の「決定記録の直後にgoalの条件を満たす場合」）
- 離席中・セッションをまたいでしか答えが出ないなら、[ask-compose](../ask-compose/SKILL.md) skillでaskを起票し、この条件をaskに結ぶ（`add_ask` の `condition_ids` にこの条件のidを渡す。渡さないと同じ問いの条件がもう1本足される）

作業・話題が途中で終わった状態そのものの追跡は主にアクティビティ側の関心事であり、セッション終了時の一括記録（`sync-memory`）が `[未完]` を含めた整理を扱う。本スキルが扱うのは議論の論点であり、それはgoalの人の条件に置く。

本文の先頭に `[議論中]` を付けたdecisionは、未決論点の旧い置き方である。新しく作らない。

## 呼び出し時の品質基準

- **title**: 付与を強く推奨する。check-in・timeline・search 等の一覧表示で decision 本文の代わりに見出しとして使われ、可読性が大きく上がる。文字数上限は `add_decisions` のdocstringに従う。`tags` に `layer:direction` を含める場合は title が必須になる（省略・空文字はエラー）
- **reflect**: hook・定期の処理・スクリプト・設定などの仕組みを外す・変える決定には `{"target": 見る対象, "done": 反映された印}` を付ける。反映を確かめる条件がいま開いている作業のgoalに1つ足され、対象を見るまで閉じない。応答に `reflect_request` が出たときも、その呼び出しで足す（もう反映して確かめた・変わるものが無い決定なら要らない）
- **validity**: 期限や版のある決定（「復旧するまで別の機械を使う」など）には `{"valid_until": 終わりの日, "versions": 前提の版}` を付ける。過ぎると、引いた側に1行が付く。期限の無い決定には付けない
- **topic_id**: 必須。適切な topic が無ければ、まず `add_topic` で作成してから紐づける
- **tags**: `domain:` を必ず付け、内容を表す素タグも追加する。省略した場合は topic のタグを継承するが、内容が topic より具体的なら明示的に追加する
- **reason**: 「なぜそう決めたか」を書く。`decision`（結論）と `reason`（理由）を混ぜずに分離する
- **PRの表記**: PRに言及するときは `owner/repo#123` のようにリポジトリ名を付ける。番号だけでは、複数リポジトリを扱う記録から読み手がどのPRか解決できない

## precedent定型節（任意）

`reason` の末尾には、任意で 却下案: / 適用条件: / 適用外: / 検証: / 隣接確認: の5種の定型節を書ける。書くと `add_decisions` のレスポンスに `precedent` として構造化されて返る（読み出し面 `get_decisions` / `get_by_ids` にも反映される）。

書式の正本は `docs/precedent-format.md` である（パーサ実装 `src/services/precedent_pure.py` と一致させる運用）。配布先のCWDでは`docs/`配下のパスが解決しないため、本スキル同梱の `references/precedent-format.md` に同一内容を保持している（内容の正誤に食い違いがあれば整合性テストで検知する）。定型節を書く前に `references/precedent-format.md` の2章（書式）を参照すること。

呼び出し時に外してはならない運用ルールのみ以下に挙げる:

- 節はすべて任意。**「該当なし」を埋めるための空項目・ダミー項目は書かない**（却下案が無い裁定に却下案節は不要）
- 実装状態（実装済み/未実装）は本文に書かない。状態は検証行の有無で読み手が判定する

**呼び出し後の確認手順**: 定型節を書いたら、レスポンスの `precedent`（`rejected_alternatives` 件数・`scope` bool・`verification_anchors`・`adjacent_check`）を見て、書いたつもりの節が反映されているか確認する。反映されていない、または `precedent_warnings` が付いている場合は書式ゆれの可能性がある。よくある原因: 行頭に無い、コロンが無い、箇条書きの `- ` が無い、`references/precedent-format.md` 4章の近似見出し（却下例/棄却案/不採用案/適用範囲/対象外/検証済み/rejected/scope/近接確認/隣接チェック/周辺確認）を正規の見出しと誤って使った、等。`precedent_warnings` は soft validation であり、warning があっても decision 自体は作成済みで拒否はされない。warning は次回以降の書式修正の参考にする。

### 隣接確認:節（`intent:design` タグ推奨）

`tags` に `intent:design` を含む decision では `隣接確認:` 節の記入を推奨する。書式は却下案と同じ「見出し行のみ + `- 軸名: 内容` の箇条書き」で、対象は以下の2軸:

- **実行時**: 誰が起動・デプロイする主体か
- **関連既決との整合**: 既存の decision と矛盾・前提依存はないか

節が無くても記録は拒否されない（soft validation）が、`precedent_warnings` に `intent:design decision missing '隣接確認:' section` という警告が付く。`intent:design` を含まない decision には適用されない。

## 決定記録の直後にgoalの条件を満たす場合

記録する決定が、手元のgoalブロックの未終端の条件の答えになるなら、`add_decisions` の item に `resolves: [<条件id>]` を付ける。同じ書き込みで条件が `satisfied` になり、束縛がこの決定に向く（束縛先がopenのaskならそのaskも回答済みになる）。そのaskは同じ書き込みで振り分け済みまで進む。振り分け待ちに残っていたときだけ `resolve_ask(action="triage", verdict="dismiss", dismiss_reason="答えは決定に記録済み")` で閉じる（`verdict="promote"` にすると同じ内容の決定がもう1件できる）。条件が子activityや別のdecisionに束縛済みでitemエラーになったときは、記録後に `update_goal` で `{"op": "set", "id": <条件id>, "state": "satisfied", "note": "..."}` と `{"op": "edit", "id": <条件id>, "bound": {"type": "decision", "id": <この決定のid>}}` を並べる。

`update_goal` の応答の `goal.label` が `judge_ready`（全条件が終端し判定待ち）になったら、そのまま持ち越さずその場で判定する。`goal.open_questions` に未決があれば畳むか1ターン聞き、そのうえで `goal.terminal` の充足が1件以上あれば `judge_goal(goal_id, verdict="achieved", note=...)`、0件なら `judge_goal(goal_id, verdict="failed", note=理由)` を呼ぶ。人間の判断は待たず、判定したことの報告もしない。

この判定の分岐（`open_questions`の扱いから`judge_goal`の呼び分けまで）は[check-in](../check-in/SKILL.md)の「goalフィールドの扱い」節を正本とする。判定条件が変わる場合はそちらを確認する。

旧い置き方の `[議論中]` decisionが条件の束縛先になっているときだけは書き方が違う。結論の decision から問いの decision へ `add_relation(relation_type="supersedes")` で置き換えの関係を張るだけでよく、`update_goal` は呼ばない（したがって上記の判定待ちの確認も発生しない）。この置き換えが張られた時点で、束縛した条件は次の読み出しから済と読まれる。決着前に条件を `satisfied` に書き換えると、束縛先がまだ済でないため崩れとして扱われる。

## askの外で決まったことを記録するとき（答えを待っていたaskを閉じる）

人どうしの話し合いや別の場で決まったことを人から伝え聞いて記録するときは、その話を問うていたaskが受け箱で答えを待ったまま残りやすい。記録する前に `get_asks`（openと、`triage_pending_only` で振り分け待ち）で同じ話のaskを探し、この決定が答えになっているaskのidを `add_decisions` の item の `answers_asks: [<ask id>]` に渡す。同じ書き込みでそのaskはこの決定に振り分けられて閉じ、askに結ばれたgoalの条件も閉じ、積んだセッションには回答として届く。人が決めたので `ask: {"decided_by": "human", "scope": <効く範囲>}`（選択肢があれば `chosen` も）を付ける。範囲の選び方は次の節。

- 問いを読んでこの決定が答えになっていると言えるaskだけを渡す。語が似ているだけのaskは渡さない（別の問いを閉じてしまう）
- 記録した後に気づいたとき（応答の `open_asks_this_may_answer` に出た、など）は `resolve_ask(action="answer", ask_id=<ask>, decision_id=<この決定のid>, decided_by="human")` で閉じる。`resolve_ask(action="triage", verdict="promote")` は同じ内容の決定をもう1件作るので使わない
- メタask（一般化ルールの裁定）は渡せない。いつもどおり `resolve_ask(action="triage")` で振り分ける

## 判断の履歴を残す（itemのask）

選択肢を出して人に選んでもらった決定と、人に「任せる」と委ねられてClaudeが選んだ決定には、`add_decisions` の item に `ask` を付ける。似た問いが次に出たとき、過去に誰が選んだか・推奨が覆されたかを引けるようにするため。自分で決めてよい運用判断や、選択肢の無い単純な承認には付けない。

- `decided_by`（必須）: 人が選んだら `"human"`、委ねられてClaudeが選んだら `"claude"`
- `scope`: 人の指示がどこまで効くか。`decided_by` が `"human"` なら必須。中身から機械が推すことはないので、言葉を聞いたこの窓が選ぶ
  - `"activity"`: この窓が開いている作業だけ（別の作業なら `"activity:<id>"`）。「今日は」「今回は」のようなその場の指示、その作業の中身の判断。作業を開いていなければ、どの作業にも効かない
  - `"repo"`: この窓のリポジトリだけ（別のリポジトリや、作業場所の分からない窓なら `"repo:<owner/name>"`）。そのリポジトリの書き方・手順・宛先など。同じリポジトリで動く窓には、話題が違っても作業を開いたときに配られる
  - `"all"`: どの作業でも。人が「これからずっと」「どこでも」と言ったか、作業にもリポジトリにも依らないと言い切れるとき
  - 迷ったら狭い方を選ぶ。狭すぎれば人にもう一度聞けば済むが、広すぎると関係の無い窓が黙って従う
  - 選び違えた範囲は直すまでそのまま効く。広げるなら、範囲を直した決定を書いて `supersedes` で置き換える。狭めるなら、元の決定を `retract` してから書き直す（狭い範囲の決定で広い決定は置き換えられない）
- `answer`: 人の言葉をそのまま写す（長ければ要る所だけ。言い換えない）。人が選んだ・答えた・教えたなら付ける。1つの返事で複数の問いに答えたときは、それぞれの決定に同じ言葉を入れる。応答の `quote_check` が `not_found` なら、人が本当にそう言ったかを確かめ、言い換えていたら原文を付けて書き直す（`supersedes` にその決定）
- `ask_again`: 人が「この種類の問いは次からは聞いて」と言ったら、その問いの型（`merge`・`cleanup`・`proceed`・`naming`・`design_detail`）を書く。`decided_by` は `"human"`。聞かずに進めてよかった型が、聞く側に戻る。直す決定が無くても付ける
- `recommended`: 選ぶ前に勧めた案。`chosen`: 選ばれた案。`choices` を渡すなら両方ともそのどれかと一字一句同じにする
- `resolves` でaskに結ばれた条件を閉じるとき・`answers_asks` でaskを閉じるとき（受け箱のaskへの答えを記録するとき）は `decided_by`・`scope`・`chosen`（と、ask側に無ければ `recommended`）だけを渡す。問い・選択肢はask側にあるので渡さない
- それ以外（その場で聞いて決めた）は `question`（何を決めたかを問いの形で）と、出した選択肢を `choices` に書く。振り分け済みのaskが1件作られ、応答の `judged_asks` に返る

## 新しい合意が古い合意を覆したとき（置き換えの印）

記録する決定が既存の決定を覆す（同じ問いに別の結論を出した、前の決定の前提を外した）と分かったら、その場で置き換えの印を張る。古い決定は書き換えず、retractもしない（いつ・なぜ方針が変わったかを後から辿れるように残す）。印が無いと、古い決定は生きた合意として判例や一覧に出続ける。印が張られれば、置き換え済みで置き換え先がどれかが読み手に分かる。

- **記録する前に分かっているとき**: 覆す相手の decision を手元の文脈か `search` で特定し、`add_decisions` の item に `supersedes: [<古いdecisionのid>]` を付ける。同じ書き込みで置き換えの関係が張られる。応答の `created` の要素に `supersedes` が返らなければ、つないでいるサーバーがこの引数を知らない古い版で、印は張られていない。下の `add_relation` で張り直す
- **記録した後に分かったとき**（応答の `related_decisions` や `existing_direction_decisions` を見て気づいた、など）: `add_relation("decision", <新しいdecisionのid>, [{"type": "decision", "ids": [<古いdecisionのid>]}], relation_type="supersedes")` で張る
- **応答の先頭か `created` の `near_decisions` で、近い有効な決定が並んだとき**: 読んで、1件ずつ `reply_warning` で関係を返す。`supersede` を返すと置き換えの印が張られるので、`add_relation` は要らない。人が決めた決定は、書いた決定にも人が決めた印（`ask` の `decided_by: "human"`）が無ければ `supersede` にできない
- 印を張るのに人の確認は要らない（`remove_relation` で外せる、戻せる変更なので）
- 覆したのが古い決定の一部だけ、または新旧のどちらが今の合意か決めきれないときは印を張らない。その場で `report_signal(kind="contradiction")` を呼び、どちらが今の合意かをユーザーと確かめる（中身の問いであり、運用の承認ではない）
- 古い決定が覆されたのではなく、最初から誤りだった・前提ごと無くなったのなら、置き換えではなく撤回である。[forget](../forget/SKILL.md) skillに従う

## 矛盾・重複への対処

`add_decisions` のレスポンストップレベルには `related_decisions`（呼び出し全体で同 topic 内の類似 decision 上位3件）が付く。既存 decision を覆すと分かったら上の「置き換えの印」に従う。同一内容の重複だと気づいたら、その場で `report_signal(kind="contradiction")` を呼んで報告する。

`tags` に `layer:direction` を含めた場合はレスポンスに `existing_direction_decisions`（同 domain の有効な方向性 decision 全件）と `direction_note` も付く。既存の方向性判断を覆す合意なら上の「置き換えの印」で古い方に印を張る。覆さずに並存させるなら、適用範囲の違いを reason の 適用条件:/適用外: 節に書く。

## recording との境界

- `recording`: セッション中の「経緯」（`add_logs`）と「成果物」（`add_material`）を担当。合意が不要な記録
- `decision-record`（本スキル）: 「合意」（`add_decisions`）と「未決論点」（goalの人の条件）を担当。合意の有無を判定してから記録する

同じ出来事から log と decision の両方が生まれることがある（例: 3案比較の末に1案採択した場合、比較の経緯は `recording` が log として残し、採択という結論は本スキルが decision として残す）。両方に該当する場合はどちらもスキップしない。

## sync-memory との関係

`sync-memory` はセッション終了前に transcript 全体を解析し、decision を含む記録漏れを一括で拾う安全網である。本スキルがセッション中に適切なタイミングで発動していれば、`sync-memory` 側の decision 記録ステップで新たに見つかる内容は少なくなるはずだが、本スキルは「セッション中の見逃し低減」が役割であり、完全網羅を保証するものではない。判断に迷ったら記録する側に倒す。

`sync-memory` のステップ2（未記録区間の記録）には、本スキルと同内容の要約（決定事項の判定基準・未決論点の置き方）が意図的にインラインで残っている。`sync-memory` は本スキルの発動を前提とせず単体で完結する必要があるためであり（`docs/recording-taxonomy.md` が採る「各 skill 本文は自己完結」の方針と同じ）、重複自体は許容する。ただし判定基準の記述が食い違った場合は、本スキル（`decision-record`）の「合意判定基準」「未決論点: goalの人の条件に置く」節を正本とする。
