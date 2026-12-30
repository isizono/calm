"""Stop hook: イベント駆動アーキテクチャ

処理フロー:
1. stdin読み込み → JSON parse
2. ブロック上限チェック（_BLOCK_LIMIT回に達したら、この回は止めずに通す。記録の更新・数えは飛ばさない）
3. transcript差分読み → イベント抽出 → events.jsonl追記
4. events.jsonl全読み
5. Skill Span判定 → Span中なら即approve（安全弁: MAX_SKILL_SPAN_TURNS）
   （人の前の答えがある問いを出しているときだけは、ここでも止める。hooks/past_answer_recheck.py）
6. 終わり際のチェックイン（_closing_checkin_reason）と、人の前の答えの照らし合わせ。両方に当たれば1回にまとめて止める
   (a) 猶予ターン以降でcheck_in/add_activityが無い
   (b) 完了の合図があるのに、最初のcheck_in以降にadd_logsが無い
   どちらも1セッション1回だけblockする。委任先かどうか・記録役が付いているかで分けない
7. nudge判定 + 状態更新 → approve
"""
import os
import sys
import traceback
from datetime import UTC, datetime
from pathlib import Path

# プロジェクトルートをパスに追加（src.db等の参照用）
_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks.heartbeat import update_heartbeat
from hooks.hook_state import HookState
from hooks.hook_transcript import (
    _CHECKIN_TOOLS,
    _RECORDING_TOOLS,
    extract_ask_registrations,
    extract_events,
    extract_last_activity_id,
)
from hooks.recorder_marker import is_recorder_cwd
from hooks.remote_mode import is_remote_connection
from hooks.signal_capture import try_capture_signal
from src.handling_table import amount
from src.harness import Harness, select_harness

_BLOCK_LIMIT = amount("turn_end_block_limit")
# ユーザー発言がこのturn数以上になってもcheck-inが無ければcheck-in強制blockを
# 1セッション1回だけ発火する(発火済みはHookStateの永続フラグで判定)。2だと
# 「hi」→「continue」のような2発言で終わる軽量セッションがほぼ確実にblockされて
# いた。3に引き上げることで2発言以内のセッションはblockを経験しない。
_CHECKIN_DEFER_TURNS = amount("turn_end_check_from")
_MAX_SKILL_SPAN_TURNS = 20
_NUDGE_INTERVAL = 2


