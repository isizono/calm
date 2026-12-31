"""聞く・聞かないの線を、問いの型ごとに人の答え方の跡から引く。

型は問いを積むClaudeが選ぶ（サーバーは問いの文から推し量らない）。人が答えるたびに答え方を
1つaskの行に残し、add_askが呼ばれたときにその型の直近の答え方を数えて判定する。判定は保存しない
ので、人が覆した直後から聞く側に戻る。型の無い問い（自動で積んだ問い・メタask）は、判定にも
数えにも使わない。
"""
from __future__ import annotations

import json
import re
import sqlite3

from src.services.ask_constants import ANSWER_RECORDED_PREFIXES

ASK_TYPES: dict[str, str] = {
    "merge": "マージ",
    "cleanup": "片付け",
    "proceed": "着手・続行",
    "naming": "命名・言い回し",
    "design_detail": "設計の細部",
    "design_core": "設計の根っこ",
    "taste": "好み・見た目",
    "outside": "外部・お金・私生活",
    "fact": "事実の確認",
}
# 答え方が揃えば聞かずに決めてよい型。ほかの型は何件揃っても人に聞く
LEARNABLE_TYPES = frozenset({"merge", "cleanup", "proceed", "naming", "design_detail"})

# 1件ごとの危なさ。どれか1つでも当てはまれば、型の線に関わらず人に聞く
RISKS: dict[str, str] = {
    "irreversible": "戻せない",
    "external": "外の人への連絡や個人情報の送信がある",
    "cost": "費用がかかる",
}

ENTRUSTED = "entrusted"
AS_RECOMMENDED = "as_recommended"
ALREADY_DONE = "already_done"
NEEDLESS = "needless"
OVERRODE = "overrode"
SIGNALS = (ENTRUSTED, AS_RECOMMENDED, ALREADY_DONE, NEEDLESS, OVERRODE)

# 「聞かない」に入る線: 直近RECENT件に覆したも読み取れない人の返事も無く、任せた・聞かなくてよかったがMIN_HANDS_OFF件以上、
# 一番新しい1件がFRESH_DAYS日以内
RECENT = 5
MIN_HANDS_OFF = 2
FRESH_DAYS = 60

SETTLED_ANSWER_PREFIX = "聞かずにおすすめで進めた: "
SETTLED_NEXT_STEP = (
    "この型の問いは聞かずにおすすめで進めてよいので、受け箱に積まずおすすめで答え済みにした。待たずに進め、"
    "add_decisionsのitemにanswers_asks=[このaskのid]を付けて決めたことを残す（人には結果だけ伝える）。"
    "あとで人が直したら、直した決定に supersedes=[その決定] と ask={decided_by: \"human\", question, chosen, scope=効く範囲} を"
    "付ける。この型はまた人に聞くようになる。人が直す中身を言わず「この種類は次からは聞いて」と言ったら、"
    "add_decisionsのitemに ask={decided_by: \"human\", ask_again: ask_line.ask_typeの値, question, "
    "answer: 人の言葉そのまま, scope} を付けて残す"
)

# 人の言葉から答え方を読む。長い返事や条件の付いた返事は、任せたとも聞かなくてよいとも読まない
_SHORT_WORDS_CHARS = 40
_CAVEAT = re.compile(r"ない|じゃなく|ではなく|けど|けれど|ただ|でも、|以外|だめ|ダメ|やめ|待って|困|次(から)?は?聞いて")
_NEEDLESS = re.compile(
    r"聞く前に(見|調べ|確かめ|確認)|聞かなくて(も)?(いい|良い|よい|よかった|大丈夫)|聞かないで|いちいち聞|聞くこと(じゃ|では)ない|"
    r"(何|なん|なに)(だ|なの)?(その|この)質問|勝手に(やって|進めて|決めて|して|マージして|消して)(いい|良い|よい|よ|くれ|ください|おいて|ほしい|。|$)"
)
# 「〜に任せる」は、相手がClaudeと分かるときだけ任せたと読む（ほかの人に任せるのは別の答え）
_ENTRUSTED = re.compile(
    r"((そっち|そちら|あなた|君|きみ|お前|おまえ|Claude|claude|クロード|AI)に(お|御)?|(?<!に)(?<!にお)(?<!に御))"
    r"(任せ(る|た|ます|ました|します|で|$)|まかせ(る|た|ます|します|で|$))|"
    r"(何|なん|どっち|どちら|どれ)でも(いい|良い|よい|OK|ok)|"
    r"(^|[、。 ]|全部|じゃあ|とりあえず)(おすすめ|オススメ|お勧め|推奨)(の(ほう|方|案|やつ))?で(?!しょ|す|は)"
)
_AS_RECOMMENDED = re.compile(r"(おすすめ|オススメ|お勧め|推奨)(の)?(どおり|どうり|通り)")

