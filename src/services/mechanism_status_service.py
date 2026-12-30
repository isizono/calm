"""CALMの仕組みごとの状態と、手入れする物を組み立てる。

聞かれたとき（get_mechanism_status）と、作業を開いた応答・新着を返すとき
（middleware/mechanism_notice_middleware.py）に、その場でDBを読んで組む。時刻で回る処理は持たない。

数は、機能のためにもう残している記録からだけ出す。検索など機能の記録が無い仕組みは、
利用の記録（CALM_TELEMETRY）を入れた人だけ数える。数えていないものを0件と書かない。

0件は、外してよい理由にも壊れている証拠にもならない。訳を次のどれかに分けて返す。
- switched_off: 切ってある
- not_reachable: いまのつなぎ方では届かない
- no_occasion: 使う場面が来ていない
- not_counted: 数えていない
- unexplained: 使う場面はあったのに動いた跡が無い（壊れている疑い）
"""
from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from src import beta, config
from src.db import get_connection
from src.env_compat import env_get
from src.infra.session_identity import (
    HARNESS_CLAUDE_CODE,
    HARNESS_CODEX,
    get_caller_session_id,
    is_unidentified_http_caller,
)
from src.services import tidy_service
from src.services.feedback_rules import PENDING_STUMBLES_SQL, PROMOTE_AT

SWITCHED_OFF = "switched_off"
NOT_REACHABLE = "not_reachable"
NO_OCCASION = "no_occasion"
NOT_COUNTED = "not_counted"
UNEXPLAINED = "unexplained"

DEFAULT_DAYS = 30
MAX_DAYS = 180
# これより少ない回数では、外すか直すかを数で決めない
MIN_SAMPLE = 20
NOTICE_EVERY_DAYS = 7
# 自動で閉じた作業のうち、この割合以上が開き直されていたら、閉じ方の手入れを知らせる
REOPENED_SHARE = 0.3
# hookが動いた跡がこの日数無ければ、止まっている疑いとして知らせる
HOOK_SILENT_DAYS = 7
MAX_LESSONS = 50

OUTCOMES = ("stopped", "fixed", "unchanged", "unknown")

# つなぎ方
REMOTE = "remote"
HOOKLESS = "hookless"
LOCAL = "local"

_CONNECTION_LABELS = {
    REMOTE: "リモート接続（手元のhookは、このサーバーの記録に届かない）",
    HOOKLESS: "hookの無い接続",
    HARNESS_CLAUDE_CODE: "手元のClaude Code",
    HARNESS_CODEX: "手元のCodex",
    LOCAL: "手元の接続（種類は不明）",
}
_NO_HOOK_CONNECTIONS = ["リモート接続", "hookの無い接続"]


def _all(conn: sqlite3.Connection, sql: str, *params) -> list[sqlite3.Row]:
    return conn.execute(sql, params).fetchall()


def _one(conn: sqlite3.Connection, sql: str, *params):
    return conn.execute(sql, params).fetchone()[0]


# ---- つなぎ方と、動いた窓の種類 ----


def connection_kind(conn: sqlite3.Connection) -> str:
    from src.middleware import warning_middleware

    if not warning_middleware.HOOKS_CARRY_STOPS:
        return REMOTE
    if is_unidentified_http_caller():
        return HOOKLESS
    row = conn.execute(
        "SELECT harness FROM sessions WHERE session_id = ?", (get_caller_session_id(),)
    ).fetchone()
    return row[0] if row and row[0] in (HARNESS_CLAUDE_CODE, HARNESS_CODEX) else LOCAL


def _window_kinds(conn: sqlite3.Connection) -> dict[str, str]:
    """窓の識別子（起動器のもの・会話のものの両方）→ human / automatic。どちらとも言えない窓は載せない。"""
    kinds: dict[str, str] = {}
    for row in _all(conn, "SELECT session_id, cli_session_id, mode, last_human_prompt_at FROM sessions"):
        kind = "automatic" if row["mode"] == "headless" else "human" if row["last_human_prompt_at"] else None
        for key in (row["session_id"], row["cli_session_id"]):
            if key and kind and kinds.get(key) != "human":
                kinds[key] = kind
    return kinds


def _split_by_window(kinds: dict[str, str], sessions: list[tuple[str | None, int]]) -> dict[str, int]:
    split = {"human": 0, "automatic": 0, "unknown": 0}
    for session_id, count in sessions:
        parent, _, agent = (session_id or "").partition(":")
        split["automatic" if agent else kinds.get(parent, "unknown")] += count
    return split


# ---- 仕組みごとの数え方 ----


