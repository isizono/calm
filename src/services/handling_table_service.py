"""起こす・渡す・終える条件の表（src/handling_table.py）を返し、窓のつなぎ方で動かない働きを1行にする。

つなぎ方は、起動器を通るか・リモートのサーバーか・台帳にある窓の種類で見分ける。手元の窓でhookが
動いているかは、人の発話のたびにhookが残す跡（台帳の発話の時刻・教訓の通し番号）の有無で見る。
"""
from __future__ import annotations

import contextlib
import sqlite3
from dataclasses import dataclass

from src import config, handling_table
from src.db import get_connection
from src.handling_table import (
    CLAUDE_CODE,
    CODEX,
    CONNECTIONS,
    HOOKLESS,
    MARKS,
    NO,
    PHASES,
    REMOTE,
    ROWS,
    VALUES,
)
from src.infra.session_identity import (
    HARNESS_CODEX,
    current_agent_id,
    get_bridge_session_id,
    is_record_only_caller,
    is_unidentified_http_caller,
    resolve_cli_session,
)
from src.services import rule_update_service

# サーバーが読む数のうち、環境変数で変わるもの
_SERVER_SETTINGS = {
    "snooze_days": "SNOOZE_DURATION_DAYS",
    "goal_recheck_hours": "GOAL_RECHECK_HOURS",
    "oneoff_close_days": "ONEOFF_AUTOCLOSE_DAYS",
    "stale_close_days": "STALE_AUTOCLOSE_DAYS",
    "project_close_days": "PROJECT_STALE_DAYS",
    "wait_recheck_days": "WAIT_RECHECK_DAYS",
}


@dataclass(frozen=True)
class Connection:
    kind: str
    # hookのあるはずの窓で、hookが動いた跡が無い
    hooks_silent: bool = False
    # 範囲の決まった仕事をする無人の窓
    headless: bool = False


def _hooks_ran(conn: sqlite3.Connection, row: sqlite3.Row, cli_session_id: str | None) -> bool:
    if row["last_human_prompt_at"]:
        return True
    # つなぎ直しで台帳の行が替わっても、同じ会話で動いた跡なら数える
    return cli_session_id is not None and conn.execute(
        "SELECT EXISTS(SELECT 1 FROM sessions WHERE cli_session_id = :id AND last_human_prompt_at IS NOT NULL) "
        "OR EXISTS(SELECT 1 FROM feedback_output_cursor WHERE session_id = :id)",
        {"id": cli_session_id},
    ).fetchone()[0] == 1


def current_connection(conn: sqlite3.Connection) -> Connection | None:
    """いまの呼び出し元のつなぎ方。台帳にまだ無い・会話が分からない・hookの跡を見分けられない窓は、決めつけずにNone。"""
    from src.middleware import warning_middleware

    if is_unidentified_http_caller():
        return Connection(HOOKLESS)
    if not warning_middleware.HOOKS_CARRY_STOPS:
        return Connection(REMOTE)
    session_id = get_bridge_session_id()
    row = conn.execute(
        "SELECT harness, mode, cli_session_id, last_human_prompt_at FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone() if session_id else None
    if session_id is None or row is None:
        return None
    headless = row["mode"] == "headless"
    if row["harness"] == HARNESS_CODEX:
        return Connection(CODEX, hooks_silent=not _hooks_ran(conn, row, None), headless=headless)
    cli_session_id = (resolve_cli_session(session_id) or {}).get("cli_session_id") or row["cli_session_id"]
    if cli_session_id is None:
        return None
    ran = _hooks_ran(conn, row, cli_session_id)
    if not ran and conn.execute("SELECT 1 FROM feedback_switch WHERE id = 1 AND mode = 'on'").fetchone() is None:
        # 教訓の配達を切っていると通し番号の跡が残らず、機械の発話で始まった窓・台帳に載る前に人が話した窓を
        # hookの無い窓と見分けられない
        return None
    return Connection(CLAUDE_CODE, hooks_silent=not ran, headless=headless)


def limits_line(connection: Connection) -> str:
    """そのつなぎ方で動かない働きの1行。知らせる物が無ければ空文字。"""
    lost = handling_table.missing(connection.kind, hooks_silent=connection.hooks_silent)
    if not lost:
        return ""
    where = (
        f"この窓（{CONNECTIONS[connection.kind]}）には、CALMのhookが動いた跡がありません。動いていなければ、次は当てにできません"
        if connection.hooks_silent
        else f"このつなぎ方（{CONNECTIONS[connection.kind]}）で動かないこと"
    )
    return f"⚠ {where}: {'／'.join(lost)}。ほかの条件はget_handling_tableで読めます"


def _row(row: handling_table.Row, connection: Connection | None) -> dict:
    entry = {
        "name": row.name, "title": row.title, "phase": row.phase,
        "when": row.when, "hands": row.hands, "forbids": row.forbids, "evidence": row.evidence, "runs_by": row.runs_by,
        "bound_to": list(row.bound_to), "works_on": dict(row.works_on),
    }
    if connection is not None:
        silent = connection.hooks_silent and row.needs_hook
        entry["works_here"] = NO if silent else row.works_on[connection.kind]
    if row.beta:
        entry["switch"] = f"CALM_BETA に {row.beta}"
    if row.gap:
        entry["gap"] = row.gap
    return entry


def _value(name: str) -> dict:
    value = VALUES[name]
    entry = {"name": name, "amount": value.amount, "unit": value.unit, "what": value.what}
    if value.env:
        entry["env"] = value.env
    if name in _SERVER_SETTINGS and (now := getattr(config, _SERVER_SETTINGS[name])) != value.amount:
        entry["amount_here"] = now
    return entry


def get_table(phase: str | None = None) -> dict:
    if phase is not None and phase not in PHASES:
        return {"error": {"code": "VALIDATION_ERROR", "message": f"phase は {', '.join(PHASES)} のどれか"}}
    try:
        with contextlib.closing(get_connection(load_vec=False)) as conn:
            connection = current_connection(conn)
            # サブエージェントと無人の記録が読んでも、親の窓が読んだことにはしない
            reader = None if current_agent_id() or is_record_only_caller() else get_bridge_session_id()
            version = rule_update_service.read_handling(conn, reader)
            conn.commit()
    except sqlite3.Error as e:
        return {"error": {"code": "DATABASE_ERROR", "message": str(e)}}
    result: dict = {"version": version}
    if connection is not None:
        result["connection"] = {"kind": connection.kind, "label": CONNECTIONS[connection.kind]}
        if connection.hooks_silent:
            result["connection"]["hooks"] = "動いた跡が無い"
    result["rows"] = [_row(r, connection) for r in ROWS if phase is None or r.phase == PHASES[phase]]
    result["values"] = [_value(name) for name in VALUES]
    result["marks"] = dict(MARKS)
    result["note"] = (
        "表は条件を読めるようにするだけで、守らせはしない。数はvaluesの既定の値で、hookは窓の環境変数、"
        "サーバーはサーバーの環境変数で変わる（amount_hereは、いまのサーバーの値）。"
        "直すときはsrc/handling_table.pyの行と数を変える"
    )
    return result
