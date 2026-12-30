"""窓が読んだ決定の控えと、読んだ後に変わった決定の知らせ。

作業の途中で前提の決定が置き換え・取り下げ・移し替えられても、書き換えを続ける窓は記録を引き直さない
ので気づけない。窓が読んだ決定を読んだ時の状態（取り下げ・置き換えた先・属する話題）と一緒に覚え、
次の呼び出しで今の状態と比べて、変わったものだけを1回知らせる。書いた側の道具を問わず状態で比べるので、
どの経路の変更も拾える。

控えはサーバーのメモリにだけ持つ（何を読んだかは記録に残さない）。サーバーが起動し直して控えが
消えた窓には、前の呼び出しより後の置き換えと取り下げを、読んだかは分からないものとして1回知らせる。
"""
from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from src.infra.session_identity import evict_for_new_key
from src.services import delta_service
from src.services.supersede_service import get_current_heads

NOTICE_KEY = "premise_changes"
ASK_KEY = "changed_since_asked"

_MAX_WINDOWS = 256
_MAX_READS = 1000
_LINES_MAX = 5
# 行にしない残りは番号だけを添える（get_by_ids が1回で受ける件数）
_REST_IDS_MAX = 20
_TITLE_CHARS = 60
_IN_CHUNK = 500
# 答えに添える行。一覧では問いの数だけ並ぶので、次の呼び出しの知らせより少なくする
_ASK_LINES_MAX = 2
_ASK_REST_IDS_MAX = 5

_HEAD_READ = (
    "📌 [前提の変化] この窓が読んだ決定が、読んだ後に変わりました。当てにして作業しているなら、"
    "書き換えを続ける前に今の決定に合わせてください（返事は要りません。関係なければそのまま続けます）:"
)
_HEAD_GAP = (
    "📌 [前提の変化] サーバーが起動し直すなどして、この窓が読んだ決定の控えが消えました。前の呼び出しより後に"
    "変わった決定です。読んで当てにしているものがあれば、今の決定に合わせてください（返事は要りません）:"
)

_DECIDER = {"human": "人が決めた", "claude": "Claudeが決めた"}
_DECIDER_UNKNOWN = "誰が決めたかの印なし"


@dataclass(frozen=True)
class State:
    retracted: bool
    head: int | None  # 置き換えを辿った先の現行の決定
    topics: frozenset[int]

    @property
    def alive(self) -> bool:
        return not self.retracted and self.head is None


@dataclass(frozen=True)
class Change:
    decision_id: int
    kind: str  # replaced / retracted / restored / moved
    now: State
    left: frozenset[int] = frozenset()  # moved で外れた話題


@dataclass(frozen=True)
class Notice:
    text: str
    changes: list[Change]


_reads: dict[str, dict[int, State]] = {}
# 控えの消えた窓に、まだ知らせていない変化（前の呼び出しの時刻は次の呼び出しで書き換わるので、引き直せない）
_gaps: dict[str, list[Change]] = {}
_lock = threading.Lock()


def _chunks(ids: list[int]) -> Iterable[list[int]]:
    for start in range(0, len(ids), _IN_CHUNK):
        yield ids[start:start + _IN_CHUNK]


def _marks(ids: list[int]) -> str:
    return ",".join("?" * len(ids))


def _states(conn: sqlite3.Connection, decision_ids: Iterable[int]) -> dict[int, State]:
    """決定の今の状態。無い id は含めない。"""
    ids = list(dict.fromkeys(decision_ids))
    retracted: dict[int, bool] = {}
    topics: dict[int, set[int]] = {}
    for chunk in _chunks(ids):
        for r in conn.execute(
            f"SELECT id, retracted_at IS NOT NULL FROM decisions WHERE id IN ({_marks(chunk)})", chunk
        ):
            retracted[r[0]] = bool(r[1])
        for r in conn.execute(
            f"SELECT source_id, target_id FROM relations WHERE source_type = 'decision' AND source_id IN ({_marks(chunk)}) "
            "AND target_type = 'topic' AND relation_type = 'belongs_to'",
            chunk,
        ):
            topics.setdefault(r[0], set()).add(r[1])
    heads = get_current_heads(conn, list(retracted))
    return {
        d: State(gone, heads[d]["id"] if d in heads else None, frozenset(topics.get(d, ())))
        for d, gone in retracted.items()
    }