@dataclass
class Counts:
    """期間内に届いた数を窓ごとに持つ。used_* のNoneは、使われたかを残していないこと。"""

    # 期間内に届いたことは分かるが、回数を残していなければNone
    by_session: list[tuple[str | None, int]] | None
    total: int
    last_run_at: str | None
    used_recent: int | None = None
    used_total: int | None = None
    # 期間内に1件も無いときの、届くはずだった場面の数。数えられない仕組みは0
    occasions: int = 0
    # 0件の訳を、この仕組みの記録から直に決められるとき
    zero: tuple[str, str] | None = None
    extra: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Mechanism:
    name: str
    label: str
    # server: どのつなぎ方でも届く / hook: 手元のhookが要る / claude_code: 手元のClaude Codeだけ / hookless: hookの無い接続だけ
    path: str
    measure: Callable[[sqlite3.Connection, str], Counts] | None = None
    # (有効か, 入れ方・切り方)。切り替えが無ければNone
    switch: Callable[[sqlite3.Connection], tuple[bool, str]] | None = None
    # 利用の記録を入れた人だけ数える
    telemetry: bool = False
    automatic: bool = False


def _since(days: int) -> str:
    return f"-{days} days"


def _grouped(conn: sqlite3.Connection, table: str, session: str, at: str, since: str, where: str = "1") -> list:
    return [
        (r[0], r[1])
        for r in conn.execute(
            f"SELECT {session}, COUNT(*) FROM {table} WHERE {where} AND datetime({at}) >= datetime('now', ?) GROUP BY 1",
            (since,),
        )
    ]


def _count_since(conn: sqlite3.Connection, table: str, at: str, since: str, where: str = "1") -> int:
    return _one(
        conn, f"SELECT COUNT(*) FROM {table} WHERE {where} AND datetime({at}) >= datetime('now', ?)", since
    )


def _table_counts(
    table: str, session: str, at: str, *, where: str = "1", used: str | None = None
) -> Callable[[sqlite3.Connection, str], Counts]:
    """1行が1回にあたる表の数え方。usedは「使われた」時刻の列。"""

    def measure(conn: sqlite3.Connection, since: str) -> Counts:
        return Counts(
            by_session=_grouped(conn, table, session, at, since, where),
            total=_one(conn, f"SELECT COUNT(*) FROM {table} WHERE {where}"),
            last_run_at=_one(conn, f"SELECT MAX({at}) FROM {table} WHERE {where}"),
            used_recent=_count_since(conn, table, used, since, where) if used else None,
            used_total=_one(conn, f"SELECT COUNT({used}) FROM {table} WHERE {where}") if used else None,
        )

    return measure


def _hook_silent(conn: sqlite3.Connection, since: str) -> str | None:
    """手元のClaude Codeの窓に発話があったのに、教訓を配るhookが動いた跡が無いときの説明。

    このhookは発話のたびに跡を残す。発話の時刻が台帳にある窓は、それが期間内のときだけ数える
    （発話の後の長い作業でツールだけが動いている窓を、hookが止まったと取り違えない）。
    発話の時刻が無い窓は、どのhookも動いていない疑いがあるので、ツールを使った時刻で数える。
    """
    if _count_since(conn, "feedback_output_cursor", "updated_at", since):
        return None
    if not _count_since(
        conn, "sessions", "COALESCE(last_human_prompt_at, last_tool_call_at)", since,
        f"harness = '{HARNESS_CLAUDE_CODE}' AND mode = 'interactive' AND last_tool_call_at IS NOT NULL",
    ):
        return None
    return (
        "手元のClaude Codeの窓は使われているのに、hookが動いた跡が無い。"
        "プラグインが入っていないか、hookが失敗している"
    )


# 教訓の、最後の手入れの後の配達の回数と結末。結末の決まらない分は不明
_SINCE_REVIEW_SQL = "(delivered_count - reviewed_delivered)"
_OUTCOMES_SQL = (
    "outcome_stopped AS stopped, outcome_fixed AS fixed, outcome_unchanged AS unchanged, "
    f"MAX({_SINCE_REVIEW_SQL} - outcome_stopped - outcome_fixed - outcome_unchanged, 0) AS unknown"
)


