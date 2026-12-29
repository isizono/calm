"""人に積む問いの宛先と読める形を、積む前に確かめる。

add_askツールだけが通す（サーバーの中で確かめるので、hookの無い接続でもほかのハーネスでも同じに効く）。
不在時の自動ask（hooks/absent_ask_hook.py）はask_service.add_askを直接呼び、ここを通らない。
会話の末尾から機械で切り出した問いなので、欠けがあっても断ると人への頼みごと消えるため。
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

from sqlite_vec import serialize_float32

from src.services.ask_constants import (
    CHOICE_MAX_LEN,
    CHOICES_MAX_COUNT,
    DECIDE_LABEL,
    QUESTION_MAX_LEN,
    WORK_LABEL,
)

TO_HUMAN = "human"
TO_CLAUDE = "claude"

DECIDE_MAX_LEN = 100
EFFECT_MAX_LEN = 80
REASON_MAX_LEN = 200
_WORK_TITLE_MAX_LEN = 40

# 選択肢の無い問いを積める型。答えが人の頭の中にしか無く、選択肢に並べられないことがある
FREE_ANSWER_TYPES = frozenset({"fact", "outside"})

# 開いた問いを「近い」とみなすコサイン距離の上限。文の埋め込みが使えないときは語の重なりだけで見る
NEAR_DISTANCE = 0.15
NEAR_MAX = 3

_CHOICES_HEAD = "選択肢"
_RECOMMENDED_HEAD = "おすすめ："

_URL = re.compile(r"https?://\S+")
_PICTURE = re.compile(r"https?://\S+|[^\s()「」]+\.(?:png|jpe?g|gif|webp|svg|html?|pdf)\b", re.I)
# 数の後に単位・小数・日付・時刻が続くもの（「ログ100行」「ログ500MB」「決定2026-12-29」）は番号ではない
_NOT_COUNT = (
    r"(?!\d|[A-Za-z]|\s?(?:[KMGT]i?B|bytes?)(?![A-Za-z])|[.,:/\-]\d"
    r"|[件つ個回本行日時年月分秒字円人名枚台週歳点倍割社通%％百千万億]|以上|以下|以内|未満|文字|ページ|種類|か所|箇所|カ所)"
)
_INTERNAL_NUMBER = re.compile(
    r"(?<![A-Za-z])(?:cmsg|session|trig|chan)_\d[A-Za-z0-9]{7,}"
    r"|(?<![A-Za-z])[DATLMG]#\d+"
    rf"|(?<![A-Za-z])(?:asks?|decisions?|activit(?:y|ies)|topics?|materials?|logs?|goals?|signals?)\s*#?\d+{_NOT_COUNT}"
    rf"|(?:決定|活動|作業|資材|話題|トピック|アクティビティ|ログ|条件)\s*#?\d{{2,}}{_NOT_COUNT}",
    re.I,
)
_REPO_WORD = r"(?:(?<![A-Za-z])(?:PR|issue)s?(?![A-Za-z])|プルリク(?:エスト)?|イシュー)"
_HASH_NUMBER = re.compile(r"#\d+")
_REPO_NUMBER = re.compile(_REPO_WORD, re.I)
# 内輪の呼び名と言い換え。普通の言葉としても使う語（子・窓口・窓）は入れない
_INSIDER_WORDS = (
    (re.compile(r"担い手"), "担い手", "この作業をしているClaude"),
    (re.compile(r"相談役"), "相談役", "相談に乗る別のClaude"),
    (re.compile(r"(?<![A-Za-z])orch(?![A-Za-z])", re.I), "orch", "全体をまとめているClaude"),
    (re.compile(r"(?<![A-Za-z\-_])bg(?![A-Za-z\-_])", re.I), "bg", "裏で動いている別のClaude"),
)
# これだけを並べても何の話か分からない言い回し
_EMPTY_PHRASES = re.compile(
    rf"{_REPO_WORD}|#?\d+"
    r"|この|その|あの|これ|それ|どちら|どっち|どれ|どう|上の|下の|番号|件|作業|変更|問い"
    r"|マージ|承認|着手|続行|対応|実行|反映|可否|ok(?![A-Za-z])|進め|閉じ|消し|決め|選ん|選ぶ"
    r"|して|する|した|てよい|てもよい|よい|良い|いい|ほしい|ください|ますか|ですか|か|に|を|の|は|が|で|て|も|る"
    r"|[\s、。・,.?？!！:：()（）「」\-—]",
    re.I,
)
# 残りがひらがなの切れ端だけなら中身の言葉は無い。「鍵を消してよいか」のように短くても、言葉があれば通す
_NO_CONTENT = re.compile(r"[ぁ-ゖ]{0,2}")

FOR_CLAUDE_MESSAGE = (
    "受け箱は人だけが読むので、Claude宛ての問いは積まない。相手が動いているなら get_sessions で宛先を引いて"
    "SendMessageで直接送る。相手がいない・分からない・SendMessageが無いなら掲示板に置く: 関係する「board」タグの話題を"
    "search_tags/get_topicsで探し（無ければ add_topic(tags=[..., \"board\"], related=[元の話題]) で作る）、説明を読んでから "
    "add_logs(items=[{topic_id, title, content, question_to: 相手の別名。分からなければ\"なし\"}]) で問いを置く"
)


def validation_error(message: str, **extra: object) -> dict:
    return {"error": {"code": "VALIDATION_ERROR", "message": message, **extra}}


@dataclass(frozen=True)
class Shape:
    """形の確かめを通った問い。"""

    decide: str
    situation: str
    choices: list[str] | None
    effects: list[str] | None
    recommended: str | None
    reason: str | None

    @property
    def identity(self) -> str:
        """同じ問いかを比べる文。作業名と選択肢は、同じ問いでも変わるので入れない。"""
        return identity_text(self.decide, self.situation)

    def compose(self, work_titles: list[str]) -> str:
        """受け箱と通知に出す問いの文。通知は頭しか見えないので、作業名と決めることを先頭の2行に置く。"""
        lines = []
        if work_titles:
            title = " ".join(work_titles[0].split())
            if len(title) > _WORK_TITLE_MAX_LEN:
                title = title[: _WORK_TITLE_MAX_LEN - 1] + "…"
            others = f"ほか{len(work_titles) - 1}件" if len(work_titles) > 1 else ""
            lines.append(f"{WORK_LABEL}「{title}」{others}")
        lines += [f"{DECIDE_LABEL}{self.decide}", "", self.situation]
        if self.choices:
            lines += ["", _CHOICES_HEAD]
            lines += [f"- {c} — {e}" for c, e in zip(self.choices, self.effects or [], strict=True)]
        if self.recommended:
            lines += ["", f"{_RECOMMENDED_HEAD}{self.recommended}（理由：{self.reason}）"]
        return "\n".join(lines)


def identity_text(decide: str, situation: str) -> str:
    """決めることと事情の文から、同じ問いかを比べる文を作る。"""
    return f"{' '.join(decide.split())}\n{situation.strip()}"


def asked_text(question: str) -> str:
    """積まれた問いの文から、呼び出し元が書いた所（決めることと事情）を取り出す。組まれていない文はそのまま返す。"""
    head, label, rest = question.partition(DECIDE_LABEL)
    if not label or (head and not head.startswith(WORK_LABEL)):
        return question
    for mark in (f"\n\n{_CHOICES_HEAD}\n", f"\n\n{_RECOMMENDED_HEAD}"):
        rest = rest.partition(mark)[0]
    return rest


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _wording_problems(field: str, text: str, *, colors: bool = False) -> list[str]:
    """人に通じない番号と呼び名。colorsなら「#333」を色の指定とみて番号に数えない。"""
    text = _URL.sub("", text)
    problems = []
    found = [m.group(0) for m in _INTERNAL_NUMBER.finditer(text)]
    rest = _INTERNAL_NUMBER.sub("", text)
    if not colors and not _REPO_NUMBER.search(rest):
        found += _HASH_NUMBER.findall(rest)
    if found:
        problems.append(
            f"{field}の「{'」「'.join(dict.fromkeys(found))}」は人に通じない番号。題や中身の言葉に言い換える"
        )
    for pattern, word, plain in _INSIDER_WORDS:
        if pattern.search(text):
            problems.append(f"{field}の「{word}」は内輪の呼び名。「{plain}」のように言い換える（普通の意味なら別の言葉にする）")
    return problems


