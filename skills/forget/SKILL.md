---
name: forget
description: 【必須】過去の記録が現状と矛盾・陳腐化したと気づいたとき、撤回して報告する。新しい決定との矛盾や、「やっぱり」「あれはナシで」「今のは撤回」などで発動。このスキルを経由せずにretractやauto-memory・CLAUDE.md・rulesの削除をしない。
user-invocable: false
---

# forget

過去の記録（decision/log/material/habit/tag-notes/auto-memory/CLAUDE.md/rules/skill）が現状と矛盾・陳腐化していると判断したときに、撤回を実行して報告するclaude自律発動スキル。撤回専用であり、新規の記憶・保存は [remember](../remember/SKILL.md) skillの担当。

撤回の権限は本スキルを正本とする。audit・recompose-context・sync-memoryなど他のskillの中で撤回するときも、下の「撤回の権限」節に従う。

## トリガー

### 発動する状況（状況認識、キーワード待ちにしない）

| # | 状況 | 発動タイミング |
|---|---|---|
| a | 新しいdecisionを記録した直後、過去のhabit/tag-notes/rulesと矛盾すると気づいた（過去のdecisionを覆したのなら撤回でなく置き換えの印。下の「発動しない状況」） | add_decisions直後 |
| b | ユーザー発話に方針転換のニュアンス（「やっぱり」「もう要らない」「あれはナシで」「今のは撤回」等）が読み取れる | 発話直後 |
| c | 作業・棚卸し中に古いhabits/rules/tag-notesと現状のズレに気づいた | 気づいた時点 |
| d | 議論クローズ（/af前後）で整理すべき撤回対象が見えた | クローズ操作の前後 |

### 発動しない状況

- 新しい合意が古いdecisionを覆した場合（retractせず、`decision-record` skillの「置き換えの印」で古いdecisionに印を張る。decisionと矛盾したhabit・tag-notes・rulesなどの撤回は本スキルの担当）
- 新規の記憶・保存依頼（[remember](../remember/SKILL.md) skillの担当）
- 議論中でまだ結論が出ていない論点（撤回ではなくgoalの人の条件に置く。`decision-record` skillの「未決論点」節の担当）
- ユーザーが直前に「forgetはいい」等、発動を明示的に拒否した直後
- ユーザーがClaudeの今の振る舞いを直したが、保存済みの記録に矛盾・陳腐化が無い場合（[remember](../remember/SKILL.md) skillの担当）
- 同一タグで方針変更が繰り返されている、または構造的な再発が疑われる場合（単発の新事実による前提消失ではなく、再発原因の分析が要る。[audit](../audit/SKILL.md) skillの担当）

## 撤回の権限

撤回はAIの運用であり、ユーザーに承認を求めない。人に聞くのは、撤回が自分の歯止めを緩めるときだけである（線引きは[remember](../remember/SKILL.md)の「確認の規定」と同じ）。

| 撤回 | 扱い |
|---|---|
| decision/log/materialの`retract` | AIが判断して実行し、報告する。`retract(..., undo=True)`で戻せる |
| habitの無効化、tag-notesの該当箇所の削除、auto-memory・CLAUDE.md・rulesファイルの削除 | AIが判断して実行し、報告する。DBの外のファイルを消すとき（tag-notesの書き換えを含む）は、消す前の本文を手順5の撤回のlogに写し、戻せるようにする |
| 自分の確認・停止の手順を定めた規則（habit・rules・CLAUDE.md・tag-notes・判例decisionのどれでも）の撤回・無効化 | 自分の歯止めを緩める変更なので、先に人に聞く。聞き方はrememberの「確認の規定」に従う（ユーザーがいればその場で、いなければメタask） |
| strength=blockのフィードバックエントリの削除・notifyへの弱化・条件を狭める変更 | 同上。先に人に聞く |
| skill | PR経路。その場で消さず実装タスクとして切り出す（マージは持ち主が行う） |

ユーザーの発話（トリガーb）で撤回するときも、AIが自分で気づいたとき（トリガーa・c・d）も、扱いは同じ表に従う。確信が持てない候補は撤回しない（下の「注意」）。

## 手順

### 1. 撤回候補の特定

- 発端となったトリガー（a〜d）を内部記録する。複数該当があれば§ 複数トリガー同時発動時の優先順位 に従いすべて記録する
- 撤回候補を1件または複数件、直近履歴・`search`・文脈から抽出する
- 各候補について「なぜ撤回すると判断したか」の根拠を一言で言語化する（ステップ5の報告とlogで使う）

### 2. 保存先判定

