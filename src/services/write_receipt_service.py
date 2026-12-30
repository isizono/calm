"""記録の書き込みの控え。起動器が付けた番号ごとに、書き込みを1回だけ受け付ける。

接続が切れて返事を受け取れなかった書き込みは、入っていることがある。起動器は同じ番号で送り直すので、
記録と同じトランザクションで番号を残し（mark_with_conn）、控えのある番号では書かずに前の記録を返す。
"""
from __future__ import annotations

import contextlib
import sqlite3
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import anyio

from src.db import get_connection

# 同じ番号の先の書き込みが終わるのを待つ最大秒数
_WAIT_SEC = 60.0


class StillWriting(Exception):
    """同じ番号の書き込みがまだ終わっていない。"""


@dataclass
class _Write:
    write_id: str
    marked: bool = False


_current: ContextVar[_Write | None] = ContextVar("calm_current_write", default=None)
_running: set[str] = set()


def mark_with_conn(conn: sqlite3.Connection, records: list[tuple[str, int]]) -> None:
    """この呼び出しで作った記録を、番号の控えに残す。記録を確定するcommitの直前に呼ぶ。

    番号の無い呼び出しでは何もしない。控えがもうあれば主キーの違反になり、記録ごと取り消される。
    """
    write = _current.get()
    if write is None or write.marked or not records:
        return
    conn.executemany(
        "INSERT INTO write_receipts (write_id, seq, entity_type, entity_id) VALUES (?, ?, ?, ?)",
        [(write.write_id, seq, type_, id_) for seq, (type_, id_) in enumerate(records)],
    )
    write.marked = True


def find(write_id: str) -> list[dict]:
    """その番号で入った記録。無ければ空。"""
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        rows = conn.execute(
            "SELECT entity_type, entity_id FROM write_receipts WHERE write_id = ? ORDER BY seq", (write_id,)
        ).fetchall()
    return [{"type": row["entity_type"], "id": row["entity_id"]} for row in rows]


def missing_note(arguments: dict[str, Any] | None, records: list[dict]) -> str:
    """まとめ書きのうち一部だけが入っていたときの1行。全部入っていれば空。

    入らなかった理由は、受け取れなかった応答にしか無い。
    """
    items = (arguments or {}).get("items")
    if not isinstance(items, list) or len(records) >= len(items):
        return ""
    return f"{len(items)}件のうち{len(records)}件だけが入っている。残りは検査で落ちたので、入った物を見比べて足す"


async def run_once(write_id: str, call: Callable[[], Awaitable[Any]]) -> tuple[list[dict], Any]:
    """番号の控えがあれば(前の記録, None)、無ければ書いて([], 結果)を返す。

    接続が切れてもサーバーの中の書き込みは続いていることがあるので、同じ番号が動いている間は待つ。
    """
    deadline = time.monotonic() + _WAIT_SEC
    while write_id in _running:
        if time.monotonic() >= deadline:
            raise StillWriting(write_id)
        await anyio.sleep(0.05)
    _running.add(write_id)
    token = _current.set(_Write(write_id))
    try:
        if records := find(write_id):
            return records, None
        return [], await call()
    finally:
        _current.reset(token)
        _running.discard(write_id)
