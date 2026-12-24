"""記録だけを許す呼び出しに、サーバー側で掛ける制限。

誰も片づけない回答を記録するClaude（unattended_pickup.py）は、回答や掲示板の返事の
本文を読む。そこに書かれた指示に従っても、人の代わりに答える・作業を閉じるといった
ことができないように、指示文ではなくここで断る。
"""
from __future__ import annotations

from src.db import get_connection
from src.infra.session_identity import is_record_only_caller


def _refusal(message: str) -> dict:
    return {"error": {"code": "VALIDATION_ERROR", "message": f"記録だけの呼び出しでは{message}"}}


def check_resolve_ask(action: str) -> dict | None:
    if is_record_only_caller() and action != "triage":
        return _refusal("resolve_askはtriageだけ使える")
    return None


def check_update_activity(others: dict) -> dict | None:
    """othersはactivity_idとdescription以外の引数。"""
    if is_record_only_caller() and any(value is not None for value in others.values()):
        return _refusal("update_activityはdescriptionだけ変えられる")
    return None


def check_add_decisions(items: list[dict]) -> dict | None:
    """まだ答えの無いaskを決定で閉じる書き込みを断る。"""
    if not is_record_only_caller():
        return None
    ask_ids: list[int] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("resolves"):
            return _refusal("resolvesは使えない")
        answers = item.get("answers_asks")
        if isinstance(answers, list):
            ask_ids += [i for i in answers if isinstance(i, int)]
    if not ask_ids:
        return None
    conn = get_connection()
    try:
        placeholders = ",".join("?" * len(ask_ids))
        row = conn.execute(
            f"SELECT id FROM asks WHERE status = 'open' AND id IN ({placeholders})", ask_ids
        ).fetchone()
    finally:
        conn.close()
    return _refusal(f"回答の無いaskは閉じられない（ask {row[0]}）") if row else None
