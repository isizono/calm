"""送り手のいなくなったaskの回答を、統合の作業（goalの条件で子・孫に結んだ作業）の窓や
後続のセッションが拾う仕組みの単体テスト。

- 作業の線（止めている作業とその上の統合の作業）のたどり方
- 拾い手のいない回答済みaskの判定（セッション台帳で生死を見る）
- check_inの応答（下の作業の拾い手のいないask）と、最初のcheck_inの一覧の目印
- Stopの待機: 統合の作業の窓が、止めている作業の窓と質問した窓に先を譲ってから起きる
- 次の発話の知らせ: 下の作業（孫まで）を止めていたaskの回答も知らせる
DBは実SQLite（temp_db）。
"""
import io
import json
from unittest.mock import patch

import pytest

from hooks import ask_waiter_hook as waiter
from hooks import ask_wake
from hooks.hook_state import HookState
from src.db import get_connection
from src.services import ask_handover_service as ah
from src.services import ask_service as ak
from src.services import checkin_notices_service as notices
from src.services.activity_service import add_activity
from src.services.checkin_tier_service import collect_and_assemble
from src.services.goal_service import set_goal

A = "sess-a"
B = "sess-b"


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch, temp_db, disable_embedding):
    monkeypatch.setenv("HOOK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CALM_DB_PATH", temp_db)
    monkeypatch.delenv("CLAUDE_PID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ATTENDED", raising=False)
    monkeypatch.setattr(waiter, "is_remote_connection", lambda: False)
    original = HookState.BASE_DIR
    HookState.BASE_DIR = tmp_path / "state"
    HookState.BASE_DIR.mkdir(parents=True, exist_ok=True)
    yield
    HookState.BASE_DIR = original


def _act(title: str) -> int:
    return add_activity(title=title, description="d", tags=["domain:test"], check_in=False)["activity_id"]


def _child_of(parent: int, child: int, handle: str) -> None:
    set_goal(parent, {"new": {"handle": handle, "statement": "s", "conditions": [
        {"statement": "c", "actor": "claude", "bound": {"type": "activity", "id": child}},
    ]}})


def _tree() -> tuple[int, int, int]:
    """統合 → 子 → 孫 の3段。"""
    top, mid, leaf = _act("統合"), _act("子"), _act("孫")
    _child_of(top, mid, "top-goal")
    _child_of(mid, leaf, "mid-goal")
    return top, mid, leaf


def _ask(act: int, *, requester: str | None = None) -> int:
    ask_id = ak.add_ask("Aでいい？", blocks=[act], tags=["domain:test"], notify=True)["id"]
    if requester:
        _sql("INSERT INTO ask_requesters (ask_id, requester_session_id) VALUES (?, ?)", ask_id, requester)
    return ask_id


def _sql(query: str, *params) -> None:
    conn = get_connection()
    try:
        conn.execute(query, params)
        conn.commit()
    finally:
        conn.close()


def _answer(ask_id: int, *, minutes_ago: int = 0) -> None:
    ak.answer_ask(ask_id, "それで")
    if minutes_ago:
        _sql("UPDATE asks SET answered_at = datetime('now', ?) WHERE id = ?", f"-{minutes_ago} minutes", ask_id)


def _live_session(session_id: str, activity_id: int | None = None, *, mode: str = "interactive") -> None:
    _sql(
        "INSERT INTO sessions (session_id, id_kind, mode, last_checkin_activity_id) VALUES (?, 'bridge', ?, ?)",
        session_id, mode, activity_id,
    )


def _end_session(session_id: str) -> None:
    _sql("UPDATE sessions SET ended_at = datetime('now'), ended_reason = 'unregister' WHERE session_id = ?", session_id)


def _orphaned(ask_ids=None, exclude=None) -> set[int]:
    conn = get_connection()
    try:
        return ah.get_orphaned_ask_ids(conn, 300, ask_ids=ask_ids, exclude_session_ids=exclude)
    finally:
        conn.close()


