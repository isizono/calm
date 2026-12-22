"""check_inのcontrol.title_check（題を中身に合わせて付け直す案内）と、前の題の残し方のテスト。"""
import re

import pytest

from src.services.activity_service import add_activity, update_activity
from src.services.checkin_tier_service import collect_and_assemble

TAGS = ["domain:test"]


@pytest.fixture
def activity_id(temp_db):
    return add_activity(title="[作業] 古い題", description="背景", tags=TAGS, check_in=False)["activity_id"]


def _activity(activity_id):
    return collect_and_assemble(activity_id)["anchor"]["activity"]


def test_check_in_asks_to_check_title(activity_id):
    assert "update_activity" in collect_and_assemble(activity_id)["control"]["title_check"]


def test_check_in_right_after_creation_does_not_ask(temp_db):
    result = add_activity(title="[作業] 新しい題", description="背景", tags=TAGS)

    assert "title_check" not in result["check_in_result"]["control"]


def test_previous_titles_are_kept_in_description(activity_id):
    update_activity(activity_id, title="[作業] 二つ目の題")
    update_activity(activity_id, title="[作業] 三つ目の題")

    activity = _activity(activity_id)
    assert activity["title"] == "[作業] 三つ目の題"
    assert activity["description"] == "背景\n\n前の題: [作業] 古い題\n前の題: [作業] 二つ目の題"


def test_rewriting_description_keeps_previous_titles(activity_id):
    update_activity(activity_id, title="[作業] 二つ目の題")
    update_activity(activity_id, description="書き直した背景")

    assert _activity(activity_id)["description"] == "書き直した背景\n\n前の題: [作業] 古い題"


def test_writing_back_full_description_does_not_duplicate(activity_id):
    update_activity(activity_id, title="[作業] 二つ目の題")
    current = _activity(activity_id)["description"]
    update_activity(activity_id, description=current + "\n追記")

    assert _activity(activity_id)["description"].count("前の題: ") == 1


def test_title_and_description_in_one_call(activity_id):
    update_activity(activity_id, title="[作業] 二つ目の題", description="新しい背景")

    assert _activity(activity_id)["description"] == "新しい背景\n\n前の題: [作業] 古い題"


def test_same_title_adds_nothing(activity_id):
    update_activity(activity_id, title="[作業] 古い題")

    assert _activity(activity_id)["description"] == "背景"


def test_status_only_update_leaves_description_untouched(activity_id):
    update_activity(activity_id, status="in_progress")

    assert _activity(activity_id)["description"] == "背景"


def test_retitle_from_waiting_mark_leaves_no_waiting_hint(temp_db):
    aid = add_activity(title="[未合意] 方式を決める", description="背景", tags=TAGS, check_in=False)["activity_id"]
    assert "unrecorded_wait" in collect_and_assemble(aid)["control"]

    update_activity(aid, title="[作業] 方式を実装する")

    assert "unrecorded_wait" not in collect_and_assemble(aid)["control"]


def test_writing_back_expanded_citation_does_not_duplicate(activity_id):
    update_activity(activity_id, title=f"A#{activity_id} の続き")
    update_activity(activity_id, title="[作業] 三つ目の題")
    stored = _activity(activity_id)["description"]
    # 読み出した説明のcitationは、保存形と違う表記に展開されて書き戻される
    expanded = re.sub(r"\{\{cite:(A#\d+)\}\}", r"元の題 (\1)", stored)

    update_activity(activity_id, description=expanded + "\n追記")

    assert _activity(activity_id)["description"].count("前の題: ") == 2


def test_multi_line_title_is_kept_on_one_line(activity_id):
    update_activity(activity_id, title="改行\n入り題")
    update_activity(activity_id, title="[作業] 三つ目の題")
    update_activity(activity_id, description="書き直した背景")

    assert _activity(activity_id)["description"].endswith("前の題: 改行 入り題")


def test_repeated_titles_are_listed_once(activity_id):
    for title in ["[作業] B", "[作業] 古い題", "[作業] B", "[作業] C"]:
        update_activity(activity_id, title=title)

    assert _activity(activity_id)["description"] == "背景\n\n前の題: [作業] 古い題\n前の題: [作業] B"


def test_subagent_check_in_does_not_ask(activity_id, monkeypatch):
    monkeypatch.setattr("src.infra.session_identity.current_agent_id", lambda: "sub-1")

    assert "title_check" not in collect_and_assemble(activity_id)["control"]
