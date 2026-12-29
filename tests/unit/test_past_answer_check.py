"""人に問いを出すときに、人の前の答えを照らして1回だけ止めるかのテスト。

返事の終わり（stop_hook）と質問の道具の直前（ask_recheck_hook）を、実DBとフックの入出力で確かめる。
"""
import io
import json

import pytest

from src.db import get_connection
from src.services import ask_service as ak
from src.services import decision_service as ds
from src.services import instruction_scope_service, retract_service
from src.services import past_answer_check_service as pac
from src.services.activity_service import add_activity
from src.services.relation_service import add_relation
from src.services.subject_service import set_subject
from src.services.topic_service import add_topic

QUESTION = "売上レポートのCSVの区切り文字は何にするか"
AGAIN = "売上レポートのCSVの区切り文字は何にしますか"


@pytest.fixture(autouse=True)
def _no_embedding(disable_embedding):
    """照合は語で行い、埋め込みを使わない。"""


def _decide(question=QUESTION, chosen="タブ", decided_by="human", tag="domain:test", title="区切り文字を決めた") -> int:
    topic_id = add_topic(title="レポート", description="d", tags=[tag])["topic_id"]
    return ds.add_decisions([{
        "topic_id": topic_id, "title": title, "decision": title, "reason": "r",
        "ask": {"question": question, "chosen": chosen, "decided_by": decided_by},
    }])["created"][0]["decision_id"]


def _find(question=AGAIN, *, offers=(), **kw) -> list[str]:
    conn = get_connection()
    try:
        questions = [question] if question else []
        return [a.answer for a in pac.find_past_answers(conn, questions=questions, offers=offers, **kw)]
    finally:
        conn.close()


def _message(question=AGAIN, body="集計を直しました。") -> str:
    return f"{body}\n\n## 依頼\n作業: 集計\n決めてほしいこと: {question}\nA: タブ\nB: カンマ\nおすすめ: A\n"


class _Hooks:
    def __init__(self, monkeypatch, tmp_path):
        self.mp, self.dir = monkeypatch, tmp_path
        self.transcript = tmp_path / "t.jsonl"
        self.transcript.write_text("")
        monkeypatch.setenv("HOOK_STATE_DIR", str(tmp_path / "state"))

    def _run(self, main, data) -> dict:
        self.mp.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "cli-a", **data})))
        out = io.StringIO()
        self.mp.setattr("sys.stdout", out)
        main()
        return json.loads(out.getvalue().strip() or "{}")

    def stop(self, message, **data) -> str | None:
        from hooks import stop_hook

        out = self._run(stop_hook.main, {
            "transcript_path": str(self.transcript), "last_assistant_message": message, **data,
        })
        return out["reason"] if out.get("decision") == "block" else None

    def ask(self, *questions, **data) -> str | None:
        from hooks import ask_recheck_hook

        out = self._run(ask_recheck_hook.main, {
            "tool_name": "AskUserQuestion", "tool_input": {"questions": [{"question": q} for q in questions]}, **data,
        }).get("hookSpecificOutput", {})
        return out["permissionDecisionReason"] if out.get("permissionDecision") == "deny" else None


@pytest.fixture
def hooks(temp_db, monkeypatch, tmp_path):
    from hooks.hook_state import HookState

    monkeypatch.setattr(HookState, "BASE_DIR", tmp_path / "state")
    return _Hooks(monkeypatch, tmp_path)


# ---- どの答えで止めるか ----


def test_human_answer_to_the_same_question_is_found(temp_db):
    _decide()
    assert _find() == ["タブ"]


def test_answered_ask_without_decision_is_found(temp_db):
    activity = add_activity(title="[作業] 集計", description="d", tags=["domain:test"], check_in=False)["activity_id"]
    ask_id = ak.add_ask(QUESTION, blocks=[activity], tags=["domain:test"], notify=False)["id"]
    assert _find() == []
    ak.answer_ask(ask_id, "タブ", decided_by="human")
    assert _find() == ["タブ"]


@pytest.mark.parametrize("question", [
    "売上レポートの配布先は誰にするか",
    "売上レポート3のCSVの区切り文字は何にするか",
])
def test_different_question_is_not_found(temp_db, question):
    _decide()
    assert _find(question) == []


