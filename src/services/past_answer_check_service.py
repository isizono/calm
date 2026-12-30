"""人に問いを出す直前に、同じ問いへ人が前に出した答えが残っていないかを照らす。

返事の終わり（hooks/stop_hook.py）と質問の道具の直前（hooks/ask_recheck_hook.py）が使う。見つけたら
呼び出し側が1回だけ止めるので、当たったとみなす条件は狭く取る。
- 相手は、人が答えた（decided_by="human"）問い。Claudeが選んだ答えでは止めない
- 同じ問いかは語の一致で決める（repeat_question_service.same_question）。意味の近さは使わない
- 同じ問いへの答えが複数あれば一番新しいものだけを見る。それが後の決定で置き換えられているか、
  取り消されていれば当たりにしない（その前の古い答えへも戻らない）
- 入っている作業と別の分野（domain タグ）の答えは、同じ形の別の問いとみなす
- 効く範囲がこの窓に及ぶと言えない答え（別の作業・別のリポジトリに限った答えなど）は使わない
- 「〜てよいか」「〜しますか」や、マージ・削除・送信のような取り消しにくい行いの問いは、その都度の
  許しなので、前に許した答えは使わない。前に断った・使えないと答えたときだけ当たりにする
- 「このPR」「今回の変更」のように指す物が文から分からない問いと、「あとで決める」のように
  決めなかった答えは使わない
"""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass

from src.services.alias_words import AliasWords
from src.services.instruction_scope_service import Window, outside
from src.services.repeat_question_service import (
    _ASK_SCAN_MAX,
    _AUTO_MIN_RATIO,
    _MIN_WORDS,
    _ONE_TIME,
    _domains,
    question_words,
    same_question,
)
from src.services.supersede_service import get_current_heads
from src.services.wait_evidence_service import _question_line, _strip_work_head

_QUESTION_CHARS = 100
_ANSWER_CHARS = 200
_SHOW_MAX = 5

_DECIDE = re.compile(r"(?:決めて|判断して)ほしいこと[^：:]{0,12}[：:]\s*(.*)$")
_NOT_QUESTION = re.compile(r"^(?:(?:案\s*)?[A-Z]\s*[:：)）]|おすすめ|推奨|宛先|#)")
_ASKING = re.compile(r"[?？]|(?:か|かな)$")
# 人に手を動かしてもらう頼み。前に「やった」と答えていても、次もやってもらう必要がある
_TASK = re.compile(r"(?:ください|下さい|お願いします|お願い|頼みます)[。!！]?$")
# 指す物が文から分からない言い方。同じ文でも別の物の話でありうる
_POINTING = re.compile(r"この|その(?!まま|他|ほか)|今回|上記|次の")

# その都度の許し。中身を選ぶ問い（何・どれ・誰など）でなければ、はい・いいえで答える問いとみなす
_CHOOSING = re.compile(
    r"何|なに|どれ|どの|どちら|どっち|どう(?!か)|どんな|いつ|誰|だれ|どこ|いくつ|いくら|それとも|か[、,]"
)
_YES_NO_END = re.compile(r"(?:か|かな|る|ます|です|ない|いい|よい)\s*[?？。]*$")
_ACTION = re.compile(
    r"可否|是非|承認(?!者)|許可|かどうか|マージ|デプロイ|リリース(?!ノート)|公開(?!範囲|先|日)|投稿(?!先)|送信(?!先|元|者)|送って|送る|削除|消す|消し|消去"
    r"|進め|実行(?!環境)|着手|始め|再開|止め|停止|中止|反映|適用|支払(?!日|先)|購入|注文|課金|解約|push|プッシュ|\bmerge\b|\bdeploy\b", re.I
)

# 許しを求める問いに、断る・使えないと答えたもの。許す言い方に含まれる「ない」は先に外す
_GRANT = re.compile(r"(?:問題|構わ|かまわ|差し支え|心配|必要|いら|要ら|変わら|わから|分から)(?:は|が)?ない|気にし(?:ない|なく)")
_REFUSAL = re.compile(
    r"やめ|だめ|ダメ|駄目|禁止|不可|いいえ|\bNG\b|眠って|止めて|止まって|壊れ|(?:し|[かがさたなばまらわえけげせてねべめれ])ない"
)
_CONSENT_HEAD = re.compile(r"^(?:[A-Z]\s*[:：]\s*)?(?:はい|うん|ええ|ok|okay|yes|いいよ|いいです|よい|どうぞ|お願い|進めて|やって)", re.I)

# 決めなかった答え
_UNDECIDED = re.compile(
    r"^(?:保留|あとで|後で|未定|スキップ|パス)|決めて(?:い)?ない|決まって(?:い)?ない|(?:わから|分から)ない|考え(?:る|て|中|させて)|検討(?:する|中)"
)