def decision_ids_in(value: Any) -> set[int]:
    """ツールの応答に載っている決定の id。置き換えの連なりなど、番号だけの参照は数えない。"""
    found: set[int] = set()

    def walk(node: Any, listed_as_decision: bool = False) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item, listed_as_decision)
            return
        if not isinstance(node, dict):
            return
        if node.get("type") == "decision" or (listed_as_decision and "type" not in node):
            data = node.get("data")
            for holder in (node, data if isinstance(data, dict) else {}):
                found.update(holder[k] for k in ("id_raw", "id") if type(holder.get(k)) is int)
        for key in ("decision_id", "decision_id_raw"):
            if type(node.get(key)) is int:
                found.add(node[key])
        for key, child in node.items():
            walk(child, key == "decisions")

    walk(value)
    return found


def is_known(key: str) -> bool:
    """この窓の控えがあるか。無ければ、初めての窓か、サーバーが起動し直して控えが消えた窓。"""
    with _lock:
        return key in _reads


def _about(reads: dict[int, State], decision_ids: set[int]) -> dict[int, State]:
    """読んだ決定のうち、渡した決定か、置き換えた先が渡した決定のもの。"""
    return {d: s for d, s in reads.items() if d in decision_ids or s.head in decision_ids}


def has_read(key: str, decision_ids: set[int]) -> bool:
    """渡した決定か、それに置き換えられた決定を、窓が読んでいるか。"""
    with _lock:
        return bool(_about(_reads.get(key, {}), decision_ids))


def note_read(conn: sqlite3.Connection, key: str, decision_ids: Iterable[int]) -> None:
    """窓が読んだ決定を今の状態で覚える。もう覚えているものは、読んだ時の状態を変えない。"""
    wanted = list(dict.fromkeys(decision_ids))
    with _lock:
        known = set(_reads.get(key, ()))
    states = _states(conn, [d for d in wanted if d not in known])
    with _lock:
        if key not in _reads:
            evict_for_new_key(_reads, _MAX_WINDOWS)
            _reads[key] = {}
        reads = _reads[key]
        for d in wanted:
            # 読み直したものは新しい側へ移し、古いものから忘れる
            if (state := reads.pop(d, None) or states.get(d)) is not None:
                reads[d] = state
        for d in list(reads)[: max(0, len(reads) - _MAX_READS)]:
            del reads[d]


def _settle(key: str, states: dict[int, State]) -> None:
    with _lock:
        reads = _reads.get(key)
        if reads is not None:
            reads.update((d, s) for d, s in states.items() if d in reads)


def _compare(decision_id: int, then: State, now: State) -> Change | None:
    if now.head is not None and now.head != then.head:
        return Change(decision_id, "replaced", now)
    if then.alive and now.retracted:
        return Change(decision_id, "retracted", now)
    if not then.alive and now.alive:
        return Change(decision_id, "restored", now)
    left = then.topics - now.topics
    if now.alive and left:
        return Change(decision_id, "moved", now, left)
    return None


def changed(conn: sqlite3.Connection, key: str, only: Iterable[int] | None = None) -> list[Change]:
    """窓が読んだ決定のうち、覚えた状態から変わったもの。only を渡すと、その決定と、それに置き換えられた決定だけを見る。"""
    with _lock:
        reads = dict(_reads.get(key, ()))
    if only is not None:
        reads = _about(reads, set(only))
    if not reads:
        return []
    now = _states(conn, reads)
    return [c for d, then in reads.items() if d in now and (c := _compare(d, then, now[d]))]


def hold_gap(conn: sqlite3.Connection, key: str, gap: list[Change]) -> None:
    """控えの消えた窓の控えを作り直し、知らせるまで gap を持っておく。もう作り直されていれば何もしない。"""
    if is_known(key):
        return
    note_read(conn, key, [])
    with _lock:
        _gaps.pop(key, None)
        if gap:
            evict_for_new_key(_gaps, _MAX_WINDOWS)
            _gaps[key] = gap


def knows_replacement(key: str, old_id: int, new_id: int) -> bool:
    """old が new に置き換わったことを、もうこの窓に知らせたか（置き換わった後に読んだときを含む）。"""
    with _lock:
        state = _reads.get(key, {}).get(old_id)
    return state is not None and state.head == new_id


def named_by_reply(conn: sqlite3.Connection, warning_id: Any) -> set[int]:
    """警告・近い決定への返事が指す決定。返事の引数には警告の番号しか無くても、置き換えの印が張られる。"""
    row = conn.execute("SELECT decision_id, near_decision_id FROM warnings WHERE id = ?", (warning_id,)).fetchone()
    return {i for i in row if i is not None} if row else set()


