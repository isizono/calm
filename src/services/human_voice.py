"""人の言葉を「問いと答えの組」として決定に残させるための文と、セッションごとに一度だけ出す印。

組の入れ物は add_decisions の ask（decided_by・question・chosen・scope）である。ここは、窓が
人の言葉を残し忘れやすい所（作業を立てたとき・食い違う決定を引いたとき・印の無い決定を
書いたとき）で返す一言を持つ。
"""
from __future__ import annotations

import threading

_ASK_SHAPE = 'ask={"decided_by": "human", "question": "<知らない窓なら人に聞く問い>", "chosen": "<人の言った要点>", "scope": "<activity|repo|all>"}'

DECIDED_BY_MISSING = (
    "誰が決めたかの印（ask.decided_by）がありません。人が決めた・答えた・指示した・教えたことなら、"
    f"{_ASK_SHAPE} を付けて書き直し、supersedes にこの決定を入れます"
    "（scope は効く範囲。この作業だけ・このリポジトリだけ・どの作業でも。迷ったら狭い方）。"
    'Claudeが決めたなら、次から ask の decided_by に "claude" を付けます。印の無い決定は人の声として扱われません'
)

ADD_ACTIVITY_HINT = (
    "人が決めた前提・指示・教えた事実は、アクティビティの説明だけでなく add_decisions にも残します"
    f"（{_ASK_SHAPE}）。説明に書いただけでは、覆しの置き換えや食い違いの確かめが働きません"
)

SEARCH_HINT = (
    "引いた決定と人の今の指示が食い違って人に聞き返すときは、先に人の指示を add_decisions に残してから聞きます"
    f"（{_ASK_SHAPE}、題に「確かめ中」）。問いだけ返して止まると、窓が閉じたとき人の言葉がどこにも残りません"
)

HUMAN_ANSWER_HINT = (
    "human_answer の付いた決定は、その問いに人が答えた値そのもので、確定しています。そのとおりに進め、"
    "本文で前に聞いたとおりにしたと1行だけ伝えます。依頼の欄の決めてほしいことや選択肢にも、"
    "「変えたければ言ってください」「必要なら変えられます」のような一言にも入れません。"
    "今の頼みがその答えと食い違うときだけ聞きます。範囲に「参考まで」とある答えは、この窓には及びません。"
    "背景として読むだけにし、要るなら聞きます"
)

_shown: set[tuple[str, str]] = set()
_lock = threading.Lock()


def first_time(session_id: str | None, key: str) -> bool:
    """このセッションでkeyの一言を初めて出すならTrue（印を付ける）。セッションが分からなければ毎回True。"""
    if not session_id:
        return True
    with _lock:
        if (session_id, key) in _shown:
            return False
        _shown.add((session_id, key))
        return True
