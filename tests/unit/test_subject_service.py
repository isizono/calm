"""subject_service の単体テスト

対象の作成・更新、別名、事実の置き換え・確認・取り下げ、記録とのつながり、
取り下げた出典の検知を、DB に書かれた内容まで確かめる。
"""
import contextlib

import pytest

from src.db import get_connection
from src.services.decision_service import add_decisions
from src.services.material_service import add_material
from src.services.relation_service import get_map
from src.services.retract_service import retract
from src.services.subject_service import get_subject, set_subject
from src.services.tag_service import update_tag
from src.services.topic_service import add_topic

TAGS = ["domain:test"]


@pytest.fixture
def topic_id(temp_db):
    return add_topic(title="t", description="d", tags=TAGS)["topic_id"]


@pytest.fixture
def decision_id(topic_id):
    res = add_decisions([{"topic_id": topic_id, "decision": "有線でつなぐ", "reason": "r"}])
    return res["created"][0]["decision_id"]


@pytest.fixture
def linux(temp_db):
    res = set_subject("linux-pc", kind="machine", name="Linux機", aliases=["Linux機", "ラボ"])
    assert res["created"] is True
    return res["subject_id"]


def _facts(handle):
    return {f["key"]: f for f in get_subject(handle)["facts"]}


def test_create_requires_registered_kind(temp_db):
    assert "kind が必要" in set_subject("x-pc")["error"]
    res = set_subject("x-pc", kind="printer")
    assert "未登録の kind" in res["error"] and "machine" in res["error"]
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM subjects").fetchone()[0] == 0


def test_lookup_by_handle_alias_id_and_alias_auto_link_default(linux):
    by_alias = get_subject("linux機")  # 別名は大文字小文字を区別しない
    assert by_alias["handle"] == "linux-pc"
    assert get_subject(linux)["handle"] == "linux-pc"
    assert by_alias["aliases"] == [
        {"alias": "Linux機", "auto_link": True},
        {"alias": "ラボ", "auto_link": False},  # 3文字未満は自動リンクしない
    ]
    assert "自動リンクにできません" in set_subject("linux-pc", aliases=[{"alias": "pc", "auto_link": True}])["error"]


def test_alias_cannot_be_taken_from_another_subject(linux):
    set_subject("mac-mini", kind="machine")
    res = set_subject("mac-mini", aliases=["ラボ"])
    assert "別の対象" in res["error"]
    assert get_subject("ラボ")["handle"] == "linux-pc"


def test_fact_replace_keeps_history(linux):
    set_subject("linux-pc", facts=[{"key": "ip", "value": "192.168.0.6"}])
    res = set_subject("linux-pc", facts=[{"key": "ip", "value": "192.168.0.7"}])
    assert res["facts"] == [
        {"key": "ip", "result": "replaced", "fact_id": res["facts"][0]["fact_id"], "previous_value": "192.168.0.6"}
    ]
    assert _facts("linux-pc")["ip"]["value"] == "192.168.0.7"
    past = get_subject("linux-pc", history=True)["past_facts"]
    assert [(p["key"], p["value"]) for p in past] == [("ip", "192.168.0.6")]
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        rows = conn.execute("SELECT id, value, superseded_by FROM subject_facts ORDER BY id").fetchall()
        assert rows[0]["superseded_by"] == rows[1]["id"] and rows[1]["superseded_by"] is None


def test_same_value_only_bumps_verification(linux):
    set_subject("linux-pc", facts=[{"key": "gpu", "value": "RTX 3060"}])
    assert set_subject("linux-pc", facts=[{"key": "gpu", "value": "RTX 3060"}])["facts"][0]["result"] == "unchanged"
    assert _facts("linux-pc")["gpu"]["verified_at"] is None
    res = set_subject("linux-pc", facts=[{"key": "gpu", "value": "RTX 3060", "verified": True}], verified_by="human")
    assert res["facts"][0]["result"] == "verified"
    fact = _facts("linux-pc")["gpu"]
    assert fact["verified_by"] == "human" and fact["verified_at"] is not None and fact["age_days"] == 0
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM subject_facts").fetchone()[0] == 1


def test_retire_fact(linux):
    set_subject("linux-pc", facts=[{"key": "zshrc", "value": "なし"}])
    assert set_subject("linux-pc", facts=[{"key": "zshrc", "value": None}])["facts"][0]["result"] == "retired"
    assert "zshrc" not in _facts("linux-pc")
    # 取り下げた後に同じ key を入れ直せる
    set_subject("linux-pc", facts=[{"key": "zshrc", "value": "あり"}])
    assert _facts("linux-pc")["zshrc"]["value"] == "あり"


def test_fact_source_validated_and_retraction_flagged(linux, decision_id):
    bad = set_subject("linux-pc", facts=[{"key": "net", "value": "有線", "source": {"type": "decision", "id": 999999}}])
    assert "source が見つかりません" in bad["error"]
    set_subject("linux-pc", facts=[{"key": "net", "value": "有線", "source": {"type": "decision", "id": decision_id}}])
    assert "source_retracted" not in _facts("linux-pc")["net"]
    retract("decision", [decision_id])
    assert _facts("linux-pc")["net"]["source_retracted"] is True


def test_error_rolls_back_whole_call(linux):
    res = set_subject("linux-pc", name="変更後", facts=[{"key": "ip", "value": "1"}, {"key": "", "value": "x"}])
    assert "key が必要" in res["error"]
    got = get_subject("linux-pc")
    assert got["name"] == "Linux機" and got["facts"] == []