def test_question_without_a_subject_is_not_found(temp_db):
    _decide("どうしますか")
    assert _find("どうしますか") == []


def test_answer_chosen_by_claude_is_not_found(temp_db):
    _decide(decided_by="claude")
    assert _find() == []


def test_replaced_or_retracted_answer_is_not_found(temp_db):
    old = _decide()
    topic_id = add_topic(title="t", description="d", tags=["domain:test"])["topic_id"]
    new = ds.add_decisions([{"topic_id": topic_id, "title": "決め直し", "decision": "カンマにする", "reason": "r"}])
    add_relation("decision", new["created"][0]["decision_id"],
                 [{"type": "decision", "ids": [old]}], relation_type="supersedes")
    assert _find() == []
    newer = _decide(chosen="セミコロン")
    assert _find() == ["セミコロン"]
    retract_service.retract("decision", [newer])
    assert _find() == []


def test_answer_from_another_domain_is_not_found(temp_db):
    _decide(tag="domain:other")
    here = add_activity(title="[作業] 集計", description="d", tags=["domain:test"], check_in=False)["activity_id"]
    assert _find(activity_id=here) == []
    assert _find() == ["タブ"]


@pytest.mark.parametrize(("answer", "found"), [
    ("いいよ", False),
    ("問題ない", False),
    ("気にしないで進めて", False),
    ("確認はいらないので進めて", False),
    ("今は眠っているので使えない", True),
    ("本番では回さない", True),
])
def test_permission_is_reused_only_when_refused(temp_db, answer, found):
    _decide("Linux機で集計ジョブを回してよいか", answer)
    assert bool(_find("Linux機で集計ジョブを回してもよいですか")) is found


@pytest.mark.parametrize(("question", "answer"), [
    ("テスト環境のデータベースを削除しますか", "はい"),
    ("テスト環境のデータベースを削除しますか", "はい、残さないで"),
    ("テスト環境のサーバーを止めますか", "止めて"),
    ("本番へのデプロイはどうしますか", "進めて"),
    ("リリースタグを切ることの可否", "OK"),
    ("集計レポートの宛名を直しますか", "はい"),
])
def test_earlier_consent_to_an_action_is_not_reused(temp_db, question, answer):
    """前の許しを「この答えのとおりに進め」と返すと、許していない今回の分まで実行してしまう。"""
    _decide(question, answer)
    assert _find(question) == []


@pytest.mark.parametrize("question", ["このPRをマージしてよいか", "この画面の背景の色は何にするか"])
def test_question_pointing_at_something_unnamed_is_not_found(temp_db, question):
    _decide(question, "まだだめ")
    assert _find(question) == []


@pytest.mark.parametrize("answer", ["あとで決める", "まだ決めてない", "保留"])
def test_undecided_answer_is_not_found(temp_db, answer):
    _decide(chosen="タブ")
    _decide(chosen=answer)
    assert _find() == []


def test_request_for_work_is_not_a_question(temp_db):
    _decide("GitHubのトークンを更新してください", "やった")
    assert pac.questions_in("GitHubのトークンを更新してください") == []


def test_alias_and_misheard_name_count_as_the_same_word(temp_db):
    set_subject("linux-desktop", kind="machine", name="Linuxデスクトップ", aliases=["Linux機", "リナックス木"])
    _decide("Linux機の電源設定は何にするか", "常時オン")
    assert _find("リナックス木の電源設定は何にする？") == ["常時オン"]
    assert _find("Mac miniの電源設定は何にする？") == []


# ---- 問いと一言の抜き出し ----


def test_questions_are_taken_without_choices_and_recommendation():
    text = (
        "作業: 集計\n**決めてほしいこと1:** 区切り文字は何にする\nA: タブ？\nB: カンマ\nおすすめ: Aでよいか\n"
        "- 決めてほしいこと:\n  配布先は誰にする\n"
        "急ぎです。締切はいつですか？"
    )
    assert pac.questions_in(text) == ["区切り文字は何にする", "配布先は誰にする", "締切はいつですか？"]