def _lessons(conn: sqlite3.Connection, since: str) -> Counts:
    """教訓は、いつ・どの窓に届いたかの履歴を持たない。期間内の回数は、0か「数えていない」のどちらかになる。"""
    rows = _all(
        conn,
        f"SELECT deleted_at, delivered_count, overridden_count, delivered_human, delivered_automatic, "
        f"{_SINCE_REVIEW_SQL} AS since_review, {_OUTCOMES_SQL} FROM feedback_entries",
    )
    live = [r for r in rows if r["deleted_at"] is None]
    outcomes = {name: sum(r[name] for r in live) for name in OUTCOMES}
    total = sum(r["delivered_count"] for r in rows)
    human, automatic = sum(r["delivered_human"] for r in rows), sum(r["delivered_automatic"] for r in rows)
    last = _one(conn, "SELECT MAX(last_delivered_at) FROM feedback_entries")
    zero = None
    if silent := _hook_silent(conn, since):
        zero = (UNEXPLAINED, silent)
    elif not live:
        zero = (NO_OCCASION, "教訓がまだ1件も無い")
    elif total and last is None:
        zero = (NOT_COUNTED, "届いた時刻を残し始めてから、まだ1件も配っていない（前の分は通算の回数だけ）")
    return Counts(
        by_session=None if _count_since(conn, "feedback_entries", "last_delivered_at", since) else [],
        total=total,
        last_run_at=last,
        used_total=outcomes["stopped"] + outcomes["fixed"],
        zero=zero,
        extra={
            "total_by": {"human": human, "automatic": automatic, "unknown": total - human - automatic},
            "since_review": sum(r["since_review"] for r in live),
            "outcomes": outcomes,
            "overridden_total": sum(r["overridden_count"] for r in rows),
            "enough_data": sum(r["since_review"] for r in live) >= MIN_SAMPLE,
        },
    )


def _remote_lessons(conn: sqlite3.Connection, since: str) -> Counts:
    """作業を開いた応答に添えた教訓の数。hookの配達とは別に、教訓ごとの通算と最後の時刻だけを持つ。"""
    return Counts(
        by_session=None if _count_since(conn, "feedback_entries", "last_attached_at", since) else [],
        total=_one(conn, "SELECT COALESCE(SUM(attached_count), 0) FROM feedback_entries"),
        last_run_at=_one(conn, "SELECT MAX(last_attached_at) FROM feedback_entries"),
        zero=None if _one(conn, "SELECT COUNT(*) FROM feedback_entries WHERE deleted_at IS NULL")
        else (NO_OCCASION, "教訓がまだ1件も無い"),
    )


def _close_answers(conn: sqlite3.Connection, since: str) -> Counts:
    counts = _table_counts("close_answers", "session_id", "created_at")(conn, since)
    answered = "outcome = 'answered'"
    counts.used_recent = _count_since(conn, "close_answers", "created_at", since, answered)
    counts.used_total = _one(conn, f"SELECT COUNT(*) FROM close_answers WHERE {answered}")
    return counts


def _feedback_switch(conn: sqlite3.Connection) -> tuple[bool, str]:
    row = conn.execute("SELECT mode FROM feedback_switch WHERE id = 1").fetchone()
    return row is not None and row[0] == "on", "DBのfeedback_switchのmode（on / off）"


def _skill_cards(conn: sqlite3.Connection, since: str) -> Counts:
    zero = None
    if not _one(conn, "SELECT COUNT(*) FROM skill_cards WHERE status = 'active'"):
        zero = (NO_OCCASION, "手順カードがまだ1枚も無い")
    elif not _count_since(conn, "skill_card_sessions", "updated_at", since) and _count_since(
        # カードのhookは、カードができた後の人の発話でだけ跡を残す
        conn, "sessions", "last_human_prompt_at", since,
        f"harness = '{HARNESS_CLAUDE_CODE}' AND mode = 'interactive' AND datetime(last_human_prompt_at) > "
        "(SELECT datetime(MIN(created_at)) FROM skill_cards WHERE status = 'active')",
    ):
        zero = (UNEXPLAINED, "カードができた後に人の発話があったのに、カードのhookが動いた跡が無い。窓の環境のCALM_BETAに無い疑い")
    return Counts(
        # 配達の行は30日で消えるので、それより長い期間を聞かれても30日分になる
        by_session=_grouped(conn, "skill_card_deliveries", "session_id", "created_at", since),
        total=_one(conn, "SELECT COALESCE(SUM(delivered_count + inlined_count), 0) FROM skill_cards"),
        last_run_at=_one(conn, "SELECT MAX(last_delivered_at) FROM skill_cards"),
        used_total=_one(conn, "SELECT COALESCE(SUM(opened_count), 0) FROM skill_cards"),
        zero=zero,
        # 本文ごと届けた分は開く必要が無いので、開かれた数と比べるときは除く
        extra={"inlined_total": _one(conn, "SELECT COALESCE(SUM(inlined_count), 0) FROM skill_cards")},
    )


