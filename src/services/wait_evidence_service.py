"""人に聞く項目（人担当のgoal条件・ask）に、待ち始めより後の別の記録を突き合わせる。

人に聞いた項目が、別の作業の記録では既に済んでいることがある（2026-12-02、Linux機の
サスペンド復帰の確認を聞いたが、同じ日にLinux機を一日使いsystemdまで組んだ記録が
別の話題に残っていた）。待ち項目と後の作業記録はrelationsでつながっていないため、
項目の文に出てくる語で後の記録を引き、聞く前と定期の点検で示す。

判定は決定論的で、埋め込み（意味検索）は使わない（埋め込みサーバーの有無で結果が
変わらないようにするため）。手順:
1. 項目の文と、その文脈（goalに紐づく活動の題名。頭の[デバッグ]のような印は除く。
   活動が無いときだけgoalの一文）から語を取り出す。語は3字以上のカタカナ・漢字の連なりと
   英数字の語（索引がtrigramなので3字未満は引けない）。同義語表の語は1つの概念に
   まとめ、どの書き方の記録も同じ語として引く（条件は「サスペンド」、後の記録は
   「スリープ」と書いていた）。goalの一文の語を使うと「検証済み」のような一般的な語が
   主題になるため、機械や話の名前が入る活動の題名を使う
2. 全記録の20%（最低50件）を超える記録に出る語は捨てる。5%（最低20件）を超える語は
   「ありふれた語」とする。ありふれた語は合っても数えない（「再起動」「スクリプト」だけで
   無関係な記録が通るため）。珍しさの合計には入れる
3. 次をすべて満たす記録を、合った語の珍しさ（IDF）の合計の大きい順に最大5件返す
   - 待ち始めから6時間より後に作られた
   - 同じスレッドに属さない
   - ありふれていない語が2語以上合い、1語以上は項目の文から
   - goal条件では、文脈の珍しい語（どの機械・どの話か）が記録の冒頭（題名と本文の最初の
     一文）に出る。その機械が記録の主題であるときだけ証拠とみなし、本文の奥で一度
     触れただけの記録を除くため。条件の文は短く、主題が活動の題名にしか無い。
     askは問いの文に主題があるので求めない
   - 待ちそのものを報告する記録ではない（下記）
4. 3を通った記録が属する話題（belongs_to）は、話題そのものが緩い規則（待ち始めから
   6時間より後・同じスレッドでない・待ちの言い直しでない・2語以上が合い1語以上は項目の
   文から・条件なら冒頭の規則）を満たせば一緒に返す。話題は後の作業が集まる場所で、中の
   記録が厳しい規則を通ったことが関係の根拠になる。話題そのものは語が少なく、
   厳しい規則では落ちることがある

同じスレッドは、項目の活動と、goalの条件でその活動を束ねている親の活動（orchなど）から、
relationsで2段以内にある記録。待ち始めから6時間以内の記録も、同じ作業の流れで書かれた
報告とみなして除く。relationsの無い状況報告もあるため、項目の文の語の8割以上を含み
（待ちを言い直している）、かつ待ちを表す語（待ち・未確認・残り など）を含む記録も除く
（実例: 親goalの状況報告が「残りは人の条件（朝用スクリプトの実行・再起動・サスペンド
再試験）待ち」と書いていた。解消の証拠になった記録は、項目の文の語を半分程度しか含まない）。

見る対象（check_target）が書かれた待ちには、文の語ではなくその対象に触れている記録だけを当てる
（_records_naming_target）。期間・同じスレッド・言い直しの除外は同じ。
"""
from __future__ import annotations

import contextlib
import contextvars
import math
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from src.services import (
    check_target,
    human_words_service,
    instruction_scope_service,
    validity_service,
)
from src.services.alias_words import AliasWords, mentions_any
from src.services.ask_constants import USER_RETURNED_REASON
from src.services.supersede_service import get_current_heads
from src.services.title_history import strip_previous_titles

MAX_RECORDS = 5

# 応答に1回だけ添える読み方。ツールのdocstringに書くと全ツール定義の字数が増えるため、
# 実際に後の記録が見つかったときだけ応答で伝える。
HINT = (
    "later_recordsは、待ち始めより後に作られた別の記録のうち、この項目と同じ語を含むもの。"
    "人に聞く前に読み、もう済んでいないか確かめる（済んでいれば聞かずに条件やaskを更新する）"
)
_MIN_MATCHED = 2
_COMMON_RATIO = 0.05
# 記録が少ないうちは5%がすぐ数件になり、ほとんどの語が「ありふれた語」になってしまうため下限を置く
_COMMON_MIN = 20
_STOP_RATIO = 0.20
# 記録が少ないうちは20%が数件になり、どの語も捨てられて照合が働かなくなるため下限を置く
_STOP_MIN = 50
_MAX_KEYWORDS = 16
_RESTATE_RATIO = 0.8
_RESTATE_MIN = 3
_THREAD_DEPTH = 2
_SAME_SESSION = timedelta(hours=6)
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_TITLE_MAX_CHARS = 60

# カタカナの連なり、漢字の連なり、英数字の語。いずれも3字以上（trigramで引ける長さ）。
_TOKEN = re.compile(r"[\u30a0-\u30ffー]{3,}|[\u4e00-\u9fff々]{3,}|[A-Za-z][A-Za-z0-9_.+-]{2,}")

# ちょうど2字の漢字・カタカナの語（「課金」「上限」「タグ」）。trigramの索引では引けないので、
# 質問の文に3字以上の珍しい語が無いときだけ、記録の本文を直接なめて引く。
_SHORT_TOKEN = re.compile(
    r"(?<![\u4e00-\u9fff々])[\u4e00-\u9fff々]{2}(?![\u4e00-\u9fff々])"
    r"|(?<![\u30a0-\u30ffー])[\u30a0-\u30ffー]{2}(?![\u30a0-\u30ffー])"
)

# 同じものを指す言い方。どれか1つが項目にあれば、記録側はどの言い方でも合ったとみなす。
# 索引がtrigramなので、ここに置くのは3字以上の言い方だけ。誤って広げると無関係な記録が
# 合うので、実例で言い換えが起きたものから足す。
_SYNONYMS: tuple[tuple[str, ...], ...] = (
    ("サスペンド", "スリープ", "休止状態", "ハイバネート", "ハイバネーション", "suspend", "sleep", "hibernate"),
    ("再起動", "リブート", "再始動", "reboot", "restart"),
    ("Wi-Fi", "WiFi", "無線LAN", "wlan"),
    ("シャットダウン", "電源断", "shutdown", "poweroff"),
    ("ログイン", "サインイン", "login"),
)
_SYNONYM_OF = {form.lower(): group[0] for group in _SYNONYMS for form in group}

# 待ちがまだ続いていることを表す言い方。項目を言い直した記録でこれを含むものは、解消の
# 証拠ではなく状況報告とみなす。
_WAITING = re.compile(r"待ち|未確認|未検証|未実施|未回答|未完|残り|まだ|保留|返答")

NOT_CHECKED_HINT = (
    "この問いは照合できていない（引ける珍しい語が無い）。recordsが空でも記録が無いとは限らないので、"
    "searchで言い換えて確かめる"
)

# 種別 -> (テーブル, 取り消しの列があるか, 本文の式, 新しさの時刻の式)。活動・資材は後から
# 書き足されるので、新しさは最終更新で見る。
_ENTITY_TABLES = {
    "log": ("discussion_logs", True, "content", "created_at"),
    "decision": ("decisions", True, "decision || char(10) || reason", "created_at"),
    "material": ("materials", True, "content", "updated_at"),
    "activity": ("activities", False, "description", "updated_at"),
    "topic": ("discussion_topics", False, "description", "created_at"),
}