def settle_resent(conn: sqlite3.Connection, session_id: str, named: set[int]) -> None:
    """窓が書いて送り直された記録が変えた決定を、窓が自分で変えたものとして覚え直す。"""
    if not is_known(session_id):
        hold_gap(conn, session_id, [c for c in gap_changes(conn, session_id) if c.decision_id not in named])
    settle(session_id, changed(conn, session_id, only=named))


def settle(key: str, changes: list[Change]) -> None:
    """知らせた（または自分で変えた）決定を、今の状態で覚え直す。"""
    _settle(key, {c.decision_id: c.now for c in changes})


def _without_repeats(key: str, changes: list[Change]) -> list[Change]:
    """読んだ決定の置き換えた先もまた置き換わったとき、先の行だけを残す（同じ新しい決定を2行で言わない）。"""
    with _lock:
        reads = dict(_reads.get(key, ()))
    replaced = {c.decision_id for c in changes if c.kind == "replaced"}
    return [
        c for c in changes
        if not (c.kind == "replaced" and c.decision_id in reads and reads[c.decision_id].head in replaced)
    ]


def _ended_since(conn: sqlite3.Connection, since: str) -> list[tuple[int, str, str]]:
    """since（DBの時刻）以後に置き換え・取り下げの書かれた決定の (id, その時刻, 作られた時刻)。新しい順。"""
    return [tuple(r) for r in conn.execute(
        """
        SELECT id, MAX(at) AS at, created_at FROM (
            SELECT id, retracted_at AS at, created_at FROM decisions WHERE retracted_at >= :since
            UNION ALL
            SELECT t.id, s.created_at, t.created_at FROM decision_supersedes s
              JOIN decisions t ON t.id = s.target_id JOIN decisions n ON n.id = s.source_id
             WHERE s.kind = 'replaces' AND s.created_at >= :since AND n.retracted_at IS NULL
        ) GROUP BY id ORDER BY at DESC, id DESC
        """,
        {"since": since},
    )]


def _ended(states: dict[int, State], decision_ids: Iterable[int]) -> list[Change]:
    return [
        Change(d, "replaced" if states[d].head is not None else "retracted", states[d])
        for d in decision_ids if not states[d].alive
    ]


def changes_since(conn: sqlite3.Connection, since: str) -> list[Change]:
    """since（DBの時刻）以後に置き換え・取り下げられた、それより前からある決定。新しい順。"""
    ids = [d for d, _, created in _ended_since(conn, since) if created <= since]
    return _ended(_states(conn, ids), ids)


