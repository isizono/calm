"""wait_evidence_service の単体テストと、組み込み先（get_goal・check_in・get_asks・get_overview）の検証。

2026-12-02の実例（goal「Linux機のスリープ復帰不具合」の人の条件を聞いたが、別の話題に
その後Linux機を使い込んだ記録があった）を、文を言い換えて再現する。
"""
from datetime import UTC, datetime, timedelta

import pytest

from src.db import get_connection
from src.services import ask_service, goal_service, overview_service
from src.services import wait_evidence_service as we
from src.services.activity_service import add_activity, update_activity
from src.services.decision_service import add_decisions
from src.services.discussion_log_service import add_logs
from src.services.material_service import add_material
from src.services.relation_service import add_relation
from src.services.retract_service import retract
from src.services.topic_service import add_topic


@pytest.fixture(autouse=True)
def _disable_embedding(disable_embedding):
    """埋め込みサーバー停止時の経路に固定する。照合は埋め込みを使わない。"""


def _ago(**kwargs) -> str:
    return (datetime.now(UTC) - timedelta(**kwargs)).strftime("%Y-%m-%d %H:%M:%S")


def _execute(sql: str, params: tuple = ()) -> None:
    conn = get_connection()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _set_created(type_: str, id_: int, when: str) -> None:
    table = {"log": "discussion_logs", "decision": "decisions", "material": "materials",
             "activity": "activities", "topic": "discussion_topics"}[type_]
    _execute(f"UPDATE {table} SET created_at = ? WHERE id = ?", (when, id_))
    _execute("UPDATE search_index SET created_at = ? WHERE source_type = ? AND source_id = ?", (when, type_, id_))


def _topic(title: str, description: str = "d", when: str | None = None) -> int:
    topic_id = add_topic(title=title, description=description, tags=["domain:test"])["topic_id"]
    if when:
        _set_created("topic", topic_id, when)
    return topic_id


def _activity(title: str, description: str = "d", topic_id: int | None = None, when: str | None = None) -> int:
    activity_id = add_activity(title=title, description=description, tags=["domain:test"], check_in=False)["activity_id"]
    if topic_id is not None:
        add_relation("activity", activity_id, [{"type": "topic", "ids": [topic_id]}], relation_type="belongs_to")
    if when:
        _set_created("activity", activity_id, when)
    return activity_id


def _material(title: str, content: str, related_activity: int | None = None, when: str | None = None) -> int:
    related = [{"type": "activity", "ids": [related_activity]}] if related_activity else None
    material_id = add_material(title=title, content=content, tags=["domain:test"], source="s", related=related)["material_id"]
    if when:
        _set_created("material", material_id, when)
    return material_id


def _log(topic_id: int, content: str, when: str | None = None) -> int:
    log_id = add_logs([{"topic_id": topic_id, "title": content[:20], "content": content}])["created"][0]["log_id"]
    if when:
        _set_created("log", log_id, when)
    return log_id


def _decision(topic_id: int, decision: str, reason: str, when: str | None = None) -> int:
    decision_id = add_decisions([{"topic_id": topic_id, "decision": decision, "reason": reason,
                                  "title": decision[:30]}])["created"][0]["decision_id"]
    if when:
        _set_created("decision", decision_id, when)
    return decision_id


def _filler(n: int) -> None:
    """ありふれた語（ユーザー・確認・実行）を多くの記録に出し、珍しい語との差を作る。"""
    topic_id = _topic("雑多な作業")
    for i in range(0, n, 10):
        add_logs([{"topic_id": topic_id, "title": f"雑記{j}", "content": f"ユーザーに確認して実行した作業{j}の記録"}
                  for j in range(i, min(i + 10, n))])