@dataclass(frozen=True)
class WaitItem:
    """突き合わせる待ち項目1件。

    text は項目そのものの文（askの問い・条件の文）、context は語を補う文脈（活動の題名）。
    since は待ち始めの時刻（askは初出、条件は最終更新）。thread_activity_ids は項目が属する
    活動で、そこから2段以内の記録を同じスレッドとして除く。require_subject は、文脈の
    珍しい語が記録の冒頭に出る記録だけに絞るか（goal条件はTrue）。target は、待ちに書かれた
    見る対象。あれば文の語ではなく、その対象に触れている記録だけを当てる。
    """

    key: tuple[str, int]
    text: str
    context: str
    since: str
    thread_activity_ids: tuple[int, ...]
    require_subject: bool = False
    target: str | None = None


def _concepts(text: str) -> list[str]:
    """文から語を取り出す。同義語表の語は代表の言い方にまとめる。出てきた順で重複なし。"""
    seen: dict[str, None] = {}
    lowered = text.lower()
    for token in _TOKEN.findall(text):
        token = token.rstrip(".-_+")
        if len(token) >= 3:
            seen.setdefault(_SYNONYM_OF.get(token.lower(), token), None)
    # トークンの区切りに乗らない言い方（「無線LAN」など）も拾う
    for group in _SYNONYMS:
        if any(form.lower() in lowered for form in group):
            seen.setdefault(group[0], None)
    return list(seen)


class _AliasedWord(str):
    """登録済みの別名でも引く語。文字列としては元の語のまま（数え方・表示は変わらない）。"""

    __slots__ = ("forms",)
    forms: tuple[str, ...]

    def __new__(cls, word: str, forms: tuple[str, ...]) -> _AliasedWord:
        self = super().__new__(cls, word)
        self.forms = forms
        return self


def _forms(concept: str) -> tuple[str, ...]:
    if isinstance(concept, _AliasedWord):
        return tuple(dict.fromkeys((*_forms(str(concept)), *concept.forms)))
    for group in _SYNONYMS:
        if group[0] == concept:
            return group
    return (concept,)


def _fts_phrase(keyword: str) -> str:
    return '"' + keyword.replace('"', '""') + '"'


_SHARED_INDEX: contextvars.ContextVar[dict | None] = contextvars.ContextVar("_SHARED_INDEX", default=None)


@contextlib.contextmanager
def shared_index():
    """この中で作る_Indexを1つにして、語ごとの検索結果を共有する。

    記録を書かない1回のツール呼び出しの中だけで使う（共有した結果は、中で書いた記録を
    反映しない）。get_overviewはgoalの条件とask（ページとmetaの保証の2回）で別々に
    find_later_recordsを呼ぶので、共有しないと同じ語のFTS検索を何度も繰り返す。
    """
    token = _SHARED_INDEX.set({})
    try:
        yield
    finally:
        _SHARED_INDEX.reset(token)


def _index_for(conn: sqlite3.Connection) -> _Index:
    """shared_index() の中ならそこで共有する_Indexを、外なら新しい_Indexを返す。"""
    shared = _SHARED_INDEX.get()
    if shared is None:
        return _Index(conn)
    index = shared.get("index")
    if index is None:
        index = shared["index"] = _Index(conn)
    index.conn = conn  # 呼び出しごとに接続が違う（前の接続は閉じている）ので差し替える
    return index