def _skill_card_switch(conn: sqlite3.Connection) -> tuple[bool, str]:
    # hookは窓の環境を見るので、サーバーの環境に無くても、最近動いた跡があれば入っている
    ran = _count_since(conn, "skill_card_sessions", "updated_at", _since(HOOK_SILENT_DAYS)) > 0
    return beta.is_enabled("skill-cards") or ran, "CALM_BETA に skill-cards"


def _human_words_switch(conn: sqlite3.Connection) -> tuple[bool, str]:
    # 手順カードと同じく、控えるhookは窓の環境を見る
    ran = _count_since(conn, "human_words", "said_at", _since(HOOK_SILENT_DAYS)) > 0
    return beta.is_enabled("human-words") or ran, "CALM_BETA に human-words"


def _with_occasions(
    measure: Callable[[sqlite3.Connection, str], Counts], table: str, at: str, where: str
) -> Callable[[sqlite3.Connection, str], Counts]:
    """1件も無いときだけ、届くはずだった場面を数える。1日たっていない分は、まだ届く途中なので入れない。"""

    def counted(conn: sqlite3.Connection, since: str) -> Counts:
        counts = measure(conn, since)
        if not counts.by_session:
            counts.occasions = _count_since(
                conn, table, at, since, f"{where} AND datetime({at}) < datetime('now', '-1 day')"
            )
        return counts

    return counted


# 相手に届けるのは人の声の決定の警告だけ。相手の窓がその後に道具を使っていなければ、まだ届く場面が無い
_WARNING_DUE = (
    "role = 'partner' AND human_voice = 1 AND human_words IS NULL AND delivered_at IS NULL AND replied_at IS NULL "
    "AND missed_at IS NULL AND unreachable_reason IS NULL "
    "AND EXISTS (SELECT 1 FROM decisions d WHERE d.id = warnings.decision_id AND d.retracted_at IS NULL) "
    "AND EXISTS (SELECT 1 FROM sessions s WHERE s.last_checkin_activity_id = warnings.activity_id "
    "AND datetime(s.last_checkin_at) < datetime(warnings.created_at) "
    "AND datetime(s.last_tool_call_at) > datetime(warnings.created_at))"
)
# 答えは、止めていた作業を開いた窓に渡る。答えの後に誰も開いていなければ、まだ渡す場面が無い
_ANSWER_DUE = (
    "status = 'answered' AND triage IS NULL AND EXISTS (SELECT 1 FROM ask_blocks b "
    "JOIN sessions s ON s.last_checkin_activity_id = b.activity_id "
    "WHERE b.ask_id = asks.id AND s.mode = 'interactive' "
    "AND datetime(s.last_checkin_at) > datetime(asks.answered_at))"
)


def _beta(feature: str) -> Callable[[sqlite3.Connection], tuple[bool, str]]:
    return lambda _conn: (beta.is_enabled(feature), f"CALM_BETA に {feature}")


def _auto_close_switch(_conn: sqlite3.Connection) -> tuple[bool, str]:
    days = (config.ONEOFF_AUTOCLOSE_DAYS, config.STALE_AUTOCLOSE_DAYS, config.PROJECT_STALE_DAYS)
    return (
        any(d > 0 for d in days),
        "CALM_ONEOFF_AUTOCLOSE_DAYS・CALM_STALE_AUTOCLOSE_DAYS・CALM_PROJECT_STALE_DAYS（0で切る）",
    )


def _auto_close(conn: sqlite3.Connection, since: str) -> Counts:
    counts = _table_counts("activities", "NULL", "closed_at", where="closed_by = 'auto'")(conn, since)
    counts.extra = {
        "reopened": {
            "recent": _count_since(conn, "auto_closes", "reopened_at", since),
            "total": _one(conn, "SELECT COUNT(reopened_at) FROM auto_closes"),
            "closed_total": _one(conn, "SELECT COUNT(*) FROM auto_closes"),
        },
        "kept_domains_stalled": tidy_service.kept_domain_backlog(conn),
    }
    return counts


def _tidy(conn: sqlite3.Connection, since: str) -> Counts:
    counts = _table_counts("tidy_handouts", "session_id", "shown_at", used="done_at")(conn, since)
    counts.extra = {
        "outcomes": {
            r[0]: r[1]
            for r in _all(conn, "SELECT COALESCE(outcome, 'waiting'), COUNT(*) FROM tidy_handouts GROUP BY 1 ORDER BY 1")
        },
        "last_tidied_at": _one(
            conn,
            "SELECT MAX(at) FROM (SELECT MAX(done_at) AS at FROM tidy_handouts UNION ALL SELECT MAX(closed_at) FROM auto_closes)",
        ),
    }
    return counts


_INBOX_ASK = "kind = 'ask' AND origin = 'inbox'"