def main() -> None:
    harness = select_harness()
    try:
        # 環境変数によるテスト用オーバーライド
        if os.environ.get("HOOK_STATE_DIR"):
            HookState.BASE_DIR = Path(os.environ["HOOK_STATE_DIR"])

        # 1. hook入力読み込み
        data = harness.read_hook_input()
        transcript_path = data.get("transcript_path") or ""
        session_id = data.get("session_id", "")

        if not session_id:
            harness.emit_approve("session_id is empty")
            return

        # Stop hookの入力にagent_typeキーがあれば（truthy）、状態を一切更新せず
        # 即承認する。判定はagent_id（実機では常にnullで届き使えない）ではなく
        # agent_typeキーの有無で行う。hooks/ask_answer_rewake_hook.py・
        # hooks/sanitize_tool_result_hook.pyと同じ判定。
        # 実測では、フォアグラウンドのAgentツールSAが終了する際に発火するのは
        # SubagentStopでありStopではないため、この分岐はそこを通らない。
        # バックグラウンドSA・teammate等でagent_type付きのStop呼び出しが
        # 届いた場合の保険として残している。session_idは親セッションと
        # 共有され得るため、ここで状態を更新すると親のturn数・block_count・
        # heartbeatがサブエージェントのターンで進んでしまう。
        if data.get("agent_type"):
            harness.emit_approve("サブエージェント呼び出しのためスキップします。")
            return

        state = HookState(session_id)

        # 2. ブロック上限チェック。上限に達した回は止めないが、transcriptの読み・askの追跡・
        # heartbeat・返らない警告の数えは止められる回と同じに行う（飛ばすと、止めた直後のターンが
        # 数えから漏れる）。止める知らせは取り出さない（取り出すと届けた印だけ付いて窓に見えない）
        may_block = state.get_block_count() < _BLOCK_LIMIT
        approve_message = ""
        if not may_block:
            state.reset_block_count()
            # 止められた依頼をそのまま出し直したなら、いつもの依頼として待つ（hooks/past_answer_recheck.py）
            try:
                from hooks.absent_ask_hook import extract_request

                if extract_request(data.get("last_assistant_message")):
                    state.set_rechecked_request(None)
            except Exception as e:
                print(f"stop_hook.py rechecked request error: {e!r}", file=sys.stderr)
            approve_message = f"ブロック上限（{_BLOCK_LIMIT}回）に達しました。強制的に通します。"

        # 2.5 この窓の作業に届いた人の止める指示と相手宛ての警告が、まだ届いていなければ1回だけ見せる
        # （書き換えの道具を呼ばずにターンを終えようとした窓のため。hooks/stop_notice_hook.py）
        stop_notice = None
        if may_block:
            try:
                from hooks.stop_notice_hook import take as take_stop_notice

                stop_notice = take_stop_notice(session_id)
            except Exception as e:
                print(f"stop_hook.py stop notice error: {e!r}", file=sys.stderr)
        if stop_notice:
            state.increment_block_count()
            harness.emit_block(stop_notice)
            return

        # 3. transcript差分読み → イベント抽出 → events.jsonl追記
        offset = state.get_transcript_offset()
        current_turn = state.get_current_turn()
        new_entries, new_offset, offset_was_reset = harness.read_transcript_entries_from_offset(transcript_path, offset)

        # オフセットリセット時はcurrent_turnとevents.jsonlもリセット
        if offset_was_reset:
            current_turn = 0
            # events.jsonlを空にする（古いイベントは無効）
            if state.events_path.exists():
                state.events_path.unlink()

        new_events, current_turn = extract_events(new_entries, current_turn)

        # add_ask/通知解除（resolve_ask unsubscribe、旧unsubscribe_ask）の追跡state反映。add_tracked_ask_ids/
        # remove_tracked_ask_idsは冪等な集合操作のため、登録済みask_id自体が
        # 重複して増えることはない。offset_was_reset（compact・resume等）で
        # transcript冒頭から読み直したときに、回答を知らせ終えたaskを追跡に
        # 戻して二度知らせないよう、delivered_ask_idsにあるものは足さない。
        # identity解決（resolve_identity_by_ancestry等）には一切触れない
        # （session_idはこのStop hook呼び出し自体が受け取った実session_id）。
        registered_ask_ids, unsubscribed_ask_ids = extract_ask_registrations(new_entries)
        if registered_ask_ids:
            delivered = state.get_delivered_ask_ids()
            registered_ask_ids = [a for a in registered_ask_ids if a not in delivered]
        if registered_ask_ids:
            state.add_tracked_ask_ids(registered_ask_ids)
        if unsubscribed_ask_ids:
            state.remove_tracked_ask_ids(unsubscribed_ask_ids)

        state.append_events(new_events)
        state.set_transcript_offset(new_offset)
        state.set_current_turn(current_turn)

        # 4. events.jsonl全読み
        all_events = state.read_events()

        has_checkin = any(
            e["e"] == "tool" and e.get("name") in _CHECKIN_TOOLS
            for e in all_events
        )
        if has_checkin:
            # activity_idを抽出して保存。4.5が今の作業の分野を見るので、その前に済ませる
            _update_checked_in_activity(state, all_events, transcript_path, harness)

        # 4.5 人に出している問いに、人の前の答えがあるか。問いを組み立てるskillの途中でも見る
        past_answers = None
        if may_block and not is_recorder_cwd(data.get("cwd")):
            past_answers = _past_answer_reason(state, harness, data)

        # 5. Skill Span判定
        in_skill_span = _is_in_skill_span(all_events, current_turn)
        if in_skill_span and past_answers is not None:
            state.increment_block_count()
            harness.emit_block(past_answers)
            return
        if in_skill_span:
            state.reset_block_count()
            harness.emit_approve(approve_message or "Skill Span中のためチェックをスキップします。")
            _safe_post_approve(
                state, all_events, transcript_path, session_id=session_id,
                last_message=data.get("last_assistant_message"),
            )
            return

        # 6. check-in判定
        reason = _closing_checkin_reason(
            state, all_events, current_turn,
            has_checkin=has_checkin,
            early_on_write=not is_recorder_cwd(data.get("cwd")),
        ) if may_block else None
        if reason is not None and transcript_path:
            reason += f"\nこのセッションのtranscript path: {transcript_path}"
        if past_answers is not None:
            reason = past_answers if reason is None else f"{reason}\n\n{past_answers}"
        if reason is not None:
            state.increment_block_count()
            harness.emit_block(reason)
            return

        # 7. nudge判定 + 状態更新 + approve
        state.reset_block_count()
        harness.emit_approve(approve_message)
        _safe_post_approve(
            state, all_events, transcript_path, current_turn,
            run_nudges=True,
            session_id=session_id,
            last_message=data.get("last_assistant_message"),
        )

    except Exception as e:
        # フェイルオープン: 例外時はapprove
        print(f"stop_hook.py error: {e}", file=sys.stderr)
        try_capture_signal(kind="machine_error", source="hook:stop", summary=str(e)[:200])
        harness.emit_approve(f"stop_hook.py internal error: {e}")