# 人の答えで決まったことに「変えたければ言って」と添える型
_CHANGE_OFFER = re.compile(
    r"(?:変え|直し|戻し|改め|逆にし|別のにし|外し)(?:たければ|たい(?:なら|場合|とき|時)|るなら|る(?:場合|とき|時)は?|てほしければ)"
    r"[^。\n]{0,20}?(?:言って|教えて|知らせて|お知らせ|声をかけて|ください|どうぞ|変えます|直します|戻します|変えられ|直せ|戻せ)"
    r"|(?:必要なら|違えば|違ったら|違うなら|お好みで|ご希望なら)[^。\n]{0,12}(?:変え(?:ます|られ)|直(?:します|せます)|戻(?:します|せます))"
    r"|(?:違えば|違ったら|違うなら)[^。\n]{0,12}(?:言って|教えて|知らせて)"
)
_BARE_ANSWER = re.compile(r"^(?:はい|いいえ|うん|ok|okay|yes|no|よい|いい|それで|お願いします)[。!！]?$", re.I)


@dataclass(frozen=True)
class PastAnswer:
    """当たった、人の前の答え。asked は今回の文。"""

    ask_id: int
    asked: str
    question: str
    answer: str
    answered_at: str
    title: str | None
    # 今どの分野の作業か分からないときだけ入る、前の答えの分野
    domains: tuple[str, ...] = ()


def questions_in(text: str) -> list[str]:
    """依頼欄（または質問の道具の文）から、人に聞いている文を取り出す。選択肢・おすすめの行は含めない。"""
    found: dict[str, None] = {}
    after_label = False
    for raw in re.sub(r"```.*?```", "", text or "", flags=re.S).splitlines():
        line = raw.replace("**", "").strip().lstrip("-*・ ").strip()
        if not line:
            continue
        if m := _DECIDE.search(line):
            after_label = not m.group(1)
            if m.group(1):
                found.setdefault(m.group(1), None)
            continue
        if _NOT_QUESTION.match(line):
            after_label = False
            continue
        if after_label:
            found.setdefault(line, None)
            after_label = False
            continue
        for sentence in re.split(r"(?<=[。？?！!])", re.sub(r"https?://\S+", "", line)):
            if _ASKING.search(sentence.rstrip(" 。）)")):
                found.setdefault(_strip_work_head(sentence.strip()), None)
    if not found and (line := _strip_work_head(_question_line(text))) and not _TASK.search(line):
        found[line] = None
    return list(found)


def change_offers_in(message: str) -> list[str]:
    """締めの2段落のうち、「変えたければ言って」の型がある段落。一言だけの段落なら、手前の段落とつなげる。"""
    paras = [p.strip() for p in re.split(r"\n\s*\n", message or "") if p.strip()]
    offers = []
    for i in range(max(0, len(paras) - 2), len(paras)):
        if not _CHANGE_OFFER.search(paras[i]):
            continue
        alone = len(question_words(_CHANGE_OFFER.sub("", paras[i]))[1]) < _MIN_WORDS
        offers.append(f"{paras[i - 1]}\n{paras[i]}" if alone and i > 0 else paras[i])
    return offers


def _numbers(text: str) -> set[str]:
    return set(re.findall(r"\d+", text))


def _answer_of(row: sqlite3.Row) -> str:
    return " ".join((row["chosen"] or row["answer_body"] or "").split())


def _refused(question: str, answer: str) -> bool:
    if _CONSENT_HEAD.match(answer):
        return False
    # 「止めますか」への「止めて」のように、問いの言葉を返した答えは断りではない
    return any(m.group(0)[:2] not in question for m in _REFUSAL.finditer(_GRANT.sub("", answer)))


def _is_permission(line: str) -> bool:
    """はい・いいえで答える問い（その都度の許し）か、取り消しにくい行いの問いか。"""
    if _ONE_TIME.search(line) or _ACTION.search(line):
        return True
    return _YES_NO_END.search(line) is not None and _CHOOSING.search(line) is None


