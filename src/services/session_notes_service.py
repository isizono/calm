"""同じものを触っている別のセッションの知らせ(session_notes)を積み、届ける。

流れ:

1. 目印が変わったとき・check_inしたときだけ、応答の外（セッション台帳の別スレッド）で
   match_and_queue がそのセッションの目印を生きている他のセッションと突き合わせる
   （peer_matching）。強い一致だけを、そのセッション宛ての知らせとして積む
2. 宛先が次にCALMのツールを呼ぶと、session_notes_middleware が応答の末尾に1件1〜2行で
   載せ、届けた印を付ける（deliver）

決まり:

- 同じ2者の同じ目印では1回だけ積む（_already_told）。2者は、作業・セッション・CLIの会話のどれかが
  同じなら同じとみなす。窓を開き直しても、check_inする前と後でも、別の作業へ移っても鳴り直さず、
  片方に知らせた重なりを、後からもう片方にも知らせることもない（急ぎは両方に1回ずつ）
- 1回の応答に PER_RESPONSE_MAX 件、1セッション1日（UTC）PER_DAY_MAX 件まで届ける（急ぎを除く）。
  あふれた分は次の呼び出しへ回し、日の上限を超えた分は capped にして届けない
  （その一致は check_in の名簿 nearby_sessions の reasons に出る）
- 相手は1時間以内に動いた、終わっていないセッションだけ。積んだ後に相手が止まったり
  終わったりしたら「さっきまで」と書いて届ける
- 急ぎ（どちらかの作業か、もとになったログに incident・outage・障害 のタグ）は相手にも積み、
  両方のセッションに、相手が誰か・どう話すか・どちらが続けるかを2者で決めて残すことを
  知らせる。人の受け箱（ask）には積まない。人に聞くのは方針や望みが要るときだけで、
  それは知らせを受けたセッションが判断する。急ぎは日の上限で捨てない
- 接続IDの無いリモートは受け手を区別できないので、作業・日付ごとに1回だけ、その作業への
  check_inの応答で渡す（anon_notes_for_checkin）
- 接続IDの変わったリモートの、未配達の知らせは、同じ作業にcheck_inした新しい行へ
  引き継ぐ（takeover_remote_notes）

ツール呼び出しの経路でしてよいのは PendingIndex.has（メモリの集合を見る）だけ。DBを読むのは
宛先に未配達の知らせがあるときだけ。別のプロセスのサーバー（ローカルとリモート）が積んだ
知らせにも気づけるよう、PendingIndex は PRAGMA data_version を最大1秒に1回だけ確かめ、
DBが書き換わっていれば集合を作り直す。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime

from src.db import get_connection, get_db_path
from src.handling_table import amount
from src.services import peer_matching, session_marks_service, session_roster_service
from src.services.peer_matching import Match, Peer
from src.services.session_ledger_service import live_condition_sql

logger = logging.getLogger(__name__)

PER_RESPONSE_MAX = amount("overlap_per_response")
PER_DAY_MAX = amount("overlap_per_day")
# この秒数に1回まで、DBが書き換わったかを確かめる
DATA_VERSION_CHECK_SEC = 1.0
NOTE_RETENTION_DAYS = 30
# この時間より前に積まれて届いていない知らせは古いので届けない
PENDING_STALE_HOURS = 24
CLEANUP_INTERVAL_SEC = 3600.0

COUNTER_MATCHED_STRONG = "matched_strong"
COUNTER_MATCHED_MEDIUM = "matched_medium"
COUNTER_NOTES_QUEUED = "notes_queued"
COUNTER_NOTES_DELIVERED = "notes_delivered"
# 突き合わせ・届けの失敗（黙って止まっていないかを見回りが読む）
COUNTER_MATCH_FAILED = "match_failed"
COUNTER_DELIVER_FAILED = "deliver_failed"

# 接続IDの無いリモートへ渡す知らせの順（同じ作業にいるセッションを先に）
_KIND_ORDER = {"activity": 0, "resource": 1, "error": 2, "file": 3}

_HARNESS_NAMES = {"claude_code": "Claude Code", "codex": "Codex"}


def _today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


# --- メモリの「宛先セッション集合」 ------------------------------------------


class PendingIndex:
    """未配達の知らせがある宛先セッションの集合。

    has() はツール呼び出しの経路から呼ばれる。集合を見るだけで、DBに触るのは
    check_sec に1回まで（PRAGMA data_version を同じ接続で読み、変わっていたら
    集合を作り直す）。最初の has() でも作り直す（サーバーの起動直後）。
    """

    def __init__(self, *, check_sec: float = DATA_VERSION_CHECK_SEC, clock: Callable[[], float] = time.monotonic):
        self._check_sec = check_sec
        self._clock = clock
        self._lock = threading.Lock()
        self._ids: frozenset[str] = frozenset()
        self._checked_at: float | None = None
        self._conn: sqlite3.Connection | None = None
        self._db_path: str | None = None
        self._version: int | None = None

    def has(self, session_id: str) -> bool:
        now = self._clock()
        if self._checked_at is None or now - self._checked_at >= self._check_sec:
            self.refresh(now)
        return session_id in self._ids

    def add(self, session_id: str) -> None:
        with self._lock:
            self._ids = self._ids | {session_id}

    def discard(self, session_id: str) -> None:
        """届け終えた宛先を外す。次の確かめでは、DBが変わっていなくても集合を作り直す。

        外す直前に別スレッドが同じ宛先へ積んで add() していると、その分まで外してしまう。
        そのとき data_version は積んだコミットの後に読み済みのことがあり、作り直さないと
        DBに別の書き込みがあるまで届かない。
        """
        with self._lock:
            if session_id in self._ids:
                self._ids = self._ids - {session_id}
            self._version = None

    def refresh(self, now: float | None = None, *, force: bool = False) -> None:
        """DBが書き換わっていれば集合を作り直す。失敗しても集合はそのまま。"""
        with self._lock:
            self._checked_at = self._clock() if now is None else now
            try:
                path = get_db_path()
                if self._conn is None or path != self._db_path:
                    self._reset_locked()
                    self._conn = sqlite3.connect(path, check_same_thread=False)
                    self._conn.execute("PRAGMA busy_timeout=1000")
                    self._db_path = path
                version = self._conn.execute("PRAGMA data_version").fetchone()[0]
                if not force and version == self._version:
                    return
                rows = self._conn.execute(
                    "SELECT DISTINCT recipient_session_id FROM session_notes "
                    "WHERE delivered_at IS NULL AND capped_at IS NULL AND recipient_session_id IS NOT NULL"
                ).fetchall()
                self._ids = frozenset(r[0] for r in rows)
                self._version = version
            except Exception:
                logger.debug("session notes index refresh failed", exc_info=True)
                self._reset_locked()

    def _reset_locked(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
        self._conn = None
        self._db_path = None
        self._version = None


_index = PendingIndex()


def get_index() -> PendingIndex:
    return _index


# --- 積む ------------------------------------------------------------------


def _ref(activity_id: int | None, session_id: str) -> str:
    return f"a{int(activity_id)}" if activity_id is not None else f"s{session_id}"


def pair_key(
    self_activity: int | None, self_session: str, peer_activity: int | None, peer_session: str, match: Match
) -> str:
    return f"{_ref(self_activity, self_session)}|{_ref(peer_activity, peer_session)}|{match.kind}|{match.fingerprint}"


@dataclass(frozen=True)
class _Party:
    """重なりの片側。harness・host・closed は、開き直した窓の前の姿かを見るのに使う。"""

    session_id: str
    activity_id: int | None
    cli_session_id: str | None
    harness: str | None
    host: str | None
    closed: bool


def _party(conn: sqlite3.Connection, session_id: str, activity_id: int | None) -> _Party:
    row = conn.execute(
        "SELECT cli_session_id, harness, host, ended_at FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()
    if row is None:
        return _Party(session_id, activity_id, None, None, None, True)
    return _Party(
        session_id, activity_id, row["cli_session_id"], row["harness"], row["host"], row["ended_at"] is not None
    )


def _same_window(now: _Party, before: _Party) -> bool:
    if now.session_id == before.session_id:
        return True
    if now.cli_session_id is not None and before.cli_session_id is not None:
        return now.cli_session_id == before.cli_session_id
    # 会話の識別子が無いランタイム（Codex）で開き直した窓は、check_inするまで前の行とつながらない。
    # 同じ機械・同じランタイムの閉じた行は、その窓の前の姿とみなす
    return (
        now.activity_id is None and before.closed and now.harness is not None
        and (now.harness, now.host) == (before.harness, before.host)
    )


def _same_party(now: _Party, before: _Party, *, by_window: bool) -> bool:
    if now.activity_id is not None and now.activity_id == before.activity_id:
        return True
    return by_window and _same_window(now, before)


# file の指紋はリポジトリなので、同じ2つの窓でも日が変わって別の作業に移れば、別のファイルの
# 重なりのことが多い。窓が同じというだけで黙るのはこの時間まで（作業も同じ2者なら時間を問わない）
FILE_SAME_WINDOW_HOURS = 24


@dataclass(frozen=True)
class _Told:
    recipient: _Party
    peer: _Party
    recent: bool


def _told(conn: sqlite3.Connection, match: Match) -> list[_Told]:
    """この目印でこれまでに積んだ知らせ（宛先の分からない、接続IDの無いリモートの分は除く）。"""
    rows = conn.execute(
        "SELECT recipient_session_id, recipient_activity_id, peer_session_id, peer_activity_id, "
        "created_at >= datetime('now', ?) AS recent FROM session_notes "
        "WHERE kind = ? AND fingerprint = ? AND recipient_session_id IS NOT NULL",
        (f"-{FILE_SAME_WINDOW_HOURS} hours", match.kind, match.fingerprint[:600]),
    ).fetchall()
    return [
        _Told(
            _party(conn, r["recipient_session_id"], r["recipient_activity_id"]),
            _party(conn, r["peer_session_id"], r["peer_activity_id"]),
            bool(r["recent"]),
        )
        for r in rows
    ]


def _already_told(told: list[_Told], kind: str, recipient: _Party, peer: _Party) -> bool:
    """同じ2者の知らせを、この向き（recipient 宛て）でもう積んだか。"""
    for t in told:
        by_window = kind != "file" or t.recent
        if _same_party(recipient, t.recipient, by_window=by_window) and _same_party(peer, t.peer, by_window=by_window):
            return True
    return False


def _session_row(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT s.harness, s.last_checkin_activity_id AS activity_id, s.ended_at, a.title AS activity_title "
        "FROM sessions s LEFT JOIN activities a ON a.id = s.last_checkin_activity_id "
        "WHERE s.session_id = ?",
        (session_id,),
    ).fetchone()


# 突き合わせは書き手の別スレッドで目印が変わるたびに走るので、目印の書き込みと同じ
# スレッドごとの接続を持ち回る（session_marks_service.background_connection）
def _matcher_connection() -> sqlite3.Connection:
    return session_marks_service.background_connection()


def close_matcher_connection() -> None:
    """このスレッドが持ち回っている接続を閉じる（テストの後始末用）。"""
    session_marks_service.close_background_connection()


# 突き合わせの一致数は突き合わせのたびに出るので、DBへは書き込みのついでか
# COUNTER_FLUSH_SEC に1回だけまとめて足す（一致の無い・新しく積むものの無い突き合わせで
# 書き込みのトランザクションを開かないため）。プロセスが落ちると最後の分は失われる
COUNTER_FLUSH_SEC = 60.0
_counts_lock = threading.Lock()
_pending_counts: dict[tuple[str | None, str], int] = {}
_counts_flushed_at: float | None = None


def _count_matches(harness: str | None, peers: list[Peer]) -> None:
    strong = sum(1 for p in peers if p.strong)
    medium = sum(1 for p in peers if p.matches and not p.strong)
    with _counts_lock:
        for name, n in ((COUNTER_MATCHED_STRONG, strong), (COUNTER_MATCHED_MEDIUM, medium)):
            if n:
                _pending_counts[(harness, name)] = _pending_counts.get((harness, name), 0) + n


def _flush_counts(conn: sqlite3.Connection) -> None:
    """溜めた一致数を conn のトランザクションで足す（commit は呼び出し側）。"""
    global _counts_flushed_at
    with _counts_lock:
        counts = dict(_pending_counts)
        _pending_counts.clear()
        _counts_flushed_at = time.monotonic()
    for (harness, name), n in counts.items():
        session_marks_service._bump(conn, harness, name, n)


def _counts_due() -> bool:
    with _counts_lock:
        if not _pending_counts:
            return False
        return _counts_flushed_at is None or time.monotonic() - _counts_flushed_at >= COUNTER_FLUSH_SEC


def flush_match_counts() -> None:
    """溜めた一致数を今すぐDBへ足す（テスト・見回りの前に）。"""
    conn = get_connection(load_vec=False)
    try:
        _flush_counts(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _insert_note(
    conn: sqlite3.Connection,
    key: str,
    recipient: tuple[str, int | None],
    peer: tuple[str, int | None],
    match: Match,
    urgent: bool,
) -> bool:
    """知らせを1件積む。recipient・peer は (セッション, 作業)。同じ組がもうあれば積まずFalse。"""
    return bool(
        conn.execute(
            """
            INSERT OR IGNORE INTO session_notes (
                recipient_session_id, recipient_activity_id, peer_session_id, peer_activity_id,
                strength, kind, fingerprint, label, pair_key, urgent)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                *recipient, *peer, match.strength, match.kind, match.fingerprint[:600],
                match.label[:300], key, 1 if urgent else 0,
            ),
        ).rowcount
    )