def _past_answer_reason(state: HookState, harness: Harness, data: dict) -> str | None:
    """人の前の答えがある問いを出していれば、止める理由。照らし合わせに失敗したら止めない。"""
    try:
        from hooks.past_answer_recheck import recheck_message

        return recheck_message(state, harness, data)
    except Exception as e:
        print(f"stop_hook.py past answer error: {e!r}", file=sys.stderr)
        try_capture_signal(kind="machine_error", source="hook:stop:past_answer", summary=str(e)[:200])
        return None


def _is_in_skill_span(events: list[dict], current_turn: int) -> bool:
    """Skill Span中かどうかを判定する。

    最後のskillイベントのturnから現在のturnまでの距離が
    MAX_SKILL_SPAN_TURNS以内で、かつ直近のturnにskillイベントがある場合。
    """
    last_skill_turn = None
    for e in events:
        if e["e"] == "skill":
            last_skill_turn = e.get("turn", 0)

    if last_skill_turn is None:
        return False

    # 安全弁: MAX_SKILL_SPAN_TURNS超過で強制終了
    if current_turn - last_skill_turn > _MAX_SKILL_SPAN_TURNS:
        return False

    # 直近turnにskillイベントがあるか（= skillイベントがないturnが来たらSpan終了）
    return last_skill_turn >= current_turn


_CHECKIN_MISSING_AFTER_WRITE_MESSAGE = (
    "ファイルを書き換えましたが、この作業はまだCALMに残っていません。"
    "searchで関連する記録を引き、add_activityで作業を残してください"
    "（続きなら既存のアクティビティにcheck_in）。"
    "方針を決めていれば、add_decisionsで決めたことと理由も残します。"
    "終わったら、ユーザーへの返事を短くまとめ直してください。"
)
_CHECKIN_MISSING_MESSAGE = (
    "アクティビティにcheck-inしてください。"
    "該当するものがなければadd_activityで作成してください。"
)
_RECORD_MISSING_MESSAGE = (
    "完了の合図（update_goalのsatisfiedまたはSendMessage）がありますが、"
    "check-in以降にadd_logsが見当たりません。経緯をadd_logsで記録してから終えてください。"
    "会話を閉じるなら、その前にsync-memoryで掃いてください。"
)