class _SuspendCase:
    """goal「Linux機のスリープ復帰不具合」の人の条件が開いたまま、別の話題で機械が使われた状況。"""

    def __init__(self):
        _filler(60)
        thread_topic = _topic("Linux機のスリープ復帰不具合", when=_ago(days=10))
        self.activity = _activity("[デバッグ] Linux機のスリープ復帰不具合と掃除", topic_id=thread_topic, when=_ago(days=10))
        goal_service.set_goal(self.activity, {"new": {
            "handle": "linux-box-sleep-bugs",
            "statement": "Linux機のスリープ復帰不具合の原因が特定され、対処が適用・検証済みでWallpaper Engineが消えている",
            "conditions": [
                {"statement": "症状ごとにログを引用した原因の推定をまとめた", "actor": "claude",
                 "state": "satisfied"},
                {"statement": "Claudeが再起動とサスペンドの手順を朝用スクリプトにした", "actor": "claude"},
                {"statement": "ユーザーが朝用スクリプトを実行・再起動し、サスペンド復帰でWi-Fiと再起動が正常に動くことを確かめた",
                 "actor": "human"},
            ],
        }})
        conn = get_connection()
        try:
            self.goal_id = conn.execute("SELECT id FROM goals WHERE handle = 'linux-box-sleep-bugs'").fetchone()[0]
            self.condition = conn.execute(
                "SELECT id FROM goal_conditions WHERE goal_id = ? AND actor = 'human'", (self.goal_id,)
            ).fetchone()[0]
            self.claude_open = conn.execute(
                "SELECT id FROM goal_conditions WHERE goal_id = ? AND actor = 'claude' AND state = 'open'",
                (self.goal_id,),
            ).fetchone()[0]
        finally:
            conn.close()
        _execute("UPDATE goal_conditions SET updated_at = ? WHERE goal_id = ?", (_ago(days=9), self.goal_id))
        # 同じスレッド: 依頼そのものを書いた報告と、同じ話題のログ。どちらも語は最もよく合う
        self.report = _material(
            "朝の報告: Linux機の不具合", "朝用スクリプトを実行し、再起動のあとサスペンド復帰とWi-Fiを確かめてほしい",
            related_activity=self.activity, when=_ago(days=9, hours=-2))
        self.thread_log = _log(thread_topic, "Linux機の再起動とサスペンドの確認待ち", when=_ago(days=8))
        self.second_hop = _material("スリープ抑止の迂回", "Linux機の再起動とサスペンドを抑止した経緯", when=_ago(days=8))
        add_relation("material", self.report, [{"type": "material", "ids": [self.second_hop]}])
        sibling_topic = _topic("Wi-Fiの切れ方", when=_ago(days=10))
        sibling = _activity("[調査] Wi-Fiの切れ方", topic_id=sibling_topic, when=_ago(days=10))
        add_relation("activity", self.activity, [{"type": "activity", "ids": [sibling]}])
        self.sibling_topic_log = _log(sibling_topic, "再起動とサスペンドのあとWi-Fiが切れる", when=_ago(days=7))
        # 親（orch）の話題に、待ちを作った直後の完了報告がある。項目の活動とはrelationsで遠いが、
        # 親の活動はgoalの条件で項目の活動を束ねている
        parent_topic = _topic("Linux機の不具合潰しのまとめ", when=_ago(days=10))
        parent = _activity("[統合] Linux機の不具合潰し", topic_id=parent_topic, when=_ago(days=10))
        goal_service.set_goal(parent, {"new": {"handle": "parent-orch", "statement": "子が終わる", "conditions": [
            {"statement": "子が終わった", "actor": "claude", "bound": {"type": "activity", "id": self.activity}},
        ]}})
        self.parent_log = _log(parent_topic, "子の完了報告。残りは人の条件（朝用スクリプトの実行・再起動・サスペンドの再試験）",
                               when=_ago(days=8))
        # 別の話題だが、待ちを作った直後（同じ作業の流れ）の記録
        self.same_session = _log(_topic("同じ夜の別メモ"), "Linux機の再起動とサスペンドの手順を書いた",
                                 when=_ago(days=9, hours=-2))
        # 待ち始めより前の記録
        self.before = _decision(_topic("昔の話"), "Linux機を再起動してスリープを試した", "前の週の記録", when=_ago(days=20))
        # 別のスレッドの後の記録（これが解消の証拠）
        rc_topic = _topic(
            "Linux機のRemote Control常駐",
            "Linux機にremote-controlをsystemdのユーザーサービスで常駐させた。01:30のPC再起動で止まり、起動し直した",
            when=_ago(hours=20))
        self.rc_topic = rc_topic
        self.rc_activity = _activity(
            "[未合意] RCのログイン前起動とスリープの扱い",
            "Linux機のRemote Controlを外から使うなら、再起動後のログイン前起動とスリープの扱いを決める",
            topic_id=rc_topic, when=_ago(hours=19))
        # 雑音: 項目の文の語を1つしか含まない
        self.noise = _decision(_topic("サーバー"), "サーバーの再起動は最新版から行う", "古い版のまま再起動していた",
                               when=_ago(hours=30))