def gap_changes(conn: sqlite3.Connection, session_id: str) -> list[Change]:
    """控えの消えた窓に、前の呼び出しより後の置き換えと取り下げ。check_in先の作業の話題のものを先に並べる。

    CALMを初めて呼ぶ窓には無い。
    """
    row = conn.execute(
        "SELECT last_tool_call_at, last_checkin_activity_id FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()
    if row is None or row[0] is None:
        return []
    found = changes_since(conn, row[0])
    if not found or row[1] is None:
        return found
    scope = set(delta_service.derive_scope(conn, row[1]))
    return sorted(found, key=lambda c: not c.now.topics & scope)


def readers_of(decision_ids: Iterable[int]) -> set[str]:
    """決定のどれかを読んだ窓の session_id。サブエージェントが読んだ分は親の窓に数えない。"""
    wanted = set(decision_ids)
    with _lock:
        return {key for key, reads in _reads.items() if not wanted.isdisjoint(reads)}


def _lines(
    conn: sqlite3.Connection, changes: list[Change], lines_max: int = _LINES_MAX, rest_ids_max: int = _REST_IDS_MAX
) -> list[str]:
    shown, rest = changes[:lines_max], changes[lines_max:]
    ids = list({i for c in shown for i in (c.decision_id, c.now.head) if i is not None})
    names = {
        r[0]: _short(r[1])
        for r in conn.execute(
            f"SELECT id, COALESCE(title, decision) FROM decisions WHERE id IN ({_marks(ids)})", ids
        )
    }
    by = {
        r[0]: r[1]
        for r in conn.execute(
            f"SELECT promoted_decision_id, decided_by FROM asks WHERE promoted_decision_id IN ({_marks(ids)}) "
            "AND decided_by IS NOT NULL ORDER BY decided_by = 'human'",
            ids,
        )
    }
    topic_ids = list({t for c in shown if c.kind == "moved" for t in c.left | c.now.topics})
    topics = {
        r[0]: _short(r[1])
        for r in conn.execute(f"SELECT id, title FROM discussion_topics WHERE id IN ({_marks(topic_ids)})", topic_ids)
    }

    def name(decision_id: int) -> str:
        return f"「{names[decision_id]}」（{_DECIDER.get(by.get(decision_id, ''), _DECIDER_UNKNOWN)}）"

    def places(ids: frozenset[int]) -> str:
        return "".join(f"「{topics[t]}」" for t in sorted(ids) if t in topics)

    lines = []
    for c in shown:
        old = name(c.decision_id)
        if c.kind == "replaced":
            assert c.now.head is not None
            lines.append(f"- 置き換え: {old} → {name(c.now.head)}。新しい方を読む: {_read_call([c.now.head])}")
        elif c.kind == "retracted":
            lines.append(f"- 取り下げ: {old}。代わりの決定はありません")
        elif c.kind == "restored":
            lines.append(f"- また有効: {old}。取り下げか置き換えが無くなりました")
        else:
            lines.append(f"- 移し替え: {old} は話題{places(c.left)}から{places(c.now.topics)}へ移りました")
    if rest:
        lines.append(f"- ほか{len(rest)}件: {_read_call([c.decision_id for c in rest[:rest_ids_max]])}")
    return lines


def _short(text: str | None) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= _TITLE_CHARS else text[: _TITLE_CHARS - 1] + "…"


def _read_call(ids: list[int]) -> str:
    return "get_by_ids(items=[" + ", ".join(f'{{"type": "decision", "id": {i}}}' for i in ids) + "])"


def unread(conn: sqlite3.Connection, key: str) -> Notice | None:
    """この窓にまだ知らせていない変化の文。見せたら told を呼ぶ（呼ばなければ次の機会に残る）。無ければ None。"""
    found = changed(conn, key)
    with _lock:
        gap = _gaps.get(key)
    blocks = []
    if changes := _without_repeats(key, found):
        blocks.append("\n".join([_HEAD_READ, *_lines(conn, changes)]))
    if gap:
        blocks.append("\n".join([_HEAD_GAP, *_lines(conn, gap)]))
    return Notice("\n".join(blocks), found) if blocks else None


def told(key: str, notice: Notice) -> None:
    settle(key, notice.changes)
    with _lock:
        _gaps.pop(key, None)


def take_before_write(conn: sqlite3.Connection, cli_session_id: str) -> str | None:
    """道具を使う前に、この会話の窓へ知らせる文。渡したものは知らせ済みにする。サブエージェントの控えは見ない。"""
    texts = []
    for (session_id,) in conn.execute(
        "SELECT session_id FROM sessions WHERE cli_session_id = ? AND ended_at IS NULL", (cli_session_id,)
    ).fetchall():
        if not is_known(session_id):
            hold_gap(conn, session_id, gap_changes(conn, session_id))
        if notice := unread(conn, session_id):
            told(session_id, notice)
            texts.append(notice.text)
    return "\n".join(texts) or None


def attach_to_answers(conn: sqlite3.Connection, asks: list[dict], key: str | None) -> None:
    """答えの出た問いに、問いを出した後で変わった決定を足す（in-place）。

    見るのは、問いが止めている作業の話題の決定と、この窓が読んだ決定。どちらにも無ければ足さない。
    """
    asked = {
        r[0]: r[1]
        for chunk in _chunks([a["id_raw"] for a in asks])
        for r in conn.execute(f"SELECT id, first_seen_at FROM asks WHERE id IN ({_marks(chunk)})", chunk)
    }
    if not asked:
        return
    # 変わった決定を引くのは、いちばん古い問いの分で1回だけにする
    rows = _ended_since(conn, min(asked.values()))
    if not rows:
        return
    states = _states(conn, [r[0] for r in rows])
    with _lock:
        reads = set(_reads.get(key, ())) if key else set()
    scopes: dict[int, set[int]] = {}
    for ask in asks:
        since = asked.get(ask["id_raw"])
        if since is None:
            continue
        scope: set[int] = set()
        for (activity_id,) in conn.execute(
            "SELECT activity_id FROM ask_blocks WHERE ask_id = ?", (ask["id_raw"],)
        ).fetchall():
            if activity_id not in scopes:
                scopes[activity_id] = set(delta_service.derive_scope(conn, activity_id))
            scope |= scopes[activity_id]
        near = _ended(states, [
            d for d, at, created in rows
            if created <= since <= at and (d in reads or states[d].topics & scope)
        ])
        if near:
            ask[ASK_KEY] = [
                "この問いを出した後に変わった決定です。答えが古い決定を前提にしていないか確かめてから使います:",
                *_lines(conn, near, _ASK_LINES_MAX, _ASK_REST_IDS_MAX),
            ]