def _closing_checkin_reason(
    state: HookState, events: list[dict], current_turn: int, *,
    has_checkin: bool, early_on_write: bool = True,
) -> str | None:
    """終わり際のチェックインでblockする理由を返す。blockしないならNone。

    次のどちらかに当たるときに止める。
    (a) 猶予ターン（_CHECKIN_DEFER_TURNS）以降で、check_in/add_activityが無い。
        猶予の途中でも、ファイルを書き換えていれば（file_writeイベント）止める。
        early_on_writeがFalse（記録役のセッション）のときは書き換えを見ない
    (b) 完了の合図(update_goalのsatisfiedかSendMessage)があるのに、最初の
        check_in以降にadd_logsが無い
    記録は話している本人がその場で書くのが本筋なので、(b)は委任先かどうか・
    記録役が付いているかどうかで分けず、全セッションに同じ規則を当てる。
    (a)(b)はそれぞれ専用の永続フラグで1セッション1回に限る。(a)で一度止めた
    セッションでも、後の(b)は止める（入口と終わり際は別の抜けを見ているため）。
    2回連続で止めない保証は呼び出し側のblock_count（_BLOCK_LIMIT）が持つ。
    (a)の判定は等値でなく「以上」: 1回のStopの間にturnが飛んだとき(人の発話
    以外のuserエントリ、resumeでの読み直し、猶予ターンがskill span中だった)
    にも発火させるため。
    """
    if not has_checkin:
        if state.get_checkin_block_fired():
            return None
        # ファイルを書き換えたのにcheck-inが無いなら、猶予を待たず止める（前の発言での書き換えも数える）
        wrote = early_on_write and any(e["e"] == "file_write" for e in events)
        if wrote or current_turn >= _CHECKIN_DEFER_TURNS:
            state.set_checkin_block_fired()
            return _CHECKIN_MISSING_AFTER_WRITE_MESSAGE if wrote else _CHECKIN_MISSING_MESSAGE
        return None
    if (
        not state.get_recording_obligation_fired()
        and _has_completion_signal(events)
        and not _has_add_logs_since_first_checkin(events)
    ):
        state.set_recording_obligation_fired()
        return _RECORD_MISSING_MESSAGE
    return None


def _has_completion_signal(events: list[dict]) -> bool:
    """完了の合図(update_goalのsatisfiedかSendMessage)があるかを判定する。"""
    return any(
        e["e"] == "tool" and (e.get("name") == "SendMessage" or (e.get("name") == "update_goal" and e.get("satisfied")))
        for e in events
    )


def _has_add_logs_since_first_checkin(events: list[dict]) -> bool:
    """最初のcheck_in/add_activity以降にadd_logsの呼び出しがあるかを判定する。

    最後のcheck_inではなく最初のcheck_inを基準にする。goal.nextを読み直す
    ためだけに同じactivityへcheck_inし直す行動は普通にあり、最後のcheck_in
    基準だとその都度add_logsの窓がリセットされ、経緯を書いていても
    誤ってblockされてしまうため。
    check_in自体が無い場合はこの条件の対象外（check-in強制blockが別途扱う）。
    """
    first_checkin_turn = None
    for e in events:
        if e["e"] == "tool" and e.get("name") in _CHECKIN_TOOLS:
            first_checkin_turn = e.get("turn", 0)
            break
    if first_checkin_turn is None:
        return False
    return any(
        e["e"] == "tool" and e.get("name") == "add_logs" and e.get("turn", 0) >= first_checkin_turn
        for e in events
    )


def _turns_since_last_recording(events: list[dict], current_turn: int) -> int:
    """最後に記録ツールが呼ばれたturnからの経過ターン数を返す。"""
    # 記録ゼロの場合はセッション開始(turn 0)から経過したとみなす
    last_recording_turn = 0
    for e in events:
        if e["e"] == "tool" and e.get("name") in _RECORDING_TOOLS and e.get("turn", 0) > last_recording_turn:
            last_recording_turn = e.get("turn", 0)
    return current_turn - last_recording_turn


def _update_checked_in_activity(
    state: HookState, events: list[dict], transcript_path: str, harness: Harness
) -> None:
    """直近のcheck_in/add_activityイベントからactivity_idを抽出し、checked_in_activityを更新する。

    add_activityは作成と同時にcheck_inするため、check_in(A)の後にadd_activity(B)が
    あればBを採る。check_in=Falseで作っただけのadd_activityは数えない。add_activityイベントにactivity_idが無い（結果が読めなかった）
    ときと、check-in系イベントが1件もactivity_idを持たないときはtranscriptを
    全走査して求める。
    """
    for e in reversed(events):
        if e["e"] != "tool" or e.get("name") not in _CHECKIN_TOOLS or e.get("no_check_in"):
            continue
        if e.get("name") == "check_in" and "activity_id" not in e:
            continue
        if "activity_id" in e:
            aid = e["activity_id"]
            changed = state.get_checked_in_activity() != aid
            state.set_checked_in_activity(aid)
            _update_checked_in_at(state, e.get("ts"), reset=changed and e.get("name") == "add_activity")
            return
        break

    # フォールバック: transcript全走査（add_activityの結果をイベントから読めなかった場合）
    aid = extract_last_activity_id(harness.read_transcript_entries(transcript_path))
    if aid is not None:
        if state.get_checked_in_activity() != aid:
            _update_checked_in_at(state, None, reset=True)
        state.set_checked_in_activity(aid)


