"""UserPromptSubmit hook: nudgeリマインダー注入（イベント駆動版）

処理フロー:
1. stdin読み込み → JSON parse（session_id取得）
2. session_idが空/null → 空JSON出力して終了
3. events.jsonl全読み
3.5. add_ask通知の二重網（追跡中askがopen以外になっていれば表示・消費、
     他のnudgeより優先） → system-reminder注入
3.6 この窓の作業に宛てた、まだ届いていない食い違いの警告・人の止める指示を、人の発話の
     ときだけ、ほかの行より先に出す（待機が切れて起こせなかった窓のため）
4. 未消費のnudgeイベント判定 → system-reminder注入
3.8 人の発話を控える（ベータ機能 human-words。hooks/human_words_hook.py）
4.5 まだcheck-inしていないセッションの人の発言1〜3回目には、手を付ける前の一言を添える
5. 何もなし → 空JSON出力

Stop hookでnudge判定とevents.jsonl追記を行い、本hookで消費して注入する。
注入タイミングが「ユーザーの次の発言時」になるため、文面もその文脈に合わせている。

add_ask通知（手順3.5）はidentity解決には一切触れない。追跡対象ask_id一覧は
Stop hook（hooks/hook_transcript.py extract_ask_registrations）がこのセッション
自身のadd_ask/resolve_ask(unsubscribe)呼び出しから直接HookStateへ書き足したものを使う
（詳細はhooks/ask_notify_section.py）。
"""
import json
import os
import sys
import tempfile
from pathlib import Path

# プロジェクトルートをパスに追加
_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks.breach_cue import (
    _VOICE_BODY,
    breach_cue_text,
    human_voice_cue_text,
    unreturned_breach_line,
)
from hooks.hook_state import HookState
from hooks.hook_transcript import _CHECKIN_TOOLS, extract_events
from hooks.recorder_marker import is_recorder_cwd
from hooks.remote_mode import is_remote_connection
from hooks.signal_capture import try_capture_signal
from hooks.turn_origin import is_nonhuman_turn
from src.harness import CodexHarness, select_harness
from src.infra.file_ops import replace_retrying

_FOLLOW_UP_NUDGE_MESSAGE = (
    "<system-reminder>"
    "直近で add_decisions を呼んだものの、関連エンティティ（topic/logs/activity/material/tag_notes）"
    "の更新が行われていません。応答に入る前に、補完すべき記録がないか確認してください。"
    "該当なしなら無視してOK。"
    "</system-reminder>"
)

_RECORD_NUDGE_TIER_LOW = (
    "直近の応答で記録ツール（add_logs/add_decisions/add_topic）が呼ばれていません。"
    "ユーザーの今回の発言に応答する前に、これまでの議論で残すべき事項がないか"
    "振り返ってください。該当があれば応答冒頭で記録してから本題に入ってください。"
    "該当なしなら無視してOK。"
)
_RECORD_NUDGE_TIER_MID = (
    "{turns_since}ターン記録ツール（add_logs/add_decisions/add_topic）が"
    "呼ばれていません。議論や作業が進んでいる場合、経緯が失われつつあります。"
    "応答前に記録すべき内容がないか確認してください。"
)
_RECORD_NUDGE_TIER_HIGH = (
    "{turns_since}ターン以上記録ツールが呼ばれていません。このまま進むと"
    "セッションの経緯が失われる可能性が高い状態です。今すぐ振り返って記録するか、"
    "記録すべき内容が本当にないかを明示的に判断してください。"
)