MECHANISMS: tuple[Mechanism, ...] = (
    Mechanism("lessons", "教訓の配達", "hook", _lessons, _feedback_switch),
    Mechanism(
        "remote-lessons", "起動器を通らない窓が作業を開いた応答に添える近い教訓", "hookless", _remote_lessons, _feedback_switch
    ),
    Mechanism("skill-cards", "手順カードの配達", "hook", _skill_cards, _skill_card_switch),
    Mechanism(
        # 控えの行は30日で消えるので、数は最大30日分。届いた数は、確かめの行か次の窓で見せた言葉
        "human-words", "記録に結ばれていない人の言葉の確かめ", "hook",
        _table_counts("human_words", "cli_session_id", "said_at",
                      where="(nudged_at IS NOT NULL OR shown_count > 0)", used="settled_at"),
        _human_words_switch,
    ),
    Mechanism(
        "warnings", "決定の食い違いの警告", "server",
        _with_occasions(
            _table_counts("warnings", "delivered_session_id", "delivered_at", where="delivered_at IS NOT NULL AND near_decision_id IS NULL",
                          used="replied_at"),
            "warnings", "created_at", _WARNING_DUE,
        ),
    ),
    Mechanism(
        "conflict-nudges", "食い違うと返したまま直していない窓への促し", "server",
        _table_counts("conflict_pairs", "nudged_session_id", "nudged_at", where="nudged_at IS NOT NULL"),
    ),
    Mechanism(
        "decision-relations", "書いた決定と近い決定の関係を選ばせる欄", "server",
        _table_counts("warnings", "delivered_session_id", "delivered_at",
                      where="delivered_at IS NOT NULL AND near_decision_id IS NOT NULL", used="replied_at"),
    ),
    Mechanism(
        "asks", "人への問い", "server",
        _table_counts("asks", "first_seen_session_id", "first_seen_at", where=_INBOX_ASK, used="answered_at"),
    ),
    Mechanism(
        "lost-asks", "受け箱に入らなかった問いを控えて返す", "server",
        _table_counts(
            "lost_asks", "session_id", "created_at", used="CASE WHEN settled_how = 'recorded' THEN settled_at END",
        ),
    ),
    Mechanism(
        "answer-handover", "人の答えを作業へ受け渡す", "server",
        _with_occasions(
            _table_counts("asks", "triaged_session_id", "triaged_at", where=f"{_INBOX_ASK} AND triaged_at IS NOT NULL"),
            "asks", "answered_at", f"{_INBOX_ASK} AND {_ANSWER_DUE}",
        ),
    ),
    Mechanism(
        "auto-close", "動きの無い作業の自動クローズ", "server",
        _auto_close, _auto_close_switch, automatic=True,
    ),
    Mechanism(
        "tidy", "溜まった片付けを開いた窓に1件渡す", "server", _tidy,
        lambda _conn: (config.TIDY, "CALM_TIDY（0で切る）"),
    ),
    Mechanism(
        "auto-bundle", "関係する作業の自動の束", "server",
        _table_counts("goals", "NULL", "created_at", where="handle GLOB 'auto-bundle-*'", used="judged_at"),
        lambda _conn: (config.AUTO_BUNDLE, "CALM_AUTO_BUNDLE（0で切る）"), automatic=True,
    ),
    Mechanism(
        "board-questions", "掲示板の問い", "server",
        _table_counts(
            "(SELECT q.session_id, l.created_at, q.closed_at FROM board_questions q "
            "JOIN discussion_logs l ON l.id = q.log_id)",
            "session_id", "created_at", used="closed_at",
        ),
    ),
    Mechanism(
        "board-replies", "掲示板の返事を問いの窓へ届ける", "server",
        _table_counts(
            "board_replies", "delivered_session_id", "delivered_at", where="delivered_session_id IS NOT NULL",
        ),
    ),
    Mechanism(
        "record-validity", "記録の終わりの日・前提の版の書き込み", "server",
        _table_counts("record_validity", "session_id", "created_at"),
    ),
    Mechanism("close-answers", "閉じるときに人の答えを残す欄", "hookless", _close_answers),
    Mechanism(
        "search", "検索", "server",
        _table_counts("search_telemetry", "caller_session_id", "timestamp"), telemetry=True,
    ),
    Mechanism(
        "related-records", "書き込みに添える近い記録", "server",
        _table_counts("injection_telemetry", "caller_session_id", "timestamp"), telemetry=True,
    ),
    Mechanism(
        "destination-candidates", "知らせる相手の候補", "server",
        _table_counts("destination_telemetry", "caller_session_id", "timestamp", where="candidate_count > 0"),
        telemetry=True,
    ),
    Mechanism(
        "precedents", "判例の引き当て", "server",
        _table_counts("precedent_telemetry", "NULL", "timestamp"), telemetry=True,
    ),
    Mechanism("new-records", "関連する話題の新着", "server"),
    Mechanism("rule-updates", "書き換わった決まりの知らせ", "server"),
    Mechanism("connection-limits", "つなぎ方で動かない働きの1行", "server"),
    Mechanism("preblock", "危ない書き方を実行前に止める", "hook"),
    Mechanism("past-answers", "人が前に答えた問いを出す前に止める", "hook"),
    Mechanism("answer-wake", "人の答えで待っている窓を起こす", "claude_code"),
    Mechanism(
        "unattended-pickup", "片づいていない答えを無人で記録する", "server",
        switch=lambda _conn: ((env_get("CALM_UNATTENDED_PICKUP") or "1") != "0", "CALM_UNATTENDED_PICKUP（0で切る）"),
        automatic=True,
    ),
    Mechanism("absent-ask", "返事の無い依頼を受け箱へ回す", "claude_code", switch=_beta("absent-ask"), automatic=True),
    Mechanism("idle-sweep", "手の空いた窓に記録の漏れを拾わせる", "claude_code", switch=_beta("idle-sweep"), automatic=True),
    Mechanism(
        "research-saves", "調べものの要点を途中で残す促し", "claude_code",
        _table_counts("research_runs", "cli_session_id", "nudged_at", where="nudged_at IS NOT NULL", used="saved_at"),
    ),
    Mechanism("improvement-notes", "改善案を残すよう添える一言", "server", switch=_beta("improvement-notes")),
)


