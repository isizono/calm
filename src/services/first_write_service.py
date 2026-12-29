"""検索の前に記録を書いたセッションへ、書いたものに近い既存の記録を返す。

検索を飛ばして書き始めたセッションは、続きの作業や前に人が答えたことに気づかないまま進む。
hookの無い接続には検索を促す知らせも届かないので、必ず通る書き込みの応答に載せる。

add_logs・add_materialは以前から近い記録（related_records）を毎回返すので、ここでは
「最初の書き込みは済んだ」と数えるだけにする。
"""
from __future__ import annotations

import logging
import sqlite3
import struct
import threading

from src.db import execute_query
from src.infra.session_identity import delivery_key, evict_for_new_key
from src.services import search_service

logger = logging.getLogger(__name__)

KEY = "similar_records"

# 応答の全体予算を測る側が、後から足すこのキーの分を空けておく字数（題・抜粋の上限×3件と案内文）
RESERVE_CHARS = 1200

_NOTE = (
    "今書いたものに近い既存の記録です。まだ検索していなければ、進める前にget_by_idsで読みます。"
    "同じ作業や話題があればそちらに続け、人が前に答えたことは聞き直しません"
)

# 検索か最初の書き込みが済んだセッション。値は使わない（既出管理の辞書と同じ形にして追い出しを共有する）
_settled: dict[str, bool] = {}
_lock = threading.Lock()
_MAX_SESSIONS = 256


def settle(session_id: str | None) -> bool:
    """検索したか、近い記録を自分で返す書き込みをした。以後このセッションには添えない。

    Returns: 先に済んでいなければTrue。呼び出し元を特定できないときは印を付けられないのでTrue。
    """
    key = delivery_key(session_id)
    if key is None:
        return True
    with _lock:
        if key in _settled:
            return False
        evict_for_new_key(_settled, _MAX_SESSIONS)
        _settled[key] = True
        return True


def is_first(session_id: str | None, *, when_unknown: bool = False) -> bool:
    """このセッションが、まだ検索も書き込みもしていないか。

    when_unknown: 呼び出し元を特定できないときの答え。検索したかも最初かも分からないので、
    作業の始まりを表す書き込み（add_activity）だけがTrueを渡し、毎回添える。
    """
    key = delivery_key(session_id)
    if key is None:
        return when_unknown
    with _lock:
        return key not in _settled


def attach(
    result: dict, session_id: str | None, tool: str, created: list[tuple[str, int]],
    shown: list[tuple[str, int]] | None = None,
) -> dict:
    """近い既存の記録があれば、応答の最初のキーに置いた新しいdictを返す。無ければそのまま返す。

    is_firstを見てから書き込みが終わるまでの間に、同じセッションの別の呼び出しが先に済んで
    いれば添えない（並行した書き込みの両方に載せない）。

    created: 今書いた記録の(type, id)。自分自身は候補に入れない。
    shown: 同じ応答の別のキーに載せた記録の(type, id)。重ねて載せない。
    """
    if not settle(session_id):
        return result
    try:
        items = [
            {"source_type": type_, "source_id": id_, "embedding": stored_embedding(type_, id_)}
            for type_, id_ in created
        ]
        # 埋め込みの無い項目は探す側には使われず、候補から外すだけになる
        items += [{"source_type": type_, "source_id": id_, "embedding": None} for type_, id_ in shown or []]
        records = search_service.build_related_records_manifest(
            trigger_tool=tool,
            created_items=items,
            entity_types=search_service.RELATED_RECORDS_CROSS_TYPES,
            caller_session_id=session_id,
        )
    except Exception:  # noqa: BLE001 添え物。引けなくても書き込みの応答は返す
        logger.warning("similar records lookup failed", exc_info=True)
        return result
    if not records:
        return result
    return {KEY: {"note": _NOTE, "records": records}, **result}


def stored_embedding(type_: str, id_: int) -> list[float] | None:
    """書き込みのときに保存した埋め込み。埋め込みサーバーが止まっていて保存されていなければNone。"""
    try:
        rows = execute_query(
            "SELECT v.embedding FROM search_index si JOIN vec_index v ON v.rowid = si.id "
            "WHERE si.source_type = ? AND si.source_id = ?",
            (type_, id_),
        )
    except sqlite3.Error:
        return None
    if not rows:
        return None
    blob = rows[0]["embedding"]
    return list(struct.unpack(f"{len(blob) // 4}f", blob))