# ローカルプラグイン経由のCALMのツール名の接頭辞（Claude Code）
_PLUGIN_TOOL_PREFIX = "mcp__plugin_calm_calm__"
_FIRST_USE_REMINDER_LEAD = (
    "このセッションでは、まだCALMのアクティビティにcheck-inしていません。"
    "コードや文書の変更・調査・方針決めの頼みなら、"
)
_FIRST_USE_REMINDER_LOAD = (
    f"最初の一手はToolSearchで select:{_PLUGIN_TOOL_PREFIX}search,{_PLUGIN_TOOL_PREFIX}add_activity "
    "を読み込むことです。"
)
_FIRST_USE_REMINDER_BODY = (
    "searchで関連する記録を引き、add_activityで作業を残してから、ファイルに手を付けます。"
    "変更が小さくても省きません。次のセッションは、ここに残った記録でしか経緯を知れないからです。"
    "方針が決まったら、返事の前にadd_decisionsで決めたことと理由を残します。"
    "一言で答えて終わる質問なら、何も作らなくてかまいません。"
)
# check-in前の発話の文脈に文を足すと、中身に関わらず、窓がはじめの一言の「先に引く」を飛ばして
# 書き換えに入りやすくなる。はじめの一言に続く頼みと発話への一言は、その間だけ
# deferred_context_hook に預け、窓が最初にCALMの道具を呼ぶ直前に出す
_FIRST_USE_FOLLOWUP = (
    "人が決めた・指示した・教えたことは、誰が決めたかの印（ask.decided_by=\"human\"）・効く範囲（ask.scope）・問いを付けて残し、"
    "前の決定と食い違って聞き返すときも先に残します。"
)
# stop_hookの_CHECKIN_DEFER_TURNSと同じ値（テストで揃いを守る）。current_turnがこれ未満の間だけ出す
_FIRST_USE_REMINDER_TURNS = 3


def _wrap_system_reminder(body: str) -> str:
    return f"<system-reminder>{body}</system-reminder>"


def _transcript_has_checkin(harness, transcript_path: str | None) -> bool:
    """transcriptに、失敗していないcheck_in/add_activity（check_in=Falseを除く）があるか。読めなければFalse。"""
    if not transcript_path:
        return False
    try:
        events, _ = extract_events(harness.read_transcript_entries(transcript_path), 0)
    except Exception:
        return False
    return any(
        e["e"] == "tool" and e.get("name") in _CHECKIN_TOOLS and not e.get("no_check_in")
        for e in events
    )


def _first_use_reminder(state: HookState, data: dict, harness) -> str | None:
    """まだcheck-inしていないセッションの、人の発言の1〜3回目に出す一言。

    current_turnはStopが最後に数えた人の発言の数で、UserPromptSubmitはStopより先に
    発火するので、K回目の発言の時点ではK-1になる（1回目はstateが空）。

    stateのchecked_in_activityはStopの途中でしか書かれず、skillの途中・blockの上限・
    resumeでは書かれないので、transcriptに成功したcheck_in/add_activityがあるかも見る。
    """
    if data.get("agent_type") or is_nonhuman_turn(data.get("prompt")):
        return None
    if is_recorder_cwd(data.get("cwd")):
        return None
    if state.get_checked_in_activity() is not None:
        return None
    if state.get_current_turn() >= _FIRST_USE_REMINDER_TURNS:
        return None
    if _transcript_has_checkin(harness, data.get("transcript_path")):
        return None
    # ToolSearchでの読み込みはClaude Codeの道具の名前と読み込み方。Codexには当てはまらない
    codex = isinstance(harness, CodexHarness)
    load = "" if codex else _FIRST_USE_REMINDER_LOAD
    # CodexにはCALMの道具の前で文脈を足す口が無いので、続く頼みもここで渡す
    followup = _FIRST_USE_FOLLOWUP if codex else ""
    breach_line = unreturned_breach_line(data.get("cwd") or os.getcwd(), data.get("session_id")) or ""
    return _wrap_system_reminder(_FIRST_USE_REMINDER_LEAD + load + _FIRST_USE_REMINDER_BODY + followup + breach_line)


def _breach_cue(data: dict) -> tuple[str, str]:
    """人の発話に当たった、窓に頼む一言の本文を (破れの合図, 人の声か作りの形) で返す。当たらなければ空文字。"""
    if data.get("agent_type") or is_nonhuman_turn(data.get("prompt")):
        return "", ""
    if is_recorder_cwd(data.get("cwd")):
        return "", ""
    return breach_cue_text(data.get("prompt")) or "", human_voice_cue_text(data.get("prompt")) or ""