class _Index:
    """1回の呼び出しの中で、語ごとの検索結果を使い回す。"""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.total = conn.execute("SELECT COUNT(*) FROM search_index").fetchone()[0]
        self._hits: dict[str, dict[tuple[str, int], str]] = {}
        self._aliased_hits: dict[tuple[str, ...], dict[tuple[str, int], str]] = {}
        self._aliases: AliasWords | None = None
        self._counts: dict[str, int] = {}

    def _scan(self, word: str) -> dict[tuple[str, int], str]:
        """3字未満の語を含む記録 -> 作成日時。trigramの索引で引けないので本文を直接なめる。"""
        found: dict[tuple[str, int], str] = {}
        for type_, (table, has_retracted, body, _time) in _ENTITY_TABLES.items():
            live = "AND e.retracted_at IS NULL" if has_retracted else ""
            rows = self.conn.execute(
                f"""
                SELECT e.id, e.created_at FROM (
                    SELECT *, COALESCE(title, '') || char(10) || COALESCE({body}, '') AS words FROM {table}
                ) e
                WHERE instr(e.words, ?) > 0 {live}
                """,
                (word,),
            ).fetchall()
            found.update({(type_, r[0]): r[1] for r in rows})
        return found

    def hits(self, concept: str) -> dict[tuple[str, int], str]:
        """語（同義語のどれか）を含む記録 -> 作成日時。"""
        if isinstance(concept, _AliasedWord):
            forms = _forms(concept)
            if forms not in self._aliased_hits:
                self._aliased_hits[forms] = {k: v for f in forms for k, v in self.hits(f).items()}
            return self._aliased_hits[forms]
        if concept not in self._hits and len(concept) < 3:
            self._hits[concept] = self._scan(concept)
        if concept not in self._hits:
            found: dict[tuple[str, int], str] = {}
            for form in _forms(concept):
                try:
                    rows = self.conn.execute(
                        """
                        SELECT si.source_type, si.source_id, si.created_at
                        FROM search_index_fts
                        JOIN search_index si ON si.id = search_index_fts.rowid
                        WHERE search_index_fts MATCH ?
                        """,
                        (_fts_phrase(form),),
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = []
                found.update({(r[0], r[1]): r[2] for r in rows})
            self._hits[concept] = found
        return self._hits[concept]

    def count(self, concept: str) -> int:
        """len(hits(concept)) と同じ値を、行を取り出さずに数える。

        止め語・ありふれた語・珍しさの判定は件数しか使わないので、ありふれた語で数千行を
        取り出さずに済ませる。search_index は (source_type, source_id) が UNIQUE なので、
        FTSの一致rowidの和集合と search_index の結合件数は、hits() の辞書の件数
        （記録の異なり数）と等しい。別名でも引く語は、元の語だけで数える（別名の件数まで
        足すと、珍しい語がありふれた語に変わり、これまで引けていた記録が落ちる）。
        """
        concept = str(concept)
        if concept in self._hits or len(concept) < 3:
            return len(self.hits(concept))
        if concept not in self._counts:
            forms = _forms(concept)
            union = " UNION ".join(
                "SELECT rowid FROM search_index_fts WHERE search_index_fts MATCH ?" for _ in forms
            )
            try:
                n = self.conn.execute(
                    f"SELECT COUNT(*) FROM ({union}) u JOIN search_index si ON si.id = u.rowid",
                    tuple(_fts_phrase(f) for f in forms),
                ).fetchone()[0]
            except sqlite3.OperationalError:
                # 1つの言い方だけが構文エラーになる場合の扱いを hits() と揃えるため、そちらに任せる
                n = len(self.hits(concept))
            self._counts[concept] = n
        return self._counts[concept]

    def with_aliases(self, text: str, words: list[str]) -> list[str]:
        """文に別名が出ていれば、その部分の語を、同じものを指すほかの言い方でも引くようにする。

        別名の部分から語が取れているときは、その語に言い方を足すだけで語の数は増やさない。取れて
        いないとき（「母艦」など）は、言い方の1つを語として加える。ありふれた言い方では広げない
        （ほとんどの記録が合ってしまうため）。
        """
        if self._aliases is None:
            self._aliases = AliasWords.load(self.conn)
        found = list(words)
        for alias, others in self._aliases.mentioned(text):
            forms = tuple(f for f in others if len(f) >= 3 and not self.is_common(f))
            if not forms:
                continue
            inside = {w.lower() for w in _concepts(alias) + _short_words(alias)}
            covered = [i for i, w in enumerate(found) if w.lower() in inside]
            for i in covered:
                found[i] = _AliasedWord(found[i], forms)
            if not covered:
                found.append(_AliasedWord(forms[0], forms))
        return found

    def is_stop(self, concept: str) -> bool:
        return self.count(concept) > max(self.total * _STOP_RATIO, _STOP_MIN)

    def is_common(self, concept: str) -> bool:
        return self.count(concept) > max(self.total * _COMMON_RATIO, _COMMON_MIN)

    def idf(self, concept: str) -> float:
        return math.log((self.total + 1) / (self.count(concept) + 1))


def _parent_activities(conn: sqlite3.Connection, activity_ids: list[int]) -> set[int]:
    """goalの条件でこれらの活動を束ねているgoalに紐づく活動（orchなどの親）。"""
    if not activity_ids:
        return set()
    placeholders = ",".join("?" * len(activity_ids))
    return {
        r[0] for r in conn.execute(
            f"""
            SELECT ga.activity_id FROM goal_conditions gc
            JOIN goal_activities ga ON ga.goal_id = gc.goal_id
            WHERE gc.bound_type = 'activity' AND gc.bound_id IN ({placeholders})
            """,
            activity_ids,
        )
    }


def _thread(conn: sqlite3.Connection, activity_ids: Iterable[int]) -> set[tuple[str, int]]:
    """項目の活動と親の活動からrelationsで2段以内にある記録と、その中のtopicに属するlog・decision。"""
    own = list(activity_ids)
    seen = {("activity", a) for a in [*own, *_parent_activities(conn, own)]}
    frontier = set(seen)
    for _ in range(_THREAD_DEPTH):
        nxt: set[tuple[str, int]] = set()
        for type_, id_ in frontier:
            for row in conn.execute(
                """
                SELECT target_type, target_id FROM relations WHERE source_type = ? AND source_id = ?
                UNION
                SELECT source_type, source_id FROM relations WHERE target_type = ? AND target_id = ?
                """,
                (type_, id_, type_, id_),
            ):
                node = (row[0], row[1])
                if node not in seen:
                    nxt.add(node)
        seen |= nxt
        frontier = nxt
    topics = [id_ for type_, id_ in seen if type_ == "topic"]
    if topics:
        placeholders = ",".join("?" * len(topics))
        for row in conn.execute(
            f"""
            SELECT source_type, source_id FROM relations
            WHERE relation_type = 'belongs_to' AND target_type = 'topic' AND target_id IN ({placeholders})
            """,
            topics,
        ):
            seen.add((row[0], row[1]))
    return seen


def _live(conn: sqlite3.Connection, keys: Iterable[tuple[str, int]]) -> dict[tuple[str, int], tuple[str, str, str]]:
    """取り消されていない記録の (題名, 本文, 新しさの時刻)。取り消し済み・消えた記録は含めない。"""
    found: dict[tuple[str, int], tuple[str, str, str]] = {}
    by_type: dict[str, list[int]] = {}
    for type_, id_ in keys:
        by_type.setdefault(type_, []).append(id_)
    for type_, ids in by_type.items():
        if type_ not in _ENTITY_TABLES:
            continue
        table, retractable, body_expr, ts_expr = _ENTITY_TABLES[type_]
        title_expr = "COALESCE(title, decision)" if type_ == "decision" else "title"
        placeholders = ",".join("?" * len(ids))
        where = " AND retracted_at IS NULL" if retractable else ""
        for row in conn.execute(
            f"SELECT id, {title_expr} AS title, {body_expr} AS body, {ts_expr} AS ts FROM {table} "
            f"WHERE id IN ({placeholders}){where}",
            ids,
        ):
            found[(type_, row["id"])] = (row["title"] or "", row["body"] or "", row["ts"] or "")
    return found


def _short(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= _TITLE_MAX_CHARS else line[: _TITLE_MAX_CHARS - 1] + "…"


@dataclass
class _Plan:
    """1項目について引く語と、その性質。"""

    own: list[str]
    subject: list[str]
    rare: set[str] = field(default_factory=set)
    all_concepts: list[str] = field(default_factory=list)


def _short_words(text: str) -> list[str]:
    """文からちょうど2字の漢字・カタカナの語を取り出す。出てきた順で重複なし。"""
    return list(dict.fromkeys(_SHORT_TOKEN.findall(text)))


def _question_plan(index: _Index, question: str) -> _Plan:
    """自由な質問の文の引き方。3字以上の珍しい語が無いときは、2字の語も足して引く。"""
    item = WaitItem(key=("question", 0), text=question, context="", since="", thread_activity_ids=())
    plan = _plan(index, item, aliases=True)
    return plan if plan.rare else _plan(index, item, short_words=True, aliases=True)


def _plan(index: _Index, item: WaitItem, *, short_words: bool = False, aliases: bool = False) -> _Plan:
    found = _concepts(item.text) + (_short_words(item.text) if short_words else [])
    if aliases:
        found = index.with_aliases(item.text, found)
    own = [c for c in found if not index.is_stop(c)]
    context = [c for c in _concepts(item.context) if not index.is_stop(c)]
    rare = {c for c in own + context if not index.is_common(c)}
    # 主題: 文脈にだけある珍しい語（どの機械・どの話か）。項目の文にも出る語は主題に数えない。
    # 数えると、項目の文の語（同義語を含む）だけで主題の条件まで満たしてしまう
    subject = [c for c in context if c in rare and c not in own]
    concepts = list(dict.fromkeys(own + context))
    # 珍しい語を優先して、引く語の数を抑える。項目の文の語は必ず残す
    extra = sorted((c for c in concepts if c not in own), key=lambda c: index.count(c))
    keep = (own + extra)[: max(_MAX_KEYWORDS, len(own))]
    return _Plan(own=own, subject=[c for c in subject if c in keep], rare=rare & set(keep), all_concepts=keep)


def _subject_in_head(concepts: list[str], subject: set[str], entry: tuple[str, str, str]) -> bool:
    """合った主題の語（同義語の書き方も含む）が、題名か本文の最初の一文に出るか。"""
    title, text, _ts = entry
    head = (title + "\n" + _first_line(text).split("。")[0]).lower()
    return any(form.lower() in head for c in concepts if c in subject for form in _forms(c))


def _topics_of(conn: sqlite3.Connection, records: Iterable[tuple[str, int]]) -> list[tuple[str, int]]:
    """記録が belongs_to している話題。"""
    topics: dict[tuple[str, int], None] = {}
    for type_, id_ in records:
        for row in conn.execute(
            """
            SELECT target_id FROM relations
            WHERE source_type = ? AND source_id = ? AND relation_type = 'belongs_to' AND target_type = 'topic'
            """,
            (type_, id_),
        ):
            topics.setdefault(("topic", row[0]), None)
    return list(topics)


def _restates_the_wait(index: _Index, plan: _Plan, matched: list[str], text: str) -> bool:
    """項目の文の語の8割以上を含み、待ちを表す語も含む記録（待ちの状況報告）か。

    割合の分母には、どの記録にも出ない語を入れない（質問の「大丈夫」のような語が分母に入ると、
    待ちを言い直した報告でも8割に届かなくなる）。
    """
    present = [c for c in plan.own if index.count(c)]
    if len(present) < _RESTATE_MIN:
        return False
    own_matched = sum(c in matched for c in present)
    needed = max(_RESTATE_MIN, math.ceil(len(present) * _RESTATE_RATIO))
    return own_matched >= needed and bool(_WAITING.search(text))


def _passing(
    conn: sqlite3.Connection,
    index: _Index,
    plan: _Plan,
    item: WaitItem,
    thread: set[tuple[str, int]],
    candidates: dict[tuple[str, int], list[str]],
) -> dict[tuple[str, int], tuple[str, str, str]]:
    """候補のうち、スレッド外・取り消されていない・待ちの言い直しでない・（条件なら）主題が冒頭にある記録。"""
    live = _live(conn, (r for r in candidates if r not in thread))
    subject = set(plan.subject)
    return {
        r: entry for r, entry in live.items()
        if not _restates_the_wait(index, plan, candidates[r], entry[0] + "\n" + entry[1])
        and (not (item.require_subject and subject) or _subject_in_head(candidates[r], subject, entry))
    }


def _records_naming_target(
    conn: sqlite3.Connection, index: _Index, item: WaitItem, target: str, after: str
) -> list[dict]:
    """待ち始めより後の別の記録のうち、見る対象に触れているもの（新しい順に最大5件）。

    PRやアドレスはその字面を含む記録だけ、ほかの対象は対象の語を2つ以上（1つしか無ければ1つ）
    含み、うち1つは珍しい語である記録だけを当てる。
    """
    marks = check_target.exact_marks(target)
    words = marks or [c for c in _concepts(target) if not index.is_stop(c)]
    matched: dict[tuple[str, int], list[str]] = {}
    created: dict[tuple[str, int], str] = {}
    for word in words:
        for record, created_at in index.hits(word).items():
            if created_at > after:
                matched.setdefault(record, []).append(word)
                created[record] = created_at
    thread = _thread(conn, item.thread_activity_ids)
    if not marks:
        needed = min(_MIN_MATCHED, len(words))
        matched = {
            r: ws for r, ws in matched.items() if len(ws) >= needed and any(not index.is_common(w) for w in ws)
        }
    live = _passing(conn, index, _plan(index, item), replace(item, require_subject=False), thread, matched)
    if marks:
        live = {
            r: e for r, e in live.items()
            if any(check_target.names_mark(e[0] + "\n" + e[1], m) for m in marks)
        }
    return [
        {"type": r[0], "id_raw": r[1], "title": _short(live[r][0]), "created_at": created[r], "matched": matched[r]}
        for r in sorted(live, key=lambda r: (created[r], r), reverse=True)[:MAX_RECORDS]
    ]


def find_later_records(conn: sqlite3.Connection, items: list[WaitItem]) -> dict[tuple[str, int], list[dict]]:
    """待ち項目ごとに、待ち始めより後の別の記録を最大5件返す（手順はモジュールのdocstring）。
    見つからない項目はキーごと含めない。

    各記録は {type, id_raw, title, created_at, matched}。matched は合った語（項目側の言い方。
    同義語は代表の言い方）で、項目の文から来た語を先に並べる。
    """
    if not items:
        return {}
    index = _index_for(conn)
    if index.total == 0:
        return {}

    result: dict[tuple[str, int], list[dict]] = {}
    for item in items:
        after = (datetime.strptime(item.since, _TIME_FORMAT) + _SAME_SESSION).strftime(_TIME_FORMAT)
        if item.target is not None:
            if named := _records_naming_target(conn, index, item, item.target, after):
                result[item.key] = named
            continue
        plan = _plan(index, item)
        if not plan.own:
            continue
        matched: dict[tuple[str, int], list[str]] = {}
        created: dict[tuple[str, int], str] = {}
        for concept in plan.all_concepts:
            for record, created_at in index.hits(concept).items():
                if created_at > after:
                    matched.setdefault(record, []).append(concept)
                    created[record] = created_at
        own = set(plan.own)
        loose = {r: cs for r, cs in matched.items() if len(cs) >= _MIN_MATCHED and own.intersection(cs)}
        strict = {
            r: cs for r, cs in loose.items()
            if len([c for c in cs if c in plan.rare]) >= _MIN_MATCHED and own.intersection(c for c in cs if c in plan.rare)
        }
        if not strict:
            continue
        thread = _thread(conn, item.thread_activity_ids)

        live = _passing(conn, index, plan, item, thread, strict)
        for topic in _topics_of(conn, live):
            if topic in loose and topic not in live:
                live.update(_passing(conn, index, plan, item, thread, {topic: loose[topic]}))
        kept = {r: loose[r] for r in live}
        score = {r: sum(index.idf(c) for c in cs) for r, cs in kept.items()}
        # 新しい順に並べてから、珍しさの合計の大きい順に安定ソートする（同点は新しい記録が先）
        ranked = sorted(kept, key=lambda r: (created[r], r), reverse=True)
        ranked.sort(key=lambda r: -score[r])
        records = []
        for r in ranked[:MAX_RECORDS]:
            cs = kept[r]
            records.append({
                "type": r[0],
                "id_raw": r[1],
                "title": _short(live[r][0]),
                "created_at": created[r],
                "matched": [c for c in cs if c in own] + [c for c in cs if c not in own],
            })
        if records:
            result[item.key] = records
    return result


# ========================================
# 待ち項目の組み立て
# ========================================


def _strip_mark(title: str) -> str:
    """題名の頭の[デバッグ]のような印を除く（印の語が主題の語にならないように）。"""
    return re.sub(r"^(?:\s*\[[^\]]*\])+\s*", "", title)


def condition_items(conn: sqlite3.Connection, condition_ids: list[int]) -> list[WaitItem]:
    """goal条件のidから待ち項目を作る。文脈はgoalに紐づく活動の題名（印を除く）。活動が無いときだけgoalの一文。"""
    if not condition_ids:
        return []
    placeholders = ",".join("?" * len(condition_ids))
    rows = conn.execute(
        f"""
        SELECT gc.id, gc.statement, gc.updated_at, gc.check_target, g.id AS goal_id, g.statement AS goal_statement
        FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id
        WHERE gc.id IN ({placeholders})
        """,
        condition_ids,
    ).fetchall()
    items = []
    for row in rows:
        activities = conn.execute(
            """
            SELECT a.id, a.title FROM activities a JOIN goal_activities ga ON ga.activity_id = a.id
            WHERE ga.goal_id = ? ORDER BY a.id
            """,
            (row["goal_id"],),
        ).fetchall()
        items.append(WaitItem(
            key=("goal_condition", row["id"]),
            text=row["statement"],
            context="\n".join(_strip_mark(a["title"]) for a in activities) or row["goal_statement"],
            since=row["updated_at"],
            thread_activity_ids=tuple(a["id"] for a in activities),
            require_subject=True,
            target=row["check_target"],
        ))
    return items


def ask_items(conn: sqlite3.Connection, ask_ids: list[int]) -> list[WaitItem]:
    """askのidから待ち項目を作る。文脈はaskが止めている活動の題名。

    askの文脈欄（context）は経緯の説明が長く語が多すぎるため、語の元にしない。
    """
    if not ask_ids:
        return []
    placeholders = ",".join("?" * len(ask_ids))
    rows = conn.execute(
        f"SELECT id, question, first_seen_at FROM asks WHERE id IN ({placeholders})", ask_ids
    ).fetchall()
    items = []
    for row in rows:
        activities = conn.execute(
            """
            SELECT a.id, a.title FROM activities a JOIN ask_blocks ab ON ab.activity_id = a.id
            WHERE ab.ask_id = ? ORDER BY a.id
            """,
            (row["id"],),
        ).fetchall()
        items.append(WaitItem(
            key=("ask", row["id"]),
            text=row["question"],
            context="\n".join(a["title"] for a in activities),
            since=row["first_seen_at"],
            thread_activity_ids=tuple(a["id"] for a in activities),
        ))
    return items


# 人待ちの正本は goal の人の条件（actor='human'）。人待ちとして数える条件（別名 gc・g の WHERE 句）は、
# 未判定の goal の、担い手が human で open の条件すべて。ask はその条件に束縛された問いかけ役なので、
# 人待ちの条件に束縛された open の ask は ask の側では数えない（ask_bound_to_human_wait_sql）。
# 条件に束縛されていない ask（メタ ask・goal の無い作業の ask）だけを ask として数える。
# 回答済みで振り分け前の ask に束縛された条件は数えない。人はもう答えていて、残りは AI の振り分けだから。
HUMAN_WAIT_CONDITION_WHERE = """
    gc.actor = 'human' AND gc.state = 'open' AND g.closed = 0
    AND NOT (gc.bound_type = 'ask' AND EXISTS (
        SELECT 1 FROM asks answered WHERE answered.id = gc.bound_id AND answered.status = 'answered'
    ))
"""

# 人待ちの条件（エイリアス gc）が待ち始めた時刻の近似。条件を作った時刻から数え、
# 一度満たしてから開き直した条件は最後に満たした時刻から数える。updated_at は
# ask を結ぶ・note を直すといった待ちが続いたままの操作でも動くので使わない。
HUMAN_WAIT_SINCE_SQL = "MAX(gc.created_at, COALESCE(gc.last_satisfied_at, gc.created_at))"


def ask_bound_to_human_wait_sql(alias: str) -> str:
    """alias の ask が、人待ちとして数える条件（HUMAN_WAIT_CONDITION_WHERE）に束縛されているかの SQL 式。"""
    return (
        "EXISTS (SELECT 1 FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id"
        f" WHERE gc.bound_type = 'ask' AND gc.bound_id = {alias}.id AND {HUMAN_WAIT_CONDITION_WHERE})"
    )


# 人の返事で止まっている活動の印。題名の頭の[未合意]などと、説明の言い回し。実データでは
# この種の活動は status=pending で作られていた（in_progressだけを見ると取りこぼす）。
_WAITING_TITLE = re.compile(r"^\[(?:未合意|確認|確認待ち|返答待ち|返事待ち|回答待ち|承認待ち|人待ち|本人待ち|保留)\]")
_WAITING_DESCRIPTION = re.compile(
    r"未合意|承認待ち|回答待ち|返答待ち|返事待ち|確認待ち|聞いたが(?:まだ)?(?:未回答|返事|返答)|"
    r"ブロッカー: ?ユーザー|ユーザーの(?:承認|返事|返答|回答)待ち"
)
_ACTIVITY_TEXT_MAX = 600
_WAITING_STATUSES = ("pending", "in_progress")


UNRECORDED_WAIT_HINT = (
    "題名・説明・止まっている理由のどれかは人の返事待ちを示すが、openのaskもgoalの人の条件も無い。"
    "待ちはadd_askで聞くか、goalの人の条件（update_goal）にする。印だけでは人待ちの一覧に出ない。"
    "もう待っていなければ、印を外す（理由は update_activity(stop_reason=\"\")）"
)


def has_waiting_mark(title: str) -> bool:
    """題名の頭に人待ちの印があるか。"""
    return bool(_WAITING_TITLE.match(title))


def is_waiting_activity(title: str, description: str) -> bool:
    """人の返事で止まっている活動か（題名の印か、説明の言い回しで判断する）。"""
    return bool(
        _WAITING_TITLE.match(title) or _WAITING_DESCRIPTION.search(strip_previous_titles(description or ""))
    )


def _activities_with_recorded_wait(conn: sqlite3.Connection, activity_ids: list[int]) -> set[int]:
    """人待ちがaskかgoalの人の条件として記録されている活動。

    openのaskがその活動を止めている、その活動のgoal（未判定）に人担当のopen条件がある、
    未判定goalの人担当のopen条件がその活動に束縛されている、のどれか。
    """
    placeholders = ",".join("?" * len(activity_ids))
    rows = conn.execute(
        f"""
        SELECT a.id FROM activities a
        WHERE a.id IN ({placeholders}) AND (
            EXISTS (
                SELECT 1 FROM ask_blocks ab JOIN asks k ON k.id = ab.ask_id
                WHERE ab.activity_id = a.id AND k.status = 'open'
            )
            OR EXISTS (
                SELECT 1 FROM goal_activities ga
                JOIN goals g ON g.id = ga.goal_id
                JOIN goal_conditions gc ON gc.goal_id = g.id
                WHERE ga.activity_id = a.id AND g.closed = 0
                  AND gc.actor = 'human' AND gc.state = 'open'
            )
            OR EXISTS (
                SELECT 1 FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id
                WHERE gc.bound_type = 'activity' AND gc.bound_id = a.id AND g.closed = 0
                  AND gc.actor = 'human' AND gc.state = 'open'
            )
        )
        """,
        activity_ids,
    ).fetchall()
    return {row["id"] for row in rows}


def has_recorded_wait(conn: sqlite3.Connection, activity_id: int) -> bool:
    return bool(_activities_with_recorded_wait(conn, [activity_id]))


def _unrecorded_waiting_rows(
    conn: sqlite3.Connection, activity_ids: list[int], *, with_stop_holder: bool = False
) -> list[sqlite3.Row]:
    if not activity_ids:
        return []
    placeholders = ",".join("?" * len(activity_ids))
    rows = conn.execute(
        f"""
        SELECT id, title, description, created_at, stop_holder FROM activities
        WHERE id IN ({placeholders}) AND status IN {_WAITING_STATUSES!r}
        """,
        activity_ids,
    ).fetchall()
    marked = [
        row for row in rows
        if (with_stop_holder and row["stop_holder"] == "human") or is_waiting_activity(row["title"], row["description"])
    ]
    if not marked:
        return []
    recorded = _activities_with_recorded_wait(conn, [row["id"] for row in marked])
    return [row for row in marked if row["id"] not in recorded]


def unrecorded_waiting_activity_ids(conn: sqlite3.Connection, activity_ids: list[int]) -> list[int]:
    """印か止まっている理由（stop_holderが人）で人待ちを示すのに、待ちがaskにもgoalの人の条件にも無い活動。

    人待ちの真実源はaskとgoalの人の条件で、題名の印は移行前の名残り。印だけの活動は
    check_inで条件にするよう案内する（UNRECORDED_WAIT_HINT）。
    """
    return [row["id"] for row in _unrecorded_waiting_rows(conn, activity_ids, with_stop_holder=True)]


def activity_items(conn: sqlite3.Connection, activity_ids: list[int]) -> list[WaitItem]:
    """印で人待ちを示すが、待ちがaskにも人の条件にも無い活動を待ち項目にする。

    askか人の条件があれば、その項目の側で突き合わせるので、活動では数えない（待ちの源を
    二重にしない）。印だけの活動は条件に移し終えるまでの経過措置として残す。
    待ち始めは活動の作成時刻。最終更新はcheck_inや状態の変更のたびに今へ進むので、
    check_inした瞬間に後の記録が見えなくなる。語は題名と説明の先頭から取る（説明は長く、
    全文から取ると語が多すぎる）。同じスレッドは活動自身とその親から数える。
    """
    rows = _unrecorded_waiting_rows(conn, activity_ids)
    return [
        WaitItem(
            key=("activity", row["id"]),
            text=row["title"] + "\n" + strip_previous_titles(row["description"] or "")[:_ACTIVITY_TEXT_MAX],
            context="",
            since=row["created_at"],
            thread_activity_ids=(row["id"],),
        )
        for row in rows
    ]


def later_records_for_activities(conn: sqlite3.Connection, activity_ids: list[int]) -> dict[int, list[dict]]:
    found = find_later_records(conn, activity_items(conn, activity_ids))
    return {key[1]: records for key, records in found.items()}


ANSWER_HINT = (
    "answer_candidatesは、質問と同じ語を含む記録を新しい順に並べたもの。"
    "読んで答えが分かれば、ユーザーに聞かずに進める。"
    "superseded_byのある決定は置き換え済みなので、置き換えた先を読む"
)
_ANSWER_TYPES = ("decision", "material", "log", "activity")
_EXCERPT_CHARS = 160


def find_answers(
    conn: sqlite3.Connection, question: str, limit: int = MAX_RECORDS, *,
    unrecorded_words: bool = False, window: instruction_scope_service.Window | None = None,
) -> dict:
    """自由な質問の文から、答えになりそうな決定・資材・ログ・活動を返す。

    並びは人が答えた問いの付いた決定が先、ほかは新しい順、置き換え済みの決定は最後。window は聞こうと
    している窓で、効く範囲がその窓に及ばない人の答えは先に出さず、範囲の文に参考と書く。

    照合の規則は待ち項目と同じ（同義語・捨てる語・ありふれた語・待ちの状況報告の除外）。
    待ち始めもスレッドも無いので、時期と結び付きでは絞らない。質問から使える語が1つしか
    なければ1語の一致でよい（「GPU」だけの質問もある）。3字以上の珍しい語が無い質問は2字の
    漢字・カタカナの語でも引き、それでも引ける語が無ければ not_checked にそう書く。

    Returns:
        {"concepts": [質問から使った語], "records": [{type, id_raw, title, updated_at, matched,
        excerpt}], "total_count": 件数で切る前の数}。unrecorded_words=True のときは、人の言葉の控えに、記録に結ばれていないまま
        同じ語を含むものがあれば unrecorded_words [{said_at, words, matched, asked?}] と読み方も付く。見つからなければ records は空。照合できなかったときは not_checked が付く。
    """
    index = _index_for(conn)
    plan = _question_plan(index, question)
    result: dict = {"concepts": plan.own, "records": [], "total_count": 0}
    _attach_past_judgments(conn, index, plan, question, result, window=window)
    words = human_words_service.matching(
        conn, {c: _forms(c) for c in plan.own}, plan.rare, min(_MIN_MATCHED, len(plan.own))
    ) if unrecorded_words else []
    if words:
        result["unrecorded_words"] = words
        result["unrecorded_words_hint"] = human_words_service.WORDS_HINT
    if index.total == 0:
        return result
    if not plan.rare:
        result["not_checked"] = NOT_CHECKED_HINT
        return result
    needed = min(_MIN_MATCHED, len(plan.own))
    matched: dict[tuple[str, int], list[str]] = {}
    for concept in plan.own:
        for record in index.hits(concept):
            if record[0] in _ANSWER_TYPES:
                matched.setdefault(record, []).append(concept)
    candidates = {r: cs for r, cs in matched.items() if len(cs) >= needed and plan.rare.intersection(cs)}
    live = _live(conn, candidates)
    kept = {
        r: (title, text, ts) for r, (title, text, ts) in live.items()
        if not _restates_the_wait(index, plan, candidates[r], title + "\n" + text)
    }
    result["total_count"] = len(kept)
    for r in _rank_answers(conn, kept, window)[:limit]:
        title, text, ts = kept[r]
        result["records"].append({
            "type": r[0],
            "id_raw": r[1],
            "title": _short(title),
            "updated_at": ts,
            "matched": candidates[r],
            "excerpt": _excerpt(text, candidates[r]),
        })
    attach_human_answers(conn, result["records"], window=window)
    validity_service.attach(conn, result["records"])
    return result


def _rank_answers(
    conn: sqlite3.Connection, kept: dict, window: instruction_scope_service.Window | None
) -> list:
    """find_answersの候補を、件数で切る前に並べる。"""
    decision_ids = [rid for kind, rid in kept if kind == "decision"]
    superseded = set(get_current_heads(conn, decision_ids))
    answered = {
        row["decision_id"]
        for row in _human_answer_rows(conn, [i for i in decision_ids if i not in superseded])
    }
    answered -= instruction_scope_service.outside(conn, answered, window)

    def is_in(ids: set, r: tuple) -> bool:
        return r[0] == "decision" and r[1] in ids

    ranked = sorted(kept, key=lambda r: (kept[r][2], r), reverse=True)
    ranked.sort(key=lambda r: (is_in(superseded, r), not is_in(answered, r)))
    return ranked


def _human_answer_rows(conn: sqlite3.Connection, decision_ids: list[int]) -> list:
    """決定に結ばれた、誰が選んだかが人のask（振り分け済み・回答済み）の行を古い順に返す。"""
    if not decision_ids:
        return []
    placeholders = ",".join("?" * len(decision_ids))
    return conn.execute(
        f"""
        SELECT promoted_decision_id AS decision_id, question, chosen, answer_body FROM asks
        WHERE decided_by = 'human' AND status IN ('promoted', 'answered')
          AND promoted_decision_id IN ({placeholders})
        ORDER BY id
        """,
        tuple(decision_ids),
    ).fetchall()


def attach_human_answers(
    conn: sqlite3.Connection, rows: list[dict], *,
    all_decisions: bool = False, window: instruction_scope_service.Window | None = None,
) -> bool:
    """決定の行に、置き換えの印と、人が答えた問いとその答えを足す（in-place）。答えを足した行があればTrue。

    決定の行は type が "decision" の行（all_decisions=True なら全部の行）。置き換え済みの決定には
    答え（human_answer）を足さず、superseded_by（置き換えを辿った先の現行の決定の id と題。
    行に superseded_by が既にあればそのまま）を足す。答えは、その決定に結ばれた誰が選んだかが
    人（decided_by="human"）のask（振り分け済み・回答済み）から取る。元の言葉の引用があれば、
    控えに無い・まとめて了承したという印と一緒に後ろへ付ける。その後ろに、答えの効く範囲を付ける
    （window は読む窓。範囲の外なら参考と書く）。
    """
    by_id: dict[int, list[dict]] = {}
    for r in rows:
        if all_decisions or r.get("type") == "decision":
            rid = r.get("id_raw", r.get("id"))
            if isinstance(rid, int):
                by_id.setdefault(rid, []).append(r)
    if not by_id:
        return False
    for decision_id, head in get_current_heads(conn, list(by_id)).items():
        for r in by_id.pop(decision_id):
            r.setdefault("superseded_by", head)
    found = _human_answer_rows(conn, list(by_id))
    quotes = human_words_service.quotes_of(conn, [row["decision_id"] for row in found])
    scopes = instruction_scope_service.rows_of(conn, {row["decision_id"] for row in found})
    for row in found:
        answer = row["chosen"] if row["chosen"] is not None else " ".join((row["answer_body"] or "").split())
        line = _short(_strip_work_head(_question_line(row["question"])))
        for r in by_id[row["decision_id"]]:
            r["human_answer"] = f"人が答えた: {line} → {answer[:_ANSWER_CHARS]}"
            # 答えそのものが元の言葉なら、同じ文を2度並べない
            if (quote := quotes.get(row["decision_id"])) and quote != f"元の言葉「{answer}」":
                r["human_answer"] += f" ／ {quote}"
            if scope := scopes.get(row["decision_id"]):
                r["human_answer"] += f" ／ {instruction_scope_service.label(conn, scope, window)}"
    return bool(found)


PAST_JUDGMENTS_HINT = (
    "past_judgmentsは、同じ語を含む問いに過去に出た判断（選ばれた答え・誰が選んだか・勧めた答えが覆されたか）。"
    "語が重なっただけで同じ問いとは限らない。same_question=trueで人が選んだ（decided_by=human）答えがあり、"
    "問いの背景（いまの状況・選択肢）もその時と変わっていなければ、"
    "聞かずにその答えで進める（add_askで積んだ後ならresolve_ask(action=\"withdraw\")で取り下げる）。"
    "Claudeが選んだ（claude）・誰が選んだか分からない（null）判断や、別の問いの判断は、答えとして流用しない。"
    "聞くなら、勧める答えを過去の選ばれ方に照らして決める（覆されてきた推奨を繰り返さない）。"
    "委ねられ続けている種類でも、自分で決めてよいと一般化しない（ask_typeを付けてadd_askすれば、"
    "聞かずに進めてよい型かをサーバーが判定する）。"
    "superseded_byのある判断は後の決定で置き換えられた古い答えなので使わず、置き換えた先の決定を読む。"
    "scopeは答えの効く範囲で、参考までとある答えはこの窓に及ばないので、答えとして流用しない"
)
_PAST_JUDGMENTS_MAX = 3
# 突き合わせる答えの出たaskの数の上限（新しい順）
_PAST_JUDGMENTS_SCAN_MAX = 500
_ANSWER_CHARS = 120


def past_judgments(conn: sqlite3.Connection, question: str, limit: int = _PAST_JUDGMENTS_MAX) -> dict:
    """質問の文と同じ語を含む、過去に答えの出たaskの判断履歴を返す。

    人に聞く前に、似た問いで誰が選んだか（人かClaudeか）・勧めた答えが覆されたかを見るため。
    照合の語はfind_answersと同じ規則（捨てる語・ありふれた語）で選び、相手はaskの問いの1行
    （「決めてほしいこと」の行、自動askの作業の頭書きは除く）から取った語と語単位で比べる
    （open_asks_answered_byと同じ。全文検索のような部分一致はしない）。見るのは振り分け済み
    （promoted）と回答済み（answered）のask（kind='ask'）を新しい順に _PAST_JUDGMENTS_SCAN_MAX 件まで。
    見送り（dismissed）・取り下げは判断ではないので数えず、答えを書いた決定が取り消されたaskも除く。

    Returns:
        {"past_judgments": [...], "past_judgments_summary": {...}, "past_judgments_hint": str}。
        合うaskが無ければ空のdict。
    """
    index = _index_for(conn)
    result: dict = {}
    _attach_past_judgments(conn, index, _question_plan(index, question), question, result, limit)
    return result


def _attach_past_judgments(
    conn: sqlite3.Connection,
    index: _Index,
    plan: _Plan,
    question: str,
    result: dict,
    limit: int = _PAST_JUDGMENTS_MAX,
    *,
    window: instruction_scope_service.Window | None = None,
) -> None:
    """past_judgmentsの本体（in-place）。合うaskが無ければ何も足さない。

    問いから使える語（大文字・小文字の違いはまとめる）が1つしか無ければ1語、それ以外は2語以上が
    askの問いの1行に出て、うち1語以上がありふれていない語なら合ったとみなす。
    same_questionは問いの指紋（add_askの重複判定と同じ正規化）か「決めてほしいこと」の行が一致するもので、語が合わなくても含める。並びは同じ問いを先に、
    次に合った語の珍しさ（IDF）の合計が大きい順、同点は新しい順。答えの決定が置き換え済みの判断は
    superseded_by を足して後ろに回す。最大limit件を返し、内訳は合った全件で数える。
    """
    from src.services.ask_service import overrode_recommendation
    from src.services.dedup_helpers import compute_fingerprint16, normalize_text

    own_lower: dict[str, str] = {}
    for c in plan.own:
        own_lower.setdefault(c.lower(), c)
    # 使える語が無い・珍しい語が無い問いでも、同じ問い（指紋が一致）だけは引く
    by_words = bool(own_lower) and bool(plan.rare)
    needed = min(_MIN_MATCHED, len(own_lower))
    normalized = normalize_text(question)
    fingerprint = compute_fingerprint16(normalized)
    rows = conn.execute(
        """
        SELECT a.id, a.question, a.fingerprint
        FROM asks a
        LEFT JOIN decisions d ON d.id = a.promoted_decision_id
        WHERE a.status IN ('promoted', 'answered') AND a.kind = 'ask' AND d.retracted_at IS NULL
        ORDER BY a.answered_at DESC, a.id DESC
        LIMIT ?
        """,
        (_PAST_JUDGMENTS_SCAN_MAX,),
    ).fetchall()
    hits: dict[int, tuple[tuple, str, list[str], bool]] = {}
    for order, row in enumerate(rows):
        line = _strip_work_head(_question_line(row["question"]))
        words = {c.lower() for c in _concepts(line) + _short_words(line)}
        matched = [
            c for w, c in own_lower.items()
            if w in words or (isinstance(c, _AliasedWord) and mentions_any(line, c.forms))
        ]
        same = row["fingerprint"] == fingerprint or normalize_text(line) == normalized
        if not same and (not by_words or len(matched) < needed or not plan.rare.intersection(matched)):
            continue
        hits[row["id"]] = ((same, sum(index.idf(c) for c in matched), -order), line, matched, same)
    if not hits:
        return
    placeholders = ",".join("?" * len(hits))
    details = {
        r["id"]: r
        for r in conn.execute(
            f"""
            SELECT id, answer_body, choices, chosen, recommended, decided_by, origin,
                   answered_at, promoted_decision_id
            FROM asks WHERE id IN ({placeholders})
            """,
            tuple(hits),
        )
    }
    replaced = get_current_heads(
        conn, [r["promoted_decision_id"] for r in details.values() if r["promoted_decision_id"] is not None]
    )
    scopes = instruction_scope_service.rows_of(
        conn, [r["promoted_decision_id"] for r in details.values() if r["promoted_decision_id"] is not None]
    )
    entries = []
    for ask_id in sorted(
        hits, key=lambda i: (details[i]["promoted_decision_id"] not in replaced, hits[i][0]), reverse=True
    ):
        _, line, matched, same = hits[ask_id]
        row = details[ask_id]
        chosen = row["chosen"]
        answer = chosen if chosen is not None else " ".join((row["answer_body"] or "").split())
        entries.append({
            "id_raw": ask_id,
            "question": _short(line),
            "same_question": same,
            "answer": answer[:_ANSWER_CHARS] + ("…" if len(answer) > _ANSWER_CHARS else ""),
            "decided_by": row["decided_by"],
            "recommended": row["recommended"],
            "overrode_recommendation": overrode_recommendation(row["choices"], row["recommended"], chosen),
            "origin": row["origin"],
            "answered_at": row["answered_at"],
            "decision_id_raw": row["promoted_decision_id"],
            "matched": matched,
        })
        head = replaced.get(row["promoted_decision_id"])
        if head:
            entries[-1]["superseded_by"] = head
        if scope := scopes.get(row["promoted_decision_id"]):
            entries[-1]["scope"] = instruction_scope_service.label(conn, scope, window)
    by: dict[str, int] = {"human": 0, "claude": 0, "unknown": 0}
    for e in entries:
        by[e["decided_by"] if e["decided_by"] in by else "unknown"] += 1
    compared = [e for e in entries if e["overrode_recommendation"] is not None]
    result["past_judgments"] = entries[:limit]
    result["past_judgments_summary"] = {
        "count": len(entries),
        "same_question": sum(1 for e in entries if e["same_question"]),
        "decided_by": by,
        "with_recommendation": len(compared),
        "overrode_recommendation": sum(1 for e in compared if e["overrode_recommendation"]),
    }
    result["past_judgments_hint"] = PAST_JUDGMENTS_HINT


def _excerpt(text: str, concepts: list[str]) -> str:
    """最初に合った語のあたりを切り出す。"""
    flat = " ".join(text.split())
    lowered = flat.lower()
    positions = [
        lowered.find(form.lower()) for c in concepts for form in _forms(c) if form.lower() in lowered
    ]
    start = max(0, min(positions) - 40) if positions else 0
    piece = flat[start:start + _EXCERPT_CHARS]
    return ("…" if start else "") + piece + ("…" if start + _EXCERPT_CHARS < len(flat) else "")


def later_records_for_conditions(conn: sqlite3.Connection, condition_ids: list[int]) -> dict[int, list[dict]]:
    found = find_later_records(conn, condition_items(conn, condition_ids))
    return {key[1]: records for key, records in found.items()}


def later_records_for_asks(conn: sqlite3.Connection, ask_ids: list[int]) -> dict[int, list[dict]]:
    found = find_later_records(conn, ask_items(conn, ask_ids))
    return {key[1]: records for key, records in found.items()}


SETTLES_HINT = (
    "open_asks_this_may_answerは、まだ回答待ちのaskのうち、いま書いた記録と珍しい語を2つ以上共有するもの。"
    "別の場で答えが出たaskを開いたままにしないため、問いを読み、この記録が答えになっていれば"
    "resolve_ask(action=\"answer\", ask_id=そのask, decision_id=いま書いた決定のid, decided_by=決めたのが"
    "人ならhuman)で、そのaskをその決定に振り分けて閉じる（新しい決定は作らない。積んだセッションは回答で起きる）。"
    "次からは、記録する前に同じ話のaskを探し、add_decisionsのitemのanswers_asksに渡せば同じ書き込みで閉じる。"
    "答えになっていなければ何もしない"
)
_SETTLES_MAX_ASKS = 3
# 書き込みのたびに語へ分ける開いたaskの数の上限（新しい順）。それより古い開いたaskは、
# 受け箱で人が見ているはずなので突き合わせない
_SETTLES_SCAN_MAX = 300


def _strip_work_head(line: str) -> str:
    """自動askの問いの頭に付く「（作業の題名｜場所）」を外す。作業の区域の語で、どの記録にも合ってしまう。

    題名に括弧が入れ子で入ることがあるので、深さを数えて対応する閉じ括弧まで外す。
    """
    if not line.startswith("（"):
        return line
    depth = 0
    for i, ch in enumerate(line):
        if ch == "（":
            depth += 1
        elif ch == "）":
            depth -= 1
            if depth == 0:
                return line[i + 1 :].lstrip()
    return line


def open_asks_answered_by(
    conn: sqlite3.Connection, records: list[tuple[str, int]]
) -> dict[tuple[str, int], list[dict]]:
    """書いたばかりの記録ごとに、その記録が答えになっていそうな回答待ちのaskを返す。

    別のセッションで答えが出たのにaskが開いたまま残るのを、書いた側に気づかせるために使う。
    見るのはaskの問いの1行（「決めてほしいこと」の行、無ければ最初の行。自動askの作業の頭書きは
    除く）。その語のうち、ありふれていない語が記録と2つ以上重なり、記録が待ちの言い直しで
    ないものを合ったとみなす。1語しか取れない問いは合わせない（それだけでは答えか判らない）。
    語の大文字・小文字は区別しない。見る開いたaskは新しい順に _SETTLES_SCAN_MAX 件まで。
    全文検索を引くのは、記録と語が2つ以上重なるaskの語だけ。
    見つからない記録はキーごと含めない。

    各askは {id_raw, question, matched}。questionは問いの要約1行。
    """
    if not records:
        return {}
    live = _live(conn, set(records))
    if not live:
        return {}
    record_words = {
        record: {c.lower() for c in _concepts(title + "\n" + text)}
        for record, (title, text, _) in live.items()
    }
    every_word = set().union(*record_words.values())

    index = _index_for(conn)
    result: dict[tuple[str, int], list[dict]] = {}
    for ask_id, line, own, rare in _waiting_asks_sharing(conn, index, every_word):
        plan = _Plan(own=own, subject=[], rare=rare, all_concepts=own)
        for record, rwords in record_words.items():
            matched = [c for c in own if c in rare and c.lower() in rwords]
            if len(matched) < _MIN_MATCHED:
                continue
            title, text, _ = live[record]
            if _restates_the_wait(index, plan, matched, title + "\n" + text):
                continue
            result.setdefault(record, []).append({
                "id_raw": ask_id,
                "question": _short(line),
                "matched": matched,
                "_score": sum(index.idf(c) for c in matched),
            })
    for asks in result.values():
        asks.sort(key=lambda a: -a["_score"])
        del asks[_SETTLES_MAX_ASKS:]
        for a in asks:
            a.pop("_score")
    return result


def _waiting_asks_sharing(
    conn: sqlite3.Connection, index: _Index, words: set[str]
) -> list[tuple[int, str, list[str], set[str]]]:
    """答えを待っているaskのうち、words（小文字）と語が2つ以上重なり、珍しい語を2つ以上持つもの。

    人が窓に戻ったので下げたばかりのaskも、答えはまだ確かめていないので含める（1日以内）。
    各要素は (ask id, 問いの1行, 止め語を除いた語, そのうち珍しい語)。
    """
    if index.total == 0:
        return []
    rows = conn.execute(
        "SELECT id, question FROM asks WHERE kind = 'ask' AND (status = 'open' OR (status = 'withdrawn' "
        "AND withdraw_reason = ? AND withdrawn_at >= datetime('now', '-1 day'))) ORDER BY id DESC LIMIT ?",
        (USER_RETURNED_REASON, _SETTLES_SCAN_MAX),
    )
    found = []
    for row in rows:
        line = _strip_work_head(_question_line(row[1]))
        concepts: dict[str, str] = {}
        for c in _concepts(line):
            concepts.setdefault(c.lower(), c)
        if len(words.intersection(concepts)) < _MIN_MATCHED:
            continue
        own = [c for c in concepts.values() if not index.is_stop(c)]
        rare = {c for c in own if not index.is_common(c)}
        if len(rare) >= _MIN_MATCHED:
            found.append((row[0], line, own, rare))
    return found


def waiting_asks_near(conn: sqlite3.Connection, text: str) -> list[int]:
    """文と珍しい語を2つ以上共有する、答えを待っているaskのid。近い順。

    人の発言が答えになっていそうな問いを、窓に見せるために使う。答えかどうかは読んだ側が決める。
    """
    words = {c.lower() for c in _concepts(text)}
    if len(words) < _MIN_MATCHED:
        return []
    index = _index_for(conn)
    scored = []
    for ask_id, _line, own, rare in _waiting_asks_sharing(conn, index, words):
        matched = [c for c in own if c in rare and c.lower() in words]
        if len(matched) >= _MIN_MATCHED:
            scored.append((sum(index.idf(c) for c in matched), ask_id))
    return [ask_id for _score, ask_id in sorted(scored, reverse=True)]


def texts_near(conn: sqlite3.Connection, question: str, texts: list[str]) -> list[int]:
    """質問の文と同じ語を持つ文の番号。語の選び方はfind_answersと同じ（珍しい語を1つ以上含むこと）。"""
    index = _index_for(conn)
    plan = _question_plan(index, question)
    needed = min(_MIN_MATCHED, len(plan.own))
    found = []
    for i, text in enumerate(texts):
        lowered = text.lower()
        shared = [c for c in plan.own if any(form.lower() in lowered for form in _forms(c))]
        if shared and len(shared) >= needed and plan.rare.intersection(shared):
            found.append(i)
    return found


def _question_line(question: str) -> str:
    """問いから「決めてほしいこと」の行（無ければ見出し以外の最初の行）を取り出す。"""
    lines = [ln.strip(" -*・") for ln in (question or "").splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    for ln in lines:
        m = re.search(r"決めてほしいこと\s*[：:]\s*(\S.*)$", ln)
        if m:
            return m.group(1)
    return lines[0] if lines else ""


# ========================================
# 定期の突き合わせ
# ========================================


def scan_open_waits(conn: sqlite3.Connection) -> list[dict]:
    """未判定goalの人担当のopen条件、その条件に束縛されていないopenのask（束縛されたaskは
    条件の側で数える）、印で人待ちを示すが待ちがaskにも条件にも無い活動を全部突き合わせ、
    後の記録がある項目を返す。

    定期の点検（audit_workflowの検出器など）から呼ぶ。待ち始めの古い順に
    {type, id_raw, title, since, later_records} を返す。
    """
    ask_ids = [
        r[0] for r in conn.execute(
            f"SELECT k.id FROM asks k WHERE k.status = 'open' AND NOT {ask_bound_to_human_wait_sql('k')}"
        )
    ]
    condition_ids = [
        r[0] for r in conn.execute(
            """
            SELECT gc.id FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id
            WHERE """ + HUMAN_WAIT_CONDITION_WHERE
        )
    ]
    activity_ids = [
        r[0] for r in conn.execute(f"SELECT id FROM activities WHERE status IN {_WAITING_STATUSES!r}")
    ]
    items = ask_items(conn, ask_ids) + condition_items(conn, condition_ids) + activity_items(conn, activity_ids)
    found = find_later_records(conn, items)
    waits = [
        {
            "type": item.key[0],
            "id_raw": item.key[1],
            "title": _short(_first_line(item.text)),
            "since": item.since,
            "later_records": found[item.key],
        }
        for item in items
        if item.key in found
    ]
    return sorted(waits, key=lambda w: (w["since"], w["type"], w["id_raw"]))


def _first_line(text: str) -> str:
    for raw in text.splitlines():
        line = raw.strip()
        if line and not re.match(r"#{1,6}(?:\s+|$)", line):
            return line.removeprefix("- ")
    return text.strip()
