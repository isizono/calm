"""hook共通: 人に出そうとしている問いを、人の前の答えと照らし、止める理由を作る。

返事の終わり（stop_hook.py）と質問の道具の直前（ask_recheck_hook.py）が使う。見せた答えは
HookState の rechecked_ask_ids に残し、同じ会話で同じ答えでは二度止めない（どちらの口で見せても数える）。
照合の規則は src/services/past_answer_check_service.py。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

from hooks.absent_ask_hook import extract_request
from hooks.hook_db_path import resolve_db_path
from hooks.hook_state import HookState
from hooks.hook_transcript import extract_last_activity_id
from hooks.remote_mode import is_remote_connection
from hooks.signal_capture import try_capture_guard_block
from src.harness import Harness

# 照合は止めるかどうかの添え物なので、DBが塞がっていれば待たずにあきらめる
_BUSY_SECONDS = 0.5


def recheck_message(state: HookState, harness: Harness, data: dict) -> str | None:
    """返事の終わりに、依頼の欄の問いと「変えたければ言って」の一言を照らす。"""
    message = data.get("last_assistant_message") or _last_text(harness, data.get("transcript_path"))
    if not message:
        return None
    from src.services.past_answer_check_service import change_offers_in, questions_in

    request = extract_request(message)
    reason = _recheck(
        state, "hook:stop:past_answer",
        questions=questions_in(request) if request else [], offers=change_offers_in(message),
        activity_id=state.get_checked_in_activity(), cwd=data.get("cwd"),
    )
    # 書き直した返事に依頼が無ければ、止めた依頼を受け箱へ回さない（absent_ask_hook.py が読む）
    state.set_rechecked_request(request if reason else None)
    return reason


def recheck_questions(
    state: HookState, questions: list[str], harness: Harness, transcript_path: str | None,
    cwd: str | None = None,
) -> str | None:
    """質問の道具に渡された問いを照らす。"""
    from src.services.past_answer_check_service import questions_in

    # 状態ファイルの作業は返事の終わりにしか更新されないので、この番で開いた作業は会話の記録から読む
    entries = harness.read_transcript_entries(transcript_path) if transcript_path else []
    return _recheck(
        state, "hook:ask_recheck", questions=[q for text in questions for q in questions_in(text)], offers=[], tool=True,
        activity_id=extract_last_activity_id(entries) or state.get_checked_in_activity(), cwd=cwd,
    )


def _recheck(
    state: HookState, source: str, *, questions: list[str], offers: list[str], activity_id: int | None,
    cwd: str | None, tool: bool = False,
) -> str | None:
    db = resolve_db_path()
    # リモート接続では、この機械のDBは別の記録なので見ない
    if not (questions or offers) or is_remote_connection() or not os.path.exists(db):
        return None
    from src.services.past_answer_check_service import find_past_answers, render

    with closing(sqlite3.connect(f"{Path(db).resolve().as_uri()}?mode=ro", uri=True, timeout=_BUSY_SECONDS)) as conn:
        conn.row_factory = sqlite3.Row
        found = find_past_answers(
            conn, questions=questions, offers=offers,
            activity_id=activity_id, skip=state.get_rechecked_ask_ids(), cwd=cwd,
        )
    if not found:
        return None
    state.add_rechecked_ask_ids([a.ask_id for a in found])
    try_capture_guard_block(source, ["人が前に答えた問いをもう一度聞こうとした"], detail=found[0].question)
    return render(found, tool=tool)


def _last_text(harness: Harness, transcript_path: str | None) -> str | None:
    """最後の人の発話より後の、最後の返事の文。Stopの入力に返事が載らないときに使う。"""
    if not transcript_path:
        return None
    for entry in reversed(harness.read_transcript_entries(transcript_path)):
        texts = [b.get("text", "") for b in entry.content if b.get("type") == "text"]
        if entry.is_meta or not any(t.strip() for t in texts):
            continue
        return "\n".join(texts) if entry.kind == "assistant" else None
    return None