def _record_nudge_body(repeat: int, turns_since: int) -> str:
    """repeat段階に応じた文面を返す（1-2: 軽い促し, 3-4: 中程度, 5: 強い）。"""
    if repeat >= 5:
        template = _RECORD_NUDGE_TIER_HIGH
    elif repeat >= 3:
        template = _RECORD_NUDGE_TIER_MID
    else:
        return _RECORD_NUDGE_TIER_LOW
    return template.format(turns_since=turns_since)


def _format_nudge_message(event: dict, ntype: str | None) -> str | None:
    """nudgeイベントから注入文面を生成する。未知typeは None を返す。

    既存type名 (follow_up / record) も HintService type 名 (follow_up_after_decision /
    record_missing) も受け付ける。
    """
    if ntype in ("follow_up_after_decision", "follow_up"):
        return _FOLLOW_UP_NUDGE_MESSAGE
    if ntype in ("record_missing", "record"):
        repeat = event.get("repeat", 1)
        # turns_sinceは後方互換フィールド。旧events.jsonl(本フィールド追加前に
        # 書かれたnudgeイベント)には存在しないため、_NUDGE_INTERVALから逆算した
        # 近似値(repeat*2)にフォールバックする。
        turns_since = event.get("turns_since", repeat * 2)
        return _wrap_system_reminder(_record_nudge_body(repeat, turns_since))
    if ntype == "logs_sparse":
        body = event.get("message", "")
        if not body:
            return None
        return _wrap_system_reminder(body)
    return None


