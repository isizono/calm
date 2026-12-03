"""対象（subject）への自動リンクと、check_in での対象の事実の出し方のテスト

- 記録を書くと、本文に自動リンク対象の別名があれば about でつながる
- 別名の端と同じ種類の文字（英数字・漢字・カタカナ）が隣にあれば別の語として一致にしない
- auto_link=0 の別名・handle・decision の reason では自動リンクしない
- add_activity が同じ呼び出しで返す check_in に、本文からつながった対象が出る
- check_in の env.subjects は直接つながった対象を先に、値は長さを切って出す
"""
import contextlib

import pytest

from src.db import get_connection
from src.services.activity_service import add_activity
from src.services.checkin_tier_service import collect_and_assemble
from src.services.decision_service import add_decisions
from src.services.discussion_log_service import add_logs
from src.services.material_service import add_material
from src.services.subject_service import (
    CHECKIN_SUBJECTS_MAX,
    _fold_case,
    _mentions,
    get_subject,
    set_subject,
)
from src.services.topic_service import add_topic

TAGS = ["domain:test"]


@pytest.fixture
def topic_id(temp_db):
    return add_topic(title="t", description="d", tags=TAGS)["topic_id"]


@pytest.fixture
def subjects(temp_db):
    set_subject("linux-pc", kind="machine", name="Linux機", aliases=["Linux機", "ラボ"])
    set_subject("oops", kind="repo", aliases=["oops repo"])


def _links(handle):
    return {(link["type"], link["id"]) for link in get_subject(handle)["recent_links"]}


@pytest.mark.parametrize(
    ("text", "alias", "expected"),
    [
        ("Linux機でビルドした", "Linux機", True),
        ("linux機で", "Linux機", True),
        ("Linux機能を使う", "Linux機", False),
        ("新Linux機", "Linux機", True),  # 英字の頭の前に漢字があるのは区切り
        ("calmのテスト", "calm", True),
        ("calmly done", "calm", False),
        ("mycalm", "calm", False),
        ("(calm)", "calm", True),
        ("ラボラトリー", "ラボ機材", False),
        ("ミニラボで", "ラボ", False),
        ("İ calm", "calm", True),  # 小文字化で長さが変わる文字があっても位置がずれない
        ("calmİ", "calm", True),
    ],
)
def test_mentions_word_edges(text, alias, expected):
    assert _mentions(_fold_case(text), _fold_case(alias)) is expected


def test_log_links_by_auto_alias(subjects, topic_id):
    log = add_logs([{"topic_id": topic_id, "content": "Linux機にRuby 3.3を入れた"}])["created"][0]["log_id"]
    assert _links("linux-pc") == {("log", log)}


def test_short_alias_and_handle_do_not_link(subjects, topic_id):
    add_logs([{"topic_id": topic_id, "content": "ラボで作業した。oopsの件"}])  # 2文字の別名と handle
    assert _links("linux-pc") == set() and _links("oops") == set()


def test_decision_links_by_body_but_not_reason(subjects, topic_id):
    dec = add_decisions([
        {"topic_id": topic_id, "decision": "oops repoのCIを回す", "reason": "却下案: Linux機で回す"},
    ])["created"][0]["decision_id"]
    assert _links("oops") == {("decision", dec)}
    assert _links("linux-pc") == set()


def test_material_links_by_title(subjects):
    mid = add_material(title="Linux機の手順", content="c", tags=TAGS, source="test")["material_id"]
    assert _links("linux-pc") == {("material", mid)}


def test_autolink_failure_keeps_the_write(subjects, topic_id, monkeypatch, caplog):
    from src.services import subject_service

    def boom(conn, records):
        conn.execute("INSERT INTO relations (source_type, source_id, target_type, target_id, relation_type) "
                     "VALUES ('log', 1, 'subject', 1, 'about')")
        raise RuntimeError("boom")

    monkeypatch.setattr(subject_service, "autolink_with_conn", boom)
    log = add_logs([{"topic_id": topic_id, "content": "Linux機の作業"}])["created"][0]["log_id"]
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        assert conn.execute("SELECT 1 FROM discussion_logs WHERE id = ?", (log,)).fetchone() is not None
        # 失敗した自動リンクの途中の書き込みは巻き戻っている
        assert conn.execute("SELECT COUNT(*) FROM relations WHERE relation_type = 'about'").fetchone()[0] == 0
    assert "subject autolink failed" in caplog.text


