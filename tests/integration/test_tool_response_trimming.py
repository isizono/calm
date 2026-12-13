"""読み出し系MCPツールの応答から、読み手のいない重複・null・空配列を省くことの統合テスト。

src.mainのツール関数を実DB経由で呼び、省いた項目が応答に無いことと、
残すべき情報（値のある項目・サービス層の結果）が変わらないことを検証する。
"""
import pytest

from src.db import get_connection
from src.main import get_activities as tool_get_activities
from src.main import get_asks as tool_get_asks
from src.main import get_by_ids as tool_get_by_ids
from src.main import get_material as tool_get_material
from src.main import get_timeline as tool_get_timeline
from src.main import search as tool_search
from src.services import (
    activity_service,
    ask_service,
    search_service,
    wait_evidence_service,
)
from src.services.decision_service import add_decisions
from src.services.discussion_log_service import add_logs
from src.services.material_service import add_material
from src.services.relation_service import add_relation
from src.services.tag_service import _injected_tags
from src.services.topic_service import add_topic

DEFAULT_TAGS = ["domain:test"]


@pytest.fixture(autouse=True)
def _disable_embedding(disable_embedding):
    """埋め込みサーバー停止時の経路（FTSのみ）に固定する。"""


@pytest.fixture(autouse=True)
def _clear_injected_tags():
    _injected_tags.clear()
    yield
    _injected_tags.clear()


def _execute(sql: str, params: tuple = ()) -> None:
    conn = get_connection()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def add_decision(decision: str, reason: str, topic_id: int, title: str | None = None) -> dict:
    item = {"topic_id": topic_id, "decision": decision, "reason": reason}
    if title is not None:
        item["title"] = title
    result = add_decisions([item])
    assert result["errors"] == [], result
    return result["created"][0]


def _topic(title: str = "応答の整理") -> int:
    return add_topic(title=title, description="d", tags=DEFAULT_TAGS)["topic_id"]


class TestSearch:
    def test_score_is_rounded_and_final_score_is_not_returned(self, temp_db):
        """searchツールの結果はscoreを小数3桁に丸め、同値のfinal_scoreを返さない。
        サービスの結果にはfinal_scoreが残る（telemetry・聞き返し検出が読む）。"""
        add_decision(decision="ゼブラ縞の整列方針を決めた", reason="r", topic_id=_topic(), title="ゼブラ縞の整列")

        service = search_service.search(keyword="ゼブラ縞")
        result = tool_search("ゼブラ縞")

        assert "error" not in result
        (item,) = result["results"]
        assert "final_score" not in item
        assert item["score"] == round(service["results"][0]["final_score"], 3)
        assert service["results"][0]["final_score"] == service["results"][0]["score"]

    def test_decision_snippet_drops_the_title_it_starts_with(self, temp_db):
        """decision本文がtitleで始まるとき、snippetはtitleの後ろから始まる。"""
        topic_id = _topic()
        add_decision(
            decision="ゼブラ縞の整列を採る。理由は描画が速いから",
            reason="r", topic_id=topic_id, title="ゼブラ縞の整列を採る",
        )

        (item,) = tool_search("ゼブラ縞")["results"]

        assert item["title"] == "ゼブラ縞の整列を採る"
        assert item["snippet"] == "理由は描画が速いから"

    def test_untitled_decision_snippet_is_empty(self, temp_db):
        """titleの無いdecisionはtitleが本文そのものなので、snippetに同じ文を繰り返さない。"""
        add_decision(decision="ゼブラ縞の整列を採る", reason="r", topic_id=_topic())

        (item,) = tool_search("ゼブラ縞")["results"]

        assert item["title"] == "ゼブラ縞の整列を採る"
        assert item["snippet"] == ""

    def test_decision_snippet_keeps_body_not_starting_with_title(self, temp_db):
        """本文がtitleで始まらないdecisionのsnippetは本文の先頭のまま。"""
        add_decision(decision="描画が速いのでゼブラ縞にする", reason="r", topic_id=_topic(), title="ゼブラ縞の採用")

        (item,) = tool_search("ゼブラ縞")["results"]

        assert item["snippet"] == "描画が速いのでゼブラ縞にする"

    def test_material_snippet_does_not_repeat_the_title(self, temp_db):
        """materialのsnippetはcontentの先頭で、titleを前置しない（titleは別のキーで返る）。"""
        add_material(title="ゼブラ縞の調査", content="描画の計測結果をまとめた", tags=DEFAULT_TAGS, source="s")

        (item,) = tool_search("ゼブラ縞")["results"]

        assert item["title"] == "ゼブラ縞の調査"
        assert item["snippet"] == "描画の計測結果をまとめた"