# ---- 状態を返す ----


def _reaches(path: str, kind: str) -> bool:
    if path == "server":
        return True
    if path == "hookless":
        # リモートサーバーに起動器を通してつないだ窓（CALM_URL）には届かない
        return is_unidentified_http_caller()
    if path == "claude_code":
        return kind in (HARNESS_CLAUDE_CODE, LOCAL)
    return kind not in (REMOTE, HOOKLESS)


def _not_counted_on(mechanism: Mechanism) -> list[str]:
    """数に入っていないつなぎ方。"""
    if mechanism.path == "hook":
        return [*_NO_HOOK_CONNECTIONS]
    if mechanism.path == "claude_code":
        return [*_NO_HOOK_CONNECTIONS, "Codex"]
    if mechanism.path == "hookless":
        return ["起動器を通る接続（Claude Code・Codex）"]
    return []


def _describe(
    conn: sqlite3.Connection, mechanism: Mechanism, kind: str, windows: dict[str, str], since: str
) -> dict:
    enabled, switch = mechanism.switch(conn) if mechanism.switch else (True, None)
    reaches = _reaches(mechanism.path, kind)
    counting = mechanism.measure is not None and (not mechanism.telemetry or config.telemetry_enabled())
    entry: dict = {
        "name": mechanism.name,
        "label": mechanism.label,
        "enabled": enabled,
        **({"switch": switch} if switch else {}),
        "reaches_this_connection": reaches,
        "counting": counting,
    }
    counts = mechanism.measure(conn, since) if counting and mechanism.measure else None
    recent: int | None = 0
    if counts is None:
        zero = (NOT_COUNTED, (
            "利用の記録（CALM_TELEMETRY）を切っているので数えていない" if mechanism.telemetry
            else "動いた回数を残していない"
        ))
    else:
        entry["last_run_at"] = counts.last_run_at
        entry["delivered"] = {"recent": None, "total": counts.total}
        if counts.by_session is None:
            recent = None
        else:
            recent = sum(n for _, n in counts.by_session)
            entry["delivered"].update(recent=recent, recent_by=(
                {"human": 0, "automatic": recent, "unknown": 0} if mechanism.automatic
                else _split_by_window(windows, counts.by_session)
            ))
        entry["used"] = {"recent": counts.used_recent, "total": counts.used_total}
        entry["enough_data"] = (recent or 0) >= MIN_SAMPLE
        entry.update(counts.extra)
        zero = counts.zero or (
            (UNEXPLAINED, f"届くはずの場面が{counts.occasions}件あったのに、動いた跡が無い") if counts.occasions
            else (NOT_COUNTED, "利用の記録を入れてから、まだ1件も無い") if mechanism.telemetry and not counts.total
            else (NO_OCCASION, "この期間に使う場面が無かった")
        )
    if recent == 0:
        if not enabled:
            zero = (SWITCHED_OFF, f"切ってある（入れ方: {switch}）")
        elif not reaches:
            zero = (NOT_REACHABLE, f"{_CONNECTION_LABELS[kind]}には届かない")
        entry["zero_reason"], entry["detail"] = zero
    not_counted_on = _not_counted_on(mechanism)
    if not_counted_on:
        entry["not_counted_on"] = not_counted_on
    return entry