class TestLine:
    def test_ancestors_by_level_and_descendants(self):
        top, mid, leaf = _tree()
        conn = get_connection()
        try:
            assert ah.get_ancestor_levels(conn, [leaf]) == [[mid], [top]]
            assert ah.get_ancestor_levels(conn, [top]) == []
            assert ah.get_descendant_activity_ids(conn, top) == sorted([mid, leaf])
            assert ah.get_descendant_activity_ids(conn, leaf) == []
        finally:
            conn.close()

    def test_shared_goal_is_not_parent_child(self):
        a, b = _act("a"), _act("b")
        _child_of(a, b, "shared")
        conn = get_connection()
        try:
            goal_id = conn.execute("SELECT goal_id FROM goal_activities WHERE activity_id = ?", (a,)).fetchone()[0]
            conn.execute("INSERT INTO goal_activities (goal_id, activity_id) VALUES (?, ?)", (goal_id, b))
            conn.commit()
            assert ah.get_ancestor_levels(conn, [b]) == []
            assert ah.get_descendant_activity_ids(conn, a) == []
        finally:
            conn.close()

    def test_cycle_is_bounded(self):
        a, b = _act("a"), _act("b")
        _child_of(a, b, "ga")
        _child_of(b, a, "gb")
        conn = get_connection()
        try:
            assert ah.get_ancestor_levels(conn, [b]) == [[a]]
            assert ah.get_descendant_activity_ids(conn, a) == [b]
        finally:
            conn.close()


class TestOrphaned:
    def test_nobody_alive_after_grace_is_orphaned(self):
        _, mid, leaf = _tree()
        ask_id = _ask(leaf, requester=A)
        _answer(ask_id, minutes_ago=10)
        assert _orphaned() == {ask_id}

    def test_within_grace_is_not_orphaned(self):
        _, _, leaf = _tree()
        ask_id = _ask(leaf)
        _answer(ask_id)
        assert _orphaned() == set()

    def test_live_requester_or_live_session_on_the_line_keeps_it(self):
        top, mid, leaf = _tree()
        ask_id = _ask(leaf, requester=A)
        _answer(ask_id, minutes_ago=10)
        _live_session(A)
        assert _orphaned() == set()
        _end_session(A)
        _live_session(B, top)  # 統合の作業にcheck_in中の窓がいる
        assert _orphaned() == set()
        assert _orphaned(exclude=[B]) == {ask_id}
        _end_session(B)
        assert _orphaned() == {ask_id}

    def test_meta_ask_without_blocks_is_orphaned_when_requester_is_gone(self):
        ask_id = ak.add_ask("置き場は？", blocks=[], tags=["domain:test"], kind="meta")["id"]
        _sql("INSERT INTO ask_requesters (ask_id, requester_session_id) VALUES (?, ?)", ask_id, A)
        _answer(ask_id, minutes_ago=10)
        _live_session(A)
        assert _orphaned() == set()
        _end_session(A)
        assert _orphaned() == {ask_id}

    def test_excluded_caller_still_counts_as_requester(self):
        _, _, leaf = _tree()
        ask_id = _ask(leaf, requester=A)
        _answer(ask_id, minutes_ago=10)
        _live_session(A)
        assert _orphaned(exclude=[A]) == set()

    def test_stale_heartbeat_or_headless_on_the_line_does_not_keep_it(self):
        top, _, leaf = _tree()
        ask_id = _ask(leaf)
        _answer(ask_id, minutes_ago=10)
        _live_session(B, top)
        _sql("UPDATE sessions SET last_heartbeat_at = datetime('now', '-1 hour') WHERE session_id = ?", B)
        assert _orphaned() == {ask_id}
        _live_session("bg", top, mode="headless")
        assert _orphaned() == {ask_id}

    def test_triaged_ask_is_not_orphaned(self):
        _, _, leaf = _tree()
        ask_id = _ask(leaf)
        _answer(ask_id, minutes_ago=10)
        ak.triage_ask(ask_id, action="dismiss", dismiss_reason="不要")
        assert _orphaned() == set()


    def test_levels_by_ask_match_single_walk(self):
        top, mid, leaf = _tree()
        other = _act("別")
        conn = get_connection()
        try:
            by_ask = ah.get_ancestor_levels_by_ask(conn, {1: [leaf], 2: [mid, leaf], 3: [other]})
            for ask_id, blocks in ((1, [leaf]), (2, [mid, leaf]), (3, [other])):
                assert by_ask[ask_id] == ah.get_ancestor_levels(conn, blocks)
        finally:
            conn.close()