class TestCitations:
    def test_no_citation_keys_when_both_are_empty(self, temp_db):
        """引用の関係が無い記録には、空のcitations_out/citations_inを付けない。"""
        decision_id = add_decision(decision="d", reason="r", topic_id=_topic())["decision_id"]

        (entry,) = tool_get_by_ids([{"type": "decision", "id": decision_id}])["results"]

        assert "citations_out" not in entry["data"]
        assert "citations_in" not in entry["data"]

    def test_both_keys_are_kept_when_one_side_has_a_citation(self, temp_db):
        """片方でも引用があれば、両方のキーを付ける。"""
        topic_id = _topic()
        target = add_decision(decision="引用先", reason="r", topic_id=topic_id, title="引用先")["decision_id"]
        owner = add_decision(
            decision="d", reason=f"{{{{cite:D#{target}}}}}を見る", topic_id=topic_id,
        )["decision_id"]

        results = tool_get_by_ids([
            {"type": "decision", "id": owner}, {"type": "decision", "id": target},
        ])["results"]
        by_id = {e["data"]["id_raw"]: e["data"] for e in results}

        assert by_id[owner]["citations_out"] == [{"type": "decision", "id": target, "title": "引用先"}]
        assert by_id[owner]["citations_in"] == []
        assert by_id[target]["citations_out"] == []
        assert [c["id"] for c in by_id[target]["citations_in"]] == [owner]


class TestMaterialReadHint:
    def test_reads_do_not_carry_the_writing_hint(self, temp_db):
        """materialの読み出し（get_by_ids・get_material）に書き方の案内を付けない。"""
        material_id = add_material(title="t", content="c", tags=DEFAULT_TAGS, source="s")["material_id"]

        (entry,) = tool_get_by_ids([{"type": "material", "id": material_id}])["results"]
        single = tool_get_material(material_id)

        assert "hint" not in entry["data"]
        assert entry["data"]["content"] == "c"
        assert "hint" not in single
        assert single["content"] == "c"


class TestGetAsks:
    def _activity(self) -> int:
        return activity_service.add_activity(title="待つ作業", description="d", tags=DEFAULT_TAGS, check_in=False)["activity_id"]

    def test_open_ask_omits_null_fields_but_keeps_choices(self, temp_db):
        """openのaskは回答・振り分け・取り下げの列（null）をキーごと省き、
        nullを約束しているchoices・overrode_recommendationは残す。"""
        ask_id = ask_service.add_ask("どちらにする？", blocks=[self._activity()], tags=DEFAULT_TAGS)["id"]

        (ask,) = tool_get_asks()["asks"]

        assert ask["id_raw"] == ask_id
        assert ask["choices"] is None
        assert ask["overrode_recommendation"] is None
        assert ask["notify_wanted"] == 1
        for key in ("answer_body", "answered_at", "triage", "promoted_decision_id", "withdrawn_at", "recommended"):
            assert key not in ask
        assert all(value is not None for key, value in ask.items() if key not in ("choices", "overrode_recommendation"))

    def test_promoted_decision_id_has_one_name(self, temp_db):
        """振り分け済みのaskはpromoted_decision_id_rawだけを持ち、未振り分けのaskは
        どちらの名前も持たない（nullのpromoted_decision_idが生の名前で残らない）。"""
        topic_id = _topic()
        promoted_id = ask_service.add_ask("q1", blocks=[self._activity()], tags=DEFAULT_TAGS)["id"]
        ask_service.answer_ask(promoted_id, "a1")
        promoted = ask_service.triage_ask(promoted_id, action="promote", decision="d", reason="r", topic_id=topic_id)
        open_id = ask_service.add_ask("q2", blocks=[self._activity()], tags=DEFAULT_TAGS)["id"]

        by_id = {a["id_raw"]: a for a in tool_get_asks(status=None)["asks"]}

        assert by_id[promoted_id]["promoted_decision_id_raw"] == promoted["promoted_decision_id"]
        assert "promoted_decision_id" not in by_id[promoted_id]
        assert "promoted_decision_id" not in by_id[open_id]
        assert "promoted_decision_id_raw" not in by_id[open_id]

    def test_service_result_keeps_null_fields(self, temp_db):
        """hookとaskボードが読むask_serviceの結果は省略しない。"""
        ask_service.add_ask("どちらにする？", blocks=[self._activity()], tags=DEFAULT_TAGS)

        (ask,) = ask_service.get_asks()["asks"]

        assert ask["answer_body"] is None
        assert ask["promoted_decision_id"] is None


