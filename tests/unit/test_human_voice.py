"""人の言葉を問いと答えの組として決定に残させる入口のテスト

人が決めた・教えた言い回しで窓に組で残すよう頼むこと、誰が決めたかの印の無い決定を
書いた応答で聞き返すこと、作業を立てたときと決定を引いたときにセッションで一度だけ
残し方を返すことを見る。
"""
import pytest

import src.main as main_module
import src.services.embedding_service as emb
from hooks.breach_cue import human_voice_cue_text
from src.main import add_activity, report_signal, search
from src.services import human_voice
from src.services.decision_service import add_decisions
from src.services.topic_service import add_topic


@pytest.fixture(autouse=True)
def disable_embedding(monkeypatch):
    monkeypatch.setattr(emb, "_server_initialized", False)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)


@pytest.fixture
def session(monkeypatch):
    sid = f"sess-{id(monkeypatch)}"
    monkeypatch.setattr(main_module, "get_caller_session_id", lambda: sid)
    return sid


def _topic() -> int:
    return add_topic("todoの期限", "d", tags=["domain:todo"])["topic_id"]


@pytest.mark.parametrize(
    "prompt",
    [
        "来週から経理が tasks.json を読む。tasks.json の形は変えないことにした",
        "期限は tasks.json に入れず due.json に分けよう。でいこう",
        "経理の佐藤さんに聞いたら、区切りはセミコロンじゃないと読めないって",
    ],
)
def test_voice_cue_asks_to_keep_human_words(prompt):
    text = human_voice_cue_text(prompt)
    assert '"decided_by": "human"' in text
    assert "add_decisions" in text


@pytest.mark.parametrize(
    "prompt",
    [
        "tasks.json の各タスクに priority を足して実装して",
        "期限機能、tasks.json の各タスクに due を足す形で実装して",
        "優先度は1〜3の数字にして",
    ],
)
def test_request_that_sets_the_shape_asks_to_keep_it_only_when_it_is_a_policy(prompt):
    text = human_voice_cue_text(prompt)
    assert '"decided_by": "human"' in text
    assert "作業の依頼だけ" in text


@pytest.mark.parametrize(
    "prompt",
    ["バグを直して", "READMEの誤字を直して、コミットして", "CSVの書き出し、ヘッダー行も付けて", "テストを書いて", None],
)
def test_voice_cue_ignores_plain_request(prompt):
    assert human_voice_cue_text(prompt) is None


def test_decision_without_mark_is_asked_back_and_marked_one_is_not(temp_db, session):
    topic = _topic()
    result = add_decisions(
        [
            {"topic_id": topic, "title": "期限は due.json", "decision": "期限は due.json に分ける", "reason": "経理"},
            {
                "topic_id": topic,
                "title": "tasks.json の形は変えない",
                "decision": "tasks.json の形は変えない",
                "reason": "経理のスクリプトが落ちる",
                "ask": {"decided_by": "human", "question": "tasks.json の形を変えてよいか", "chosen": "変えない"},
            },
        ]
    )
    assert result["errors"] == []
    unmarked, marked = result["created"]
    assert unmarked["decided_by_missing"] == human_voice.DECIDED_BY_MISSING
    assert "decided_by_missing" not in marked
    assert marked["judged_asks"][0]["created"] is True


def test_add_activity_returns_hint_once_per_session(temp_db, session):
    first = add_activity("期限を足す", "d", ["domain:todo", "intent:discuss"], check_in=False)
    second = add_activity("優先度を足す", "d", ["domain:todo", "intent:discuss"], check_in=False)
    assert first["human_voice_hint"] == human_voice.ADD_ACTIVITY_HINT
    assert "human_voice_hint" not in second


def test_search_hit_on_decision_returns_hint_once_per_session(temp_db, session):
    topic = _topic()
    add_decisions([{"topic_id": topic, "title": "期限は due.json", "decision": "期限は due.json に分ける", "reason": "経理"}])
    first = search("due.json")
    assert any(r["type"] == "decision" for r in first["results"])
    assert first["human_voice_hint"] == human_voice.SEARCH_HINT
    assert "human_voice_hint" not in search("due.json")


def test_search_without_decision_hit_has_no_hint(temp_db, session):
    add_activity("期限を足す", "d", ["domain:todo", "intent:discuss"], check_in=False)
    result = search("期限を足す", entity_type="activity")
    assert "human_voice_hint" not in result


def test_report_signal_fills_activity_of_last_checkin(temp_db, session):
    from contextlib import closing

    from src.db import get_connection

    act = add_activity("CSVの書き出し", "d", ["domain:todo", "intent:discuss"], check_in=False)["activity_id"]
    with closing(get_connection()) as conn:
        conn.execute(
            "INSERT INTO sessions (session_id, id_kind, last_checkin_activity_id) VALUES (?, 'bridge', ?)", (session, act)
        )
        conn.commit()
    sid = report_signal("precedent_miss", "二度聞き: 区切り", detail="セミコロン", context={"route": "A"})["id"]
    with closing(get_connection()) as conn:
        ctx = conn.execute("SELECT json_extract(context, '$.activity_id') FROM signal_events WHERE id = ?", (sid,)).fetchone()
    assert ctx[0] == act