class TestCheckIn:
    def test_parent_check_in_shows_orphaned_answer_below_with_guide(self):
        top, mid, leaf = _tree()
        ask_id = _ask(leaf)
        _answer(ask_id, minutes_ago=10)
        frame = collect_and_assemble(top)["control"]["orphan_asks"]
        assert [i["id_raw"] for i in frame["items"]] == [ask_id]
        item = frame["items"][0]
        assert item["answer_body"] == "それで" and item["activity"] == "孫"
        from src.services.checkin_tier_service import _ORPHAN_ASKS_GUIDE

        assert frame["guide"] == _ORPHAN_ASKS_GUIDE

    def test_not_shown_while_someone_is_on_the_work(self):
        top, mid, leaf = _tree()
        ask_id = _ask(leaf)
        _answer(ask_id, minutes_ago=10)
        _live_session(B, leaf)
        assert "orphan_asks" not in collect_and_assemble(top)["control"]

    def test_own_asks_stay_in_own_frame(self):
        top, _, _ = _tree()
        ask_id = _ask(top)
        _answer(ask_id, minutes_ago=10)
        control = collect_and_assemble(top)["control"]
        assert "orphan_asks" not in control
        assert [a["id_raw"] for a in control["asks"]["awaiting_triage"]] == [ask_id]


    def test_listed_once_not_also_in_neighbor_asks(self):
        _, mid, leaf = _tree()
        ask_id = _ask(leaf)
        _answer(ask_id, minutes_ago=10)
        control = collect_and_assemble(mid)["control"]
        assert [i["id_raw"] for i in control["orphan_asks"]["items"]] == [ask_id]
        assert "neighbor_asks" not in control

    def test_callers_own_ask_is_not_offered_as_orphaned(self):
        top, _, leaf = _tree()
        ask_id = _ask(leaf, requester=A)
        _answer(ask_id, minutes_ago=10)
        _live_session(A, top)
        assert "orphan_asks" not in collect_and_assemble(top, session_id=A)["control"]

    def test_headless_or_subagent_caller_gets_no_frame(self, monkeypatch):
        top, _, leaf = _tree()
        ask_id = _ask(leaf)
        _answer(ask_id, minutes_ago=10)
        _live_session("bg", None, mode="headless")
        assert "orphan_asks" not in collect_and_assemble(top, session_id="bg")["control"]
        from src.infra import session_identity

        token = session_identity.set_current_agent_id("agent-1")
        try:
            assert "orphan_asks" not in collect_and_assemble(top)["control"]
        finally:
            session_identity.reset_current_agent_id(token)