@pytest.mark.parametrize("closing", [
    "CSVの区切り文字はタブにしました。変えたければ言ってください。",
    "CSVの区切り文字はタブにしました。\n\n変えたい場合は教えてください。",
    "CSVの区切り文字は前と同じタブです。必要なら変えられます。",
])
def test_change_offer_on_a_human_answer_is_found(temp_db, closing):
    _decide()
    assert _find(None, offers=pac.change_offers_in(f"直しました。\n\n{closing}")) == ["タブ"]


@pytest.mark.parametrize("closing", [
    "CSVの区切り文字は前に聞いたとおりタブにしました。",
    "見出しの色は青にしました。変えたければ言ってください。",
    "CSVの区切り文字はタブです。手順が必要なら教えてください。",
    "CSVの区切り文字はタブです。必要なら手順も書くので言ってください。",
])
def test_plain_report_and_claudes_own_choice_are_not_found(temp_db, closing):
    _decide()
    assert _find(None, offers=pac.change_offers_in(closing)) == []


# ---- 止め方 ----


def test_stop_blocks_once_and_shows_the_answer(hooks):
    _decide()
    reason = hooks.stop(_message())
    assert "タブ" in reason and QUESTION in reason
    assert hooks.stop(_message()) is None
    # 止めた次の回は上限で通るので、さらに次でも止まらないことまで見る
    assert hooks.stop(_message()) is None


def test_many_answers_in_one_reply_are_marked_at_once(hooks):
    questions = [f"売上レポートの{x}は何にするか" for x in ("区切り文字", "見出し書式", "保存場所", "配布時刻", "印刷用紙", "印刷余白")]
    for q in questions:
        _decide(q, f"値{q[7:9]}")
    message = "直しました。\n\n## 依頼\n" + "\n".join(f"決めてほしいこと{i}: {q}" for i, q in enumerate(questions))
    assert "ほかの1件" in hooks.stop(message)
    assert [hooks.stop(message) for _ in range(4)] == [None] * 4


def test_activity_opened_in_this_turn_decides_the_domain(hooks):
    """この番で作業を開いたばかりでも、別の分野の答えでは止めない。"""
    _decide(tag="domain:other")
    here = add_activity(title="[作業] 集計", description="d", tags=["domain:test"], check_in=False)["activity_id"]
    entries = [
        {"type": "user", "message": {"role": "user", "content": "やって"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "u1", "name": "mcp__calm__check_in", "input": {"activity_id": here}}]}},
    ]
    hooks.transcript.write_text("".join(json.dumps(e) + "\n" for e in entries))
    assert hooks.ask(AGAIN, transcript_path=str(hooks.transcript)) is None
    assert hooks.stop(_message()) is None


def test_domain_is_shown_when_the_current_work_is_unknown(hooks):
    _decide(tag="domain:other")
    assert "（分野: other）" in hooks.stop(_message())


@pytest.mark.parametrize(("second", "waits"), [("前に聞いたとおりタブにしました。", False), (None, True)])
def test_stopped_request_is_not_carried_to_the_inbox(hooks, monkeypatch, second, waits):
    """止めて書き直した返事に依頼が無ければ、裏で待つhookは止めた依頼を受け箱へ積まない。"""
    from hooks import absent_ask_hook
    from hooks.hook_state import HookState

    monkeypatch.setenv("CALM_BETA", "absent-ask")
    monkeypatch.setenv("CALM_ABSENT_ASK_MINUTES", "10")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ATTENDED", raising=False)
    monkeypatch.setattr(absent_ask_hook, "_wait", lambda *_a, **_k: 0)

    def absent(message):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "cli-a", "last_assistant_message": message})))
        absent_ask_hook.main()
        return HookState("cli-a").get_absent_ask_pending()

    _decide()
    assert hooks.stop(_message()) and absent(_message())
    reply = second or _message()
    assert hooks.stop(reply) is None
    assert bool(absent(reply)) is waits
    # 出し直した依頼は、裏の作業の報告をはさんでもいつもどおり引き継ぐ
    assert bool(absent("裏の作業が終わりました。")) is waits