# 英語は、返事の全体が下の言い回しと添え言葉だけでできているときに限って読む。一部だけの一致で読むと、
# 「up to you, but not today」のような条件の付いた返事や、ほかの人に任せる返事まで聞かない側に数えてしまう
_EN_CHARS = 120
_EN_ABOUT = r"(?: me)?(?: (?:about )?(?:this|that|these|those))?"
_EN_SIGNALS: dict[str, str] = {
    NEEDLESS: (
        rf"(?:there(?:'s| is) )?no need to ask{_EN_ABOUT}|"
        rf"(?:you )?(?:don't|do not|didn't|did not) (?:need|have) to ask{_EN_ABOUT}|"
        # 対象の無い "don't ask me" は「私に聞かれても分からない」でも使うので読まない
        rf"stop asking{_EN_ABOUT}|"
        r"(?:don't|do not) ask(?: me)? (?:about )?(?:this|that|these|those)|"
        rf"(?:just )?(?:do|merge) it without asking{_EN_ABOUT}|"
        r"you (?:could have|could've) just done it"
    ),
    AS_RECOMMENDED: (
        r"(?:(?:do|go) )?as (?:you )?(?:recommended|suggested|proposed)|"
        r"your recommendation (?:is fine|is good|works)"
    ),
    ENTRUSTED: (
        r"(?:it's |its |it is )?(?:up to you|your (?:call|choice))|"
        r"you (?:can )?(?:decide|choose|pick)|"
        r"(?:i(?:'ll| will) |i )?leave (?:it|that) (?:up )?to you|"
        r"(?:either|either one|either way|any|any of them|anything)(?: one)? (?:is fine|works)|"
        r"(?:i )?(?:don't|do not) mind(?: (?:either way|which))?|no preference|"
        r"go with (?:your|the) (?:recommendation|pick|suggestion)|"
        r"(?:go with )?(?:the )?recommended (?:one|option)|"
        r"(?:go with )?whatever you (?:recommend|suggest|prefer|think(?: is best)?)|"
        r"(?:do )?what(?:ever)? you think is best|"
        r"use your (?:own )?(?:judgment|judgement)"
    ),
}
_EN_FILLER = (
    r"ok|okay|sure|yes|yeah|yep|fine|please|thanks|thank you|sounds good|go ahead|just do it|do it|i trust you"
)
# 「?」は区切りにしない（"up to you?" は任せた返事ではなく聞き返し）
_EN_SEP = r"(?:[\s,.;:!()\-–—]+|$)"
_EN_REPLY = re.compile(rf"(?:(?:{'|'.join(_EN_SIGNALS.values())}|{_EN_FILLER}){_EN_SEP})+")
_DID_IT = r"(済ませ(た|て(い)?(る|た))|マージした|片付けた|やった|やってある|終わらせた|終えた|対応した)(?!か|ら|い|ほう|方|こと)"
_HUMAN_DID_IT = re.compile(rf"(本人|ユーザー|人)(が|は)[^。、\n]{{0,20}}?{_DID_IT}")
_DID_IT_SELF = re.compile(_DID_IT)


def validation_error(message: str) -> dict:
    return {"error": {"code": "VALIDATION_ERROR", "message": message}}


def _type_list() -> str:
    return ", ".join(f"{code}={label}" for code, label in ASK_TYPES.items())


def check_type(ask_type: object, *, kind: str = "ask", required: bool = False) -> dict | None:
    """型の指定の誤りをエラーdictで返す（正しければNone）。"""
    if kind == "meta":
        return validation_error("kind='meta' does not take ask_type") if ask_type is not None else None
    if ask_type is None and not required:
        return None
    if not isinstance(ask_type, str) or ask_type not in ASK_TYPES:
        return validation_error(
            f"ask_type is required and must be one of: {_type_list()}. "
            "問いの中身に一番近い型を1つ選ぶ。迷ったら人に聞き続ける側（design_core・taste・outside）にする"
        )
    return None