class TestNoticesMark:
    def test_orphaned_ask_is_marked_with_pickup_steps(self, monkeypatch):
        _, _, leaf = _tree()
        orphan = _ask(leaf)
        _answer(orphan, minutes_ago=10)
        fresh = _ask(leaf)
        _answer(fresh)
        monkeypatch.setattr(notices.session_identity, "get_bridge_session_id", lambda: None)
        conn = get_connection()
        try:
            text = notices._build_open_asks_section(conn)
        finally:
            conn.close()
        lines = text.splitlines()
        assert any(f"#{orphan}" in line and notices._ORPHAN_MARK in line for line in lines)
        assert not any(f"#{fresh}" in line and notices._ORPHAN_MARK in line for line in lines)
        cta = lines.index(notices._ORPHAN_CTA)
        marked = next(i for i, line in enumerate(lines) if f"#{orphan}" in line)
        assert cta > marked

    def test_no_steps_when_no_marked_line_is_shown(self, monkeypatch):
        _, _, leaf = _tree()
        fresh = _ask(leaf)
        _answer(fresh)
        monkeypatch.setattr(notices.session_identity, "get_bridge_session_id", lambda: None)
        conn = get_connection()
        try:
            text = notices._build_open_asks_section(conn)
        finally:
            conn.close()
        assert f"#{fresh}" in text
        assert notices._ORPHAN_MARK not in text and notices._ORPHAN_CTA not in text

    def test_headless_caller_gets_mark_but_no_steps(self, monkeypatch):
        _, _, leaf = _tree()
        orphan = _ask(leaf)
        _answer(orphan, minutes_ago=10)
        _live_session("bg", None, mode="headless")
        monkeypatch.setattr(notices.session_identity, "get_bridge_session_id", lambda: "bg")
        conn = get_connection()
        try:
            text = notices._build_open_asks_section(conn)
        finally:
            conn.close()
        assert notices._ORPHAN_MARK in text
        assert notices._ORPHAN_CTA not in text


class TestDecideForLineWaiter:
    def test_waits_through_grace_then_nearest_level_wins(self):
        ask_wake.register_waiter(10, A, "ga", 100.0)  # 祖父
        ask_wake.register_waiter(20, B, "gb", 90.0)  # 親（近い段）
        levels = [[20], [10]]
        grace = ask_wake.LINE_GRACE_SECONDS
        assert ask_wake.decide_for_line_waiter(9, [30], levels, B, "gb", 100.0, grace - 1) == "wait"
        assert ask_wake.decide_for_line_waiter(9, [30], levels, A, "ga", 100.0, grace) == "wait"
        assert ask_wake.decide_for_line_waiter(9, [30], levels, B, "gb", 100.0, grace) == "wake"
        assert ask_wake.decide_for_line_waiter(9, [30], levels, B, "gb", 100.0, grace) == "skip"

    def test_yields_to_live_asker_until_stuck(self):
        ask_wake.register_waiter(20, B, "gb", 100.0)
        grace, stuck = ask_wake.LINE_GRACE_SECONDS, ask_wake.LINE_STUCK_SECONDS
        assert ask_wake.decide_for_line_waiter(9, [30], [[20]], B, "gb", 100.0, grace, asker_alive=True) == "wait"
        assert ask_wake.decide_for_line_waiter(9, [30], [[20]], B, "gb", 100.0, stuck, asker_alive=True) == "wake"

    def test_yields_to_live_blocks_waiter_until_stuck(self):
        ask_wake.register_waiter(30, A, "ga", 100.0)  # 止めている作業の窓
        ask_wake.register_waiter(20, B, "gb", 100.0)
        grace = ask_wake.LINE_GRACE_SECONDS
        assert ask_wake.decide_for_line_waiter(9, [30], [[20]], B, "gb", 100.0, grace) == "wait"
        stuck = ask_wake.LINE_STUCK_SECONDS
        assert ask_wake.decide_for_line_waiter(9, [30], [[20]], B, "gb", 100.0, stuck) == "wake"


def _mechanism_since_long_ago() -> None:
    """この仕組みを入れたのは回答よりずっと前（名簿の起点の印を1日前にする）。"""
    import os
    import time

    old = time.time() - 86400
    for kind, name in (("", f"since_{ask_wake._db_key()}"), ("line", f"since_line_{ask_wake._db_key()}")):
        ask_wake.pickup_since(0.0, kind=kind)
        os.utime(ask_wake._dir("ask_claims").parent / name, (old, old))