def test_shape_request_keeps_only_human_part_and_asks_for_unsaid_value():
    text = human_voice_cue_text("経理に渡すCSVの書き出しコマンドを足して。ファイル名には送り先の部署コードを入れて")
    assert "人にしか分からない値" in text
    assert "値そのものを依頼の欄" in text
    assert "確かめ直しません" in text
    assert 'decided_by="claude"' in text


def test_guide_asks_for_human_only_values_but_not_back_on_own_details():
    """利用ガイドの依頼の節は、人にしか分からない値は聞き、自分で決めた細部は「逆なら言って」の一言も添えず確かめ直さないと1文で言う"""
    sentence = next(s for s in main_module.RULES.split("。") if "人にしか分からない値" in s)
    assert "決めてほしいことで聞き" in sentence
    assert "「逆にしたければ言ってください」の一言も変え方も添えず" in sentence
    assert "確かめ直しません" in sentence


def _human_and_claude_decisions(topic: int) -> tuple[int, int]:
    created = add_decisions(
        [
            {
                "topic_id": topic, "title": "期限は due.json", "decision": "期限は due.json に分ける", "reason": "経理",
                "ask": {"decided_by": "human", "question": "期限をどこに持つか", "chosen": "due.json に分ける"},
            },
            {
                "topic_id": topic, "title": "due.json の鍵はタスク番号", "decision": "due.json の鍵はタスク番号にする",
                "reason": "番号は消えない", "ask": {"decided_by": "claude", "question": "due.json の鍵を何にするか"},
            },
        ]
    )["created"]
    return created[0]["decision_id"], created[1]["decision_id"]


def test_search_shows_human_answer_only_on_human_decided_rows_and_hint_once(temp_db, session):
    human_id, claude_id = _human_and_claude_decisions(_topic())
    first = search("due.json", entity_type="decision")
    rows = {r.get("id_raw", r.get("id")): r for r in first["results"]}
    assert rows[human_id]["human_answer"] == "人が答えた: 期限をどこに持つか → due.json に分ける"
    assert "human_answer" not in rows[claude_id]
    assert first["human_answer_hint"] == human_voice.HUMAN_ANSWER_HINT
    assert "human_answer_hint" not in search("due.json", entity_type="decision")


def test_check_in_decisions_and_find_answers_carry_human_answer(temp_db, session):
    from src.db import get_connection
    from src.services.checkin_queries import _get_decisions_from_topics
    from src.services.wait_evidence_service import find_answers

    topic = _topic()
    human_id, claude_id = _human_and_claude_decisions(topic)
    conn = get_connection()
    try:
        decisions = {d["id_raw"]: d for d in _get_decisions_from_topics(conn, [topic])}
        found = find_answers(conn, "期限は due.json に分けるのか")
    finally:
        conn.close()
    assert decisions[human_id]["human_answer"] == "人が答えた: 期限をどこに持つか → due.json に分ける"
    assert "human_answer" not in decisions[claude_id]
    answers = [r.get("human_answer") for r in found["records"] if r["type"] == "decision" and r["id_raw"] == human_id]
    assert answers == ["人が答えた: 期限をどこに持つか → due.json に分ける"]


def test_replaced_decision_shows_the_current_one_instead_of_the_human_answer(temp_db, session):
    from src.db import get_connection
    from src.services.checkin_queries import _get_decisions_from_topics
    from src.services.wait_evidence_service import find_answers

    topic = _topic()
    old_id, _ = _human_and_claude_decisions(topic)
    [new] = add_decisions([{
        "topic_id": topic, "title": "期限は tasks.json", "decision": "期限は tasks.json に入れる", "reason": "やり直し",
        "supersedes": [old_id],
        "ask": {"decided_by": "human", "question": "期限をどこに持つか", "chosen": "tasks.json に入れる"},
    }])["created"]
    head = {"id": new["decision_id"], "title": "期限は tasks.json"}

    rows = {r.get("id_raw", r.get("id")): r for r in search("due.json", entity_type="decision")["results"]}
    assert "human_answer" not in rows[old_id]
    assert rows[old_id]["superseded_by"] == new["decision_id"]

    conn = get_connection()
    try:
        decisions = {d["id_raw"]: d for d in _get_decisions_from_topics(conn, [topic])}
        found = find_answers(conn, "期限は due.json に分けるのか")
    finally:
        conn.close()
    assert "human_answer" not in decisions[old_id]
    assert decisions[old_id]["superseded_by"] == head
    assert decisions[new["decision_id"]]["human_answer"] == "人が答えた: 期限をどこに持つか → tasks.json に入れる"
    assert "superseded_by" not in decisions[new["decision_id"]]
    [old_record] = [r for r in found["records"] if r["type"] == "decision" and r["id_raw"] == old_id]
    assert "human_answer" not in old_record
    assert old_record["superseded_by"] == head
