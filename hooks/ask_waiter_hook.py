"""Stop hook: check_in中の作業を止めているaskに回答が来たか、掲示板に自分あての投稿が
来たか、作業に宛てた食い違いの警告が来たら、このセッションを起こす。

ターンを終えたセッションが、check_in中の作業（完了していないもの）を止めている
askの回答を裏で待つ（asyncRewake）。回答が来たaskについて、この作業で最後に
ターンを終えた生きた待機が自分なら、引き取りの印を取って exit 2 で起こす
（hooks/ask_wake.py）。質問したセッションがもう閉じていても、同じ作業を続けて
いる窓が回答を拾える。

待つのは次のask（どれも通知希望のもの）:
- 待ち始めた後に回答・振り分けされたask（待ち始めた後に積まれたものも含む）
- 回答済みのまま振り分けされていないask（直近7日に回答されたもの）。質問した
  セッションが閉じていて誰も拾っていないものを、この窓が引き取る
check_in中の作業の下の作業（goalの条件で結んだ子・孫…）を止めているaskも、回答済みの
まま振り分けられていなければ待つ。こちらは止めている作業の窓と質問した窓に先を譲り、
どちらも引き取らなければ、近い段の統合の作業の窓から引き取る（ask_wake.decide_for_line_waiter）。
どの窓かが既に知らせた（引き取りの印がある）ものは待たない。回答・振り分けを
見てから1周おいて判定する（そのセッション自身がresolve_askで処理したなら、その間に
印が付く。hooks/ask_self_action_hook.py）。

check_in中の作業にもその下の作業にも関係ないaskは、回答からask_wake.IDLE_GRACE_SECONDS
（質問した窓か作業の線の窓が生きていればLINE_STUCK_SECONDS）たっても引き取りが無ければ、
最後にターンを終えた窓が引き取る（直近7日・仕組みを入れた後の回答）。引き取った窓が振り分けない
ままIDLE_RETURN_SECONDSたち、また待っているか閉じていれば、印を一度だけ戻して別の窓に回す。

掲示板は、自分が出した開いた問いへの返事と、自分の別名あての開いた問いを待つ。相手の窓が
もう生きていなければ、その問いが出た（宛先なら宛先が最後にcheck_inした）作業で最後に
ターンを終えた待機が引き取る。会話の記録の末尾4MBの同じ行に題と番号がもう出ている投稿と、
次の応答でもう届けた返事（src/services/board_delivery_service.py）では起きない。自分が出した問いが
返事を待つ期限を過ぎたときも、集まった分で決めて閉じるために同じ条件で1回起きる。

食い違いの警告（src/services/warning_service.py）は、人が決めた決定のもので、まだ誰も読んで
いなければ、この作業で最後にターンを終えた待機が起きる。1件の警告で起こすのは1回だけで、
起こした印はDBの警告の行に付ける（この待機がDBに書くのはこのときだけ）。人が数分以内に話しかけた
窓・待機を張った後に人が話しかけた窓（ターンの途中）は起こさない。ほかの用で起きる周では
取らず、起きた窓の次の呼び出しで届くのに任せる。

check_in中の作業が完了していなければ、止めているaskがまだ無くても待つ（後から
積まれたask・窓が閉じたときの自動askの回答も拾えるように）。check_in先は毎周
読み直す（同じStopで別のhookが書くので、待ち始めは前の値のことがある）。
次のStop（同じセッションの新しい待機）・セッションの終了で抜ける。サブエージェント・
無人実行・リモート接続では動かない。想定外の例外はすべて握って exit 0 にする。
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import sys
import time
import uuid
from collections.abc import Callable
from functools import cached_property
from pathlib import Path

import filelock

_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks import ask_wake
from hooks.hook_state import HookState
from hooks.remote_mode import is_remote_connection
from src.handling_table import amount
from src.harness import select_harness
from src.infra.lock_file import is_process_alive

WAIT_LIMIT_SECONDS = ask_wake.WAIT_LIMIT_SECONDS
PICKUP_DAYS = amount("pickup_days")
START_GRACE_SECONDS = 3
START_RETRIES = 5
TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024

_TEMPLATE = (
    "CALM: この作業を止めていたask {ids} に回答がありました。"
    "get_asks(ids=[{id_list}], status=null) で回答を読み、回答に沿って作業を続けてください。"
    "答えを決定として残すなら add_decisions の item に resolves=[goal_conditionsでstateがopenの条件id] "
    'と、人の答えなら ask（decided_by="human" と効く範囲の scope）'
    "を付けて記録すると、askも同じ書き込みで処理済みになります"
    "(結んだ条件が無いaskやメタaskは resolve_ask(action='triage', verdict='promote', ...))。"
    "残さないなら resolve_ask(action='triage', verdict='dismiss', dismiss_reason=...) で閉じてください"
    "（振り分け済みのものは読むだけでよい）。"
)


_LINE_TEMPLATE = (
    "CALM: この作業の下の作業を止めていたask {ids} に回答があってからしばらくたつが、質問した窓も"
    "その作業の窓も引き取っていないので、この窓で引き取ってください。get_asks(ids=[{id_list}], status=null) で回答を読み、"
    "続きをやるなら止めていた作業にcheck_inして回答に沿って進め、"
    "答えを決定に残すなら add_decisions の answers_asks で、残さないなら "
    "resolve_ask(action='triage', verdict='dismiss', dismiss_reason=...) で閉じてください"
    "（止めていた作業が閉じていれば、続ける作業へ update_activity(move_asks_to) で付け替えてから）。"
)


_IDLE_TEMPLATE = (
    "CALM: 回答から{minutes}分たっても、どの窓も引き取っていないask {ids} があります。"
    "この会話の作業と関係が無くても引き取ってください。手元の作業は大きく止めず、サブエージェントに任せて片づけます。"
    "get_asks(ids=[{id_list}], status=null) で回答と止めている作業を読み、回答に沿って進め、結果をCALMに書いてください。"
    "答えを決定に残すなら add_decisions の answers_asks で、残さないなら "
    "resolve_ask(action='triage', verdict='dismiss', dismiss_reason=...) で閉じます"
    "（止めていた作業が閉じていれば、続ける作業へ update_activity(move_asks_to) で付け替えてから）。"
    "人に知らせるのは、この窓では扱えない・失敗した・人の判断がまた要るときだけです。"
)


_BOARD_TEMPLATE = (
    "CALM: 掲示板に次の投稿があります。\n{posts}\n"
    'get_by_ids(items=[{{"type": "log", "id": 投稿のlog番号}}]) で読んでください。'
    "返事を受け入れるなら、受け入れを書くadd_logsか決定のadd_decisionsに closes_questions=[問いのlog番号] を付けて閉じる。"
    "自分宛ての問いには、add_logsの reply_to=問いのlog番号 で返してください。"
)


_BOARD_DUE_TEMPLATE = (
    "CALM: 掲示板に置いた問いが、返事を待つ期限を過ぎました。\n{questions}\n"
    "待ち続けずに、集まった返事（get_by_ids で読む）で決めてください。返事が無ければ自分の見立てで決めます。"
    "決めたことを書く add_decisions か add_logs に closes_questions=[問いのlog番号] を付けて閉じる。"
    "人にしか決められないなら add_ask で受け箱へ積む。掲示板の説明に別の締め方があれば、それに従ってください。"
)


def _connect(db_path: str) -> sqlite3.Connection | None:
    try:
        return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def _activity_status(db_path: str, activity_id: int) -> str | None:
    conn = _connect(db_path)
    if conn is None:
        return None
    try:
        row = conn.execute("SELECT status FROM activities WHERE id = ?", (activity_id,)).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _blocking_asks(
    db_path: str, activity_id: int, since: float, pickup_from: float
) -> list[tuple] | None:
    """(id, status, fresh) のリスト。開いているもの、直近に回答されたもの、振り分け済みの
    もの。通知希望のものだけ。freshは待ち始め（since）より後に回答されたか。"""
    conn = _connect(db_path)
    if conn is None:
        return None
    try:
        return conn.execute(
            f"""
            SELECT a.id, a.status,
                   COALESCE(a.answered_at >= datetime(?, 'unixepoch'), 0)
            FROM asks a
            JOIN ask_blocks b ON b.ask_id = a.id
            WHERE b.activity_id = ? AND a.notify_wanted = 1
              AND (a.status = 'open'
                   OR (a.status = 'answered'
                       AND a.answered_at >= datetime('now', '-{PICKUP_DAYS} days')
                       AND a.answered_at >= datetime(?, 'unixepoch'))
                   OR a.status IN ('promoted', 'dismissed'))
            ORDER BY a.id
            """,
            (int(since), activity_id, int(pickup_from)),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _line_asks(db_path: str, activity_id: int, pickup_from: float) -> list[tuple] | None:
    """check_in中の作業の下の作業（子・孫…）を止めている、回答済みのまま振り分けられて
    いないaskの (id, 回答からの秒数, 止めている作業のid一覧, 統合の作業の段, 質問した窓が生きているか)。
    check_in中の作業自身を止めているものは含めない（_blocking_asksが拾う）。
    通知希望のもので、直近PICKUP_DAYS日・仕組みを入れた後に回答されたものだけ。"""
    conn = _connect(db_path)
    if conn is None:
        return None
    try:
        from src.services import ask_handover_service

        below = ask_handover_service.get_descendant_activity_ids(conn, activity_id)
        if not below:
            return []
        marks = ",".join("?" * len(below))
        rows = conn.execute(
            f"""
            SELECT DISTINCT a.id,
                   CAST(strftime('%s', 'now') AS INTEGER) - CAST(strftime('%s', a.answered_at) AS INTEGER)
            FROM asks a
            JOIN ask_blocks b ON b.ask_id = a.id
            WHERE b.activity_id IN ({marks}) AND a.notify_wanted = 1
              AND a.status = 'answered' AND a.triage IS NULL
              AND a.answered_at >= datetime('now', '-{PICKUP_DAYS} days')
              AND a.answered_at >= datetime(?, 'unixepoch')
              AND a.id NOT IN (SELECT ask_id FROM ask_blocks WHERE activity_id = ?)
            ORDER BY a.id
            """,
            (*below, int(pickup_from), activity_id),
        ).fetchall()
        ids = [int(r[0]) for r in rows]
        if not ids:
            return []
        blocks_by_ask: dict[int, list[int]] = {i: [] for i in ids}
        for ask_id, act in conn.execute(
            f"SELECT ask_id, activity_id FROM ask_blocks WHERE ask_id IN ({','.join('?' * len(ids))})"
            " ORDER BY activity_id",
            ids,
        ).fetchall():
            blocks_by_ask[int(ask_id)].append(int(act))
        levels = ask_handover_service.get_ancestor_levels_by_ask(conn, blocks_by_ask)
        asked_alive = ask_handover_service.get_asks_with_live_requester(conn, ids)
        out = [
            (ask_id, float(age or 0), blocks_by_ask[int(ask_id)], levels[int(ask_id)], int(ask_id) in asked_alive)
            for ask_id, age in rows
        ]
        return out
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _idle_asks(db_path: str, pickup_from: float) -> list[int]:
    """回答からIDLE_GRACE_SECONDS以上たち、振り分けられていない通知希望のaskのid。
    質問した窓か、止めている作業の線の窓が生きているうちは、LINE_STUCK_SECONDSまで譲る
    （その窓がターンの途中だと、同じ回答を別の窓が並行して片づけ始めるため）。"""
    conn = _connect(db_path)
    if conn is None:
        return []
    try:
        from src.services import ask_handover_service

        rows = conn.execute(
            f"""
            SELECT id, answered_at <= datetime('now', '-{ask_wake.LINE_STUCK_SECONDS} seconds') FROM asks
            WHERE status = 'answered' AND triage IS NULL AND notify_wanted = 1
              AND answered_at >= datetime('now', '-{PICKUP_DAYS} days')
              AND answered_at >= datetime(?, 'unixepoch')
              AND answered_at <= datetime('now', '-{ask_wake.IDLE_GRACE_SECONDS} seconds')
            ORDER BY id
            """,
            (int(pickup_from),),
        ).fetchall()
        recent = [int(r[0]) for r in rows if not r[1]]
        unattended = ask_handover_service.get_orphaned_ask_ids(
            conn, ask_wake.IDLE_GRACE_SECONDS, ask_ids=recent
        )
        return [int(r[0]) for r in rows if r[1] or int(r[0]) in unattended]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _decide_idle(
    db_path: str, pickup_from: float, session_id: str, gen: str, now: float, state: HookState,
    *, exclude: set[int],
) -> list[int]:
    """誰も引き取らないaskのうち、この窓が引き取ると決まったもの（引き取りの印は取り済み）。"""
    ids = _idle_asks(db_path, pickup_from)
    if not ids:
        return []
    skipped = state.get_delivered_ask_ids() | exclude
    woke = []
    for ask_id in ids:
        if ask_id in skipped:
            continue
        try:
            if ask_wake.decide_for_idle_waiter(ask_id, session_id, gen, now):
                woke.append(ask_id)
        except Exception:  # noqa: BLE001
            # 1件の失敗で、先に引き取った分を起こさずに終わらせない
            continue
    return woke


def _return_unhandled(db_path: str, session_id: str, now: float) -> None:
    """作業に関係なく引き取られて、振り分けられないままのaskの印を戻す。戻すのは、
    引き取った窓がまた待っているとき（自分）か、その窓が閉じたと台帳で分かるとき。"""
    due = ask_wake.idle_claims_due(now)
    if not due:
        return
    conn = _connect(db_path)
    if conn is None:
        return
    try:
        from src.services import session_ledger_service

        waiting = {
            int(r[0])
            for r in conn.execute(
                f"SELECT id FROM asks WHERE id IN ({','.join('?' * len(due))})"
                " AND status = 'answered' AND triage IS NULL",
                [ask_id for ask_id, _ in due],
            ).fetchall()
        }
        returns = [
            (ask_id, owner)
            for ask_id, owner in due
            if ask_id in waiting
            and (owner == session_id or session_ledger_service.is_cli_session_gone(conn, owner))
        ]
    except sqlite3.Error:
        return
    finally:
        conn.close()
    for ask_id, _ in due:
        if ask_id not in waiting:
            ask_wake.forget_idle_claim(ask_id)
    for ask_id, owner in returns:
        ask_wake.return_claim(ask_id, owner)


class _BoardWindows:
    """掲示板の問いの宛先を突き止めるための台帳と別名の対応表。要るときだけ読む。
    別名は途中で変わるので、周回をまたいで持たない。"""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    @cached_property
    def ledger(self) -> dict[str, tuple]:
        """bridge id -> (会話id, 最後のcheck_in先)。古い順に並ぶ。"""
        return {
            r[0]: (r[1], r[2])
            for r in self._conn.execute(
                "SELECT session_id, cli_session_id, last_checkin_activity_id FROM sessions"
                " ORDER BY last_checkin_at"
            ).fetchall()
        }

    @cached_property
    def live_ids(self) -> set[str]:
        from src.services import ask_handover_service

        return {r[0] for r in ask_handover_service.live_session_rows(self._conn)}

    @cached_property
    def live_cli(self) -> set[str]:
        return {self.ledger[i][0] for i in self.live_ids if i in self.ledger} - {None}

    @cached_property
    def holders(self) -> dict[str, tuple]:
        """別名 -> (会話id, 別名を付けた作業)。対応表が読めなければ空。"""
        from src.services import session_registry_service

        try:
            registry = json.loads(session_registry_service.registry_path().read_text(encoding="utf-8"))
            return {
                e["alias"]: (cli, e.get("alias_activity_id"))
                for cli, e in registry["sessions"].items()
                if e.get("alias")
            }
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            return {}

    def asker_window(self, asker: str | None, asked_from: int | None) -> tuple[bool, int | None]:
        """問いを出した窓が生きているかと、問いが出た作業。"""
        alive = asker is not None and (
            asker in self.live_ids or self.ledger.get(asker, (None,))[0] in self.live_cli
        )
        return alive, asked_from

    def addressee_window(
        self, asked_to: str, cli_session_id: str, activity_id: int
    ) -> tuple[bool, bool, int | None]:
        """宛先の窓が、この窓か、生きているか、最後にcheck_inした作業。"""
        holder = self.holders.get(asked_to)
        if holder is None:
            from src.services import session_roster_service

            # 別名の対応表に載らない窓（Codexなど）は台帳で見る。生きていれば、次の呼び出しで本人に届く
            if session_roster_service.board_window(self._conn, asked_to) is not None:
                return False, True, None
            # 窓が消えた後の別名は対応表から掃除されるので、この作業から作られる別名かで見る
            from src.services import session_registry_service

            title = self._conn.execute("SELECT title FROM activities WHERE id = ?", (activity_id,)).fetchone()
            base = session_registry_service.derive_alias(title[0] if title else "", activity_id)
            derived = re.fullmatch(re.escape(base) + r"(@\w+)?(-\d+)?", asked_to)
            return False, False, activity_id if derived else None
        cli, alias_activity_id = holder
        if cli == cli_session_id:
            return True, True, None
        last = [a for c, a in self.ledger.values() if c == cli and a is not None]
        return False, cli in self.live_cli, last[-1] if last else alias_activity_id


def _own_ids(conn: sqlite3.Connection, cli_session_id: str) -> set[str]:
    """この窓の識別子。問いに残るのはbridge id、hookが受け取るのは会話id。再接続前のbridge idも自分のもの。"""
    return {cli_session_id} | {
        r[0]
        for r in conn.execute(
            "SELECT session_id FROM sessions WHERE cli_session_id = ?", (cli_session_id,)
        ).fetchall()
    }


def _board_posts(
    db_path: str, cli_session_id: str, activity_id: int, pickup_from: float,
    skip: Callable[[int], bool],
) -> list[dict]:
    """起こす候補の掲示板の投稿。開いた問いへの返事と、開いた問いのうち、この窓か、
    この作業で引き取るもの（相手の窓がもう生きていない）に当たるもの。skipが真の投稿は見ない。"""
    conn = _connect(db_path)
    if conn is None:
        return []
    try:
        from src.services.board_service import ASKED_NOBODY, OPEN_QUESTION_SQL

        window = (
            f"p.retracted_at IS NULL AND p.created_at >= datetime('now', '-{PICKUP_DAYS} days')"
            " AND p.created_at >= datetime(?, 'unixepoch')"
        )
        rows = conn.execute(
            f"""
            SELECT p.id, p.title, q.log_id, ql.title, q.session_id, q.activity_id, q.asked_to, 1, r.session_id
              FROM board_replies r
              JOIN board_questions q ON q.log_id = r.question_log_id
              JOIN discussion_logs p ON p.id = r.log_id
              JOIN discussion_logs ql ON ql.id = q.log_id
             WHERE {OPEN_QUESTION_SQL} AND {window} AND r.delivered_session_id IS NULL
            UNION ALL
            SELECT p.id, p.title, q.log_id, p.title, q.session_id, q.activity_id, q.asked_to, 0, NULL
              FROM board_questions q
              JOIN discussion_logs p ON p.id = q.log_id
             WHERE {OPEN_QUESTION_SQL} AND {window}
             ORDER BY 1
            """,
            (int(pickup_from), int(pickup_from)),
        ).fetchall()
        rows = [r for r in rows if not skip(r[0])]
        if not rows:
            return []
        mine = _own_ids(conn, cli_session_id)
        # 返事は自分の問いかこの作業で出た問いへのもの、問いは他の窓が誰かに宛てたもの
        relevant = []
        for row in rows:
            asker, asked_from, asked_to, is_reply, author = row[4:]
            if author in mine:
                continue
            if is_reply:
                if asker in mine or asked_from == activity_id:
                    relevant.append(row)
            elif asker not in mine and asked_to != ASKED_NOBODY:
                relevant.append(row)

        windows = _BoardWindows(conn)
        posts = []
        for post_id, post_title, q_id, q_title, asker, asked_from, asked_to, is_reply, _ in relevant:
            if is_reply:
                direct = asker in mine
                alive, home = (True, None) if direct else windows.asker_window(asker, asked_from)
            else:
                direct, alive, home = windows.addressee_window(asked_to, cli_session_id, activity_id)
            if direct or (not alive and home == activity_id):
                posts.append(
                    {"id": post_id, "title": post_title, "question_id": q_id,
                     "question_title": q_title, "is_reply": bool(is_reply), "direct": direct}
                )
        return posts
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _overdue_questions(
    db_path: str, cli_session_id: str, activity_id: int, stopped_at: float, now: float
) -> list[dict]:
    """返事を待つ期限を過ぎ、まだ誰にも知らせていない開いた問いのうち、この窓が出したものと、
    この作業から出て、出した窓がもう生きていないもの。急がない用なので、人と話している窓は起こさない
    （次の呼び出しの応答で届く）。"""
    conn = _connect(db_path)
    if conn is None:
        return []
    try:
        from src.services import warning_service
        from src.services.board_service import OPEN_QUESTION_SQL, REPLY_IDS_SQL

        rows = conn.execute(
            f"""
            SELECT q.log_id, ql.title, q.session_id, q.activity_id, {REPLY_IDS_SQL}
              FROM board_questions q
              JOIN discussion_logs ql ON ql.id = q.log_id
             WHERE q.reply_by <= datetime('now') AND q.reply_by >= datetime('now', '-{PICKUP_DAYS} days')
               AND q.reply_by_told_at IS NULL AND {OPEN_QUESTION_SQL}
             ORDER BY q.log_id
            """
        ).fetchall()
        if not rows or warning_service.human_is_here(conn, cli_session_id, stopped_at, now):
            return []
        mine = _own_ids(conn, cli_session_id)
        windows = _BoardWindows(conn)
        out = []
        for q_id, title, asker, asked_from, reply_ids in rows:
            direct = asker in mine
            if direct or (asked_from == activity_id and not windows.asker_window(asker, asked_from)[0]):
                out.append({"id": q_id, "title": title, "direct": direct, "reply_ids": reply_ids})
        return out
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _decide_overdue(
    db_path: str, activity_id: int, session_id: str, gen: str, now: float, stopped_at: float
) -> list[str]:
    """この窓が起きると決まった、期限を過ぎた問いの知らせ（引き取りの印は取り済み）。"""
    woke = []
    for q in _overdue_questions(db_path, session_id, activity_id, stopped_at, now):
        try:
            if not q["direct"]:
                live = ask_wake.live_waiters([activity_id], now)
                if not live or (live[0]["session_id"], live[0]["gen"]) != (session_id, gen):
                    continue
            if ask_wake.claim(q["id"], session_id, "board_due"):
                suffix = "" if q["direct"] else "（問いを出した窓がもう無いので、同じ作業のこの窓が引き取る）"
                replies = f"返事: log {q['reply_ids'].replace(',', '、')}" if q["reply_ids"] else "返事は無い"
                woke.append(f"- 問い(log {q['id']})「{q['title']}」{suffix} {replies}")
        except Exception:  # noqa: BLE001
            continue
    return woke


def _in_transcript(path: str | None, post_id: int, title: str) -> bool:
    """投稿を会話でもう見ているか（記録の末尾の、同じ行に題と番号の両方がある）。
    読めなければFalse（起こす側に倒す）。"""
    if not path or not title:
        return False
    # 会話の記録はJSONで、道具の結果はその中のJSON文字列なので、2重のエスケープまで見る
    forms = {title}
    for _ in range(2):
        forms |= {json.dumps(f, ensure_ascii=a)[1:-1] for f in forms for a in (True, False)}
    number = re.compile(rf"(?<!\d){int(post_id)}(?!\d)")
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - TRANSCRIPT_TAIL_BYTES))
            tail = f.read().decode("utf-8", errors="replace")
    except OSError:
        return False
    return any(any(f in line for f in forms) and number.search(line) for line in tail.split("\n"))


def _decide_board(
    db_path: str,
    activity_id: int,
    pickup_from: float,
    session_id: str,
    gen: str,
    now: float,
    transcript_path: str | None,
    *,
    seen: set[int],
    read: set[int],
) -> list[str]:
    """この窓が起きると決まった掲示板の投稿の知らせ（引き取りの印は取り済み）。"""
    woke = []

    def _done(post_id: int) -> bool:
        return post_id in read or ask_wake.is_claimed(post_id, "board")

    for post in _board_posts(db_path, session_id, activity_id, pickup_from, _done):
        post_id = post["id"]
        # 1周おく。自分の投稿や読んだ投稿が会話の記録に書かれるのを待つ
        if post_id not in seen:
            seen.add(post_id)
            continue
        try:
            if not post["direct"]:
                live = ask_wake.live_waiters([activity_id], now)
                if not live or (live[0]["session_id"], live[0]["gen"]) != (session_id, gen):
                    continue
            if _in_transcript(transcript_path, post_id, post["title"]):
                read.add(post_id)
                # 残さないと、誰も読んでいない返事として記録役に渡る
                ask_wake.mark_read(post_id)
                continue
            if post["is_reply"]:
                line = (
                    f"- 問い(log {post['question_id']})「{post['question_title']}」への返事"
                    f"(log {post_id})「{post['title']}」"
                )
            else:
                line = f"- あなた宛ての問い(log {post_id})「{post['title']}」"
            if not post["direct"]:
                line += "（相手の窓がもう無いので、同じ作業のこの窓が引き取る）"
            if ask_wake.claim(post_id, session_id, "board"):
                woke.append(line)
        except Exception:  # noqa: BLE001
            continue
    return woke


def _take_warnings(
    db_path: str, activity_id: int, pickup_from: float, session_id: str, gen: str, now: float,
    stopped_at: float, *, seen: set[int],
) -> str | None:
    """この窓が起きると決まった食い違いの警告の知らせ（起こした印は付け済み）。無ければNone。"""
    from src.services import warning_service

    conn = _connect(db_path)
    if conn is None:
        return None
    try:
        ids = warning_service.wakeable_ids(conn, session_id, activity_id, pickup_from)
        if not ids or warning_service.human_is_here(conn, session_id, stopped_at, now):
            return None
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    # 1周おく。同じ作業で動いている窓が、次の道具で先に受け取るのを待つ
    fresh = set(ids) - seen
    seen |= fresh
    if fresh:
        return None
    live = ask_wake.live_waiters([activity_id], now)
    if not live or (live[0]["session_id"], live[0]["gen"]) != (session_id, gen):
        return None

    from src.db import get_connection

    # 印を書けなければ例外のまま抜け、次の周でやり直す
    with contextlib.closing(get_connection(load_vec=False)) as rw:
        items = warning_service.take_for_wake(rw, session_id, activity_id, pickup_from)
        text = warning_service.render_wake(items) if items else None
        rw.commit()
    return text


def _blocks_of(db_path: str, ask_id: int) -> list[int]:
    conn = _connect(db_path)
    if conn is None:
        return []
    try:
        return ask_wake.ask_blocks(conn, ask_id)
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _read_int_env(name: str) -> int | None:
    raw = os.environ.get(name)
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def _candidates(rows: list[tuple], seen_open: set[int], done: set[int]) -> list[int]:
    out = []
    for ask_id, status, fresh in rows:
        if ask_id in done:
            continue
        if status == "answered" or (
            status in ("promoted", "dismissed") and (ask_id in seen_open or fresh)
        ):
            out.append(ask_id)
    return out


def _decide_line(
    db_path: str,
    activity_id: int,
    pickup_from: float,
    session_id: str,
    gen: str,
    now: float,
    state: HookState,
    *,
    exclude: set[int],
    covered: set[int],
) -> list[int]:
    """下の作業のaskのうち、この窓が引き取ると決まったもの（引き取りの印は取り済み）。"""
    rows = _line_asks(db_path, activity_id, pickup_from)
    if not rows:
        return []
    covered.update(r[0] for r in rows)
    skipped = state.get_delivered_ask_ids()
    woke = []
    for ask_id, age, blocks, levels, asker_alive in rows:
        if ask_id in exclude or ask_id in skipped or ask_wake.is_claimed(ask_id):
            continue
        try:
            verdict = ask_wake.decide_for_line_waiter(
                ask_id, blocks, levels, session_id, gen, now, age, asker_alive=asker_alive
            )
        except Exception:  # noqa: BLE001
            continue
        if verdict == "wake":
            woke.append(ask_id)
    return woke


def _register(activity_id: int, session_id: str, gen: str, stopped_at: float) -> None:
    """名簿に載る。ロックが取れなくても待機は続ける（次の周の生存の印で載り直す）。"""
    try:
        ask_wake.register_waiter(activity_id, session_id, gen, stopped_at)
    except filelock.Timeout:
        pass


def wait_for_answers(
    session_id: str, activity_id: int, gen: str, db_path: str, *, sleep, now,
    transcript_path: str | None = None,
) -> int:
    state = HookState(session_id)
    claude_pid = _read_int_env("CLAUDE_PID")
    start = now()
    stopped_at = start
    seen_open: set[int] = set()
    # 回答・振り分けを見た周。1周おいてから判定する
    resolved_seen: set[int] = set()
    pickup_from = ask_wake.pickup_since(start)
    # 下の作業のaskを拾うのは、それを始めてから回答されたものだけ（入れた直後に過去の
    # 回答でまとめて起きないため）
    line_pickup_from = ask_wake.pickup_since(start, kind="line")
    board_pickup_from = ask_wake.pickup_since(start, kind="board")
    idle_pickup_from = ask_wake.pickup_since(start, kind="idle")
    warning_pickup_from = ask_wake.pickup_since(start, kind="warning")
    warning_seen: set[int] = set()
    board_seen: set[int] = set()
    board_read: set[int] = set()
    _register(activity_id, session_id, gen, start)
    try:
        while True:
            if state.get_ask_waiter_gen() != gen:
                return 0
            if claude_pid is not None and not is_process_alive(claude_pid):
                return 0
            t = now()
            current = state.get_checked_in_activity()
            # 同じStopでcheck_in先が書き換わった（またはこのターンで別の作業へ移った）。
            # 移った先の状態が読めない周（DBのロック等）は、移らずに次の周で読み直す
            moved_status = (
                _activity_status(db_path, current)
                if current is not None and current != activity_id
                else None
            )
            if moved_status == "completed":
                return 0
            if current is not None and moved_status is not None:
                ask_wake.unregister_waiter(activity_id, session_id, gen)
                activity_id = current
                _register(activity_id, session_id, gen, stopped_at)
                seen_open.clear()
                resolved_seen.clear()
            if not ask_wake.beat(activity_id, session_id, gen, t, stopped_at):
                return 0
            rows = _blocking_asks(db_path, activity_id, start, pickup_from)
            woke, line_woke = [], []
            # この窓の作業とその下の作業のask。下の2つの拾い方に任せる
            covered = {ask_id for ask_id, _, _ in rows or []}
            if rows is not None:
                seen_open |= {ask_id for ask_id, status, _ in rows if status == "open"}
                skipped = state.get_delivered_ask_ids()
                for ask_id in _candidates(rows, seen_open, skipped):
                    if ask_wake.is_claimed(ask_id):
                        continue
                    if ask_id not in resolved_seen:
                        resolved_seen.add(ask_id)
                        continue
                    try:
                        blocks = _blocks_of(db_path, ask_id) or [activity_id]
                        verdict = ask_wake.decide_for_waiter(ask_id, blocks, session_id, gen, t)
                    except Exception:  # noqa: BLE001
                        # 1件の失敗で、先に引き取った分を起こさずに終わらせない
                        continue
                    if verdict == "wake":
                        woke.append(ask_id)
                try:
                    line_woke = _decide_line(
                        db_path, activity_id, line_pickup_from, session_id, gen, t, state,
                        exclude=set(woke), covered=covered,
                    )
                except Exception:
                    # 下の作業の拾い上げで失敗しても、この作業自身のaskの待ち受けは続ける
                    line_woke = []
            idle_woke = []
            try:
                _return_unhandled(db_path, session_id, t)
                idle_woke = _decide_idle(
                    db_path, idle_pickup_from, session_id, gen, t, state, exclude=covered,
                )
            except Exception:  # noqa: BLE001
                # 関係ない作業の拾い上げで失敗しても、ほかの待ち受けは続ける
                pass
            try:
                board_woke = _decide_board(
                    db_path, activity_id, board_pickup_from, session_id, gen, t, transcript_path,
                    seen=board_seen, read=board_read,
                )
            except Exception:
                # 掲示板で失敗しても、askの待ち受けは続ける
                board_woke = []
            try:
                overdue_woke = _decide_overdue(db_path, activity_id, session_id, gen, t, stopped_at)
            except Exception:  # noqa: BLE001
                overdue_woke = []
            if woke or line_woke or idle_woke or board_woke or overdue_woke:
                # 引き取りの印はもう取った。知らせ済みの記録に失敗しても起きる
                # （起きないと、印だけ残って誰もこの回答で起きなくなる）
                ask_wake.mark_delivered_best_effort(state, woke + line_woke + idle_woke)
                parts = []
                if woke:
                    ids = "、".join(f"#{a}" for a in woke)
                    parts.append(_TEMPLATE.format(ids=ids, id_list=", ".join(str(a) for a in woke)))
                if line_woke:
                    ids = "、".join(f"#{a}" for a in line_woke)
                    parts.append(
                        _LINE_TEMPLATE.format(ids=ids, id_list=", ".join(str(a) for a in line_woke))
                    )
                if idle_woke:
                    ids = "、".join(f"#{a}" for a in idle_woke)
                    parts.append(
                        _IDLE_TEMPLATE.format(
                            minutes=ask_wake.IDLE_GRACE_SECONDS // 60,
                            ids=ids, id_list=", ".join(str(a) for a in idle_woke),
                        )
                    )
                if board_woke:
                    parts.append(_BOARD_TEMPLATE.format(posts="\n".join(board_woke)))
                if overdue_woke:
                    parts.append(_BOARD_DUE_TEMPLATE.format(questions="\n".join(overdue_woke)))
                sys.stderr.write("\n".join(parts) + "\n")
                return 2
            try:
                warning_text = _take_warnings(
                    db_path, activity_id, warning_pickup_from, session_id, gen, t, stopped_at,
                    seen=warning_seen,
                )
            except Exception:  # noqa: BLE001
                # 警告で失敗しても、ほかの待ち受けは続ける
                warning_text = None
            if warning_text:
                sys.stderr.write(warning_text + "\n")
                return 2
            if t - start > WAIT_LIMIT_SECONDS:
                return 0
            sleep(ask_wake.POLL_INTERVAL_SECONDS)
    finally:
        ask_wake.unregister_waiter(activity_id, session_id, gen)


def main(*, sleep=time.sleep, now=time.time) -> int:
    try:
        if os.environ.get("HOOK_STATE_DIR"):
            HookState.BASE_DIR = Path(os.environ["HOOK_STATE_DIR"])

        data = select_harness(hook_event_name="Stop").read_hook_input()
        session_id = data.get("session_id")
        if not session_id or data.get("agent_type"):
            return 0
        if os.environ.get("CLAUDE_CODE_SESSION_ATTENDED") == "0":
            return 0

        state = HookState(session_id)
        # このStopより前に待っていた待機はここで降りる
        gen = uuid.uuid4().hex
        state.set_ask_waiter_gen(gen)
        if is_remote_connection():
            return 0

        activity_id = state.get_checked_in_activity()
        # 同じStopで別のhook（stop_hook）がcheck_in先を書くことがある（大きなtranscriptでは
        # 数秒かかる）ので、少しずつおいて読み直す
        for _ in range(START_RETRIES):
            if activity_id is not None:
                break
            sleep(START_GRACE_SECONDS)
            if state.get_ask_waiter_gen() != gen:
                return 0
            activity_id = state.get_checked_in_activity()
        if activity_id is None:
            return 0
        from src.db import get_db_path

        db_path = str(get_db_path())
        if _activity_status(db_path, activity_id) in (None, "completed"):
            return 0
        ask_wake.cleanup_claims(now())
        return wait_for_answers(
            session_id, activity_id, gen, db_path, sleep=sleep, now=now,
            transcript_path=data.get("transcript_path"),
        )
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