def match_and_queue(session_id: str, urgent_fingerprints: frozenset[str] | set[str] = frozenset()) -> int:
    """そのセッションの目印を他の生きているセッションと突き合わせ、強い一致を知らせとして積む。

    urgent_fingerprints: いま書いたログに急ぎのタグがあったとき、そのログから抜いた
    error・resource の指紋（その目印での一致を急ぎにする）。

    急ぎの一致は相手宛てにも積む（誰が続けるかを2者で決めるには、両方が知っている必要がある）。
    急ぎでない一致は、突き合わせたセッション（後から来た方）にだけ積み、相手へは後からも積まない。

    新しく積むものが無ければ書き込みのトランザクションを開かない。

    Returns:
        新しく積んだ知らせの数（相手宛ての分を含む）。
    """
    queued: list[tuple[str, str | None]] = []  # (宛先, 宛先のランタイム)
    row: sqlite3.Row | None = None
    conn = _matcher_connection()
    try:
        row = _session_row(conn, session_id)
        if row is None or row["ended_at"] is not None:
            return 0
        activity_id = row["activity_id"]
        peers = peer_matching.match_peers(conn, self_session_id=session_id, self_activity_id=activity_id)
        _count_matches(row["harness"], peers)
        me = _party(conn, session_id, activity_id)
        candidates = [
            (peer, match, _party(conn, peer.session_id, peer.activity_id)) for peer in peers for match in peer.strong
        ]
        urgent_acts = peer_matching.urgent_activities(
            conn, {i for i in (activity_id, *(p.activity_id for p, _, _ in candidates)) if i is not None}
        )

        def wanted() -> Iterator[tuple[Peer, Match, bool, bool, bool]]:
            """まだ知らせていない一致と、(急ぎか, 自分宛てに積むか, 相手宛てに積むか)。"""
            for peer, match, other in candidates:
                urgent = (
                    activity_id in urgent_acts
                    or peer.activity_id in urgent_acts
                    or (match.kind in ("error", "resource") and match.fingerprint in urgent_fingerprints)
                )
                told = _told(conn, match)
                to_me = _already_told(told, match.kind, me, other)
                to_peer = _already_told(told, match.kind, other, me)
                if urgent:
                    to_self, to_other = not to_me, not to_peer
                else:
                    to_self, to_other = not (to_me or to_peer), False
                if to_self or to_other:
                    yield peer, match, urgent, to_self, to_other

        if next(wanted(), None) is None:
            if _counts_due():
                _flush_counts(conn)
                conn.commit()
            return 0
        # 別のプロセスのサーバーが同じ重なりを同時に積むことがあるので、書き込みのロックを取ってから見直す
        conn.execute("BEGIN IMMEDIATE")
        for peer, match, urgent, to_self, to_other in wanted():
            key = pair_key(activity_id, session_id, peer.activity_id, peer.session_id, match)
            if to_self and _insert_note(
                conn, key, (session_id, activity_id), (peer.session_id, peer.activity_id), match, urgent
            ):
                queued.append((session_id, row["harness"]))
            if to_other:
                back_key = pair_key(peer.activity_id, peer.session_id, activity_id, session_id, match)
                if back_key == key:  # 同じ作業にいる2つは作業で数えると鍵が同じになる
                    back_key = f"{key}|{_ref(None, peer.session_id)}"
                if _insert_note(
                    conn, back_key, (peer.session_id, peer.activity_id), (session_id, activity_id), match, urgent
                ):
                    queued.append((peer.session_id, peer.harness))
        for recipient_harness in {h for _, h in queued}:
            session_marks_service._bump(
                conn, recipient_harness, COUNTER_NOTES_QUEUED, sum(1 for _, h in queued if h == recipient_harness)
            )
        _flush_counts(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        session_marks_service.bump_counter(row["harness"] if row is not None else None, COUNTER_MATCH_FAILED)
        raise
    for recipient, _ in queued:
        _index.add(recipient)
    _maybe_cleanup()
    return len(queued)


def after_log_marks(session_id: str, texts: list[str], tags: list[str]) -> int:
    """ログから目印を書き、書けたら突き合わせる。ログに急ぎのタグがあれば、そのログの
    目印での一致を急ぎにする。

    Returns:
        新しく積んだ知らせの数。
    """
    from src.services import mark_extraction

    if not session_marks_service.add_log_marks(session_id, texts, tags):
        return 0
    urgent: frozenset[str] = frozenset()
    if any(peer_matching.is_urgent_tag(t) for t in tags):
        urgent = frozenset(m.fingerprint for m in mark_extraction.extract_marks(texts, tags))
    return match_and_queue(session_id, urgent)


# --- 届ける ----------------------------------------------------------------


def _who(harness: str | None, host: str | None) -> str:
    runtime = _HARNESS_NAMES.get(harness or "", harness)
    base = f"{runtime}のセッション" if runtime else "別のセッション"
    return f"{base}（{host}）" if host else base


def _what(match: Match) -> str:
    if match.kind == "file":
        return f"同じファイル{match.label}を変更中"
    if match.kind == "error":
        return f"同じエラー（{match.label[:60]}）に当たっている"
    if match.kind == "resource":
        return f"同じ外部リソース（{match.label}）を触っている"
    return "同じ作業にcheck_inしている"


# 急ぎの知らせの2行目。どちらが続けるかはセッション同士で決める
_URGENT_ACTIVE = (
    "どちらが対応を続けるかは相手のセッションと決める。get_sessionsで相手の行を見つけて直接話し"
    "（SendMessage）、使えない（相手がCodexなど）・届かないなら、その行の別名を宛先にしてboardのトピックで"
    "話して、決めたことをログに残す。"
    "人に聞くのは、方針や人の望みが要るときだけ。"
)
_URGENT_STOPPED = (
    "相手は止まっているので、残っている記録を読み、対応を引き取ることをログに残してから続ける。"
    "人に聞くのは、方針や人の望みが要るときだけ。"
)


def format_note(
    *,
    harness: str | None,
    host: str | None,
    activity_title: str | None,
    match: Match,
    idle_min: int | None,
    peer_active: bool,
    urgent: bool,
) -> str:
    """知らせの1件（1〜2行）。内部の識別子（番号・セッションID）は出さない。

    急ぎの2行目は、どちらが続けるかを相手のセッションと決めて残すことを促す。
    """
    head = "共有意識（急ぎ）" if urgent else "共有意識"
    where = f"「{activity_title}」で" if activity_title else ""
    if not peer_active:
        when = "さっきまで動いていた（今は止まっている）"
    elif idle_min is None:
        when = "最近動いた"
    elif idle_min == 0:
        when = "1分以内に動いた"
    else:
        when = f"{idle_min}分前に動いた"
    tail = "中身はその作業の記録へ。" if activity_title else ""
    text = f"{head}: {_who(harness, host)}が{where}{_what(match)}。{when}。{tail}"
    if urgent:
        text += "\n" + (_URGENT_ACTIVE if peer_active else _URGENT_STOPPED)
    return text


_PENDING_SQL = f"""
    SELECT n.id, n.kind, n.fingerprint, n.label, n.urgent, n.strength,
           s.harness, s.host, s.last_tool_call_at, s.last_checkin_at,
           CASE WHEN s.session_id IS NOT NULL AND {live_condition_sql('s')} THEN 1 ELSE 0 END AS peer_live,
           a.title AS activity_title
    FROM session_notes n
    LEFT JOIN sessions s ON s.session_id = n.peer_session_id
    LEFT JOIN activities a ON a.id = n.peer_activity_id
    WHERE n.recipient_session_id = ? AND n.delivered_at IS NULL AND n.capped_at IS NULL
    ORDER BY n.urgent DESC, n.id
"""


def _note_text(row: sqlite3.Row) -> dict:
    moved = session_roster_service._last_moved(row)
    match = Match(row["strength"], row["kind"], row["fingerprint"], row["label"])
    idle = peer_matching.minutes_since(moved)
    active = bool(row["peer_live"])
    return {
        "text": format_note(
            harness=row["harness"], host=row["host"], activity_title=row["activity_title"],
            match=match, idle_min=idle, peer_active=active, urgent=bool(row["urgent"]),
        ),
        "harness": row["harness"],
        "host": row["host"],
        "activity_title": row["activity_title"],
        "kind": row["kind"],
        "label": row["label"],
        "idle_min": idle,
        "peer_active": active,
        "urgent": bool(row["urgent"]),
    }


def deliver(session_id: str) -> list[dict]:
    """そのセッション宛ての未配達の知らせを、上限まで取り出して届けた印を付ける。

    1回に PER_RESPONSE_MAX 件、その日（UTC）届けた数と合わせて PER_DAY_MAX 件まで。
    日の上限に達したら残りは capped にする。急ぎは日の上限に関わらず届ける（先に並ぶ）。未配達が残らなければ集合から外す。

    Returns:
        届ける知らせ [{text, harness, host, activity_title, kind, label, idle_min, peer_active, urgent}]。
    """
    conn = get_connection(load_vec=False)
    harness = None
    try:
        conn.execute(
            "UPDATE session_notes SET capped_at = CURRENT_TIMESTAMP "
            "WHERE recipient_session_id = ? AND delivered_at IS NULL AND capped_at IS NULL "
            "AND created_at < datetime('now', ?)",
            (session_id, f"-{PENDING_STALE_HOURS} hours"),
        )
        pending = conn.execute(_PENDING_SQL, (session_id,)).fetchall()
        if not pending:
            conn.commit()
            _index.discard(session_id)
            return []
        delivered_today = conn.execute(
            "SELECT COUNT(*) FROM session_notes WHERE recipient_session_id = ? AND delivered_at >= ?",
            (session_id, _today()),
        ).fetchone()[0]
        # 急ぎが先に並ぶ（_PENDING_SQL）ので、先頭から取ればよい
        take = [
            r for i, r in enumerate(pending[:PER_RESPONSE_MAX]) if r["urgent"] or delivered_today + i < PER_DAY_MAX
        ]
        claimed: set[int] = set()
        if take:
            ids = [r["id"] for r in take]
            claimed = {
                r[0]
                for r in conn.execute(
                    f"UPDATE session_notes SET delivered_at = CURRENT_TIMESTAMP "
                    f"WHERE id IN ({','.join('?' * len(ids))}) AND delivered_at IS NULL "
                    f"AND capped_at IS NULL RETURNING id",
                    ids,
                )
            }
        rest = [r["id"] for r in pending[len(take):]]
        over = [r["id"] for r in pending[len(take):] if not r["urgent"]]
        if over and delivered_today + len(claimed) >= PER_DAY_MAX:
            conn.execute(
                f"UPDATE session_notes SET capped_at = CURRENT_TIMESTAMP "
                f"WHERE id IN ({','.join('?' * len(over))}) AND delivered_at IS NULL",
                over,
            )
            rest = [i for i in rest if i not in over]
        if claimed:
            harness_row = conn.execute(
                "SELECT harness FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            harness = harness_row["harness"] if harness_row else None
            session_marks_service._bump(conn, harness, COUNTER_NOTES_DELIVERED, len(claimed))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if not rest:
        _index.discard(session_id)
    return [_note_text(r) for r in take if r["id"] in claimed]


# --- 接続IDの無いリモート・接続IDの変わったリモート --------------------------------


def anon_notes_for_checkin(activity_id: int) -> list[dict]:
    """接続IDの無い呼び出し元のcheck_inに渡す知らせ（作業・日付ごとに1回だけ）。

    その作業にcheck_inしていたセッションの目印と、同じ作業への同時check_inで決まる
    強い一致を、最大 PER_RESPONSE_MAX 件。渡した分は宛先NULLの届けた行として残す
    （その日の2回目以降のcheck_inでは渡さない）。
    """
    day = _today()
    conn = get_connection(load_vec=False)
    try:
        exists = conn.execute(
            "SELECT 1 FROM session_notes WHERE pair_key = ?", (f"anon|a{int(activity_id)}|{day}|0",)
        ).fetchone()
        if exists:
            return []
        rows = peer_matching.activity_marks(conn, activity_id)
        self_marks = sorted({(k, fp, label) for _, k, fp, label in rows})
        by_peer = {
            sid: sorted({(k, fp, label) for other, k, fp, label in rows if other != sid})
            for sid in {r[0] for r in rows}
        }
        peers = peer_matching.match_peers(
            conn, self_session_id=None, self_activity_id=activity_id,
            self_marks=self_marks, marks_by_peer=by_peer,
        )
        candidates = [(p, m) for p in peers for m in p.strong]
        if not candidates:
            return []
        urgent_acts = peer_matching.urgent_activities(
            conn, {activity_id} | {p.activity_id for p, _ in candidates if p.activity_id is not None}
        )
        scored = sorted(
            candidates,
            key=lambda pm: (
                0 if (activity_id in urgent_acts or pm[0].activity_id in urgent_acts) else 1,
                _KIND_ORDER.get(pm[1].kind, 9),
                -(pm[0].moved_at.timestamp() if pm[0].moved_at else 0.0),
                pm[1].label,
            ),
        )[:PER_RESPONSE_MAX]
        conn.execute("BEGIN IMMEDIATE")
        delivered: list[dict] = []
        for i, (peer, match) in enumerate(scored):
            urgent = activity_id in urgent_acts or peer.activity_id in urgent_acts
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO session_notes (
                    recipient_session_id, recipient_activity_id, peer_session_id, peer_activity_id,
                    strength, kind, fingerprint, label, pair_key, urgent, delivered_at)
                VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (
                    activity_id, peer.session_id, peer.activity_id, match.strength, match.kind,
                    match.fingerprint[:600], match.label[:300], f"anon|a{int(activity_id)}|{day}|{i}",
                    1 if urgent else 0,
                ),
            )
            if not cur.rowcount:
                # 同じ日に別のcheck_inが先に渡した
                conn.rollback()
                return []
            delivered.append(
                {
                    "text": format_note(
                        harness=peer.harness, host=peer.host, activity_title=peer.activity_title,
                        match=match, idle_min=peer_matching.minutes_since(peer.moved_at),
                        peer_active=True, urgent=urgent,
                    ),
                    "harness": peer.harness,
                    "host": peer.host,
                    "activity_title": peer.activity_title,
                    "kind": match.kind,
                    "label": match.label,
                    "idle_min": peer_matching.minutes_since(peer.moved_at),
                    "peer_active": True,
                    "urgent": urgent,
                }
            )
        _count_matches(None, peers)
        _flush_counts(conn)
        session_marks_service._bump(conn, None, COUNTER_NOTES_QUEUED, len(delivered))
        session_marks_service._bump(conn, None, COUNTER_NOTES_DELIVERED, len(delivered))
        conn.commit()
        return delivered
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def takeover_remote_notes(session_id: str, activity_id: int) -> int:
    """同じ作業にcheck_inした新しいリモートの行（接続IDの変わった行）へ、期限切れの
    リモートの行の未配達の知らせを引き継ぐ。

    相手（peer）がその新しい行自身の知らせは引き継がない（自分のことを知らされるため）。

    Returns:
        引き継いだ数。
    """
    conn = get_connection(load_vec=False)
    try:
        moved = conn.execute(
            f"""
            UPDATE session_notes SET recipient_session_id = ?
            WHERE delivered_at IS NULL AND capped_at IS NULL AND recipient_activity_id = ?
              AND recipient_session_id != ? AND peer_session_id != ?
              AND recipient_session_id IN (
                  SELECT s.session_id FROM sessions s
                  WHERE s.id_kind = 'ephemeral' AND NOT ({live_condition_sql('s')}))
            """,
            (session_id, activity_id, session_id, session_id),
        ).rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if moved:
        _index.add(session_id)
    return moved


def takeover_expired_remote_notes() -> int:
    """期限切れになったリモートの行の未配達の知らせを、同じ作業にcheck_inしている生きた
    リモートの行（同じランタイム・同じ機械。最後にcheck_inした行）へ引き継ぐ。

    つなぎ直した直後の check_in の時点では古い行はまだ1時間生きて見えるため、
    on_checkin の引き継ぎでは拾えない。古い行が期限切れになった後の掃除のついでに呼ぶ。

    Returns:
        引き継いだ数。
    """
    new_owner = f"""
        SELECT s2.session_id FROM sessions s2
        WHERE s2.id_kind = 'ephemeral' AND {live_condition_sql('s2')}
          AND s2.last_checkin_activity_id = session_notes.recipient_activity_id
          AND s2.session_id != session_notes.recipient_session_id
          AND s2.session_id != session_notes.peer_session_id
          AND s2.harness IS old.harness AND s2.host IS old.host
        ORDER BY s2.last_checkin_at DESC LIMIT 1
    """
    conn = get_connection(load_vec=False)
    try:
        rows = conn.execute(
            f"""
            UPDATE session_notes SET recipient_session_id = (
                SELECT ({new_owner}) FROM sessions old
                WHERE old.session_id = session_notes.recipient_session_id)
            WHERE delivered_at IS NULL AND capped_at IS NULL AND recipient_activity_id IS NOT NULL
              AND EXISTS (
                  SELECT 1 FROM sessions old
                  WHERE old.session_id = session_notes.recipient_session_id
                    AND old.id_kind = 'ephemeral' AND NOT ({live_condition_sql('old')})
                    AND ({new_owner}) IS NOT NULL)
            RETURNING recipient_session_id
            """
        ).fetchall()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    for r in rows:
        _index.add(r[0])
    return len(rows)


def on_checkin(session_id: str) -> None:
    """check_inの後の別スレッドの仕事: リモートの引き継ぎと突き合わせ。"""
    conn = get_connection(load_vec=False)
    try:
        row = conn.execute(
            "SELECT id_kind, last_checkin_activity_id AS activity_id FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is not None and row["activity_id"] is not None and row["id_kind"] == "ephemeral":
        takeover_remote_notes(session_id, row["activity_id"])
    match_and_queue(session_id)


# --- 掃除 ------------------------------------------------------------------

_cleanup_lock = threading.Lock()
_last_cleanup: float | None = None


def cleanup_old_notes(retention_days: int = NOTE_RETENTION_DAYS) -> int:
    """retention_days より前に積んだ知らせを消す（同じ組の知らせは、消えた後なら積み直せる）。"""
    conn = get_connection(load_vec=False)
    try:
        removed = conn.execute(
            "DELETE FROM session_notes WHERE created_at < datetime('now', ?)",
            (f"-{int(retention_days)} days",),
        ).rowcount
        conn.commit()
        return removed
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _maybe_cleanup() -> None:
    global _last_cleanup
    now = time.monotonic()
    with _cleanup_lock:
        if _last_cleanup is not None and now - _last_cleanup < CLEANUP_INTERVAL_SEC:
            return
        _last_cleanup = now
    try:
        cleanup_old_notes()
    except Exception:
        logger.warning("session notes cleanup failed", exc_info=True)