def _lesson_rows(conn: sqlite3.Connection, since: str, whole: dict) -> list[dict]:
    """教訓1件ごとの数。手入れの後の配達が多い順。"""
    rows = _all(
        conn,
        "SELECT name, strength, timing, delivered_count, overridden_count, last_delivered_at, "
        f"{_SINCE_REVIEW_SQL} AS since_review, overridden_count - reviewed_overridden AS overridden_since_review, "
        f"COALESCE(last_delivered_at >= datetime('now', ?), 0) AS ran, {_OUTCOMES_SQL} "
        "FROM feedback_entries WHERE deleted_at IS NULL ORDER BY since_review DESC, id LIMIT ?",
        since, MAX_LESSONS,
    )
    lessons = []
    for r in rows:
        lesson = {
            "name": r["name"], "strength": r["strength"], "timing": r["timing"],
            "last_delivered_at": r["last_delivered_at"],
            "delivered_total": r["delivered_count"], "overridden_total": r["overridden_count"],
            "since_review": {"delivered": r["since_review"], "overridden": r["overridden_since_review"]},
            "outcomes": {name: r[name] for name in OUTCOMES},
            "enough_data": r["since_review"] >= MIN_SAMPLE,
        }
        if not r["ran"]:
            if "zero_reason" in whole:
                lesson["zero_reason"] = whole["zero_reason"]
            elif r["delivered_count"] and r["last_delivered_at"] is None:
                lesson["zero_reason"] = NOT_COUNTED
            else:
                lesson["zero_reason"] = NO_OCCASION
        lessons.append(lesson)
    return lessons


def get_status(name: str | None = None, days: int = DEFAULT_DAYS) -> dict:
    if not 1 <= days <= MAX_DAYS:
        return {"error": {"code": "VALIDATION_ERROR", "message": f"days は1〜{MAX_DAYS}"}}
    chosen = [m for m in MECHANISMS if name in (None, m.name)]
    if not chosen:
        names = ", ".join(m.name for m in MECHANISMS)
        return {"error": {"code": "NOT_FOUND", "message": f"name '{name}' は無い。あるのは {names}"}}
    since = _since(days)
    try:
        with contextlib.closing(get_connection(load_vec=False)) as conn:
            kind = connection_kind(conn)
            windows = _window_kinds(conn)
            mechanisms = [_describe(conn, m, kind, windows, since) for m in chosen]
            result: dict = {
                "connection": {"kind": kind, "label": _CONNECTION_LABELS[kind]},
                "days": days,
                "telemetry": config.telemetry_enabled(),
                "mechanisms": mechanisms,
            }
            if name == "lessons":
                result["lessons"] = _lesson_rows(conn, since, mechanisms[0])
            result["upkeep"] = [{"what": u.what, "how": u.how} for u in upkeep(conn, kind)]
    except sqlite3.Error as e:
        return {"error": {"code": "DATABASE_ERROR", "message": str(e)}}
    result["note"] = (
        f"0件だけでは外さない。届いた数が{MIN_SAMPLE}回に満たない間は、外す判断に使わない。"
        "教訓は消さずに弱めて、また起きるかを見る"
    )
    return result


# ---- 手入れする物 ----


@dataclass(frozen=True)
class Upkeep:
    # 知らせた時刻を残すときの名前
    item: str
    what: str
    how: str