候補ごとに保存先を判定し、実行方式を決める。実行方式は保存先によって`retract`ツール・`update_habit(active=False)`・`update_tag`全文置換・物理削除のいずれかになる。判定表は § 保存先別の撤回方式 を参照。

対象がskillの場合は、実行前に § skill撤回時の依存検出 を行う。

### 3. 歯止めを緩める候補だけ聞く

候補のうち「撤回の権限」の表で先に人に聞くもの（確認・停止の手順を定めた規則、blockのエントリ）があれば、その分だけを1件ずつ聞く（一括で聞かない）。聞き方はrememberの「確認の規定」に従う。人がいない場面ではメタaskを起票し、答えが来るまで撤回しない。それ以外の候補は聞かずに次へ進む。

### 4. 実行

聞いて断られた候補と、答え待ちの候補を除いて実行する。

- CALM decision/log/material → `retract`実行
- habit → `update_habit(habit_id, active=False)`で無効化（`retract`はhabitを受け付けない）
- tag-notes → `retract`ツール非対応のため、`update_tag`で対象箇所を除いた全文を書き込む方式で代替する
- auto-memory / CLAUDE.md / rules ファイル → 物理削除
- skill → § skill撤回時の依存検出 を行い、削除を実装タスクとして切り出す
- rules・habits・CLAUDE.mdの規則を撤回したら、規則名で`get_feedback_entries(query=<規則名>)`を引く。bodyかrefに、撤回した規則の名前かその規則へのポインタが明示されているエントリ（鏡像）だけを対象に絞り、消すか直す。対象かどうか迷うエントリは消さず、`add_feedback_note`でnoteを足すだけにとどめる。鏡像がblockでも、元の規則を撤回してよいかの判断（歯止めなら人に聞く）がすでに済んでいるので、改めて聞かない。実行後に報告する

### 5. 実行結果をlogに記録して報告する

撤回実行した内容を `recording` skill経由で `add_logs` に記録する。発端（a〜d）・撤回対象・根拠・方式・聞いて断られた候補と答え待ちの候補（あれば）を含める。DBの外のファイル・tag-notesを消した場合は、消す前の本文もこのlogに写す。

そのうえで、ユーザーに次の形で報告する（内部の番号ではなくタイトルや要約で書く）。

```
撤回した記録 (N件、発端: 検知順a→b→c→dで表示、複数該当は隠さず併記):
- [対象] 要約 — 根拠 / 方式
答えを待っている撤回 (あれば):
- [対象] 要約 — 聞いている理由
```

## 保存先別の撤回方式

| 保存先 | 撤回方式 | 備考 |
|---|---|---|
| CALM decision/log/material | `retract` | 論理削除 |
| habit | `update_habit(habit_id, active=False)` | `retract`はhabitを受け付けない（`ENTITY_TABLE_MAP`にhabitは存在しない） |
| tag-notes | `update_tag`で対象箇所を除いた全文を書き込む | tag-notesに`retract`概念はない（全文置換方式） |
| auto-memory（MEMORY.md / feedback_*.md等） | 物理削除 | ファイル削除 + MEMORY.mdの参照行削除をセットで行う |
| CLAUDE.md | 物理削除（行編集） | 周辺コンテキストを保全し、対象行のみ削除 |
| ~/.claude/rules/ | 物理削除 | ファイル削除。git管理下ならgit rm。`cc-memory-habits.md`はhabitsの自動投影ファイルで対象外（habitの撤回はhabit行の方式を使う） |
| skill | PR経路の実装タスクとして切り出す（依存検出必須） | 実行前に § skill撤回時の依存検出 |

## skill撤回時の依存検出

skillの撤回はgrepベースの簡易検出で十分とする（AST解析は過剰）。

1. 対象skill名で他skillのSKILL.md本文・`hooks/hooks.json`をgrep検索し、参照されていないか確認する
2. 参照が見つかった場合、依存箇所を実装タスクの説明に書き、参照側の直しも同じタスクに含める
3. skillの削除そのものはPR経路で行う（「撤回の権限」の表）。マージの判断は持ち主が行う

## 複数トリガー同時発動時の優先順位

複数トリガー（a〜d）が同時に該当する場合、検知した順（a→b→c→d固定）を表示順とする。該当するトリガーは隠さずすべて併記する（1つに絞らない）。

## 注意

- 撤回専用スキル。新規の記憶・保存は[remember](../remember/SKILL.md) skillの担当
- 人に聞くのは、自分の歯止めを緩める撤回だけ（「撤回の権限」節）。それ以外は聞かずに実行し、必ず報告とlogを残す
- 判断に迷う場合は撤回しない側に倒す（false-positiveによる重要記録消失の方が実害が大きい）
