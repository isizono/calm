---
name: ask-answer
description: 【必須】open askを1件ずつ人間に提示し、回答をresolve_ask(action="answer")で記録する。「askに答える」「open ask消化して」「溜まってるask片付けたい」などで発動。このスキルを経由せずにresolve_ask(action="answer")を呼ばない。
---

# ask-answer

open askを一覧し、1件ずつ人間に提示して回答を得たら`resolve_ask(action="answer")`で記録する最小skill。トリアージ判定・同型判定・監視ループは持たず、「聞く→答える→記録する」の直線フローだけを担当する。

「askに答える」「open ask消化して」「溜まってるask片付けたい」「判断待ちに回答する」などの依頼で使う。

## 手順

1. `get_asks()`を1回だけ呼ぶ（`status`の既定値は`"open"`なので省略してよい）。ユーザーが明示的にkind/tags等を指定しない限り、追加のフィルタ引数は渡さない。`limit`はデフォルト（20件）のままでよく、ページネーションのために追加呼び出しを重ねる必要はない。
2. `total_count`が0件なら「open askはありません」と提示し、`resolve_ask(action="answer")`を呼ばずにここで終了する。
3. 人に出す前に、`obsolete_hint`の付いたask（止めていた作業がすべて閉じた）は、まだ人の答えが要るかを読んで判断する。要らなければ`resolve_ask(action="withdraw", obsolete=True, reason=<そう判断した根拠>)`で閉じて提示から外し、閉じた件数と問いの要約を最後の報告で伝える（間違いなら`resolve_ask(action="reopen")`で戻せる）。要るものはそのまま提示に回す。
4. 返り値の`asks`件数が`total_count`より少ない場合は「上位N件のみ表示（全M件）」と明記してから、1件ずつ順に人間へ提示する。提示は`question`（概要）を中心に、必要なら`context`も見せる。内部ID（`id_raw`）は表示せず、タイトル・要約ベースで「これは何のaskか」が伝わる形にする。
5. 人間から回答が得られたら、その発言をそのまま、または意図を汲んだ文面で`resolve_ask(ask_id=<該当askのid_raw>, action="answer", answer_body=<回答本文>)`を呼ぶ。回答本文は人間の判断そのものであり、AIが代わりに考えて埋めない。`A`/`はい`のような一言回答も、そのまま`answer_body`に渡してよい（`ask-compose`のテンプレートが一言回答を許容しているため）。人が目の前で答えたので`decided_by="human"`を付ける。「任せる」「聞かなくていい」のような答えは言い換えない（この言葉から、次に同じ型の問いを聞くかどうかが決まる）。
6. `resolve_ask(action="answer")`が成功し、返り値の`next_step`にトリアージへの誘導が含まれていても、それはこのskillでは実行しない（次のaskへ進む）。対象がすでにanswered/promoted/dismissed等で`resolve_ask(action="answer")`がエラーを返した場合は、エラーをそのまま提示して次のaskへ進む。
7. 残りのaskについて4〜6を繰り返し、最後まで進んだら完了を短く報告する。

## 注意

- 回答本文（`answer_body`）は人間の発言・意図をそのまま反映したものであり、AIが自分の判断で作文して埋めてはならない
- 1つのaskに対して`resolve_ask(action="answer")`が成功するのは1回だけ。既にanswered/promoted/dismissed等になったaskへの再回答は拒否される
- `resolve_ask`のtriage（promote/dismiss）・withdrawはこのskillの手順に含めない（手順3の、要らなくなったaskを人に出す前に閉じるwithdrawだけは例外）。答えた後の裁定（一般化ルールとして発効させるか、見送るか）は別経路（次回のcheck-in・`get_asks(triage_pending_only=true)`を使った非メタask自走裁定等）に委ねる。理由: このskillのスコープは「順に答えるだけ」であり、答えたその場でのtriageまでは含まない設計判断のため
- `resolve_ask(action="answer")`だけではaskは「回答済み・未triage」として残り、止めているactivityのcheck_inにも回答済み未triageとして出続ける（待ちから外れるのは`resolve_ask`のtriage（promote/dismiss）、またはwithdraw）。このskillで回答した後もその状態のままであることを、完了報告時に人間へ伝える
- 提示は常にタイトル・question・context等の内容ベースで行い、内部ID（`id_raw`）をユーザーに見せない
- `kind="meta"`のaskも通常のaskと同じ手順（一覧→提示→`resolve_ask(action="answer")`）で処理できる（answerの引数は`kind`に依存しない）。メタask固有の配置作業（`rule-placement` skillへの誘導）はこのskillの手順に含めない

## 関連skillとの境界

- `ask-compose`: `add_ask`を呼ぶ**前**にquestion/contextを構成する。ask-answerは既に起票済みのaskに答える側であり、起票前の作業は担当しない
- `ask-distill`: `add_ask`呼び出し**後**、`similar_asks`から同型askの反復に気づいたときにメタaskを起票する。ask-answerは回答フローに専念し、同型判定・メタask起票は行わない
- `ask-watch`: open askの滞留をMonitorでイベント駆動監視し続けるスキル。ask-answerは1回限りの一覧+回答フローであり、継続監視は行わない