def normalize_risks(risks: object) -> list[str] | None | dict:
    if risks is None:
        return None
    if not isinstance(risks, list) or any(r not in RISKS for r in risks if isinstance(r, str)) or not all(
        isinstance(r, str) for r in risks
    ):
        return validation_error(
            "risks must be a list of: " + ", ".join(f"{k}={v}" for k, v in RISKS.items())
            + " (pass [] when none applies)"
        )
    return list(dict.fromkeys(risks))


# ----------------------------------------
# 判定
# ----------------------------------------


def _recent_signals(conn: sqlite3.Connection, ask_type: str) -> list[sqlite3.Row]:
    """答え方の新しい順。おすすめの付いた問いへの人の返事で読み取れなかったものもNULLのまま返す。"""
    return conn.execute(
        """
        SELECT answer_signal, COALESCE(signal_at, answered_at) >= datetime('now', ?) AS fresh FROM asks
        WHERE ask_type = ? AND (answer_signal IS NOT NULL OR (
            kind = 'ask' AND origin = 'inbox' AND settled_by_line = 0 AND decided_by = 'human'
            AND recommended IS NOT NULL AND answered_at IS NOT NULL))
        ORDER BY COALESCE(signal_at, answered_at) DESC, id DESC LIMIT ?
        """,
        (f"-{FRESH_DAYS} days", ask_type, RECENT),
    ).fetchall()


def is_open_line(conn: sqlite3.Connection, ask_type: str) -> bool:
    """この型が、いま「聞かない」に入っているか。"""
    if ask_type not in LEARNABLE_TYPES:
        return False
    rows = _recent_signals(conn, ask_type)
    signals = [r["answer_signal"] for r in rows]
    return (
        len(signals) == RECENT
        and OVERRODE not in signals
        # 「やめて」のような自由文の断りかもしれないので、読み取れない返事があるうちは聞く
        and None not in signals
        and sum(s in (ENTRUSTED, NEEDLESS) for s in signals) >= MIN_HANDS_OFF
        and bool(rows[0]["fresh"])
    )


def judge(
    conn: sqlite3.Connection, ask_type: str, *, recommended: str | None, risks: list[str] | None
) -> dict:
    """型の線と1件ごとの条件を照らす。{"ask_type", "ask_human": bool, "why": str} を返す。"""

    def ask_human(why: str) -> dict:
        return {"ask_type": ask_type, "ask_human": True, "why": why}

    label = ASK_TYPES[ask_type]
    if ask_type == "fact":
        return ask_human("事実の確認は、人に聞く前に自分で調べる。調べて分かったらこの問いを取り下げる")
    if ask_type not in LEARNABLE_TYPES:
        return ask_human(f"{label}の問いは、いつも人に聞く")
    if not is_open_line(conn, ask_type):
        return ask_human(f"{label}の問いは、聞かずに決めてよいほど人の答え方がまだ揃っていない")
    if risks:
        return ask_human("・".join(RISKS[r] for r in risks) + "ので人に聞く")
    if risks is None:
        return ask_human("戻せるか・外に出ないか・費用がかからないかが書かれていないので人に聞く（どれも無ければrisks=[]）")
    if not recommended:
        return ask_human("おすすめが付いていないので人に聞く")
    return {
        "ask_type": ask_type, "ask_human": False,
        "why": f"{label}の問いは、直近の答え方からおすすめで進めてよい",
    }


def preview(conn: sqlite3.Connection, ask_type: str) -> dict:
    """問いを書く前の予告（find_answers）。1件ごとの条件はまだ分からないので、型の線だけを見る。"""
    verdict = judge(conn, ask_type, recommended="(preview)", risks=[])
    if not verdict["ask_human"]:
        verdict["why"] += "。戻せて外に出ず費用もかからないなら、問いにせずadd_ask(risks=[], recommended=...)で答え済みにする"
    return verdict


def human_chose_otherwise(conn: sqlite3.Connection, fingerprint: str, recommended: str | None) -> bool:
    """同じ問いに人が前に、今のおすすめと違う答えを出しているか。

    見送りで閉じた問いも、人の答えがあれば見る（断られた問いは決定を作らず見送ることが多い）。
    """
    row = conn.execute(
        """
        SELECT a.chosen, a.recommended, a.answer_signal, a.settled_by_line
        FROM asks a LEFT JOIN decisions d ON d.id = a.promoted_decision_id
        WHERE a.fingerprint = ? AND a.kind = 'ask' AND a.answered_at IS NOT NULL
          AND (a.decided_by = 'human' OR a.answer_signal = 'overrode') AND d.retracted_at IS NULL
        ORDER BY a.answered_at DESC, a.id DESC LIMIT 1
        """,
        (fingerprint,),
    ).fetchone()
    if row is None or row["answer_signal"] in (ENTRUSTED, NEEDLESS):
        return False
    if row["settled_by_line"]:
        return True  # 聞かずに進めて人に直された問い
    chosen = row["chosen"]
    if chosen is None and row["answer_signal"] == AS_RECOMMENDED:
        chosen = row["recommended"]
    return chosen != recommended


