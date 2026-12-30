"""起こす・渡す・終える条件の表（src/handling_table.py）が、登録されたhook・道具の応答・実際に使う数とずれないこと。"""
import importlib
import json
import re
from pathlib import Path

import pytest

from src import beta, config_registry, handling_table
from src.handling_table import (
    CLAUDE_CODE,
    CODEX,
    CONNECTIONS,
    HOOKLESS,
    MARKS,
    NO,
    OTHER_HOOKS,
    PART,
    PHASES,
    REMOTE,
    ROWS,
    VALUES,
    YES,
    amount,
)
from tests.helpers import all_tool_descriptions
from tests.unit.test_hooks_json_lint import (
    _CODEX_HOOKS_JSON_PATH,
    _HOOKS_JSON_PATH,
    _registered_scripts_by_event,
)

_ROOT = Path(__file__).resolve().parents[2]
_REGISTERED = {
    CLAUDE_CODE: _registered_scripts_by_event(_HOOKS_JSON_PATH),
    CODEX: _registered_scripts_by_event(_CODEX_HOOKS_JSON_PATH),
}


def _hooks(row) -> list[tuple[str, str]]:
    return [(b.split(":")[1], b.split(":")[2]) for b in row.bound_to if b.startswith("hook:")]


def _is_registered(connection: str, hook: tuple[str, str]) -> bool:
    event, script = hook
    return script in _REGISTERED[connection].get(event, [])


@pytest.mark.parametrize("row", ROWS, ids=lambda r: r.name)
def test_every_row_is_bound_to_a_registered_hook_or_a_response(row):
    assert row.bound_to
    for bound in row.bound_to:
        kind, _, rest = bound.partition(":")
        if kind == "hook":
            assert _is_registered(CLAUDE_CODE, tuple(rest.split(":"))), f"{bound} が hooks/hooks.json に無い"
        elif kind == "tool":
            assert rest in all_tool_descriptions(), f"{bound} という道具は無い"
        else:
            assert kind == "server", bound
            module, _, name = rest.partition(":")
            assert callable(getattr(importlib.import_module(module), name))


@pytest.mark.parametrize("row", [r for r in ROWS if "middleware" in str(r.bound_to)], ids=lambda r: r.name)
def test_rows_delivered_with_responses_are_registered_on_the_server(row):
    import src.main as main

    registered = {type(m).__name__ for m in main.mcp.middleware}
    names = [b.rpartition(":")[2] for b in row.bound_to if "middleware" in b]
    assert set(names) <= registered


@pytest.mark.parametrize("row", [r for r in ROWS if r.needs_hook], ids=lambda r: r.name)
def test_hook_rows_match_what_each_connection_registers(row):
    """hookだけが担う行は、つなぎ方の列が登録と揃う。遠隔と起動器なしの列はhookの登録からは決まらない。"""
    for connection in (CLAUDE_CODE, CODEX):
        ran = any(_is_registered(connection, h) for h in _hooks(row))
        assert (row.works_on[connection] in (YES, PART)) == ran, connection
    assert row.works_on[HOOKLESS] == NO


def test_every_registered_hook_is_in_the_table_or_declared_unrelated():
    """新しいhookは、表の行かOTHER_HOOKSのどちらかに入れる。"""
    registered = {s for events in _REGISTERED.values() for scripts in events.values() for s in scripts}
    in_table = {script for row in ROWS for _, script in _hooks(row)}
    assert registered - in_table - OTHER_HOOKS == set(), "src/handling_table.py の行か OTHER_HOOKS に足す"
    assert OTHER_HOOKS <= registered, "登録の無いhookが OTHER_HOOKS に残っている"
    assert not in_table & OTHER_HOOKS


def test_rows_are_complete():
    assert len({r.name for r in ROWS}) == len({r.title for r in ROWS}) == len(ROWS)
    assert {r.phase for r in ROWS} == set(PHASES.values())
    for row in ROWS:
        assert set(row.works_on) == set(CONNECTIONS), row.name
        assert set(row.works_on.values()) <= set(MARKS), row.name
        assert all((row.when, row.hands, row.forbids, row.evidence, row.runs_by)), row.name
        if row.beta:
            assert row.beta in beta.BETA_REVIEW_ON
        # 動かないつなぎ方があるのに何も知らせない行は、入れた人だけの働きに限る
        assert NO not in row.works_on.values() or row.tell or row.beta, row.name