def check(
    *,
    to: object,
    ask_type: str,
    decide: object,
    question: object,
    choices: object,
    effects: object,
    recommended: object,
    reason: object,
    context: object,
) -> Shape | dict:
    """宛先と形を確かめる。足りない所は1回で全部返し、出し直しを1度で済ませられるようにする。"""
    if to == TO_CLAUDE:
        return validation_error(FOR_CLAUDE_MESSAGE)
    problems, shape = examine(
        to=to, ask_type=ask_type, decide=decide, question=question, choices=choices, effects=effects,
        recommended=recommended, reason=reason, context=context,
    )
    if problems:
        return validation_error(
            "この問いはまだ人に出せない。次を直してadd_askを呼び直す"
            "（作業名・選択肢・おすすめはサーバーが問いの文に組むので、questionには重ねて書かない）:\n- "
            + "\n- ".join(problems)
        )
    return shape


def examine(
    *,
    to: object,
    ask_type: str,
    decide: object,
    question: object,
    choices: object,
    effects: object,
    recommended: object,
    reason: object,
    context: object,
) -> tuple[list[str], Shape]:
    """人に宛てた問いの足りない所の一覧と、引数を整えた形。一覧が空のときだけ形を使う。"""
    problems: list[str] = []
    if to != TO_HUMAN:
        problems.append('to: 誰に答えてほしいか。人なら"human"、ほかのClaudeなら"claude"（受け箱には積まない）')

    decide_text = " ".join(_text(decide).split())
    if not decide_text:
        problems.append(f"decide: 決めてほしいことを、対象を入れた1文で（{DECIDE_MAX_LEN}字以内）")
    elif len(decide_text) > DECIDE_MAX_LEN:
        problems.append(f"decide: {DECIDE_MAX_LEN}字以内にする（いま{len(decide_text)}字）。事情はquestionに書く")
    elif _NO_CONTENT.fullmatch(_EMPTY_PHRASES.sub("", _URL.sub("", decide_text))):
        problems.append(
            f"decide:「{decide_text}」だけでは何の話か分からない。番号や「この」ではなく、中身を言葉で書く"
            "（例: 検索結果を新しい順に並べる変更をマージしてよいか）"
        )

    situation = _text(question)
    if not situation:
        problems.append("question: 何が起きていて、なぜいま決める必要があるかを1〜3文で")
    elif len(situation) > QUESTION_MAX_LEN:
        problems.append(
            f"question: {QUESTION_MAX_LEN}字以内にする（いま{len(situation)}字）。詳しい経緯はcontextに書く"
        )

    options = [_text(c) for c in choices] if isinstance(choices, list) else []
    notes = [_text(e) for e in effects] if isinstance(effects, list) else []
    if not options:
        if ask_type not in FREE_ANSWER_TYPES:
            problems.append("choices: 選べる形にする（2〜4件。する／しないだけの問いも2件にする）")
        elif notes:
            problems.append("effects: choicesと一緒に渡す")
    else:
        if len(options) == 1:
            problems.append("choices: 選べるよう2件以上にする")
        elif len(options) > CHOICES_MAX_COUNT:
            problems.append(f"choices: {CHOICES_MAX_COUNT}件までに絞る（いま{len(options)}件）。残りはcontextに書く")
        if not all(options) or len(set(options)) != len(options):
            problems.append("choices: 空のもの・同じものを除く")
        if any(len(o) > CHOICE_MAX_LEN for o in options):
            problems.append(f"choices: 1件{CHOICE_MAX_LEN}字以内にする。説明はeffectsに書く")
        if len(notes) != len(options) or not all(notes):
            problems.append("effects: 選ぶと何が起きるかを、choicesと同じ順・同じ件数で1つずつ書く")
        elif any(len(n) > EFFECT_MAX_LEN for n in notes):
            problems.append(f"effects: 1件{EFFECT_MAX_LEN}字以内にする")

    pick, why = _text(recommended), _text(reason)
    if not pick and (options or ask_type not in FREE_ANSWER_TYPES):
        problems.append("recommended: おすすめを1つ選ぶ（choicesのどれかと同じ文字列）")
    elif options and pick not in options:
        problems.append("recommended: choicesのどれかと一字一句同じ文字列にする")
    if not why and (pick or options or ask_type not in FREE_ANSWER_TYPES):
        problems.append(f"reason: そのおすすめの理由を一言で（{REASON_MAX_LEN}字以内）")
    elif len(why) > REASON_MAX_LEN:
        problems.append(f"reason: {REASON_MAX_LEN}字以内にする")

    if ask_type == "taste" and not _PICTURE.search(f"{situation}\n{_text(context)}"):
        problems.append(
            "question: 見た目は言葉では選べない。画面の写真か見本のページを用意し、そのリンクをquestionに入れて積み直す"
            "（見た目ではない好みなら、ask_typeをdesign_coreかoutsideにする）"
        )

    for field, text in (
        ("decide", decide_text), ("question", situation), ("choices", "\n".join(options)),
        ("effects", "\n".join(notes)), ("reason", why),
    ):
        problems += _wording_problems(field, text, colors=ask_type == "taste")

    return problems, Shape(
        decide=decide_text, situation=situation, choices=options or None, effects=notes or None,
        recommended=pick or None, reason=why or None,
    )


