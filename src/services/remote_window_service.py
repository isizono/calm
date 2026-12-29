"""起動役（launcher）を通らない窓が作業を開いた応答に添える節。

リモート接続などの窓ではCALMのhookが動かず、人に「前に言った」と返されても合図が出ず、躓きの教訓も
届かない。作業を開いた応答は必ず読まれ、利用ガイドのような字数の上限も無いので、二度聞きの申し出方と、
この作業に意味の近い教訓を同じ所で渡す。接続を覚えておけないので、開くたびに付ける。
"""
from __future__ import annotations

import contextlib
import logging
import sqlite3

from src.config import CHECKIN_HARD_MAX_CHARS
from src.db import get_connection
from src.infra.session_identity import is_unidentified_http_caller
from src.services import embedding_service, feedback_service
from src.services.response_budget import measure_chars

logger = logging.getLogger(__name__)

KEY = "remote_window"
LESSONS_MAX = 2

_LESSONS_NOTE = (
    "この作業の題と説明に意味の近い、前の躓きの教訓。近さだけで選んだので、当てはまるかは自分で判断し、"
    "当てはまらなければ使わない"
)


def _report_line(activity_id: int) -> str:
    return (
        "人に「前に言った」「さっき答えた」のように返されたら、その場で二度聞きを1件残す: "
        'report_signal(kind="precedent_miss", summary="二度聞き: <もう一度言わせた事柄>", detail="<人の答え>", '
        f'context={{"route": "A", "activity_id": {activity_id}}})。'
        "route の A は記録に無かったとき。記録があったなら B（この窓に届いていなかった）か C（見なかった）にして、"
        'refs=[{"type": "decision", "id": <前の答え>}] を足す'
    )


def _lessons(conn: sqlite3.Connection, activity_id: int) -> list[dict]:
    row = conn.execute("SELECT title, description FROM activities WHERE id = ?", (activity_id,)).fetchone()
    if row is None or not feedback_service.is_on(conn):
        return []
    text = embedding_service.build_embedding_text(row["title"], row["description"])
    return feedback_service.nearest_entries(conn, text, LESSONS_MAX)


def _size(section: dict) -> int:
    return measure_chars({KEY: section})


def attach(result: dict, activity_id: int) -> None:
    """起動役を通らない窓の、成功したcheck_inの応答の control の先頭に節を置く。失敗しても応答は変えない。"""
    if not is_unidentified_http_caller():
        return
    section: dict = {"when_told_again": _report_line(activity_id)}
    try:
        with contextlib.closing(get_connection()) as conn:
            lessons = _lessons(conn, activity_id)
            if lessons:
                shown = [{k: v for k, v in e.items() if k != "id" and v} for e in lessons]
                full = {**section, "lessons": {"note": _LESSONS_NOTE, "items": shown}}
                # 応答の上限を超えると結果ごとファイルへ逃がされて読まれないので、そのときは教訓を諦める
                if measure_chars(result) + _size(full) <= CHECKIN_HARD_MAX_CHARS:
                    feedback_service.note_attached(conn, [e["id"] for e in lessons])
                    conn.commit()
                    section = full
    except Exception:  # noqa: BLE001 添え物。引けなくても作業は開ける
        logger.warning("attaching lessons failed", exc_info=True)
    result["control"] = {KEY: section, **(result.get("control") or {})}