class TestSuspendCase:
    def test_get_goal_shows_the_later_records_from_another_thread(self, temp_db):
        case = _SuspendCase()

        goal = goal_service.get_goal(goal_id=case.goal_id)

        (human,) = [c for c in goal["conditions"] if c["actor"] == "human"]
        records = human["later_records"]
        assert [(r["type"], r["id_raw"]) for r in records] == [("activity", case.rc_activity), ("topic", case.rc_topic)]
        assert records[0]["matched"] == ["再起動", "スリープ", "Linux"]
        assert goal["later_records_hint"] == we.HINT
        claude_open = [c for c in goal["conditions"] if c["id_raw"] == case.claude_open]
        assert claude_open and "later_records" not in claude_open[0]

    def test_own_thread_older_records_and_single_word_matches_are_left_out(self, temp_db):
        case = _SuspendCase()

        found = we.later_records_for_conditions(get_connection(), [case.condition])

        ids = {(r["type"], r["id_raw"]) for r in found[case.condition]}
        assert ("material", case.report) not in ids
        assert ("log", case.thread_log) not in ids
        assert ("decision", case.before) not in ids
        assert ("decision", case.noise) not in ids
        assert ("log", case.parent_log) not in ids
        assert ("material", case.second_hop) not in ids
        assert ("log", case.sibling_topic_log) not in ids
        assert ("log", case.same_session) not in ids

    def test_check_in_block_keeps_the_records_outside_of_folding(self, temp_db):
        case = _SuspendCase()

        conn = get_connection()
        try:
            block = goal_service.build_goal_block_for_activity(conn, case.activity)
        finally:
            conn.close()

        assert block["later_records"][0]["condition_id_raw"] == case.condition
        assert block["later_records"][0]["records"][0]["id_raw"] == case.rc_activity

    def test_overview_marks_the_human_wait(self, temp_db):
        case = _SuspendCase()

        section = overview_service.get_overview()["awaiting_human"]

        (item,) = section["goal_human_waiting"]["items"]
        assert item["id_raw"] == case.condition
        assert item["later_records"][0]["id_raw"] == case.rc_activity
        assert section["later_records_hint"] == we.HINT

    def test_nothing_is_shown_once_the_goal_is_judged(self, temp_db):
        case = _SuspendCase()
        goal_service.judge_goal(case.goal_id, "failed", note="別の形で確かめた")

        goal = goal_service.get_goal(goal_id=case.goal_id)

        assert all("later_records" not in c for c in goal["conditions"])
        assert "later_records_hint" not in goal

    def test_periodic_scan_lists_the_wait(self, temp_db):
        case = _SuspendCase()

        waits = we.scan_open_waits(get_connection())

        assert [(w["type"], w["id_raw"]) for w in waits] == [("goal_condition", case.condition)]
        assert waits[0]["title"].startswith("ユーザーが朝用スクリプトを実行")
        assert waits[0]["later_records"][0]["id_raw"] == case.rc_activity


class TestMatchingRules:
    def _wait(self, text: str, context: str = "", since_days: int = 5) -> we.WaitItem:
        return we.WaitItem(key=("goal_condition", 1), text=text, context=context,
                           since=_ago(days=since_days), thread_activity_ids=())

    def _find(self, item: we.WaitItem) -> list[dict]:
        conn = get_connection()
        try:
            return we.find_later_records(conn, [item]).get(item.key, [])
        finally:
            conn.close()

    def test_needs_two_words_one_of_them_from_the_item_itself(self, temp_db):
        _filler(30)
        t = _topic("t")
        both = _log(t, "ベンチマークをグラフィックで計測した")
        context_only = _log(t, "グラフィックとドライバを更新した")

        records = self._find(self._wait("ベンチマークを取り直す", context="グラフィックとドライバの話"))

        assert [r["id_raw"] for r in records] == [both]
        assert context_only not in [r["id_raw"] for r in records]

    def test_common_words_do_not_count(self, temp_db):
        _filler(60)
        _log(_topic("t"), "ユーザーに確認して実行した")

        assert self._find(self._wait("ユーザーに確認して実行する")) == []

    def test_retracted_records_are_left_out(self, temp_db):
        _filler(30)
        material = _material("ベンチマークのグラフィック", "ベンチマークとグラフィックの結果")
        retract("material", [material])

        assert self._find(self._wait("ベンチマークのグラフィックを見る")) == []

    def test_retracted_mark_is_checked_even_if_the_index_still_has_the_record(self, temp_db):
        _filler(30)
        material = _material("ベンチマークのグラフィック", "ベンチマークとグラフィックの結果")
        _execute("UPDATE materials SET retracted_at = CURRENT_TIMESTAMP WHERE id = ?", (material,))

        assert self._find(self._wait("ベンチマークのグラフィックを見る")) == []

    def test_ranks_by_words_from_the_item_then_by_newness(self, temp_db):
        _filler(30)
        t = _topic("t")
        old_strong = _log(t, "ベンチマークとグラフィックとドライバ", when=_ago(days=3))
        new_weak = _log(t, "ベンチマークとグラフィック", when=_ago(days=1))
        new_strong = _log(t, "ベンチマークとグラフィックとドライバ", when=_ago(days=2))
        for i in range(3):
            _log(t, f"ベンチマークとグラフィック{i}", when=_ago(days=4))

        records = self._find(self._wait("ベンチマークとグラフィックとドライバ"))

        assert [r["id_raw"] for r in records] == [new_strong, old_strong, new_weak]

    def test_long_titles_are_cut(self, temp_db):
        _filler(30)
        long = "ベンチマークとグラフィック" + "あ" * 100
        add_decisions([{"topic_id": _topic("t"), "decision": long, "reason": "r"}])

        (record,) = self._find(self._wait("ベンチマークとグラフィック"))

        assert record["title"] == long[:59] + "…"

    def test_empty_inputs(self, temp_db):
        assert we.find_later_records(get_connection(), []) == {}
        assert self._find(self._wait("ベンチマークとグラフィック")) == []