def main() -> None:
    harness = select_harness(hook_event_name="UserPromptSubmit")
    try:
        # 環境変数によるテスト用オーバーライド
        if os.environ.get("HOOK_STATE_DIR"):
            HookState.BASE_DIR = Path(os.environ["HOOK_STATE_DIR"])

        # 1. hook入力読み込み
        data = harness.read_hook_input()
        session_id = data.get("session_id", "")

        # 2. session_idが空/null → 空応答
        if not session_id:
            harness.emit_empty()
            return

        # 3. events.jsonl全読み
        state = HookState(session_id)
        events = state.read_events()

        # 3.1 ターンが始まったら、放置時の掃除を待っているhookを降ろす
        # （hooks/idle_sweep_hook.py）。人の発話でないターンでも、作業中に
        # 起こさないよう降ろす。
        try:
            HookState.cancel_idle_sweep(session_id)
        except Exception as e:
            print(f"user_prompt_submit_hook.py cancel_idle_sweep error: {e!r}", file=sys.stderr)
        # 3.2 人が戻ってきたら、返事待ちの依頼をaskにする待ちを止め、作った自動askを
        # 取り下げる（hooks/absent_ask_hook.py）。人の発話でないターン（裏の作業の
        # 報告等）では何もしない（待っていた依頼は次のStopが待ち始めた時刻ごと引き継ぐ）。
        if not is_nonhuman_turn(data.get("prompt")):
            try:
                from hooks.absent_ask_hook import on_user_returned

                on_user_returned(session_id)
            except Exception as e:
                print(f"user_prompt_submit_hook.py on_user_returned error: {e!r}", file=sys.stderr)
            # 人がこの窓にいる目安として、人の最後の発話の時刻を台帳に書く。本文は、このターンで
            # 窓が別の窓の作業を止めたとき、人の言葉としてその窓へ届けるのに使う
            if not data.get("agent_type") and not is_recorder_cwd(data.get("cwd")) and not is_remote_connection():
                try:
                    from src.services.session_ledger_service import (
                        record_human_prompt,
                        record_human_turn_of_window,
                    )

                    record_human_prompt(session_id, data.get("prompt"))
                    if isinstance(harness, CodexHarness):
                        # Codexの行は会話の識別子を持たないので、起動器の識別子で時刻だけを残す
                        # （hookが動いた跡として、動かない働きの1行を出すかの判断に使う）
                        record_human_turn_of_window(harness.resolve_session_identity())
                except Exception as e:
                    print(f"user_prompt_submit_hook.py record_human_prompt error: {e!r}", file=sys.stderr)
        elif not data.get("agent_type"):
            # 人でないターンでは、人の発話で始まったターンの印（本文）を降ろす
            try:
                from src.services.session_ledger_service import clear_human_prompt

                clear_human_prompt(session_id)
            except Exception as e:
                print(f"user_prompt_submit_hook.py clear_human_prompt error: {e!r}", file=sys.stderr)

        # 3.5 add_ask通知の二重網（add_ask後の回答待ちhookが無いハーネスや、
        # 待機が途切れた場合のフォールバック）。identity解決には一切触れない。他のnudgeより優先する
        # （人間の回答が届いた事実は、記録忘れ等の促しより時宜性が高いため）。
        # 本経路はcompose()を経由せずharness.emit_additional_contextへ直接
        # 渡すため文字数予算による切り詰めが発生しない。budget_charsを渡さず
        # resolved全件をそのまま消費する。
        from hooks.ask_notify_section import (
            build_ask_notify_lines,
            build_neighbor_ask_lines,
            build_open_ask_reminder_lines,
            mark_neighbor_asks_notified,
            mark_open_asks_reminded,
        )

        # 人の発話のターンだけ、その発言が答えになっていそうな、まだ開いている問いを見せる
        # （会話の中で答えが出ていれば結んでもらう）。隣の作業の行と同じ扱いで出す。
        # 順序に注意: build_ask_notify_linesより先に呼ぶ。後にすると、そちらが通知を外したaskを
        # 追跡から外した後に読むことになり、そのaskの知らせが黙って消える。
        open_lines: list[str] = []
        open_ids: list[int] = []
        if not is_nonhuman_turn(data.get("prompt")):
            whole_job = not data.get("agent_type") and not is_recorder_cwd(data.get("cwd"))
            answer_text = data.get("prompt") if whole_job else None
            try:
                open_lines, open_ids = build_open_ask_reminder_lines(session_id, answer_text)
            except Exception as e:
                print(f"user_prompt_submit_hook.py open ask reminder error: {e!r}", file=sys.stderr)

        try:
            first_use = _first_use_reminder(state, data, harness)
        except Exception as e:
            first_use = None
            print(f"user_prompt_submit_hook.py first use reminder error: {e!r}", file=sys.stderr)
        try:
            breach, voice = _breach_cue(data)
        except Exception as e:
            breach, voice = "", ""
            print(f"user_prompt_submit_hook.py breach cue error: {e!r}", file=sys.stderr)
        # はじめの一言を出す発話では、続く頼みと、破れの合図・作りの形の一言を預ける。
        # 人の声の一言（人が決めた・教えた発話）は預けると決定に残さずに終える窓が増えるので、その場で出す
        defer = bool(first_use) and not isinstance(harness, CodexHarness)
        held = voice if voice == _VOICE_BODY else ""
        if not data.get("agent_type") and not is_nonhuman_turn(data.get("prompt")):
            try:
                followup = _FIRST_USE_FOLLOWUP + breach + ("" if held else voice) if defer else None
                state.set_deferred_context(_wrap_system_reminder(followup) if followup else None)
            except Exception as e:
                defer = False
                print(f"user_prompt_submit_hook.py deferred context error: {e!r}", file=sys.stderr)
        cue_body = held if defer else breach + voice
        cue = _wrap_system_reminder(cue_body) if cue_body else None
        extras = [x for x in (first_use, cue) if x]

        # 人の発話を控え、前の発話で結ばれていない言葉があれば1行添える。check-in前の
        # はじめの一言を出す発話では、文を足すと先に引く手順が飛ばされやすいので添えない
        if not is_nonhuman_turn(data.get("prompt")):
            try:
                from hooks.human_words_hook import on_prompt

                if unrecorded := on_prompt(data, harness, show=not first_use):
                    extras.append(_wrap_system_reminder(unrecorded))
            except Exception as e:
                print(f"user_prompt_submit_hook.py human words error: {e!r}", file=sys.stderr)

        ask_notify_lines = build_ask_notify_lines(session_id)
        # check_in先と隣の作業を止めていたaskの知らせ。自分のaskの行と同じ1回の
        # 出力にまとめる。早期returnは自分のaskの行を出したときだけで、隣の作業の
        # 行だけのときは下の人間発話判定・nudge判定へ進み、記録の促しを押し出さない。
        neighbor_lines, neighbor_ids = build_neighbor_ask_lines(session_id)
        side_lines = [*neighbor_lines, *open_lines]

        def _mark_side_lines() -> None:
            # 出力はもう済んでいる。印付けで失敗しても外側のexceptで空応答を二重に出さないよう、ここで受ける
            try:
                mark_neighbor_asks_notified(session_id, neighbor_ids)
                mark_open_asks_reminded(session_id, open_ids)
            except Exception as e:
                print(f"user_prompt_submit_hook.py mark side lines error: {e!r}", file=sys.stderr)

        # この窓の作業に宛てた警告のうち、まだ届いていないもの。待機が切れた窓・人がいるので
        # 起こさなかった窓には、ここで初めて届く。取ると届けた印が付くので、出力の直前で取る
        head: list[str] = []
        if not data.get("agent_type") and not is_nonhuman_turn(data.get("prompt")) and not is_recorder_cwd(data.get("cwd")):
            try:
                from hooks.stop_notice_hook import take as take_warnings

                if warning_text := take_warnings(session_id):
                    head.append(_wrap_system_reminder(warning_text))
            except Exception as e:
                print(f"user_prompt_submit_hook.py undelivered warnings error: {e!r}", file=sys.stderr)

        if ask_notify_lines:
            body = "\n".join([*ask_notify_lines, *side_lines])
            out = "\n".join([*head, _wrap_system_reminder(body), *extras])
            harness.emit_additional_context(out)
            _mark_side_lines()
            return

        def _emit(message: str | None) -> None:
            """neighbor行・開いたままのaskの行（あれば）とnudge文面（あれば）を1回の出力にまとめて出す。"""
            parts = list(head)
            if side_lines:
                parts.append(_wrap_system_reminder("\n".join(side_lines)))
            if message:
                parts.append(message)
            parts.extend(extras)
            if parts:
                harness.emit_additional_context("\n".join(parts))
                if side_lines:
                    _mark_side_lines()
            else:
                harness.emit_empty()

        # 3.7 人間の発話でないターン（SAの報告中継・他セッションからのメッセージ・
        # バックグラウンドタスク通知・システム通知）ではnudgeを配達しない。
        # イベントはconsumedマークせず温存し、次の人間の発話で改めて判定する。
        if is_nonhuman_turn(data.get("prompt")):
            harness.emit_empty()
            return

        # 4. 未消費のnudgeイベント判定（events空なら for loop は即抜ける）
        # 最新のnudgeイベントを探す（consumed=Trueでないもの）
        for ev in reversed(events):
            if ev.get("e") != "nudge":
                continue
            if ev.get("consumed"):
                continue

            ntype = ev.get("type")
            message = _format_nudge_message(ev, ntype)
            if message is None:
                # 未知typeはconsumed扱いせず温存する (将来バージョンが追加handlerで
                # 消費する想定)。長期肥大化は session_end でevents.jsonlがローテート
                # されるため抑えられる。
                continue

            ev["consumed"] = True
            _rewrite_events(state, events)
            _emit(message)
            return

        # 5. nudgeなし（隣の作業のask行があればそれだけを出す）
        _emit(None)

    except Exception as e:
        # フェイルオープン: 例外時は空応答 + stderrログ
        print(f"user_prompt_submit_hook.py error: {e}", file=sys.stderr)
        try_capture_signal(kind="machine_error", source="hook:user_prompt_submit", summary=str(e)[:200])
        harness.emit_empty()


def _rewrite_events(state: HookState, events: list[dict]) -> None:
    """events.jsonlを全書き換えする（nudge消費マーク用）。
    tempfile + os.replace()でアトミックに書き換える。
    Note: stop_hookのappend_eventsと同じファイルを操作するが、
    発火順（Stop→ユーザー入力→UserPromptSubmit）上は通常競合しない。"""
    dir_ = state.events_path.parent
    with tempfile.NamedTemporaryFile("w", dir=dir_, delete=False, suffix=".tmp", encoding="utf-8") as f:
        tmp = f.name
        for event in events:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    replace_retrying(tmp, state.events_path)


if __name__ == "__main__":
    main()