def _run_waiter(session: str, *, sleep, now) -> tuple[int, str]:
    payload = {"session_id": session, "hook_event_name": "Stop"}
    stderr = io.StringIO()
    with patch.object(waiter.sys, "stdin", io.StringIO(json.dumps(payload))), \
         patch.object(waiter.sys, "stderr", stderr):
        code = waiter.main(sleep=sleep, now=now)
    return code, stderr.getvalue()


def _clock(*effects, start=1000.0, step=15.0):
    clock = [start]
    calls = []

    def _sleep(_s):
        calls.append(_s)
        i = len(calls) - 1
        if i < len(effects) and effects[i] is not None:
            effects[i]()
        clock[0] += step
        if len(calls) > 2000:
            raise RuntimeError("runaway wait")

    return _sleep, (lambda: clock[0])


class TestWaiterOnParent:
    def test_parent_window_picks_up_answer_below_after_grace(self):
        top, _, leaf = _tree()
        ask_id = _ask(leaf)
        _mechanism_since_long_ago()
        _answer(ask_id, minutes_ago=10)  # 質問した窓は閉じていた
        HookState(B).set_checked_in_activity(top)
        sleep, now = _clock()
        code, stderr = _run_waiter(B, sleep=sleep, now=now)
        expected = waiter._LINE_TEMPLATE.format(ids=f"#{ask_id}", id_list=str(ask_id))
        assert code == 2 and expected in stderr
        assert ask_wake.is_claimed(ask_id)
        assert ask_id in HookState(B).get_delivered_ask_ids()

    def test_parent_window_does_not_take_a_fresh_answer(self):
        top, _, leaf = _tree()
        ask_id = _ask(leaf)
        _mechanism_since_long_ago()
        _answer(ask_id)
        HookState(B).set_checked_in_activity(top)
        sleep, now = _clock(None, None, None, lambda: HookState(B).set_ask_waiter_gen("newer"))
        assert _run_waiter(B, sleep=sleep, now=now) == (0, "")
        assert not ask_wake.is_claimed(ask_id)

    def test_parent_window_ignores_answer_someone_claimed(self):
        top, _, leaf = _tree()
        ask_id = _ask(leaf)
        _mechanism_since_long_ago()
        _answer(ask_id, minutes_ago=10)
        ask_wake.claim(ask_id, A)
        HookState(B).set_checked_in_activity(top)
        sleep, now = _clock(None, None, lambda: HookState(B).set_ask_waiter_gen("newer"))
        assert _run_waiter(B, sleep=sleep, now=now) == (0, "")

    def test_answers_from_before_line_pickup_started_do_not_wake(self):
        top, _, leaf = _tree()
        ask_id = _ask(leaf)
        _answer(ask_id, minutes_ago=10)  # 下の作業の拾い上げを始める前の回答
        import os
        import time

        # 自分の作業のaskを拾う仕組みはずっと前からある
        ask_wake.pickup_since(0.0)
        old = time.time() - 86400
        os.utime(ask_wake._dir("ask_claims").parent / f"since_{ask_wake._db_key()}", (old, old))
        HookState(B).set_checked_in_activity(top)

        sleep, now = _clock(None, None, lambda: HookState(B).set_ask_waiter_gen("newer"), start=time.time())
        assert _run_waiter(B, sleep=sleep, now=now) == (0, "")
        assert not ask_wake.is_claimed(ask_id)


class TestNextPromptNotice:
    def test_answers_below_including_grandchildren_are_listed(self):
        top, _, leaf = _tree()
        ask_id = _ask(leaf)
        conn = get_connection()
        try:
            since = conn.execute("SELECT datetime('now', '-1 minute')").fetchone()[0]
            _answer(ask_id)
            ids = [a["id_raw"] for a in ah.get_asks_answered_since(conn, top, since)]
        finally:
            conn.close()
        assert ids == [ask_id]