class _Answers:
    """人が答えた問いの一覧（新しい順）と、照合に使う下ごしらえ。"""

    def __init__(self, conn: sqlite3.Connection, activity_id: int | None, before: str | None = None, cwd: str | None = None):
        self.conn = conn
        self.window = Window(conn, activity_id, cwd)
        self.aliases = AliasWords.load(conn)
        self.here = set(_domains(conn, activity_id, []))
        self.rows = conn.execute(
            f"""
            SELECT a.id, a.question, a.chosen, a.answer_body, a.answered_at, a.promoted_decision_id AS decision_id,
                   d.title, d.retracted_at
            FROM asks a LEFT JOIN decisions d ON d.id = a.promoted_decision_id
            WHERE a.kind = 'ask' AND a.decided_by = 'human' AND a.status IN ('promoted', 'answered')
              {"AND a.answered_at < ?" if before else ""}
            ORDER BY a.answered_at DESC, a.id DESC LIMIT ?
            """,
            (*([before] if before else []), _ASK_SCAN_MAX),
        ).fetchall()
        self.words = [question_words(self.aliases.unify(r["question"])) for r in self.rows]

    def _domains_of(self, row: sqlite3.Row) -> set[str]:
        return set(_domains(self.conn, None, [("decision", row["decision_id"])])) if row["decision_id"] else {
            f"domain:{r[0]}"
            for r in self.conn.execute(
                "SELECT t.name FROM ask_tags k JOIN tags t ON t.id = k.tag_id WHERE k.ask_id = ? AND t.namespace = 'domain'",
                (row["id"],),
            )
        }

    def _elsewhere(self, row: sqlite3.Row) -> bool:
        if row["decision_id"] and outside(self.conn, [row["decision_id"]], self.window):
            return True
        if not self.here:
            return False
        there = self._domains_of(row)
        return bool(there) and not self.here & there

    def _pick(self, row: sqlite3.Row, asked: str) -> PastAnswer | None:
        """一番新しい当たりを返してよいか。置き換え・取り消し済みならNone。"""
        if row["retracted_at"] or (row["decision_id"] and get_current_heads(self.conn, [row["decision_id"]])):
            return None
        answer = _answer_of(row)
        if not answer or _UNDECIDED.search(answer):
            return None
        return PastAnswer(
            row["id"], asked[:_QUESTION_CHARS],
            _strip_work_head(_question_line(row["question"]))[:_QUESTION_CHARS],
            answer[:_ANSWER_CHARS], (row["answered_at"] or "")[:10], row["title"],
            () if self.here else tuple(sorted(self._domains_of(row))),
        )

    def for_question(self, question: str) -> PastAnswer | None:
        line, words = question_words(self.aliases.unify(question))
        if _POINTING.search(line):
            return None
        for row, (old_line, old_words) in zip(self.rows, self.words, strict=True):
            if not same_question(line, words, old_line, old_words) or self._elsewhere(row):
                continue
            if (_is_permission(line) or _is_permission(old_line)) and not _refused(old_line, _answer_of(row)):
                return None
            return self._pick(row, question)
        return None

    def for_offer(self, text: str) -> PastAnswer | None:
        """「変えたければ言って」の段落が、人の答えで決まったことを指しているか。"""
        low = self.aliases.unify(text).lower()
        for row, (old_line, old_words) in zip(self.rows, self.words, strict=True):
            if not old_words or _is_permission(old_line) or _POINTING.search(old_line) or not _numbers(old_line) <= _numbers(low):
                continue
            hit = sum(w in low for w in old_words)
            answer = re.sub(r"^[A-Z]\s*[:：]\s*", "", _answer_of(row)).lower()
            names_answer = len(answer) >= 2 and not _BARE_ANSWER.match(answer) and answer in low
            if not (
                (hit >= _MIN_WORDS and hit / len(old_words) >= _AUTO_MIN_RATIO)
                or (names_answer and hit / len(old_words) >= 0.5)
            ):
                continue
            if self._elsewhere(row):
                continue
            return self._pick(row, _CHANGE_OFFER.search(text).group(0))  # type: ignore[union-attr]
        return None


def find_past_answers(
    conn: sqlite3.Connection,
    *,
    questions: Collection[str] = (),
    offers: Collection[str] = (),
    activity_id: int | None = None,
    skip: Collection[int] = (),
    before: str | None = None,
    cwd: str | None = None,
) -> list[PastAnswer]:
    """問いと「変えたければ言って」の段落に当たる、置き換わっていない人の答え。同じ答えは1回だけ返す。

    skip は、この会話で既に見せた答えのask id。before を渡すと、その時刻より前の答えだけを見る（測定用）。
    cwd は窓の作業場所で、リポジトリに限った答えが及ぶかを見る。
    """
    if not questions and not offers:
        return []
    answers = _Answers(conn, activity_id, before, cwd)
    if not answers.rows:
        return []
    found: dict[int, PastAnswer] = {}
    for hit in [*(answers.for_question(q) for q in questions), *(answers.for_offer(o) for o in offers)]:
        if hit is not None and hit.ask_id not in skip:
            found.setdefault(hit.ask_id, hit)
    return list(found.values())


def render(found: list[PastAnswer], *, tool: bool = False) -> str:
    """止めたときに窓へ見せる文。tool は質問の道具を止めたとき。"""
    lines = ["人に聞こうとしていることに、人は前に答えています。同じ答えで止めるのはこの1回だけです。"]
    for a in found[:_SHOW_MAX]:
        title = f"（決定「{a.title}」）" if a.title else ""
        if a.domains:
            title += f"（分野: {'・'.join(d.removeprefix('domain:') for d in a.domains)}）"
        lines.append(f"- 今回: {a.asked}\n  前の問い: {a.question}\n  人の答え（{a.answered_at}）: {a.answer}{title}")
    if len(found) > _SHOW_MAX:
        lines.append(f"- ほかの{len(found) - _SHOW_MAX}件の問いにも前の答えがあります。find_answers に問いを渡して確かめてください。")
    lines.append(
        "この答えのとおりに進め、"
        + ("この問いは出し直さないでください（ほかの問いは出し直してよい）。" if tool
           else "依頼の欄からこの問いと「変えたければ言って」の一言を外して、返事を短くまとめ直してください。")
        + "本文には、前に聞いたとおりにしたと1行だけ書きます。"
    )
    lines.append(
        "今の頼みや状況がこの答えと食い違うとき、または別の問い（別の分野・別の物の話）のときは、何が前と違うのかを問いに書き足して、そのまま聞いてかまいません。"
    )
    return "\n".join(lines)