def settle_with_conn(conn: sqlite3.Connection, ask_id: int, session_id: str | None) -> None:
    """積んだばかりのaskを、人に聞かずおすすめで答え済みにする。待つ人がいないので通知はしない。"""
    conn.execute(
        """
        UPDATE asks
        SET status = 'answered', answer_body = ? || recommended, answered_at = CURRENT_TIMESTAMP,
            answered_session_id = ?, chosen = recommended, decided_by = 'claude',
            settled_by_line = 1, notify_wanted = 0
        WHERE id = ? AND status = 'open'
        """,
        (SETTLED_ANSWER_PREFIX, session_id, ask_id),
    )


# ----------------------------------------
# 答え方を残す
# ----------------------------------------


def _read_english(text: str) -> str | None:
    """英語の返事の答え方。全体が決まった言い回しだけでできていなければNone。"""
    text = text.lower().replace("’", "'")
    if len(text) > _EN_CHARS or not _EN_REPLY.fullmatch(text):
        return None
    for signal, phrases in _EN_SIGNALS.items():
        if re.search(rf"\b(?:{phrases}){_EN_SEP}", text):
            return signal
    return None


def read_words(words: str | None) -> str | None:
    """人の言葉だけから分かる答え方。分からなければNone。"""
    text = " ".join((words or "").split())
    if signal := _read_english(text):
        return signal
    if not text or len(text) > _SHORT_WORDS_CHARS:
        return None
    needless = _NEEDLESS.search(text) is not None
    # 「聞くことじゃない」の「ない」のように、言い回しそのものに入る語は条件と読まない
    if _CAVEAT.search(_NEEDLESS.sub("", text)):
        return None
    if needless:
        return NEEDLESS
    if _AS_RECOMMENDED.search(text):
        return AS_RECOMMENDED
    return ENTRUSTED if _ENTRUSTED.search(text) else None


def _signal_of(row: sqlite3.Row, words: str | None) -> str | None:
    human = row["decided_by"] == "human"
    # 選択肢の無い問いの推奨と答えはどちらも自由文なので、一致だけを数え、違いは覆したと数えない
    same = row["recommended"] is not None and row["recommended"] == row["chosen"]
    if human and row["choices"] and None not in (row["recommended"], row["chosen"]) and not same:
        return OVERRODE
    if words is None and human and not (row["answer_body"] or "").startswith(ANSWER_RECORDED_PREFIXES):
        words = row["answer_body"]
    if words is not None and (
        words.strip() == row["recommended"] or (row["choices"] and words.strip() == row["chosen"])
    ):
        words = None  # 選択肢やおすすめの文は問いを書いた側の言葉で、人の言葉ではない
    return read_words(words) or (AS_RECOMMENDED if human and same else None)


def record_answer_with_conn(conn: sqlite3.Connection, ask_id: int, words: str | None = None) -> None:
    """答えの入ったaskに、人の答え方を残す。

    wordsは人の言葉そのもの（Claudeが書き写したもの）。渡さなければ、人が選んだ答えのときだけ
    回答本文を人の言葉として読む。型の無い問い・その場で決めた問い・Claudeが選んだか誰が選んだか
    分からない答えは数えない。読み取れないときは前に残した答え方を消さない。覆した印は、後から
    決定に書き写すときの取り違えで消さない。
    """
    row = conn.execute(
        """
        SELECT kind, origin, ask_type, choices, recommended, chosen, decided_by, answer_body,
               settled_by_line, status, answer_signal
        FROM asks WHERE id = ?
        """,
        (ask_id,),
    ).fetchone()
    if row is None or row["kind"] != "ask" or row["origin"] != "inbox" or row["ask_type"] is None:
        return
    if row["answer_signal"] == OVERRODE or row["settled_by_line"] or row["status"] not in ("answered", "promoted"):
        return
    signal = _signal_of(row, words)
    if signal is not None:
        conn.execute(
            "UPDATE asks SET answer_signal = ?, signal_at = COALESCE(answered_at, CURRENT_TIMESTAMP) WHERE id = ?",
            (signal, ask_id),
        )