def test_link_unlink_and_relations_graph_untouched(linux, decision_id, topic_id):
    mid = add_material(title="セットアップ手順", content="c", tags=TAGS, source="test")["material_id"]
    res = set_subject("linux-pc", link=[{"type": "decision", "id": decision_id}, {"type": "material", "id": mid}])
    assert (res["linked"], res["unlinked"]) == (2, 0)
    assert set_subject("linux-pc", link=[{"type": "decision", "id": decision_id}])["linked"] == 0  # 冪等
    links = get_subject("linux-pc")["recent_links"]
    assert {(link["type"], link["id"]) for link in links} == {("decision", decision_id), ("material", mid)}
    # about 行は既存の関係グラフ（get_map）に出ない（decision の belongs_to 先 topic は出る）
    graph = get_map("decision", decision_id)
    assert "error" not in graph
    assert "subject" not in str(graph) and "topic" in str(graph)
    retract("material", [mid])
    assert [(link["type"], link["id"]) for link in get_subject("linux-pc")["recent_links"]] == [("decision", decision_id)]
    res = set_subject("linux-pc", unlink=[{"type": "decision", "id": decision_id}])
    assert res["unlinked"] == 1
    assert get_subject("linux-pc")["recent_links"] == []
    assert "link 先が見つかりません" in set_subject("linux-pc", link=[{"type": "log", "id": 424242}])["error"]


def test_list_and_kind_immutable(linux, topic_id):
    set_subject("calm", kind="repo", tag="domain:test", facts=[{"key": "default_branch", "value": "main"}])
    assert get_subject()["subjects"] == [
        {"handle": "linux-pc", "kind": "machine", "name": "Linux機", "facts": 0},
        {"handle": "calm", "kind": "repo", "name": "calm", "facts": 1},
    ]
    assert [s["handle"] for s in get_subject(kind="repo")["subjects"]] == ["calm"]
    assert get_subject("calm")["tag"] == "domain:test"
    assert "kind は変えられません" in set_subject("calm", kind="machine")["error"]
    assert "見つかりません" in get_subject("nope")["error"]


def test_tag_must_exist_and_can_be_cleared(linux, topic_id):
    assert "タグが見つかりません" in set_subject("linux-pc", tag="domain:typo")["error"]
    assert "namespace" in set_subject("linux-pc", tag="foo:bar")["error"]
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM tags WHERE name IN ('typo', 'bar')").fetchone()[0] == 0
    set_subject("linux-pc", tag="domain:test", anchor="192.168.0.6")
    assert (get_subject("linux-pc")["tag"], get_subject("linux-pc")["anchor"]) == ("domain:test", "192.168.0.6")
    set_subject("linux-pc", tag="", anchor="")
    assert (get_subject("linux-pc")["tag"], get_subject("linux-pc")["anchor"]) == (None, None)


def test_subject_tag_follows_canonical(linux, topic_id):
    add_topic(title="t2", description="d", tags=["domain:test2"])
    set_subject("linux-pc", tag="domain:test2")
    assert "error" not in update_tag("domain:test2", canonical="domain:test")
    assert get_subject("linux-pc")["tag"] == "domain:test"


def test_readd_alias_keeps_explicit_auto_link(linux):
    set_subject("linux-pc", aliases=[{"alias": "Linux機", "auto_link": False}])
    set_subject("linux-pc", aliases=["Linux機"])
    assert {"alias": "Linux機", "auto_link": False} in get_subject("linux-pc")["aliases"]
    assert "true/false" in set_subject("linux-pc", aliases=[{"alias": "Linux機", "auto_link": "no"}])["error"]


def test_verified_must_be_bool(linux):
    res = set_subject("linux-pc", facts=[{"key": "ip", "value": "1", "verified": "false"}])
    assert "true/false" in res["error"]
    assert get_subject("linux-pc")["facts"] == []


def test_digit_handle_wins_over_id(linux):
    set_subject("2024", kind="repo")
    assert get_subject("2024")["handle"] == "2024"
    assert get_subject(linux)["handle"] == "linux-pc"  # int は id として引く


def test_history_marks_retired(linux):
    set_subject("linux-pc", facts=[{"key": "ip", "value": "1"}])
    set_subject("linux-pc", facts=[{"key": "ip", "value": "2"}])
    set_subject("linux-pc", facts=[{"key": "ip", "value": None}])
    past = get_subject("linux-pc", history=True)["past_facts"]
    assert [(p["value"], p["retired"]) for p in past] == [("1", False), ("2", True)]


def test_recent_link_title_falls_back_to_body(linux, decision_id):
    set_subject("linux-pc", link=[{"type": "decision", "id": decision_id}])
    assert get_subject("linux-pc")["recent_links"] == [{"type": "decision", "id": decision_id, "title": "有線でつなぐ"}]


def test_same_value_with_new_source_updates_source(linux, decision_id):
    set_subject("linux-pc", facts=[{"key": "net", "value": "有線"}])
    res = set_subject(
        "linux-pc", facts=[{"key": "net", "value": "有線", "source": {"type": "decision", "id": decision_id}}]
    )
    assert res["facts"][0]["result"] == "source_updated"
    fact = get_subject("linux-pc")["facts"][0]
    assert fact["source"] == {"type": "decision", "id": decision_id}


def test_input_shapes_rejected_as_errors(linux):
    assert "handle" in set_subject("Linux-PC", kind="machine")["error"]
    assert "remove_aliases" in set_subject("linux-pc", remove_aliases=[1])["error"]
    assert "name" in set_subject("linux-pc", name=123)["error"]


def test_handle_lookup_ignores_surrounding_spaces(linux):
    assert get_subject(" linux-pc ")["handle"] == "linux-pc"