def _sqlite_utc(iso_ts: str | None) -> str | None:
    """transcriptのISO8601時刻をDBのCURRENT_TIMESTAMPと同じUTC書式へ直す。解釈できなければNone。"""
    if not iso_ts:
        return None
    try:
        parsed = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _update_checked_in_at(state: HookState, iso_ts: str | None, *, reset: bool = False) -> None:
    """check_inした時刻を保存する。transcriptから時刻が取れず、既に値がある場合は触らない
    （Stopのたびに現在時刻で上書きして「check_in後」の基準が進むのを防ぐ。
    resetは対象activityが替わったときに既存値を捨てて現在時刻で取り直す指定）。"""
    ts = _sqlite_utc(iso_ts)
    if ts is None:
        if not reset and state.get_checked_in_at() is not None:
            return
        ts = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    state.set_checked_in_at(ts)


def _safe_post_approve(
    state: HookState, events: list[dict], transcript_path: str,
    current_turn: int = 0,
    *,
    run_nudges: bool = False,
    session_id: str | None = None,
    last_message: str | None = None,
) -> None:
    """approve出力後の状態更新。例外はstderrログのみ（double-output防止）。

    各処理は独立したtryブロックで囲み、一方の失敗が他方を阻害しないようにする。
    """
    try:
        _update_state_on_approve(
            state, events, transcript_path, session_id=session_id, last_message=last_message
        )
    except Exception as e:
        print(
            f"stop_hook.py post-approve error (state): {e}\n{traceback.format_exc()}",
            file=sys.stderr,
        )
    if run_nudges:
        try:
            _handle_nudges(state, events, current_turn, session_id=session_id)
        except Exception as e:
            print(
                f"stop_hook.py post-approve error (nudge): {e}\n{traceback.format_exc()}",
                file=sys.stderr,
            )


def _update_state_on_approve(
    state: HookState, events: list[dict], transcript_path: str,
    *,
    session_id: str | None = None,
    last_message: str | None = None,
) -> None:
    """approve時の状態更新（heartbeat、返らない警告の数え、答えに結ばれなかった問いの戻し）"""
    # heartbeat更新
    activity_id = state.get_checked_in_activity()
    if activity_id is not None:
        update_heartbeat(activity_id, session_id)
    # 最後の記録の後の書き換えの数のうち、まだDBに写していない分を写す
    try:
        from hooks import write_tally

        write_tally.flush(session_id)
    except Exception as e:
        print(f"stop_hook.py write tally error: {e!r}", file=sys.stderr)
    # 返事を書かないままターンを終えた警告を、返らない警告として数える（画面には何も出さない）。
    # 最後の出力で人に頼みを出していれば、その本文を渡して「人に問うた」と見分けさせる
    if session_id:
        request = None
        try:
            from hooks.absent_ask_hook import (
                extract_request,
                last_assistant_text,
                restore_unanswered,
            )

            request = extract_request(last_message or last_assistant_text(transcript_path))
            state.set_last_request(request)
            restore_unanswered(session_id)
        except Exception as e:
            print(f"stop_hook.py restore unanswered asks error: {e!r}", file=sys.stderr)
        try:
            from src.services.warning_service import count_unanswered_for_cli

            count_unanswered_for_cli(session_id, activity_id, request)
        except Exception as e:
            print(f"stop_hook.py count unanswered warnings error: {e!r}", file=sys.stderr)