def upkeep(conn: sqlite3.Connection, kind: str) -> list[Upkeep]:
    """手入れする物。配達が0件というだけでは載せない。"""
    items: list[Upkeep] = []
    if kind in (HARNESS_CLAUDE_CODE, LOCAL) and _feedback_switch(conn)[0]:
        ran_before = _one(conn, "SELECT COUNT(*) FROM feedback_output_cursor")
        if ran_before and (silent := _hook_silent(conn, _since(HOOK_SILENT_DAYS))):
            items.append(Upkeep("hooks-silent", silent, "プラグインの入り方とhookのエラーを確かめて直す"))
    for r in _all(
        conn,
        "SELECT name, delivered_count - reviewed_delivered AS delivered, "
        "overridden_count - reviewed_overridden AS overridden FROM feedback_entries "
        "WHERE deleted_at IS NULL AND strength = 'block' AND delivered_count - reviewed_delivered >= ? "
        "AND (overridden_count - reviewed_overridden) * 2 > delivered_count - reviewed_delivered "
        "ORDER BY overridden DESC, id",
        MIN_SAMPLE,
    ):
        items.append(Upkeep(
            f"lesson-overridden:{r['name']}",
            f"止める教訓「{r['name']}」が、手入れの後{r['delivered']}回届いて{r['overridden']}回押し切られている",
            "write_feedback_entryで止める場面を絞る。絞っても多ければ、消さずに知らせるだけに弱めて"
            "また起きるかを見る（弱めてよいかは人に1件だけ聞く）。変えないと決めたら、わけをadd_feedback_noteに残す"
            "（残すまで毎週知らせる）",
        ))
    for r in _all(
        conn,
        f"SELECT e.name, {PENDING_STUMBLES_SQL} AS pending FROM feedback_entries e WHERE e.deleted_at IS NULL "
        "AND EXISTS (SELECT 1 FROM feedback_notes s WHERE s.entry_id = e.id AND s.kind = 'stumble' "
        "AND s.created_at < datetime('now', '-1 day') AND s.id > COALESCE((SELECT MAX(m.id) FROM feedback_notes m "
        "WHERE m.entry_id = e.id AND m.kind = 'note'), 0)) "
        f"AND {PENDING_STUMBLES_SQL} >= ? ORDER BY pending DESC, e.id",
        PROMOTE_AT,
    ):
        items.append(Upkeep(
            f"lesson-stumbles:{r['name']}",
            f"教訓「{r['name']}」があるのに{r['pending']}回また躓いていて、見直していない",
            "get_feedback_entriesでノートを読み、条件か本文を直して、結果をadd_feedback_noteに残す",
        ))
    if _skill_card_switch(conn)[0]:
        for r in _all(
            conn,
            "SELECT c.name, COUNT(d.id) AS n FROM skill_cards c JOIN skill_card_deliveries d ON d.card_id = c.id "
            "WHERE c.status = 'active' AND d.mode = 'pointer' AND d.created_at > c.updated_at "
            "AND (c.last_opened_at IS NULL OR c.last_opened_at < c.updated_at) "
            "GROUP BY c.id HAVING n >= ? ORDER BY n DESC, c.id",
            MIN_SAMPLE,
        ):
            items.append(Upkeep(
                f"card-unopened:{r['name']}",
                f"手順カード「{r['name']}」が、直してから{r['n']}回案内されて一度も開かれていない",
                "write_skill_cardで、出す場面か要約を直す",
            ))
    closed, reopened = conn.execute("SELECT COUNT(*), COUNT(reopened_at) FROM auto_closes").fetchone()
    if closed >= MIN_SAMPLE and reopened >= closed * REOPENED_SHARE:
        items.append(Upkeep(
            "auto-close-reopened",
            f"自動で閉じた作業{closed}件のうち{reopened}件が、後で開き直されている",
            "開き直された作業を見て、閉じるまでの日数（CALM_STALE_AUTOCLOSE_DAYSなど）を延ばすか、"
            "CALM_AUTOCLOSE_KEEP_DOMAINSに領域を足す案を、人に1件だけ聞く",
        ))
    return items


def take_notice(conn: sqlite3.Connection) -> str | None:
    """出す知らせの1行を取り、出した時刻を残す（commitは呼び出し側）。1週間に1行だけ、前に出していない物から。"""
    shown = {
        r["item"]: r["shown_at"]
        for r in _all(conn, "SELECT item, shown_at FROM mechanism_notices ORDER BY shown_at")
    }
    recent = f"-{NOTICE_EVERY_DAYS} days"
    if shown and _count_since(conn, "mechanism_notices", "shown_at", recent):
        return None
    items = upkeep(conn, connection_kind(conn))
    if not items:
        return None
    chosen = min(items, key=lambda u: shown.get(u.item, ""))
    # 同時に呼んだ窓のうち1つだけが取れるように、書き込みの中でもう一度確かめる
    taken = conn.execute(
        "INSERT INTO mechanism_notices (item) SELECT ? "
        "WHERE NOT EXISTS (SELECT 1 FROM mechanism_notices WHERE shown_at >= datetime('now', ?)) "
        "ON CONFLICT(item) DO UPDATE SET shown_at = CURRENT_TIMESTAMP",
        (chosen.item, recent),
    )
    if taken.rowcount != 1:
        return None
    more = f"（ほかに{len(items) - 1}件）" if len(items) > 1 else ""
    return (
        f"🔧 CALMの手入れ: {chosen.what}{more}。いまの作業の区切りで、この1件だけ手入れする: {chosen.how}。"
        "状況はget_mechanism_statusで見られる。この知らせは1週間に1回まで"
    )