# ----------------------------------------
# 近い開いた問い
# ----------------------------------------


def _numbers(text: str) -> set[str]:
    return set(re.findall(r"\d+", text))


def find_near_open_asks(conn: sqlite3.Connection, shape: Shape, embedding: list[float] | None) -> list[dict]:
    """人の答えを待っている問いのうち、言い回しは違っても同じことを聞いていそうなもの。近い順。"""
    from src.services.repeat_question_service import asks_again
    from src.services.wait_evidence_service import _question_line, _strip_work_head

    rows = conn.execute(
        """
        SELECT a.id, a.question, a.choices, (
            SELECT act.title FROM ask_blocks b JOIN activities act ON act.id = b.activity_id
            WHERE b.ask_id = a.id ORDER BY b.added_at, b.activity_id LIMIT 1
        ) AS work
        FROM asks a WHERE a.status = 'open' AND a.kind = 'ask' ORDER BY a.last_seen_at DESC, a.id DESC
        """
    ).fetchall()
    if not rows:
        return []
    distance: dict[int, float] = {}
    if embedding is not None:
        marks = ",".join("?" * len(rows))
        distance = {
            r[0]: r[1]
            for r in conn.execute(
                f"SELECT rowid, vec_distance_cosine(embedding, ?) FROM ask_vec WHERE rowid IN ({marks})",
                (serialize_float32(embedding), *(r["id"] for r in rows)),
            )
        }
    near = []
    for row in rows:
        line = _strip_work_head(_question_line(row["question"]))
        numbers = _numbers(line), _numbers(shape.decide)
        # 「12番をマージしてよいか」と「13番をマージしてよいか」は、文が近くても別の問い
        if all(numbers) and numbers[0].isdisjoint(numbers[1]):
            continue
        gap = distance.get(row["id"], 1.0)
        if gap <= NEAR_DISTANCE or asks_again(row["question"], shape.identity):
            near.append((gap, {"id_raw": row["id"], "question": line[:DECIDE_MAX_LEN], "work": row["work"]}))
    return [item for _gap, item in sorted(near, key=lambda n: n[0])[:NEAR_MAX]]


def near_error(near: list[dict]) -> dict:
    return validation_error(
        "近い問いがもう人の答えを待っている。同じことを聞いているなら same_as=<その問いのid_raw>、どれとも違うなら "
        "same_as=0 を足して、同じ引数で呼び直す。same_asで合流すると、問いの文・選択肢・おすすめが今回のものに替わる",
        near_open_asks=near,
    )
