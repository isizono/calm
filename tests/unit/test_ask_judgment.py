"""askの判断の履歴（どこで聞いたか・推奨・選ばれた答え・誰が選んだか）の単体テスト。

add_askのrecommended、回答（answer_ask）でのdecided_by・chosen、add_decisionsのitemのask
（結んだaskへの書き込みと、その場で決めた判断のask作成）、get_asksのoverrode_recommendationを検証する。
"""
import json

from src.db import get_connection
from src.services import ask_service as ak
from src.services import decision_service as ds
from src.services import goal_service as gs
from src.services.activity_service import add_activity
from src.services.topic_service import add_topic


def _make_activity(title: str = "a1") -> int:
    return add_activity(title=title, description="d", tags=["domain:test"], check_in=False)["activity_id"]


def _make_topic(tags: list[str] | None = None) -> int:
    return add_topic(title="t", description="d", tags=tags or ["domain:test"])["topic_id"]


def _ask_row(ask_id: int) -> dict:
    conn = get_connection()
    try:
        return dict(conn.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone())
    finally:
        conn.close()


def _ask_tags(ask_id: int) -> set[str]:
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT t.namespace, t.name FROM ask_tags at JOIN tags t ON t.id = at.tag_id
            WHERE at.ask_id = ?
            """,
            (ask_id,),
        ).fetchall()
        return {f"{r['namespace']}:{r['name']}" if r["namespace"] else r["name"] for r in rows}
    finally:
        conn.close()


def _decide(topic_id: int, **extra) -> dict:
    item = {"topic_id": topic_id, "decision": "Aにする", "reason": "速い", "title": "Aにする", **extra}
    return ds.add_decisions([item])


def _ask_on_goal(question: str = "AとBどっち？", choices: list[str] | None = None, **kw) -> tuple[int, int]:
    act = _make_activity()
    gs.set_goal(act, {"new": {"handle": f"g{act}", "statement": "s",
                              "conditions": [{"statement": "c", "actor": "claude"}]}})
    ask_id = ak.add_ask(question, tags=["domain:test"], blocks=[act], notify=False, choices=choices, **kw)["id"]
    conn = get_connection()
    try:
        cond_id = conn.execute(
            "SELECT id FROM goal_conditions WHERE bound_type = 'ask' AND bound_id = ?", (ask_id,)
        ).fetchone()["id"]
    finally:
        conn.close()
    return ask_id, cond_id


class TestExistingRowsDefault:
    def test_add_ask_is_inbox_with_empty_judgment(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_make_activity()], notify=False)["id"]
        row = _ask_row(ask_id)
        assert (row["origin"], row["recommended"], row["chosen"], row["decided_by"]) == ("inbox", None, None, None)


class TestAddAskRecommended:
    def test_recommended_is_stored(self, temp_db):
        act = _make_activity()
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[act], choices=["A", "B"], recommended="A")["id"]
        assert _ask_row(ask_id)["recommended"] == "A"

    def test_recommended_must_be_a_choice(self, temp_db):
        act = _make_activity()
        result = ak.add_ask("q", tags=["domain:test"], blocks=[act], choices=["A", "B"], recommended="C")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_free_text_recommended_without_choices(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_make_activity()], recommended="Aがよさそう")["id"]
        assert _ask_row(ask_id)["recommended"] == "Aがよさそう"

    def test_dedup_keeps_first_recommended(self, temp_db):
        act = _make_activity()
        first = ak.add_ask("q", tags=["domain:test"], blocks=[act], choices=["A", "B"], recommended="A")
        again = ak.add_ask("q", tags=["domain:test"], blocks=[act], choices=["A", "B"], recommended="B")
        assert again["id"] == first["id"] and again["deduped"]
        assert _ask_row(first["id"])["recommended"] == "A"


class TestAnswerRecordsWhoChose:
    def test_answer_defaults_to_unknown_chooser_and_records_matching_choice(self, temp_db):
        act = _make_activity()
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[act], choices=["A", "B"], recommended="A")["id"]
        ak.answer_ask(ask_id, "B")
        row = _ask_row(ask_id)
        assert (row["decided_by"], row["chosen"]) == (None, "B")

    def test_human_answer_is_recorded_as_human(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_make_activity()], choices=["A", "B"])["id"]
        ak.answer_ask(ask_id, "A", decided_by="human")
        assert (_ask_row(ask_id)["decided_by"], _ask_row(ask_id)["chosen"]) == ("human", "A")

    def test_free_answer_leaves_chosen_empty(self, temp_db):
        act = _make_activity()
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[act], choices=["A", "B"])["id"]
        ak.answer_ask(ask_id, "AでもBでもなくCで", decided_by="human")
        row = _ask_row(ask_id)
        assert (row["decided_by"], row["chosen"]) == ("human", None)

    def test_claude_can_answer_as_delegate(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_make_activity()])["id"]
        ak.answer_ask(ask_id, "A", decided_by="claude")
        assert _ask_row(ask_id)["decided_by"] == "claude"

    def test_invalid_decided_by_rejected(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_make_activity()])["id"]
        result = ak.answer_ask(ask_id, "A", decided_by="someone")
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert _ask_row(ask_id)["status"] == "open"


class TestOverrodeRecommendation:
    def _listed(self, ask_id: int) -> dict:
        (item,) = ak.get_asks(status=None, ids=[ask_id])["asks"]
        return item

    def test_true_when_answer_differs_from_recommendation(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_make_activity()],
                            choices=["A", "B"], recommended="A")["id"]
        ak.answer_ask(ask_id, "B")
        item = self._listed(ask_id)
        assert (item["recommended"], item["chosen"], item["overrode_recommendation"]) == ("A", "B", True)

    def test_false_when_recommendation_taken(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_make_activity()],
                            choices=["A", "B"], recommended="A")["id"]
        ak.answer_ask(ask_id, "A")
        assert self._listed(ask_id)["overrode_recommendation"] is False

    def test_none_for_free_text_without_choices(self, temp_db):
        topic_id = _make_topic()
        created = _decide(topic_id, ask={"question": "どこで動かす？", "decided_by": "claude",
                                         "recommended": "Linux機で動かす", "chosen": "Linux機で動かす。"})
        ask_id = created["created"][0]["judged_asks"][0]["ask_id"]
        item = self._listed(ask_id)
        assert (item["recommended"], item["chosen"]) == ("Linux機で動かす", "Linux機で動かす。")
        assert item["overrode_recommendation"] is None

    def test_none_without_both(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_make_activity()], choices=["A", "B"])["id"]
        ak.answer_ask(ask_id, "A")
        assert self._listed(ask_id)["overrode_recommendation"] is None


class TestDecisionWritesToBoundAsk:
    def test_resolves_bound_ask_gets_who_chose(self, temp_db):
        ask_id, cond_id = _ask_on_goal(choices=["A", "B"], recommended="B")
        result = _decide(_make_topic(), resolves=[cond_id],
                         ask={"decided_by": "claude", "chosen": "A", "recommended": "A"})

        (created,) = result["created"]
        assert created["judged_asks"] == [{"ask_id": ask_id, "created": False}]
        row = _ask_row(ask_id)
        assert row["status"] == "promoted" and row["promoted_decision_id"] == created["decision_id"]
        # 問いを立てた側の推奨は上書きしない
        assert (row["origin"], row["decided_by"], row["chosen"], row["recommended"]) == ("inbox", "claude", "A", "B")

    def test_fills_recommended_when_empty(self, temp_db):
        ask_id, cond_id = _ask_on_goal()
        _decide(_make_topic(), resolves=[cond_id], ask={"decided_by": "human", "recommended": "A案"})
        assert _ask_row(ask_id)["recommended"] == "A案"

    def test_keeps_chosen_from_answer_when_not_given(self, temp_db):
        ask_id, cond_id = _ask_on_goal(choices=["A", "B"])
        ak.answer_ask(ask_id, "B")
        _decide(_make_topic(), resolves=[cond_id], ask={"decided_by": "human"})
        row = _ask_row(ask_id)
        assert (row["chosen"], row["decided_by"]) == ("B", "human")

    def test_question_not_allowed_for_bound_ask(self, temp_db):
        ask_id, cond_id = _ask_on_goal()
        result = _decide(_make_topic(), resolves=[cond_id], ask={"decided_by": "human", "question": "別の問い"})
        assert result["created"] == [] and result["errors"][0]["error"]["code"] == "ITEM_ERROR"
        # itemごと巻き戻るので、askも条件も元のまま
        assert _ask_row(ask_id)["status"] == "open"

    def test_chosen_must_be_a_choice_of_the_bound_ask(self, temp_db):
        ask_id, cond_id = _ask_on_goal(choices=["A", "B"])
        result = _decide(_make_topic(), resolves=[cond_id], ask={"decided_by": "human", "chosen": "C"})
        assert result["created"] == []
        assert _ask_row(ask_id)["status"] == "open"

    def test_withdrawn_ask_is_not_written(self, temp_db):
        """条件はopenのままaskだけ取り下げられていても、答えの出ていないaskに判断を書かない。"""
        ask_id, cond_id = _ask_on_goal(choices=["A", "B"])
        conn = get_connection()
        try:
            conn.execute("UPDATE asks SET status = 'withdrawn', withdraw_reason = 'x', withdrawn_at = CURRENT_TIMESTAMP"
                         " WHERE id = ?", (ask_id,))
            conn.commit()
        finally:
            conn.close()

        result = _decide(_make_topic(), resolves=[cond_id], ask={"decided_by": "human", "chosen": "A"})

        assert result["errors"] == []
        assert not result["created"][0].get("judged_asks")
        row = _ask_row(ask_id)
        assert (row["status"], row["decided_by"], row["chosen"]) == ("withdrawn", None, None)

    def test_resolves_without_ask_leaves_who_chose_unknown(self, temp_db):
        ask_id, cond_id = _ask_on_goal()
        _decide(_make_topic(), resolves=[cond_id])
        row = _ask_row(ask_id)
        assert row["status"] == "promoted" and row["decided_by"] is None


class TestDecisionCreatesInlineAsk:
    def test_creates_promoted_inline_ask(self, temp_db):
        topic_id = _make_topic(["domain:test", "intent:design"])
        result = _decide(topic_id, tags=["cache"], ask={
            "decided_by": "human", "question": "キャッシュはLRUとLFUどっち？",
            "choices": ["LRU", "LFU"], "recommended": "LFU", "chosen": "LRU", "context": "背景",
        })

        assert result["errors"] == []
        (created,) = result["created"]
        ((judged),) = created["judged_asks"]
        assert judged["created"] is True
        row = _ask_row(judged["ask_id"])
        assert row["status"] == "promoted" and row["triage"] == "promote"
        assert row["promoted_decision_id"] == created["decision_id"]
        assert row["answered_at"] is not None and row["triaged_at"] is not None
        assert (row["origin"], row["kind"], row["notify_wanted"]) == ("inline", "ask", 0)
        assert (row["recommended"], row["chosen"], row["decided_by"]) == ("LFU", "LRU", "human")
        assert row["answer_body"] == "LRU" and row["context"] == "背景"
        assert json.loads(row["choices"]) == ["LRU", "LFU"]
        # 決定の有効タグ（topicの継承込み）を写す
        assert _ask_tags(judged["ask_id"]) == {"domain:test", "intent:design", "cache"}

    def test_answer_body_falls_back_to_decision_title(self, temp_db):
        result = _decide(_make_topic(), ask={"decided_by": "claude", "question": "どっち？"})
        ask_id = result["created"][0]["judged_asks"][0]["ask_id"]
        row = _ask_row(ask_id)
        assert (row["answer_body"], row["decided_by"], row["chosen"]) == ("Aにする", "claude", None)

    def test_question_required_when_nothing_bound(self, temp_db):
        result = _decide(_make_topic(), ask={"decided_by": "human"})
        assert result["created"] == [] and "question" in result["errors"][0]["error"]["message"]

    def test_decided_by_required(self, temp_db):
        result = _decide(_make_topic(), ask={"question": "どっち？"})
        assert result["created"] == [] and "decided_by" in result["errors"][0]["error"]["message"]

    def test_unknown_key_rejected(self, temp_db):
        result = _decide(_make_topic(), ask={"decided_by": "human", "question": "q", "answer": "x"})
        assert result["created"] == [] and "answer" in result["errors"][0]["error"]["message"]

    def test_recommended_must_be_a_choice(self, temp_db):
        result = _decide(_make_topic(), ask={
            "decided_by": "human", "question": "q", "choices": ["A", "B"], "recommended": "C",
        })
        assert result["created"] == []

    def test_inline_ask_does_not_block_an_open_ask_with_same_question(self, temp_db):
        # その場で決めた判断は振り分け済みなので、同じ問いを後で受け箱に積める
        _decide(_make_topic(), ask={"decided_by": "human", "question": "同じ問い"})
        posted = ak.add_ask("同じ問い", tags=["domain:test"], blocks=[_make_activity()])
        assert "error" not in posted and posted["deduped"] is False

    def test_failed_item_creates_no_ask(self, temp_db):
        topic_id = _make_topic()
        result = ds.add_decisions([
            {"topic_id": topic_id, "decision": "ok", "reason": "r",
             "ask": {"decided_by": "human", "question": "残る問い"}},
            {"topic_id": topic_id, "decision": "ng", "reason": "r", "supersedes": [999999],
             "ask": {"decided_by": "human", "question": "消える問い"}},
        ])
        assert len(result["created"]) == 1 and len(result["errors"]) == 1
        conn = get_connection()
        try:
            questions = [r["question"] for r in conn.execute("SELECT question FROM asks").fetchall()]
        finally:
            conn.close()
        assert questions == ["残る問い"]

    def test_stats_count_by_origin(self, temp_db):
        ak.add_ask("q", tags=["domain:test"], blocks=[_make_activity()])
        _decide(_make_topic(), ask={"decided_by": "human", "question": "q2"})
        stats = ak.get_asks(include_stats=True)["stats"]
        assert stats["by_origin"] == {"inbox": 1, "inline": 1}


def _two_goal_ask(choices: list[str] | None = None) -> tuple[int, int, int]:
    """二つの作業（それぞれgoalあり）を止めるask。各goalにaskへ結んだ条件が1本ずつ付く。"""
    acts = [_make_activity("a1"), _make_activity("a2")]
    for act in acts:
        gs.set_goal(act, {"new": {"handle": f"g{act}", "statement": "s",
                                  "conditions": [{"statement": "c", "actor": "claude"}]}})
    ask_id = ak.add_ask("二つを止める問い", tags=["domain:test"], blocks=acts, notify=False, choices=choices)["id"]
    conn = get_connection()
    try:
        c1, c2 = [r["id"] for r in conn.execute(
            "SELECT id FROM goal_conditions WHERE bound_type = 'ask' AND bound_id = ? ORDER BY id", (ask_id,)
        ).fetchall()]
    finally:
        conn.close()
    return ask_id, c1, c2


class TestAskAlreadyClosedTogether:
    """同じaskの別の条件を先のresolvesで一緒に閉じていても、itemのaskはそのaskに書く。"""

    def test_second_item_in_same_call_writes_to_the_same_ask(self, temp_db):
        ask_id, c1, c2 = _two_goal_ask(choices=["A", "B"])
        topic_id = _make_topic()
        result = ds.add_decisions([
            {"topic_id": topic_id, "decision": "A", "reason": "r", "resolves": [c1],
             "ask": {"decided_by": "human", "chosen": "A"}},
            {"topic_id": topic_id, "decision": "A補足", "reason": "r", "resolves": [c2],
             "ask": {"decided_by": "claude", "chosen": "A"}},
        ])
        assert result["errors"] == []
        assert [c["judged_asks"] for c in result["created"]] == [
            [{"ask_id": ask_id, "created": False}], [{"ask_id": ask_id, "created": False}],
        ]
        assert _ask_row(ask_id)["decided_by"] == "claude"

    def test_later_call_with_question_does_not_duplicate_the_ask(self, temp_db):
        ask_id, c1, c2 = _two_goal_ask()
        _decide(_make_topic(), resolves=[c1])
        result = _decide(_make_topic(), resolves=[c2], ask={"decided_by": "human", "chosen": "A"})
        assert result["created"][0]["judged_asks"] == [{"ask_id": ask_id, "created": False}]
        conn = get_connection()
        try:
            assert conn.execute("SELECT COUNT(*) FROM asks").fetchone()[0] == 1
        finally:
            conn.close()
        assert _ask_row(ask_id)["decided_by"] == "human"


class TestInlineAskGuards:
    def test_same_question_waiting_in_inbox_is_refused(self, temp_db):
        ask_id = ak.add_ask("AとBどっち？", tags=["domain:test"], blocks=[_make_activity()], notify=False)["id"]
        ak.answer_ask(ask_id, "A")
        result = _decide(_make_topic(), ask={"decided_by": "human", "question": "AとBどっち？"})
        assert result["created"] == []
        assert f"answers_asks=[{ask_id}]" in result["errors"][0]["error"]["message"]

    def test_mixed_resolves_writes_only_to_the_bound_ask(self, temp_db):
        ask_id, cond_id = _ask_on_goal()
        act = _make_activity("plain")
        goal_id = gs.set_goal(act, {"new": {"handle": "plain", "statement": "s",
                                            "conditions": [{"statement": "c", "actor": "human"}]}})["goal"]["goal_id_raw"]
        conn = get_connection()
        try:
            plain_cond = conn.execute("SELECT id FROM goal_conditions WHERE goal_id = ?", (goal_id,)).fetchone()["id"]
        finally:
            conn.close()
        result = _decide(_make_topic(), resolves=[plain_cond, cond_id], ask={"decided_by": "human"})
        assert result["created"][0]["judged_asks"] == [{"ask_id": ask_id, "created": False}]

    def test_recommended_not_checked_when_the_ask_already_has_one(self, temp_db):
        ask_id, cond_id = _ask_on_goal(choices=["A", "B"], recommended="A")
        result = _decide(_make_topic(), resolves=[cond_id], ask={"decided_by": "human", "recommended": "別案"})
        assert result["errors"] == []
        assert _ask_row(ask_id)["recommended"] == "A"


class TestOriginFilterAndEmbedding:
    def test_get_asks_filters_by_origin(self, temp_db):
        inbox = ak.add_ask("q", tags=["domain:test"], blocks=[_make_activity()])["id"]
        _decide(_make_topic(), ask={"decided_by": "human", "question": "q2"})
        listed = ak.get_asks(status=None, origin="inbox")
        assert [a["id_raw"] for a in listed["asks"]] == [inbox]
        assert ak.get_asks(status=None, origin="other")["error"]["code"] == "VALIDATION_ERROR"

    def test_inline_ask_gets_an_embedding(self, temp_db, monkeypatch):
        written: list[int] = []
        monkeypatch.setattr(ak, "encode_document", lambda text: [0.0] * 384)
        monkeypatch.setattr(ak, "insert_ask_embedding_with_conn", lambda conn, ask_id, emb: written.append(ask_id))
        result = _decide(_make_topic(), ask={"decided_by": "human", "question": "埋め込む問い"})
        assert written == [result["created"][0]["judged_asks"][0]["ask_id"]]

    def test_embedding_failure_keeps_the_decision(self, temp_db, monkeypatch):
        def boom(text):
            raise RuntimeError("embedding down")
        monkeypatch.setattr(ak, "encode_document", boom)
        result = _decide(_make_topic(), ask={"decided_by": "human", "question": "q"})
        assert "error" not in result and result["errors"] == [] and len(result["created"]) == 1