def test_stop_passes_without_request_or_past_answer(hooks):
    assert hooks.stop(_message()) is None
    _decide()
    assert hooks.stop("区切り文字の話を直しました。") is None


@pytest.mark.parametrize("data", [{"agent_type": "worker"}])
def test_subagent_is_not_blocked(hooks, data):
    _decide()
    assert hooks.stop(_message(), **data) is None
    assert hooks.ask(AGAIN, **data) is None


def test_remote_connection_is_not_blocked(hooks, monkeypatch):
    _decide()
    monkeypatch.setenv("CALM_URL", "https://example.com/mcp")
    assert hooks.stop(_message()) is None
    assert hooks.ask(AGAIN) is None


def test_stop_blocks_even_while_a_skill_is_running(hooks, monkeypatch):
    from hooks import stop_hook

    _decide()
    monkeypatch.setattr(stop_hook, "_is_in_skill_span", lambda *_: True)
    assert "タブ" in hooks.stop(_message())
    assert hooks.stop(_message()) is None


def test_stop_combines_with_the_missing_checkin_reason(hooks, monkeypatch):
    from hooks import stop_hook

    _decide()
    monkeypatch.setattr(stop_hook, "_closing_checkin_reason", lambda *_a, **_k: "check-inしてください")
    reason = hooks.stop(_message())
    assert "check-inしてください" in reason and "タブ" in reason


def test_answer_limited_to_another_repository_does_not_stop(hooks, monkeypatch):
    """どちらの口でも、渡された作業場所のリポジトリに答えの範囲が及ぶときだけ止める。"""
    monkeypatch.setattr(instruction_scope_service, "repo_of", lambda cwd: cwd and "acme" + cwd)
    topic_id = add_topic(title="レポート", description="d", tags=["domain:test"])["topic_id"]
    ds.add_decisions([{
        "topic_id": topic_id, "title": "区切り", "decision": "区切り", "reason": "r",
        "ask": {"question": QUESTION, "chosen": "タブ", "decided_by": "human", "scope": "repo:acme/shop"},
    }])
    assert hooks.stop(_message(), cwd="/blog") is None
    assert hooks.ask(AGAIN, cwd="/blog") is None
    assert "タブ" in hooks.ask(AGAIN, cwd="/shop")


def test_failure_in_the_check_lets_the_turn_end(hooks, monkeypatch):
    _decide()
    monkeypatch.setattr(pac, "find_past_answers", lambda *_a, **_k: 1 / 0)
    assert hooks.stop(_message()) is None
    assert hooks.ask(AGAIN) is None


def test_codex_reads_the_reply_from_the_transcript(hooks, monkeypatch):
    _decide()
    monkeypatch.setenv("CALM_HARNESS", "codex")
    hooks.transcript.write_text("\n".join(
        json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {
            "type": kind, "content": [{"type": "text", "text": text}]}}})
        for kind, text in (("UserMessage", "直して"), ("AgentMessage", _message()))
    ))
    assert "タブ" in hooks.stop(None)


def test_question_tool_is_denied_once_and_shares_the_mark_with_stop(hooks):
    _decide()
    reason = hooks.ask("配布先は誰にしますか？", AGAIN)
    assert "タブ" in reason and "出し直さない" in reason
    assert hooks.ask(AGAIN) is None
    assert hooks.stop(_message()) is None


def test_block_is_counted_as_a_signal(hooks):
    _decide()
    hooks.ask(AGAIN)
    conn = get_connection()
    try:
        [row] = conn.execute("SELECT source FROM signal_events WHERE kind = 'guard_block'").fetchall()
    finally:
        conn.close()
    assert row[0] == "hook:ask_recheck"


def test_mark_survives_compact_and_resume(hooks):
    from hooks.hook_state import HookState

    HookState("cli-a").add_rechecked_ask_ids([3])
    for source in ("compact", "resume"):
        HookState.clear_for_source("cli-a", source)
        assert HookState("cli-a").get_rechecked_ask_ids() == {3}
    HookState.clear_for_source("cli-a", "clear")
    assert HookState("cli-a").get_rechecked_ask_ids() == set()