class TestAsks:
    def _ask(self, question: str, activity: int, when: str) -> int:
        ask_id = ask_service.add_ask(question=question, blocks=[activity], tags=["domain:test"])["id"]
        _execute("UPDATE asks SET first_seen_at = ? WHERE id = ?", (when, ask_id))
        return ask_id

    def test_open_ask_gets_the_later_records_but_answered_one_does_not(self, temp_db):
        _filler(30)
        blocked = _activity("待つ作業")
        open_id = self._ask("ベンチマークのグラフィックを見てもらえますか", blocked, _ago(days=5))
        answered = self._ask("ベンチマークとグラフィックの別件", blocked, _ago(days=5))
        ask_service.answer_ask(answered, "はい")
        later = _log(_topic("別の話"), "ベンチマークをグラフィックで見た")

        result = ask_service.get_asks(status=None)

        by_id = {a["id_raw"]: a for a in result["asks"]}
        assert [r["id_raw"] for r in by_id[open_id]["later_records"]] == [later]
        assert "later_records" not in by_id[answered]
        assert result["later_records_hint"] == we.HINT

    def test_hook_path_does_not_compute(self, temp_db):
        _filler(30)
        self._ask("ベンチマークのグラフィックを見てもらえますか", _activity("待つ作業"), _ago(days=5))
        _log(_topic("別の話"), "ベンチマークをグラフィックで見た")

        conn = get_connection()
        try:
            result = ask_service.get_asks_with_conn(conn)
        finally:
            conn.close()

        assert all("later_records" not in a for a in result["asks"])

    def test_records_in_the_blocked_activitys_thread_are_left_out(self, temp_db):
        _filler(30)
        topic = _topic("待つ話")
        blocked = _activity("待つ作業", topic_id=topic)
        ask_id = self._ask("ベンチマークのグラフィックを見てもらえますか", blocked, _ago(days=5))
        _log(topic, "ベンチマークをグラフィックで見るよう頼んだ")

        assert ask_id not in we.later_records_for_asks(get_connection(), [ask_id])

    def test_overview_passes_the_records_through(self, temp_db):
        _filler(30)
        ask_id = self._ask("ベンチマークのグラフィックを見てもらえますか", _activity("待つ作業"), _ago(days=5))
        later = _log(_topic("別の話"), "ベンチマークをグラフィックで見た")

        (item,) = overview_service.get_overview()["awaiting_human"]["items"]

        assert item["id_raw"] == ask_id
        assert item["later_records"][0]["id_raw"] == later


def test_scan_skips_judged_goals_claude_conditions_and_closed_asks(temp_db):
    _filler(30)
    activity = _activity("ベンチマークの作業")
    goal_service.set_goal(activity, {"new": {"handle": "bench", "statement": "s", "conditions": [
        {"statement": "Claudeがベンチマークのグラフィックを測った", "actor": "claude"},
        {"statement": "ベンチマークのグラフィックを人が見た", "actor": "human"},
    ]}})
    _execute("UPDATE goal_conditions SET updated_at = ?", (_ago(days=5),))
    _log(_topic("別の話"), "ベンチマークをグラフィックで見た")

    answered = ask_service.add_ask(question="ベンチマークのグラフィックを見ましたか", blocks=[_activity("別")],
                                   tags=["domain:test"])["id"]
    _execute("UPDATE asks SET first_seen_at = ? WHERE id = ?", (_ago(days=5), answered))
    ask_service.answer_ask(answered, "見た")

    assert [w["type"] for w in we.scan_open_waits(get_connection())] == ["goal_condition"]
    update_activity(activity, status="completed")
    conn = get_connection()
    try:
        goal_id = conn.execute("SELECT id FROM goals WHERE handle = 'bench'").fetchone()[0]
    finally:
        conn.close()
    goal_service.judge_goal(goal_id, "failed", note="取り下げ")

    assert we.scan_open_waits(get_connection()) == []