def test_add_activity_checkin_shows_linked_subject(subjects):
    set_subject("linux-pc", facts=[{"key": "ip", "value": "192.168.0.6", "verified": True}])
    res = add_activity(title="Linux機でoopsのテストを回す", description="d", tags=TAGS)
    assert res["check_in_result"]["env"]["subjects"] == {
        "items": [
            {"handle": "linux-pc", "kind": "machine", "name": "Linux機",
             "facts": [{"key": "ip", "value": "192.168.0.6", "age_days": 0}]},
        ]
    }


def test_checkin_order_stale_note_and_value_cut(subjects, topic_id):
    set_subject("calm", kind="repo", tag="domain:test", facts=[{"key": "tools", "value": "x" * 300}])
    set_subject("linux-pc", facts=[{"key": "ruby", "value": "3.3"}])
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        conn.execute("UPDATE subject_facts SET observed_at = datetime('now', '-40 days') WHERE key = 'ruby'")
        conn.commit()
    act = add_activity(title="Linux機の作業", description="d", tags=TAGS, check_in=False)["activity_id"]
    subjects_env = collect_and_assemble(act)["env"]["subjects"]
    # 本文でつながった linux-pc が、タグ一致だけの calm より先に来る
    assert [i["handle"] for i in subjects_env["items"]] == ["linux-pc", "calm"]
    assert subjects_env["items"][0]["facts"] == [
        {"key": "ruby", "value": "3.3", "age_days": 40, "check": "古い。使う前に確かめる"}
    ]
    cut = subjects_env["items"][1]["facts"][0]["value"]
    assert cut.startswith("x" * 120) and cut.endswith("（全文は get_subject）") and len(cut) < 300


def test_checkin_caps_subjects_and_counts_rest(topic_id):
    for i in range(CHECKIN_SUBJECTS_MAX + 2):
        set_subject(f"m{i}", kind="machine", tag="domain:test")
    act = add_activity(title="無関係", description="d", tags=TAGS, check_in=False)["activity_id"]
    env = collect_and_assemble(act)["env"]["subjects"]
    assert len(env["items"]) == CHECKIN_SUBJECTS_MAX and env["more"] == 2


def test_checkin_without_subjects_has_no_section(topic_id):
    act = add_activity(title="無関係", description="d", tags=TAGS, check_in=False)["activity_id"]
    assert "subjects" not in collect_and_assemble(act)["env"]


def test_subjects_block_folds_over_cap():
    from src.services.checkin_tier_service import (
        CHECKIN_SUBJECTS_CAP_CHARS,
        _fold_subjects,
    )
    from src.services.response_budget import measure_chars

    facts = [{"key": f"k{i}", "value": "v" * 100, "age_days": 0} for i in range(8)]
    response = {"env": {"subjects": {"items": [
        {"handle": f"m{n}", "kind": "machine", "name": "m", "facts": [dict(f) for f in facts]} for n in range(5)
    ]}}}
    _fold_subjects(response)
    block = response["env"]["subjects"]
    assert measure_chars(block) <= CHECKIN_SUBJECTS_CAP_CHARS
    # 対象は残したまま事実から削り、削った数を more_facts に出す
    assert len(block["items"]) == 5
    assert all(len(i.get("facts", [])) + i["more_facts"] == 8 for i in block["items"])


def test_subjects_block_folds_subjects_when_facts_run_out(monkeypatch):
    from src.services import checkin_tier_service

    monkeypatch.setattr(checkin_tier_service, "CHECKIN_SUBJECTS_CAP_CHARS", 10)
    response = {"env": {"subjects": {"items": [
        {"handle": f"m{n}", "kind": "machine", "name": "m", "facts": [{"key": "k", "value": "v", "age_days": 0}]}
        for n in range(3)
    ]}}}
    checkin_tier_service._fold_subjects(response)
    # 事実も対象も畳みきったら、空の items は残さず数だけ出す
    assert response["env"]["subjects"] == {"more": 3}