def _handle_nudges(
    state: HookState, events: list[dict], current_turn: int,
    session_id: str | None = None,
) -> None:
    """nudge判定: events.jsonlから直接判定してnudgeイベントを追記する。

    user_prompt_submit_hookがevents.jsonlを読んでnudge注入を判定するため、
    nudgeフラグの代わりにnudgeイベントをevents.jsonlに追記する。
    typeはHintServiceの値域 (record_missing / follow_up_after_decision / logs_sparse) と統一する。

    記録役(長い作業の引き継ぎで付ける別セッション)が付いていても催促は止めない。
    記録は話している本人がその場で書くのが本筋で、記録役は引き継ぎの補助に限るため。
    """
    nudge_events: list[dict] = []

    if current_turn > 0 and current_turn % _NUDGE_INTERVAL == 0:
        recent_turn_threshold = current_turn - _NUDGE_INTERVAL
        has_recent_record = any(
            e["e"] == "tool"
            and e.get("name") in _RECORDING_TOOLS
            and e.get("turn", 0) > recent_turn_threshold
            for e in events
        )
        if not has_recent_record:
            turns_since = _turns_since_last_recording(events, current_turn)
            repeat = max(1, min(turns_since // _NUDGE_INTERVAL, 5))
            nudge_events.append({
                "e": "nudge",
                "type": "record_missing",
                "turn": current_turn,
                "repeat": repeat,
                "turns_since": turns_since,
            })

    recent_events = [e for e in events if e.get("turn", 0) == current_turn]
    decision_events = [
        e for e in recent_events
        if e["e"] == "tool" and e.get("name") == "add_decisions"
    ]
    if decision_events:
        companion_tools = (_RECORDING_TOOLS | _CHECKIN_TOOLS) - {"add_decisions"}
        has_companion = any(
            e["e"] == "tool" and e.get("name") in companion_tools for e in recent_events
        )
        if not has_companion:
            nudge_events.append({
                "e": "nudge",
                "type": "follow_up_after_decision",
                "turn": current_turn,
            })

        nudge_events.extend(
            _collect_logs_sparse_nudges(decision_events, current_turn)
        )

    if nudge_events:
        state.append_events(nudge_events)


def _collect_logs_sparse_nudges(
    decision_events: list[dict], current_turn: int
) -> list[dict]:
    """直近turnのadd_decisions topic_idからlogs_sparse判定を行う。

    HintService経由でtopic scopeの遅延hint (logs_sparse) を抽出する。

    リモート接続（CALM_URL）のときは判定しない。topic_idはリモートのDBの番号で、
    ローカルDBの同じ番号のtopicは別物であり、get_hintsはcooldownも書く。
    """
    if is_remote_connection():
        return []
    topic_ids: list[int] = []
    seen: set[int] = set()
    for e in decision_events:
        for tid in e.get("topic_ids", []) or []:
            try:
                tid_int = int(tid)
            except (ValueError, TypeError):
                continue
            if tid_int in seen:
                continue
            seen.add(tid_int)
            topic_ids.append(tid_int)
    if not topic_ids:
        return []

    try:
        from src.services import hint_service
    except ImportError as e:
        print(f"stop_hook.py logs_sparse import error: {e}", file=sys.stderr)
        try_capture_signal(kind="machine_error", source="hook:stop:logs_sparse", summary=str(e)[:200])
        return []

    nudges: list[dict] = []
    for tid in topic_ids:
        # 1topicのDB障害が他topicの判定を止めないようループ内で握る (フェイルオープン)
        try:
            hints = hint_service.get_hints("topic", tid)
        except Exception as e:
            print(f"stop_hook.py logs_sparse get_hints error: {e}", file=sys.stderr)
            try_capture_signal(kind="machine_error", source="hook:stop:logs_sparse", summary=str(e)[:200])
            continue
        for h in hints:
            if h.get("delivery_hint") != "deferred":
                continue
            if h.get("type") != "logs_sparse":
                continue
            nudges.append({
                "e": "nudge",
                "type": "logs_sparse",
                "turn": current_turn,
                "topic_id": tid,
                "message": h["message"],
            })
    return nudges


if __name__ == "__main__":
    main()
