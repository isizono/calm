"""セッション台帳(sessions テーブル)への読み書きサービス。

`sessions` テーブルは起動器(launcher)プロセスごとに1行を持つ台帳で、行は削除
しない。unregister・TTL失効・世代交代のいずれも `ended_at`/`ended_reason` を
立てるだけで残す(migrations/0078_add_sessions.sql参照)。
"""
from __future__ import annotations

import contextlib
import logging
import socket
import sqlite3
from pathlib import Path
from typing import Literal

from src.db import get_connection, get_db_path
from src.handling_table import amount
from src.infra.cli_session import read_cli_session
from src.infra.lock_file import is_process_alive
from src.infra.session_identity import resolve_cli_session

logger = logging.getLogger(__name__)

# heartbeatが届かないという推測で閉じた終了理由。同じsession_idのheartbeatが
# 届けば復活させる(register参照)。unregister・supersededは事実で閉じたので戻さない。
_REVIVABLE_REASONS = frozenset({"stale_on_startup", "ttl"})

# heartbeatもツール呼び出しもこの秒数無い行は動いていないとみなす（生きている判定の窓・
# close_idle_sessionsでttlとして閉じる境目）。heartbeatを送らない接続（リモート）は
# ツールを呼ばない間も生きているため、launcherの心拍のTTLより長くとる。
IDLE_TIMEOUT_SEC = amount("window_idle_minutes") * 60


def last_active_sql(alias: str = "") -> str:
    """最後に動いた時刻の式: heartbeatと最後のツール呼び出しの新しい方（どちらも無ければ空文字）。

    列はどちらもCURRENT_TIMESTAMPの形式なので文字列の大小で比べられる。
    """
    p = f"{alias}." if alias else ""
    return f"MAX(COALESCE({p}last_heartbeat_at, ''), COALESCE({p}last_tool_call_at, ''))"


def live_condition_sql(alias: str = "") -> str:
    """生きている行の条件（終わっておらず、最後に動いてからIDLE_TIMEOUT_SEC以内）。"""
    p = f"{alias}." if alias else ""
    return (
        f"{p}ended_at IS NULL AND {last_active_sql(alias)} "
        f">= datetime('now', '-{IDLE_TIMEOUT_SEC} seconds')"
    )


