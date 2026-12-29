"""hooks/ask_notify_section.py の単体テスト。

UserPromptSubmit hookが使う、tracked_ask_ids（HookState）を
get_asksで直接照会して表示・消費するロジックを、実DB + 実HookStateファイルで
検証する（identity解決には一切触れない経路であることの確認も兼ねる）。
"""

import pytest

from hooks.ask_notify_section import build_ask_notify_lines
from hooks.hook_state import HookState
from src.services import ask_service as ak
from src.services.activity_service import add_activity


def _make_activity() -> int:
    return add_activity(
        title="a1", description="d", tags=["domain:test"], check_in=False
    )["activity_id"]


@pytest.fixture
def hook_state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
    return tmp_path


SESSION_ID = "sess-ask-notify-1"


class TestBuildAskNotifyLines:
    def test_no_session_id_returns_empty(self, temp_db, hook_state_dir):
        assert build_ask_notify_lines(None) == []
        assert build_ask_notify_lines("") == []

    def test_no_tracked_ids_returns_empty(self, temp_db, hook_state_dir):
        assert build_ask_notify_lines(SESSION_ID) == []

    def test_still_open_ask_produces_no_lines_and_stays_tracked(self, temp_db, hook_state_dir):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        state = HookState(SESSION_ID)
        state.add_tracked_ask_ids([r1["id"]])

        lines = build_ask_notify_lines(SESSION_ID)

        assert lines == []
        assert state.get_tracked_ask_ids() == [r1["id"]]

    def test_answered_ask_is_reported_and_consumed(self, temp_db, hook_state_dir):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "the answer")
        state = HookState(SESSION_ID)
        state.add_tracked_ask_ids([r1["id"]])

        lines = build_ask_notify_lines(SESSION_ID)

        assert len(lines) == 2  # ヘッダ行 + 1件
        assert "q1" in lines[1]
        assert "get_asks" in lines[1]
        assert "the answer" not in lines[1]  # 回答本文はhook経由で注入しない
        assert state.get_tracked_ask_ids() == []

    def test_dismissed_ask_is_reported_and_consumed(self, temp_db, hook_state_dir):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "the answer")
        ak.triage_ask(r1["id"], "dismiss", dismiss_reason="not needed")
        state = HookState(SESSION_ID)
        state.add_tracked_ask_ids([r1["id"]])

        lines = build_ask_notify_lines(SESSION_ID)

        assert any("却下" in line and "not needed" in line for line in lines)
        assert state.get_tracked_ask_ids() == []

    def test_mixed_open_and_resolved_only_consumes_resolved(self, temp_db, hook_state_dir):
        act = _make_activity()
        r1 = ak.add_ask("still open", tags=["domain:test"], blocks=[act])
        r2 = ak.add_ask("already answered", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r2["id"], "done")
        state = HookState(SESSION_ID)
        state.add_tracked_ask_ids([r1["id"], r2["id"]])

        lines = build_ask_notify_lines(SESSION_ID)

        assert len(lines) == 2  # ヘッダ行 + r2の1件のみ
        assert "already answered" in lines[1]
        assert state.get_tracked_ask_ids() == [r1["id"]]

    def test_second_call_after_consumption_returns_empty(self, temp_db, hook_state_dir):
        """一度消費されたaskは、以降の呼び出しで再表示されない。"""
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "the answer")
        state = HookState(SESSION_ID)
        state.add_tracked_ask_ids([r1["id"]])

        first = build_ask_notify_lines(SESSION_ID)
        second = build_ask_notify_lines(SESSION_ID)

        assert first != []
        assert second == []