class TestGetTimeline:
    def test_replaces_keys_only_when_set(self, temp_db):
        """置き換えの関係の無い項目にはreplaces/replaced_byを付けず、
        関係のあるdecisionには{type, id_raw}で付ける。"""
        topic_id = _topic()
        add_logs([{"topic_id": topic_id, "title": "経緯", "content": "c"}])
        old = add_decision(decision="古い", reason="r", topic_id=topic_id, title="古い")["decision_id"]
        new = add_decision(decision="新しい", reason="r", topic_id=topic_id, title="新しい")["decision_id"]
        assert "error" not in add_relation("decision", new, [{"type": "decision", "ids": [old]}], relation_type="supersedes")

        items = tool_get_timeline(topic_id=topic_id)["items"]
        by_title = {i["title"]: i for i in items}

        assert "replaces" not in by_title["経緯"] and "replaced_by" not in by_title["経緯"]
        assert by_title["新しい"]["replaces"] == {"type": "decision", "id_raw": old}
        assert "replaced_by" not in by_title["新しい"]
        assert by_title["古い"]["replaced_by"] == {"type": "decision", "id_raw": new}
        assert "replaces" not in by_title["古い"]


class TestGetActivitiesLaterRecordsHint:
    def test_hint_is_dropped_when_the_waiting_activity_is_cut(self, temp_db):
        """later_recordsを持つ活動が字数予算で切られたら、later_records_hintも残さない。"""
        topic_id = _topic("雑多な作業")
        for i in range(0, 30, 10):
            add_logs([{"topic_id": topic_id, "title": f"雑記{j}", "content": f"ユーザーに確認して実行した作業{j}の記録"}
                      for j in range(i, i + 10)])
        waiting = activity_service.add_activity(
            title="[未合意] workspaceのsudo pacman許可を外す",
            description="workspaceの設定にある `Bash(sudo pacman:*)` の許可を外す。**変更は未合意**",
            tags=DEFAULT_TAGS, check_in=False,
        )["activity_id"]
        _execute(
            "UPDATE activities SET created_at = datetime('now', '-3 days'), updated_at = datetime('now', '-3 days') WHERE id = ?",
            (waiting,),
        )
        add_logs([{"topic_id": _topic("設定の作業"), "title": "許可を外した",
                   "content": "Bash(sudo pacman:*) の許可をworkspaceの設定から外した"}])
        for i in range(60):
            activity_service.add_activity(title=f"Activity {i}", description="d" * 200, tags=DEFAULT_TAGS, check_in=False)

        # 予算を当てる前のサービスの結果では、待っている活動にlater_recordsとhintが付いている
        service = activity_service.get_activities(None, "pending", 61, None, None)
        assert "later_records" in {a["id_raw"]: a for a in service["activities"]}[waiting]
        assert service["later_records_hint"] == wait_evidence_service.HINT

        result = tool_get_activities(status="pending", limit=61)

        assert any(c["section"] == "activities" and c["cut"] > 0 for c in result["truncated"]["cuts"])
        assert waiting not in [a["id_raw"] for a in result["activities"]]
        assert "later_records_hint" not in result

    def test_hint_stays_when_the_waiting_activity_is_kept(self, temp_db):
        """later_recordsを持つ活動が応答に残れば、later_records_hintも付く。"""
        topic_id = _topic("雑多な作業")
        for i in range(0, 30, 10):
            add_logs([{"topic_id": topic_id, "title": f"雑記{j}", "content": f"ユーザーに確認して実行した作業{j}の記録"}
                      for j in range(i, i + 10)])
        waiting = activity_service.add_activity(
            title="[未合意] workspaceのsudo pacman許可を外す",
            description="workspaceの設定にある `Bash(sudo pacman:*)` の許可を外す。**変更は未合意**",
            tags=DEFAULT_TAGS, check_in=False,
        )["activity_id"]
        _execute("UPDATE activities SET created_at = datetime('now', '-3 days') WHERE id = ?", (waiting,))
        later = add_logs([{"topic_id": _topic("設定の作業"), "title": "許可を外した",
                           "content": "Bash(sudo pacman:*) の許可をworkspaceの設定から外した"}])["created"][0]["log_id"]

        result = tool_get_activities(status="pending", limit=5)

        (activity,) = result["activities"]
        assert [r["id_raw"] for r in activity["later_records"]] == [later]
        assert result["later_records_hint"] == wait_evidence_service.HINT