def test_hooks_and_the_server_read_the_numbers_from_the_table():
    from hooks import (
        absent_ask_hook,
        ask_answer_rewake_hook,
        ask_waiter_hook,
        ask_wake,
        idle_sweep_hook,
        stop_hook,
        stop_notice_hook,
    )
    from src.infra import held_writes
    from src.services import (
        board_delivery_service,
        board_service,
        conflict_service,
        human_words_service,
        lost_ask_service,
        oneoff_autoclose_service,
        peer_matching,
        research_service,
        session_ledger_service,
        session_notes_service,
        stop_notice_service,
        tidy_service,
        unattended_pickup,
        warning_service,
    )

    used = {
        "wake_poll_seconds": [
            ask_wake.POLL_INTERVAL_SECONDS, ask_answer_rewake_hook.POLL_INTERVAL_SECONDS,
            absent_ask_hook.POLL_INTERVAL_SECONDS,
        ],
        "wait_limit_seconds": [
            ask_wake.WAIT_LIMIT_SECONDS, ask_answer_rewake_hook.WAIT_LIMIT_SECONDS,
            absent_ask_hook.WAIT_LIMIT_SECONDS, idle_sweep_hook.WAIT_LIMIT_SECONDS,
        ],
        "asker_yield_seconds": [ask_wake.YIELD_LIMIT_SECONDS],
        "parent_grace_seconds": [ask_wake.LINE_GRACE_SECONDS],
        "parent_stuck_seconds": [ask_wake.LINE_STUCK_SECONDS],
        "any_window_seconds": [ask_wake.IDLE_GRACE_SECONDS],
        "give_back_seconds": [ask_wake.IDLE_RETURN_SECONDS],
        "pickup_days": [
            ask_waiter_hook.PICKUP_DAYS, unattended_pickup.PICKUP_DAYS, warning_service.WAKE_DAYS,
            board_delivery_service._REPLY_DAYS,
        ],
        "human_recent_seconds": [warning_service.HUMAN_RECENT_SECONDS],
        "idle_sweep_minutes": [idle_sweep_hook.DEFAULT_MINUTES],
        "absent_ask_minutes": [absent_ask_hook.DEFAULT_MINUTES],
        "board_route_minutes": [board_service.ROUTE_AFTER_MINUTES],
        "board_reply_hours": [board_service.REPLY_WITHIN_HOURS],
        "unattended_delay_minutes": [unattended_pickup.DELAY_SECONDS // 60],
        "unattended_per_day": [unattended_pickup.MAX_ITEMS_PER_DAY],
        "stop_pace_seconds": [stop_notice_hook._PACE_SEC],
        "premise_wait_seconds": [stop_notice_hook._PREMISE_TIMEOUT_SEC],
        "premise_pause_seconds": [stop_notice_hook._PREMISE_PAUSE_SEC],
        "stop_followup_days": [stop_notice_service.ACTIVE_DAYS],
        "stop_agent_days": [stop_notice_service._AGENT_STOP_DAYS],
        "touch_grace_days": [oneoff_autoclose_service.TOUCH_GRACE_DAYS],
        "window_idle_minutes": [session_ledger_service.IDLE_TIMEOUT_SEC // 60],
        "overlap_moved_minutes": [peer_matching.PEER_MOVED_WITHIN_MIN],
        "overlap_per_response": [session_notes_service.PER_RESPONSE_MAX],
        "overlap_per_day": [session_notes_service.PER_DAY_MAX],
        "conflict_nudge_minutes": [conflict_service.NUDGE_SECONDS // 60],
        "lost_ask_days": [lost_ask_service._EXPIRE_DAYS],
        "lost_ask_anonymous_minutes": [lost_ask_service._ANONYMOUS_MINUTES],
        "human_words_days": [human_words_service.KEEP_DAYS],
        "human_words_shows": [human_words_service.SHOWN_MAX],
        "research_calls": [research_service.NUDGE_AFTER],
        "research_gap_minutes": [research_service.GAP_MINUTES],
        "resend_same_minutes": [held_writes._SAME_WRITE_SEC / 60],
        "resend_keep_days": [held_writes._REJECTED_KEEP_SEC / 86400],
        "tidy_settle_days": [tidy_service.SETTLE_DAYS],
        "tidy_rest_days": [tidy_service.REST_DAYS],
        "tidy_long_rest_days": [tidy_service.LONG_REST_DAYS],
        "tidy_tries": [tidy_service.MAX_TRIES],
        "tidy_window_hours": [tidy_service.SAME_WINDOW_HOURS],
        "turn_end_check_from": [stop_hook._CHECKIN_DEFER_TURNS],
        "turn_end_block_limit": [stop_hook._BLOCK_LIMIT],
    }
    assert {name: {amount(name)} for name in used} == {name: set(values) for name, values in used.items()}
    # ここで見ていない数は、環境変数の既定値として下のテストが見る
    assert set(VALUES) - set(used) == {n for n, v in VALUES.items() if v.env and v.read_by == "server"}


def test_the_stop_hook_looks_back_as_far_as_the_table_says():
    """hookは重いimportの前に自分の問い合わせで見る。サーバーの長さと食い違うと、届ける物があっても見落とす。"""
    from hooks import stop_notice_hook

    lengths = {
        name: set(re.findall(r"'-(\d+) days?'", " ".join(queries)))
        for name, queries in (
            ("stop_followup_days", stop_notice_hook._UNDELIVERED), ("stop_agent_days", stop_notice_hook._AGENT_STOPS),
        )
    }
    assert lengths == {name: {str(amount(name))} for name in lengths}


def test_every_notice_put_on_responses_is_in_the_table_or_declared_unrelated():
    """応答に知らせを足すmiddlewareが増えたら、表の行かここのどちらかに入れる。"""
    import src.main as main

    unrelated = {
        # 応答に知らせを足さない・引数を直す・失敗を残す
        "InflightMiddleware", "AgentIdentityMiddleware", "SignalCaptureMiddleware", "ArgAliasMiddleware",
        "UnrecordedWriteMiddleware", "RuleBaselineMiddleware", "HooklessInstructionsMiddleware",
        # 表の働きそのものを知らせる
        "ConnectionLimitsMiddleware",
        # 書いた資料の欠けを尋ねる・CALMの手入れを促す・話題の新着と知らせる相手の候補を添える
        "ResearchMiddleware", "MechanismNoticeMiddleware", "DeltaNotificationMiddleware", "DestinationCandidateMiddleware",
    }
    ours = {type(m).__name__ for m in main.mcp.middleware if type(m).__module__.startswith("src.")}
    in_table = {b.rpartition(":")[2] for row in ROWS for b in row.bound_to if b.startswith("server:src.middleware.")}
    assert ours - in_table - unrelated == set(), "src/handling_table.py の行か、関わらない物の一覧に足す"
    assert not in_table & unrelated


def test_wait_ends_before_the_registered_hook_timeout():
    config = json.loads(_HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    timeouts = {
        h["timeout"] for groups in config["hooks"].values() for g in groups for h in g["hooks"] if h.get("asyncRewake")
    }
    assert timeouts and all(amount("wait_limit_seconds") < t for t in timeouts)


@pytest.mark.parametrize("name", [n for n, v in VALUES.items() if v.env])
def test_env_defaults_in_registry_and_docs_match_the_table(name):
    value = VALUES[name]
    default = next(v.default for v in config_registry.ENV_VARS if v.name == value.env)
    assert default == str(value.amount)
    for doc in ("docs/setup.md", "skills/man/SKILL.md"):
        shown = re.search(rf"^\| `{value.env}` \| `([^`]*)`", (_ROOT / doc).read_text(encoding="utf-8"), re.MULTILINE)
        assert shown is None or shown[1] == str(value.amount), doc


def test_text_follows_the_numbers():
    """数だけを変えて文が前のまま残ることが無いよう、文の中の数はVALUESから組む。"""
    source = (_ROOT / "src" / "handling_table.py").read_text(encoding="utf-8")
    rows = source.split("ROWS: tuple", 1)[1]
    hand_written = re.findall(r"[0-9]+(?:秒|日|分(?!の)|件(?!に|ご)|回目)", rows)
    assert [h for h in hand_written if h not in ("1日", "1件")] == []


def test_body_names_the_row_on_every_line():
    titles = tuple(f"{r.title}｜" for r in ROWS)
    lines = handling_table.body().splitlines()
    assert all(line.startswith(titles) for line in lines)
    # 200字を超える行は文ごとに分けて比べられ、どの行の変更か分からなくなる
    assert max(map(len, lines)) <= 200


def test_missing_is_empty_only_where_hooks_run():
    assert handling_table.missing(CLAUDE_CODE) == []
    for connection in (CODEX, REMOTE, HOOKLESS):
        assert any("起きない" in t for t in handling_table.missing(connection))
    silent = handling_table.missing(CLAUDE_CODE, hooks_silent=True)
    assert silent and set(handling_table.missing(CODEX)) < set(silent)