class TestNotifySectionSkipsWhatNeedsNoNotice:
    def test_notify_false_ask_is_not_reported_and_untracked(self, temp_db, hook_state_dir):
        act = _make_activity()
        r1 = ak.add_ask("q-mute", tags=["domain:test"], blocks=[act], notify=False)
        ak.answer_ask(r1["id"], "a")
        state = HookState(SESSION_ID)
        state.add_tracked_ask_ids([r1["id"]])

        assert build_ask_notify_lines(SESSION_ID) == []
        assert state.get_tracked_ask_ids() == []

    def test_notify_false_ask_shared_with_another_requester_is_still_reported(
        self, temp_db, hook_state_dir
    ):
        act = _make_activity()
        r1 = ak.add_ask("q-shared", tags=["domain:test"], blocks=[act], notify=False, session_id="a")
        ak.add_ask("q-shared", tags=["domain:test"], blocks=[act], notify=True, session_id="b")
        ak.answer_ask(r1["id"], "a")
        state = HookState(SESSION_ID)
        state.add_tracked_ask_ids([r1["id"]])

        lines = build_ask_notify_lines(SESSION_ID)

        assert any("q-shared" in line for line in lines)

    def test_ask_shared_by_two_requesters_is_reported_even_if_both_asked_without_notice(
        self, temp_db, hook_state_dir
    ):
        """通知希望はaskに1つしか持たず最初に積んだ側の値なので、2件目の要求元の希望は
        読めない。要求元が2件以上なら、両方notify=Falseで積んでいても知らせる。"""
        act = _make_activity()
        r1 = ak.add_ask("q-both", tags=["domain:test"], blocks=[act], notify=False, session_id="a")
        ak.add_ask("q-both", tags=["domain:test"], blocks=[act], notify=False, session_id="b")
        ak.answer_ask(r1["id"], "a")
        state = HookState(SESSION_ID)
        state.add_tracked_ask_ids([r1["id"]])

        lines = build_ask_notify_lines(SESSION_ID)

        assert any("q-both" in line for line in lines)

    def test_already_delivered_ask_is_not_reported_again(self, temp_db, hook_state_dir):
        act = _make_activity()
        r1 = ak.add_ask("q-del", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a")
        state = HookState(SESSION_ID)
        state.mark_asks_delivered([r1["id"]])
        state.add_tracked_ask_ids([r1["id"]])  # 別のhookが追跡に足し直した場合

        assert build_ask_notify_lines(SESSION_ID) == []

    def test_reported_ask_is_marked_delivered(self, temp_db, hook_state_dir):
        act = _make_activity()
        r1 = ak.add_ask("q-d", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a")
        state = HookState(SESSION_ID)
        state.add_tracked_ask_ids([r1["id"]])

        build_ask_notify_lines(SESSION_ID)

        assert state.get_delivered_ask_ids() == {r1["id"]}


class TestBuildOpenAskReminderLines:
    """人が戻ったとき、このセッションが積んでまだ開いているaskを一度だけ知らせる。"""

    def test_open_tracked_ask_is_listed_once(self, temp_db, hook_state_dir):
        from hooks.ask_notify_section import (
            build_open_ask_reminder_lines,
            mark_open_asks_reminded,
        )

        act = _make_activity()
        r1 = ak.add_ask("# 配色\n決めてほしいこと: 青か赤か", tags=["domain:test"], blocks=[act])
        state = HookState(SESSION_ID)
        state.add_tracked_ask_ids([r1["id"]])

        lines, ids = build_open_ask_reminder_lines(SESSION_ID)
        assert ids == [r1["id"]]
        assert len(lines) == 2 and f"(#{r1['id']})" in lines[1]
        # 印を付けるまでは何度でも同じ行を返す（出せなかった分を落とさない）
        assert build_open_ask_reminder_lines(SESSION_ID)[1] == [r1["id"]]

        mark_open_asks_reminded(SESSION_ID, ids)
        assert build_open_ask_reminder_lines(SESSION_ID) == ([], [])
        # 追跡は続ける（回答が来たら従来どおり知らせる）
        assert state.get_tracked_ask_ids() == [r1["id"]]

    def test_closed_or_untracked_asks_are_not_listed(self, temp_db, hook_state_dir):
        from hooks.ask_notify_section import build_open_ask_reminder_lines

        act = _make_activity()
        answered = ak.add_ask("q-answered", tags=["domain:test"], blocks=[act])
        ak.answer_ask(answered["id"], "a")
        ak.add_ask("q-other-session", tags=["domain:test"], blocks=[act])
        HookState(SESSION_ID).add_tracked_ask_ids([answered["id"]])

        assert build_open_ask_reminder_lines(SESSION_ID) == ([], [])
        assert build_open_ask_reminder_lines(None) == ([], [])

    def test_merged_ask_shared_with_another_session_is_not_listed(self, temp_db, hook_state_dir):
        from hooks.ask_notify_section import build_open_ask_reminder_lines
        from src.db import get_connection

        act = _make_activity()
        r1 = ak.add_ask("q-shared", tags=["domain:test"], blocks=[act])
        conn = get_connection()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO ask_requesters (ask_id, requester_session_id) VALUES (?, ?), (?, ?)",
                (r1["id"], "sess-a", r1["id"], "sess-b"),
            )
            conn.commit()
        finally:
            conn.close()
        HookState(SESSION_ID).add_tracked_ask_ids([r1["id"]])

        assert build_open_ask_reminder_lines(SESSION_ID) == ([], [])

    def test_ask_filed_without_notify_is_still_listed(self, temp_db, hook_state_dir):
        """通知を外したaskも人の受け箱には残るので知らせる。"""
        from hooks.ask_notify_section import build_open_ask_reminder_lines

        act = _make_activity()
        r1 = ak.add_ask("q-muted", tags=["domain:test"], blocks=[act], notify=False)
        HookState(SESSION_ID).add_tracked_ask_ids([r1["id"]])

        assert build_open_ask_reminder_lines(SESSION_ID)[1] == [r1["id"]]


class TestNearQuestions:
    """人の発言に近い、まだ答えの出ていない問いを3件まで見せる。"""

    @pytest.fixture(autouse=True)
    def _setup(self, temp_db, hook_state_dir, disable_embedding):
        self.act = _make_activity()

    def _ask(self, question: str) -> int:
        return ak.add_ask(question, tags=["domain:test"], blocks=[self.act])["id"]

    def _lines(self, prompt: str):
        from hooks.ask_notify_section import build_open_ask_reminder_lines

        return build_open_ask_reminder_lines(SESSION_ID, prompt)

    def test_question_from_another_window_is_shown_when_the_reply_is_near(self):
        from hooks.ask_notify_section import mark_open_asks_reminded

        near = self._ask("請求書をGmailで先方へ送ってよいか")
        self._ask("ローカルLLMをKubernetesで動かしてよいか")
        prompt = "請求書はGmailで送っておいて。" + "ついでに別の話もしたい。" * 6

        lines, ids = self._lines(prompt)

        assert ids == [near]
        assert "別の窓の問い" in lines[1]
        mark_open_asks_reminded(SESSION_ID, ids)
        assert self._lines(prompt) == ([], [])

    def test_unrelated_talk_shows_nothing(self):
        self._ask("請求書をGmailで先方へ送ってよいか")
        assert self._lines("観葉植物の水やりを手伝って") == ([], [])

    def test_short_reply_is_read_with_the_request_it_answers(self):
        near = self._ask("請求書をGmailで先方へ送ってよいか")
        assert self._lines("Bでいいよ") == ([], [])
        HookState(SESSION_ID).set_last_request("請求書をGmailで送るか決めてください")
        assert self._lines("Bでいいよ")[1] == [near]

    def test_only_three_are_listed_and_the_rest_are_counted(self):
        for i in range(5):
            self._ask(f"請求書をGmailで送ってよいか（{i}社目）")
        lines, ids = self._lines("請求書はGmailで送って")
        assert len(ids) == 3
        assert len(lines) == 5
        assert lines[-1].startswith("- ほか2件")

    def test_own_question_told_before_is_shown_again_when_the_reply_is_near(self):
        from hooks.ask_notify_section import mark_open_asks_reminded

        own = self._ask("請求書をGmailで先方へ送ってよいか")
        state = HookState(SESSION_ID)
        state.add_tracked_ask_ids([own])
        state.add_reminded_open_ask_ids([own])
        assert self._lines("観葉植物の話")[1] == []
        lines, ids = self._lines("請求書はGmailで送って")
        assert ids == [own]
        assert "別の窓の問い" not in lines[1]
        mark_open_asks_reminded(SESSION_ID, ids)
        assert self._lines("請求書はGmailで送って")[1] == []