def register(
    session_id: str,
    *,
    id_kind: Literal["bridge", "ephemeral"],
    harness: str | None,
    host: str | None,
    mode: Literal["interactive", "headless"],
) -> None:
    """起動器プロセスをセッション台帳へ登録する(heartbeat再送も同じ経路を通る)。

    同一harness・同一cli_session_idを持つ終了していない別行があれば、新しい
    行を立てる前にended_reason='superseded'で閉じる(世代交代)。閉じる処理と
    upsertは同一トランザクションで行う。順序を誤ると部分一意索引
    (idx_sessions_cli_live、(harness, cli_session_id)の複合)違反になる。
    一意性をharnessでも区切るのは、会話識別子の番号体系がharnessごとに
    異なり、異なるharness間で同じcli_session_id値が偶然一致しても別の会話
    として扱う必要があるため。

    既にended済みの行はupsertで復活させない(`ON CONFLICT DO UPDATE ... WHERE
    ended_at IS NULL` によりno-op)。復活を許すと、supersededで閉じた旧世代の
    行に遅延したheartbeatが届いた際、新世代の生存行とcli_session_idが重複して
    部分一意索引違反になる。

    例外は、生死を推測で閉じた行(stale_on_startup・ttl)。どちらも「heartbeatが
    一定時間届かなかった」という推測で閉じたもので、同じsession_idのheartbeatが
    届いた時点で生きていたと分かるため復活させる。生死が判定できない間は死と
    扱い、生存の申告が届いたら生に戻す。ttlで閉じた後に同じ会話識別子の
    別行が生存行として立っている場合は、そちらが新しい世代(ttlの後に登録
    された)なので復活させず、閉じたままにする。

    resolve_cli_session() は解決不能な状況を推定せずNoneを返す(fail-close)
    設計のため、一度解決できた会話識別子が後続のheartbeatで一時的に解決失敗
    することがありうる。その場合は直前に保持していた解決済みの値を維持する
    (同一launcherプロセスの会話識別子が別物に変わることは無いため)。

    session_id自身の行が既にended済みの場合(supersededで閉じられた旧世代への
    遅延heartbeat等)は、他行を閉じる処理そのものを行わない。行うと、既に
    死んでいるはずの旧世代からの遅延heartbeatが、同じcli_session_idを持つ
    現行世代の生存行を誤ってsupersededで閉じてしまう。

    この判定に使うSELECTは書き込みと同一トランザクションでBEGIN IMMEDIATEに
    より書き込みロックを先取りする。デフォルトのDEFERREDトランザクション
    (sqlite3モジュールはSELECT単体ではBEGINを発行しない)のままだと、
    SELECTと後続UPDATE/INSERTの間に別接続の書き込みが割り込みうる。割り込むと
    「session_id自身が既にended済みか」の判定が古いスナップショットのまま
    書き込みが実行され、他接続が新たに確立した現行世代の生存行を誤って
    supersededで閉じてしまう(TOCTOU)。
    """
    entry = resolve_cli_session(session_id)

    conn = get_connection(load_vec=False)
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT cli_session_id, cli_pid, cwd, cli_resolve_status, ended_at, ended_reason "
            "FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        ended_reason = (
            existing["ended_reason"]
            if existing is not None and existing["ended_at"] is not None
            else None
        )

        if entry is not None and entry.get("cli_session_id") is not None:
            cli_session_id = entry.get("cli_session_id")
            cli_pid = entry.get("cli_pid")
            cwd = entry.get("cwd")
            cli_resolve_status = "resolved"
        elif entry is not None:
            # resolve_cli_session()はCLIセッションファイルが見つかっても、
            # 中身にsessionIdフィールドが無ければcli_session_id=Noneのまま
            # 辞書を返すことがある(read_cli_session参照)。この場合
            # 会話識別子としては使えないため、'resolved'を名乗らない。
            cli_session_id = None
            cli_pid = entry.get("cli_pid")
            cwd = entry.get("cwd")
            cli_resolve_status = "stale"
        elif existing is not None and existing["cli_session_id"] is not None:
            cli_session_id = existing["cli_session_id"]
            cli_pid = existing["cli_pid"]
            cwd = existing["cwd"]
            cli_resolve_status = existing["cli_resolve_status"]
        else:
            cli_session_id = None
            cli_pid = None
            cwd = None
            cli_resolve_status = "not_found"

        # 推測で閉じた行(stale_on_startup・ttl)は、同じsession_idのheartbeatが
        # 届いた時点で生きていたと分かるため復活させる(下のON CONFLICT参照)。
        # ttlの行は、閉じている間に同じ会話識別子の新しい世代が立っていれば
        # そちらを生かし、この行は閉じたままにする。
        revive = ended_reason in _REVIVABLE_REASONS
        if revive and cli_session_id is None and existing is not None and existing["cli_session_id"] is not None:
            # 今回は会話識別子を解決できなかった(stale)。戻す行の識別子は既知の値の
            # ままにし、下の「新しい世代が生きているか」もその値で見る
            cli_session_id = existing["cli_session_id"]
        if revive and ended_reason == "ttl" and cli_session_id is not None:
            newer_live = conn.execute(
                "SELECT 1 FROM sessions WHERE cli_session_id = ? AND harness IS ? "
                "AND session_id != ? AND ended_at IS NULL",
                (cli_session_id, harness, session_id),
            ).fetchone()
            revive = newer_live is None
        already_ended = ended_reason is not None and not revive

        if cli_session_id is not None and not already_ended:
            # 世代交代: 新しい行を立てる前に、同じharness・同じ会話識別子を
            # 持つ終了していない別行を閉じる。この順序を逆にすると部分一意
            # 索引違反になる。harnessも条件に含めるのは、索引が
            # (harness, cli_session_id)の複合になったため(harness IS ?は
            # NULL同士を一致させるSQLの標準的な比較方法)。
            conn.execute(
                """
                UPDATE sessions
                SET ended_at = CURRENT_TIMESTAMP, ended_reason = 'superseded'
                WHERE cli_session_id = ? AND harness IS ? AND session_id != ? AND ended_at IS NULL
                """,
                (cli_session_id, harness, session_id),
            )

        conn.execute(
            """
            INSERT INTO sessions (
                session_id, id_kind, harness, host, cwd,
                cli_session_id, cli_pid, cli_resolve_status, mode,
                last_heartbeat_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(session_id) DO UPDATE SET
                id_kind = excluded.id_kind,
                harness = excluded.harness,
                host = excluded.host,
                cwd = excluded.cwd,
                cli_session_id = excluded.cli_session_id,
                cli_pid = excluded.cli_pid,
                cli_resolve_status = excluded.cli_resolve_status,
                mode = excluded.mode,
                last_heartbeat_at = excluded.last_heartbeat_at,
                ended_at = NULL,
                ended_reason = NULL
            WHERE ended_at IS NULL OR ? = 1
            """,
            (
                session_id, id_kind, harness, host, cwd, cli_session_id, cli_pid,
                cli_resolve_status, mode, 1 if revive else 0,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def mark_ended(session_id: str, reason: Literal["unregister", "ttl", "stale_on_startup"]) -> None:
    """session_idの行をended状態にする。

    既にended済みの行、または存在しないsession_idはno-op(冪等)。
    """
    conn = get_connection(load_vec=False)
    try:
        conn.execute(
            """
            UPDATE sessions
            SET ended_at = CURRENT_TIMESTAMP, ended_reason = ?
            WHERE session_id = ? AND ended_at IS NULL
            """,
            (reason, session_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _count_unanswered_safely(session_id, expired=reason != "unregister")


def _count_unanswered_safely(session_id: str, *, expired: bool) -> None:
    try:
        with contextlib.closing(get_connection(load_vec=False)) as conn:
            count_on_close(conn, session_id, expired=expired)
            conn.commit()
    except Exception:
        logger.warning("count unanswered warnings on session close failed", exc_info=True)


def count_on_close(conn: sqlite3.Connection, session_id: str, *, expired: bool) -> None:
    """閉じた窓が返さなかった警告を数える（commit は呼び出し元）。expired は心拍の期限で閉じたこと。同じ作業にほかの生きた窓がいれば、作業宛ての分はその窓に残す。

    殺された窓の行は心拍の期限まで ended_at が空のまま残る。ended_at だけで見ると、その行のせいで
    作業宛ての分を数えずに飛ばすので、心拍の期限と、同じマシンの行ならCLIのプロセスが生きているかも見る。
    """
    from src.services import warning_service
    from src.services.ask_handover_service import live_session_rows

    row = conn.execute("SELECT last_checkin_activity_id FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    activity_id = row[0] if row else None
    if activity_id is not None:
        live = {r[0] for r in live_session_rows(conn) if r[1] == activity_id and r[0] != session_id}
        if any(not _cli_dead_here(pid, host) for sid, pid, host in conn.execute(
            "SELECT session_id, cli_pid, host FROM sessions WHERE last_checkin_activity_id = ? AND ended_at IS NULL",
            (activity_id,),
        ) if sid in live):
            activity_id = None
    warning_service.count_unanswered(conn, [session_id], activity_id, closing=True, expired=expired)


def _cli_dead_here(cli_pid: int | None, host: str | None) -> bool:
    """このマシンの行で、CLIのプロセスがもう無いと分かるか。別のマシンの行や pid の無い行は分からないので False。"""
    return isinstance(cli_pid, int) and host == socket.gethostname() and not is_process_alive(cli_pid)


def is_cli_session_gone(conn, cli_session_id: str) -> bool:
    """この会話の窓がもう無いと台帳で分かるか。台帳に行が無ければ分からないのでFalse。

    列は位置で読む（hookの読み取り専用接続から呼ぶ）。
    """
    from src.services.ask_handover_service import live_session_rows

    rows = conn.execute(
        "SELECT session_id, cli_pid, host FROM sessions WHERE cli_session_id = ?", (cli_session_id,)
    ).fetchall()
    if not rows:
        return False
    live = {r[0] for r in live_session_rows(conn)}
    return not any(sid in live and not _cli_dead_here(pid, host) for sid, pid, host in rows)


def close_stale_sessions(liveness_timeout_sec: float) -> int:
    """前のサーバープロセスの時代から`ended_at`が空のまま残っている行を閉じる。

    サーバー起動直後はこのプロセスのSessionManagerが持つin-memoryのliveness
    reaperがまだ何も監視していない（register()されたheartbeatの記録がゼロ）
    ため、以前のサーバープロセスが生きていた間にliveness TTLを超えて
    heartbeatが途絶していた行（＝旧サーバーのreaperが処理しきれないうちに
    サーバー自体が終了したもの）は、新サーバーが自発的に拾わない限り
    `ended_at IS NULL`のまま永久に残る。liveness reaperが本来使う判定基準
    （`last_heartbeat_at`がTTLを超えて更新されていない）をサーバー起動時点に
    1回だけ適用し、同じ経路で閉じる。

    `liveness_timeout_sec<=0`（liveness reaper自体が無効化されている設定）の
    場合は何もしない（「stale」の定義自体が存在しないため）。

    まだ生きていて、たまたまheartbeatがTTLを超えて途絶した直後の行も対象に
    なりうる。この場合も、以後そのlauncherからheartbeat（register()）が届いた
    時点で行は復活する（ended_at/ended_reasonがNULLに戻る）。ツール呼び出し
    （touch_tool_calls）でも同じく復活する。

    heartbeatを送らない接続（リモートの行）は最後のツール呼び出しで見る。
    IDLE_TIMEOUT_SEC以内にツールを呼んでいれば閉じない。

    Returns:
        閉じた行数。
    """
    if liveness_timeout_sec <= 0:
        return 0

    conn = get_connection(load_vec=False)
    try:
        cursor = conn.execute(
            """
            UPDATE sessions
            SET ended_at = CURRENT_TIMESTAMP, ended_reason = 'stale_on_startup'
            WHERE ended_at IS NULL
              AND (last_heartbeat_at IS NULL OR last_heartbeat_at < datetime('now', ?))
              AND (last_tool_call_at IS NULL OR last_tool_call_at < datetime('now', ?))
            """,
            (f"-{liveness_timeout_sec} seconds", f"-{IDLE_TIMEOUT_SEC} seconds"),
        )
        conn.commit()
        return cursor.rowcount
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# 作業に入った時刻はミリ秒まで残す（同じ秒に入った窓の順も決める）
_NOW_MS_SQL = "strftime('%Y-%m-%d %H:%M:%f', 'now')"


def _entered_at_sql(activity_id: str) -> str:
    """check_in先がactivity_idになる行の、その作業に入った時刻の式（UPDATEの中で古い値を読む）。

    同じ作業への入り直しでは進めない。つなぎ直しで替わった行は、同じ会話の前の行が最後に
    いた作業が同じなら、その時刻を引き継ぐ。
    """
    return f"""CASE
        WHEN sessions.last_checkin_activity_id IS {activity_id}
        THEN COALESCE(sessions.activity_entered_at, sessions.last_checkin_at, {_NOW_MS_SQL})
        WHEN sessions.last_checkin_activity_id IS NULL
        THEN COALESCE((
            SELECT CASE WHEN prev.last_checkin_activity_id = {activity_id}
                        THEN COALESCE(prev.activity_entered_at, prev.last_checkin_at) END
            FROM sessions AS prev
            WHERE prev.cli_session_id = sessions.cli_session_id AND prev.harness IS sessions.harness
              AND prev.session_id != sessions.session_id AND prev.last_checkin_at IS NOT NULL
            ORDER BY prev.last_checkin_at DESC LIMIT 1), {_NOW_MS_SQL})
        ELSE {_NOW_MS_SQL} END"""


def moved_activity_since(session_id: str | None, sent_at: float) -> bool:
    """この窓が、sent_at（epoch秒）より後に別の作業へ移ったか。同じ作業への入り直しは数えない。"""
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        return conn.execute(
            "SELECT 1 FROM sessions WHERE session_id = ? "
            "AND COALESCE(activity_entered_at, last_checkin_at) > strftime('%Y-%m-%d %H:%M:%f', ?, 'unixepoch')",
            (session_id, sent_at),
        ).fetchone() is not None


def repair_alive_sessions(activity_ids: list[int]) -> int:
    """activity_idsに最後にいた窓のうち、台帳では終わり扱いだがプロセスは生きているものを直す。

    CALMとのつなぎが切れた・心拍が途絶えた窓は、人と話し続けていても台帳から消える。この
    マシンの行で、CLIのプロセスが生きていて会話識別子も同じなら、生きていると確かめたことに
    なるので、終わりの印を外して今の時刻を心拍に書く。同じ会話の別の行がもう生きていれば
    （つなぎ直し）その行を残し、作業がまだ無いときだけ引き継がせる。

    Returns:
        直した行数。
    """
    if not activity_ids:
        return 0
    marks = ",".join("?" * len(activity_ids))
    conn = get_connection(load_vec=False)
    try:
        # 同じ会話の行のうち、最後にcheck_inした行だけを見る（前にいた作業へ戻さない）
        rows = conn.execute(
            f"""
            SELECT s.session_id, s.harness, s.cli_session_id, s.cli_pid, s.last_checkin_activity_id AS activity_id,
                   s.last_checkin_at, s.activity_entered_at
            FROM sessions s
            WHERE s.last_checkin_activity_id IN ({marks}) AND s.ended_at IS NOT NULL
              AND s.host = ? AND s.cli_session_id IS NOT NULL AND s.cli_pid IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM sessions o
                  WHERE o.cli_session_id = s.cli_session_id AND o.harness IS s.harness AND o.session_id != s.session_id
                    AND (o.last_checkin_at, o.session_id) > (s.last_checkin_at, s.session_id))
            """,
            (*activity_ids, socket.gethostname()),
        ).fetchall()
        alive = []
        for row in rows:
            session = read_cli_session(row["cli_pid"])
            if session is not None and session["cli_session_id"] == row["cli_session_id"]:
                alive.append(row)
        if not alive:
            return 0
        conn.execute("BEGIN IMMEDIATE")
        repaired = 0
        for row in alive:
            live = conn.execute(
                "SELECT session_id, last_checkin_activity_id FROM sessions "
                "WHERE cli_session_id = ? AND harness IS ? AND ended_at IS NULL",
                (row["cli_session_id"], row["harness"]),
            ).fetchone()
            if live is None:
                cursor = conn.execute(
                    "UPDATE sessions SET ended_at = NULL, ended_reason = NULL, last_heartbeat_at = CURRENT_TIMESTAMP "
                    "WHERE session_id = ? AND ended_at IS NOT NULL",
                    (row["session_id"],),
                )
            elif live["last_checkin_activity_id"] is None:
                cursor = conn.execute(
                    "UPDATE sessions SET last_checkin_activity_id = ?, last_checkin_at = ?, activity_entered_at = ? "
                    "WHERE session_id = ? AND last_checkin_activity_id IS NULL",
                    (row["activity_id"], row["last_checkin_at"], row["activity_entered_at"], live["session_id"]),
                )
            else:
                continue
            repaired += cursor.rowcount
        conn.commit()
        return repaired
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def record_checkin(
    session_id: str | None,
    activity_id: int,
    *,
    id_kind: Literal["bridge", "ephemeral"] | None = None,
) -> None:
    """check_in時にlast_checkin_activity_id/last_checkin_at/activity_entered_atを書く。

    session_idがNoneなら何もしない。対応する行が無いとき、id_kindが分かれば
    （台帳に載せる呼び出し元なら）その場で行を作る。ツール呼び出しによる行の作成
    （touch_tool_calls）は応答の外で遅れて走るため、最初の呼び出しがcheck_inだと
    まだ行が無いことがある。id_kindがNoneなら従来どおり何もしない。
    """
    if session_id is None:
        return
    conn = get_connection(load_vec=False)
    try:
        if id_kind is None:
            conn.execute(
                f"""
                UPDATE sessions
                SET last_checkin_activity_id = :activity, last_checkin_at = CURRENT_TIMESTAMP,
                    activity_entered_at = {_entered_at_sql(':activity')}
                WHERE session_id = :session
                """,
                {"activity": activity_id, "session": session_id},
            )
        else:
            conn.execute(
                f"""
                INSERT INTO sessions (
                    session_id, id_kind, mode, last_tool_call_at,
                    last_checkin_activity_id, last_checkin_at, activity_entered_at
                ) VALUES (?, ?, 'interactive', CURRENT_TIMESTAMP, ?, CURRENT_TIMESTAMP, {_NOW_MS_SQL})
                ON CONFLICT(session_id) DO UPDATE SET
                    last_checkin_activity_id = excluded.last_checkin_activity_id,
                    last_checkin_at = excluded.last_checkin_at,
                    activity_entered_at = {_entered_at_sql('excluded.last_checkin_activity_id')}
                """,
                (session_id, id_kind, activity_id),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def touch_tool_calls(entries: list[tuple[str, Literal["bridge", "ephemeral"]]]) -> None:
    """ツールを呼んだセッションの last_tool_call_at を今にする（まとめて1トランザクション）。

    行が無ければ作る（harness・host・cwdはNULLのまま。launcherの登録が後から来れば
    register()が埋める）。推測で閉じた行(ttl・stale_on_startup)は生き返らせる。
    ただし同じharness・同じ会話識別子の別の行が生きているなら、そちらが新しい世代
    なので閉じたままにする（部分一意索引 idx_sessions_cli_live を破らないため）。
    unregister・supersededで閉じた行は戻さず、何も書かない。

    サブエージェントの呼び出しは親の識別子で呼ばれる（別行を作らない）。
    """
    if not entries:
        return
    conn = get_connection(load_vec=False)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(
            """
            INSERT INTO sessions (session_id, id_kind, mode, last_tool_call_at)
            VALUES (?, ?, 'interactive', CURRENT_TIMESTAMP)
            ON CONFLICT(session_id) DO UPDATE SET
                last_tool_call_at = excluded.last_tool_call_at,
                ended_at = NULL,
                ended_reason = NULL
            WHERE sessions.ended_at IS NULL
               OR (sessions.ended_reason IN ('ttl', 'stale_on_startup')
                   AND (sessions.cli_session_id IS NULL OR NOT EXISTS (
                       SELECT 1 FROM sessions AS other
                       WHERE other.cli_session_id = sessions.cli_session_id
                         AND other.harness IS sessions.harness
                         AND other.session_id != sessions.session_id
                         AND other.ended_at IS NULL)))
            """,
            entries,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def close_idle_sessions(idle_timeout_sec: float = IDLE_TIMEOUT_SEC) -> int:
    """heartbeatもツール呼び出しもidle_timeout_sec無い、終わっていない行をttlで閉じる。

    launcher由来の行はSessionManagerのliveness reaperがheartbeatの途絶で閉じるが、
    heartbeatを送らない接続（リモート・別の機械のlauncher）の行は誰も閉じないため、
    ツール呼び出しの書き込みのついでに低頻度で走らせる。閉じた行も、同じ識別子で
    ツールを呼ぶかheartbeatが届けば生き返る。

    Returns:
        閉じた行数。
    """
    conn = get_connection(load_vec=False)
    try:
        cursor = conn.execute(
            f"""
            UPDATE sessions
            SET ended_at = CURRENT_TIMESTAMP, ended_reason = 'ttl'
            WHERE ended_at IS NULL AND {last_active_sql()} < datetime('now', ?)
            RETURNING session_id
            """,
            (f"-{idle_timeout_sec} seconds",),
        )
        closed = [row["session_id"] for row in cursor.fetchall()]
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    for session_id in closed:
        _count_unanswered_safely(session_id, expired=True)
    return len(closed)


# 台帳に残す人の発話の本文の上限（字）。止める指示として別の窓に見せる分だけあればよい
_HUMAN_PROMPT_LIMIT = 2000


def _update_hook_ledger(sql: str, params: tuple) -> None:
    """hookから台帳を書く。DBのファイルが無ければ作らずに抜け、台帳の表・列がまだ無ければ黙って抜ける。

    入れたばかりでサーバーがまだDBを作っていないとき、hookが空のファイルを作ると、その後の
    初期化が空のファイルを相手にすることになるので、ファイルの有無を先に見る。プラグインを
    更新した直後は、サーバーが新しいmigrationを当てるまで hook だけが新しく、列がまだ無い。
    """
    if not Path(get_db_path()).exists():
        return
    conn = get_connection(load_vec=False)
    try:
        conn.execute(sql, params)
        conn.commit()
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e) and "no such column" not in str(e):
            raise
    finally:
        conn.close()


def record_human_prompt(cli_session_id: str | None, prompt: str | None = None) -> None:
    """人の発話の時刻（last_human_prompt_at）と本文（last_human_prompt）を、その会話の生きている行に書く（hookから呼ぶ）。"""
    if not cli_session_id:
        return
    _update_hook_ledger(
        "UPDATE sessions SET last_human_prompt_at = CURRENT_TIMESTAMP, last_human_prompt = ? "
        "WHERE cli_session_id = ? AND ended_at IS NULL",
        ((prompt or "")[:_HUMAN_PROMPT_LIMIT] or None, cli_session_id),
    )


def record_human_turn_of_window(session_id: str | None) -> None:
    """人の発話の時刻だけを、起動器の識別子の行に書く（hookから呼ぶ）。会話の識別子を台帳に持たない窓（Codex）で使う。"""
    if not session_id:
        return
    _update_hook_ledger(
        "UPDATE sessions SET last_human_prompt_at = CURRENT_TIMESTAMP WHERE session_id = ? AND ended_at IS NULL",
        (session_id,),
    )


def clear_human_prompt(cli_session_id: str | None) -> None:
    """人でないターンが始まったら本文を消す（今のターンが人の発話で始まったかの印を降ろす）。"""
    if not cli_session_id:
        return
    _update_hook_ledger(
        "UPDATE sessions SET last_human_prompt = NULL WHERE cli_session_id = ? AND ended_at IS NULL "
        "AND last_human_prompt IS NOT NULL",
        (cli_session_id,),
    )