def record_withdraw_with_conn(conn: sqlite3.Connection, ask_id: int, reason: str, *, by_human: bool) -> None:
    """取り下げの理由が「本人がもう済ませた」なら、その答え方を残す。ほかの理由の取り下げは数えない。"""
    if not (_DID_IT_SELF if by_human else _HUMAN_DID_IT).search(reason):
        return
    conn.execute(
        "UPDATE asks SET answer_signal = ?, signal_at = CURRENT_TIMESTAMP "
        "WHERE id = ? AND kind = 'ask' AND ask_type IS NOT NULL",
        (ALREADY_DONE, ask_id),
    )


def _mark_corrected(conn: sqlite3.Connection, where: str, params: tuple) -> list[str]:
    rows = conn.execute(
        f"UPDATE asks SET answer_signal = 'overrode', signal_at = CURRENT_TIMESTAMP "
        f"WHERE settled_by_line = 1 AND {where} RETURNING ask_type",
        params,
    ).fetchall()
    return sorted({r["ask_type"] for r in rows})


def record_correction_with_conn(
    conn: sqlite3.Connection, decision_id: int, judged_ask_ids: list[int], chosen: str | None
) -> list[str]:
    """人が決めた決定が、聞かずに決めたことを直していれば、その型を聞く側に戻す。戻した型を返す。

    直したとみなすのは、聞かずに決めた決定を（間に別の置き換えを挟んでも）置き換えたときと、
    まだ決定に残していない問いに人がおすすめと違う答えを出したとき。
    """
    types = _mark_corrected(
        conn,
        """promoted_decision_id IN (
            WITH RECURSIVE older(id) AS (
                SELECT target_id FROM decision_supersedes WHERE source_id = ? AND kind = 'replaces'
                UNION
                SELECT s.target_id FROM decision_supersedes s JOIN older ON s.source_id = older.id
                WHERE s.kind = 'replaces'
            ) SELECT id FROM older)""",
        (decision_id,),
    )
    for ask_id in judged_ask_ids:
        types += _mark_corrected(conn, "id = ? AND recommended IS NOT ?", (ask_id, chosen))
    return sorted(set(types))


def record_ask_again_with_conn(conn: sqlite3.Connection, ask_id: int, ask_type: str) -> None:
    """人が「この型は次からは聞いて」と言ったのを残したaskに「覆した」を付け、その型を聞く側に戻す。

    直す決定が無くても戻せるようにするための印で、「覆した」が直近の件数から外れるまで聞く。
    """
    conn.execute(
        "UPDATE asks SET ask_type = ?, answer_signal = 'overrode', signal_at = CURRENT_TIMESTAMP WHERE id = ?",
        (ask_type, ask_id),
    )


def record_late_supersede_with_conn(conn: sqlite3.Connection, decision_id: int) -> None:
    """決定を書いた後から置き換えの辺を張ったとき、人が決めた決定なら直しとして数える。"""
    if conn.execute(
        "SELECT 1 FROM asks WHERE promoted_decision_id = ? AND decided_by = 'human' LIMIT 1", (decision_id,)
    ).fetchone():
        record_correction_with_conn(conn, decision_id, [], None)


def counts_by_type(conn: sqlite3.Connection) -> dict[str, dict]:
    """型ごとの答え方の件数と、いま聞くかどうか。問いのある型だけを返す。"""
    result: dict[str, dict] = {}
    for row in conn.execute(
        """
        SELECT ask_type, answer_signal, COUNT(*) AS c, SUM(settled_by_line) AS settled
        FROM asks WHERE ask_type IS NOT NULL GROUP BY ask_type, answer_signal
        """
    ).fetchall():
        entry = result.setdefault(
            row["ask_type"], {"asks": 0, "settled_without_asking": 0, "signals": dict.fromkeys(SIGNALS, 0)}
        )
        entry["asks"] += row["c"]
        entry["settled_without_asking"] += row["settled"]
        if row["answer_signal"] is not None:
            entry["signals"][row["answer_signal"]] = row["c"]
    for ask_type, entry in result.items():
        entry["ask_human"] = not is_open_line(conn, ask_type)
    return result


def dumps_risks(risks: list[str] | None) -> str | None:
    return None if risks is None else json.dumps(risks)
