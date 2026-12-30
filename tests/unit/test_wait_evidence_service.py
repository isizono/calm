"""wait_evidence_service の単体テストと、組み込み先（get_goal・check_in・get_asks・get_overview）の検証。

2026-12-02の実例（goal「Linux機のスリープ復帰不具合」の人の条件を聞いたが、別の話題に
その後Linux機を使い込んだ記録があった）を、文を言い換えて再現する。
"""
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from src.db import get_connection
from src.services import ask_service, goal_service, overview_service
from src.services import wait_evidence_service as we
from src.services.activity_service import add_activity, get_activities, update_activity
from src.services.checkin_tier_service import collect_and_assemble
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


# 本番の文（2026-12-02に本番DBのコピーで試した記録より）。IPアドレスなどは除いた。
_GOAL_STATEMENT = "Linux機のスリープ復帰不具合の原因が特定され、対処が適用・検証済みでWallpaper Engineが消えている"
_CONDITION_902 = "ユーザーが朝用スクリプトを実行・再起動し、サスペンド復帰でWi-Fiと再起動が正常に動くことを確かめた"


def _prod_like_filler() -> None:
    """本番に近い語の頻度を作る。「ユーザー」は全記録の2割超（捨てる語）、「スクリプト」
    「再起動」は5〜20%（ありふれた語）。本番ではこの3語がありふれた語として扱われ、条件902の
    文から使える語は「サスペンド」「Wi-Fi」だけになっていた。"""
    topic_id = _topic("雑多な作業")
    for i in range(0, 300, 10):
        items = []
        for j in range(i, i + 10):
            extra = "スクリプトを直した。" if j % 10 == 0 else ("サーバーを再起動した。" if j % 10 == 1 else "")
            items.append({"topic_id": topic_id, "title": f"雑記{j}", "content": f"ユーザーの依頼で作業{j}をした。{extra}"})
        add_logs(items)


class _Goal278:
    """goal 278（Linux機のスリープ復帰不具合）の条件902が開いたまま、別の話題で機械が使われた状況。"""

    def __init__(self):
        _prod_like_filler()
        thread_topic = _topic("Linux機のスリープ復帰不具合", when=_ago(days=10))
        self.activity = _activity("[デバッグ] Linux機のスリープ復帰不具合と掃除", topic_id=thread_topic, when=_ago(days=10))
        goal_service.set_goal(self.activity, {"new": {
            "handle": "linux-box-sleep-bugs",
            "statement": _GOAL_STATEMENT,
            "conditions": [
                {"statement": "症状ごとにログ行を引用した原因の推定と対処案をmaterialにまとめた", "actor": "claude",
                 "state": "satisfied"},
                {"statement": "Claudeが再起動とサスペンドの手順を朝用スクリプトにした", "actor": "claude"},
                {"statement": _CONDITION_902, "actor": "human"},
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

        # 同じスレッド: 依頼そのものを書いた報告（活動に関連付け済み）と、2段目の資材、話題のログ
        self.report = _material(
            "朝の報告: Linux機の不具合とInkling試走(11/24)",
            "朝にユーザーがやること: morning-fix.sh を読んで sudo で適用 → 再起動 → サスペンドを1回だけ → Wi-Fiを確かめる",
            related_activity=self.activity, when=_ago(days=9, hours=-2))
        self.second_hop = _material("Linux機のスリープ抑止: inhibit拒否と迂回(11/24)",
                                    "Linux機の自動サスペンドを止め、12時間で切れるスリープ抑止を入れた", when=_ago(days=8))
        add_relation("material", self.report, [{"type": "material", "ids": [self.second_hop]}])
        self.thread_log = _log(thread_topic, "Linux機の再起動とサスペンドの確認待ち", when=_ago(days=8))
        # 関連する活動が属する話題のログ（話題が2段目、ログは3段目）
        sibling_topic = _topic("Wi-Fiの切れ方", when=_ago(days=10))
        sibling = _activity("[調査] Linux機のWi-Fiの切れ方", topic_id=sibling_topic, when=_ago(days=10))
        add_relation("activity", self.activity, [{"type": "activity", "ids": [sibling]}])
        self.sibling_topic_log = _log(sibling_topic, "Linux機は再起動とサスペンドのあとWi-Fiが切れる", when=_ago(days=7))
        # 別の話題だが、待ちを作った直後（同じ作業の流れ）に書いた手順
        self.same_session = _log(_topic("同じ夜の別メモ"), "Linux機の再起動とサスペンドの手順を書いた",
                                 when=_ago(days=9, hours=-2))
        # 親（orch）の話題: 待ちを作った直後の完了報告。項目の活動とrelationsで遠い
        parent_topic = _topic("Linux機の不具合潰しとInkling試走", when=_ago(days=10))
        parent = _activity("[統合] Linux機の不具合潰しとInkling試走", topic_id=parent_topic, when=_ago(days=10))
        goal_service.set_goal(parent, {"new": {"handle": "parent-orch", "statement": "子が終わる", "conditions": [
            {"statement": "子が終わった", "actor": "claude", "bound": {"type": "activity", "id": self.activity}},
        ]}})
        self.parent_log = _log(
            parent_topic,
            "子「[デバッグ] Linux機のスリープ復帰不具合と掃除」のclaude条件3件をsatisfiedにした。"
            "残りは人の条件（朝にスクリプト実行・再起動・サスペンド再試験）だけ。修正は未検証",
            when=_ago(days=8))

        # 余計に出た記録: 親goalの状況報告。relationsが無く、待ち始めから約30時間後
        self.status_report = _log(
            _topic("Inkling断らない版とClaude Code接続の経緯"),
            "ユーザーの「状況報告」に対して現状を確認して返した（2026-11-24）。\n"
            "- 親goalは3条件中2つが済み（試走の子・努力目標の子はachieved）。残りはデバッグの子で、"
            "人の条件（朝用スクリプトの実行・再起動・サスペンド再試験）待ち\n"
            "- Macから対象機へのSSH（読み取りで、sleep.conf.dの有無・sysrq・mem_sleep・suspendログ・"
            "Wallpaper Engineパッケージ・claude-nosleepの状態を見る予定だった）は接続タイムアウト。"
            "スリープ中・電源断・再起動でIPが変わった・Wi-Fi断のどれかは判別できない\n"
            "- ユーザーには、対象機の状態と朝の手順を実施したかを聞いた。返答はまだ",
            when=_ago(days=7, hours=17))
        # 本番DBのコピーで試した記録そのもの（次のコピーには入る）。条件の文を引用している
        self.trial_log = _log(
            _topic("人間待ちの照合"),
            f"PR #937を本番DBのコピーで試した。条件902の文は「{_CONDITION_902}」。"
            "親goalの状況報告は「人の条件（朝用スクリプトの実行・再起動・サスペンド再試験）待ち」と書いていた",
            when=_ago(hours=2))

        # 期待の記録（別の話題。Linux機をその後使い込んだ）
        self.rc_topic = _topic(
            "Linux機のRemote Control常駐とDuet接続",
            "作業用Linux機（Arch）に `claude remote-control` をsystemdのユーザーサービスで常駐させてclaude.aiに登録し、"
            "Claude Duetやスマホから操作できるようにする件。2026-12-02 01:25に試行で起動。"
            "01:30のPC再起動で止まり（自動起動が未登録だった）、01:42に起動し直して自動起動も登録した。",
            when=_ago(hours=20))
        self.rc_decision = _decision(
            self.rc_topic,
            "Linux機に `claude remote-control` をsystemdのユーザーサービスとして立て、claude.aiに登録する。"
            "権限モードは auto、名前は linux-pc。ログイン時に自動起動する。",
            "Claude DuetからLinux機を操作できるようにするため。"
            "未決: linger（ログイン前からの起動）、スリープの扱い、Duetから見えるかは未確認。",
            when=_ago(hours=20))
        self.rc_activity = _activity(
            "[未合意] RCのログイン前起動とスリープの扱い",
            "Linux機のRemote Controlを外出先からも使うかどうかで、次の2つを決める。どちらもユーザーに聞いたが未回答。\n"
            "1. ログイン前からの起動: 今はgraphical-session.target連動なので、再起動後はログインするまでつながらない見込み。\n"
            "2. スリープ: スリープ中はつながらない。このPCにはスリープ復帰の不具合の記録がある"
            "（「[統合] Linux機の不具合潰しとInkling試走」）\n家で使うだけなら、今のままで足りる。",
            when=_ago(hours=19))

        # 主題（Linux機）を含まない記録: 語は合うが別の機械・別の話
        self.mac_state = _material("Mac mini状態の読み取り結果（12/2、見張り準備）",
                                   "pmsetのスリープ設定は無効。Wi-Fiは有線と併用している", when=_ago(hours=10))
        self.restart_noise = _decision(_topic("サーバー"), "restart_serverはinstallPathの最新版から起動する",
                                       "古い版のまま再起動していた。スクリプトから再起動するときも同じ", when=_ago(hours=30))
        # 待ち始めより前の記録
        self.before = _decision(_topic("昔の話"), "Linux機を再起動してスリープを試した", "前の週の記録", when=_ago(days=20))


class TestGoal278Regression:
    """本番DBのコピーで、期待の記録が出ず親の状況報告が出た件（2026-12-02）の回帰テスト。"""

    def _found(self, case) -> list[tuple[str, int]]:
        conn = get_connection()
        try:
            found = we.later_records_for_conditions(conn, [case.condition])
        finally:
            conn.close()
        return [(r["type"], r["id_raw"]) for r in found.get(case.condition, [])]

    def test_the_expected_records_appear_and_nothing_else(self, temp_db):
        case = _Goal278()

        assert self._found(case) == [
            ("activity", case.rc_activity), ("decision", case.rc_decision), ("topic", case.rc_topic),
        ]

    def test_paraphrase_of_the_items_own_word_counts(self, temp_db):
        """条件は「サスペンド」、期待の記録は「スリープ」と書いている。"""
        case = _Goal278()

        goal = goal_service.get_goal(goal_id=case.goal_id)

        (human,) = [c for c in goal["conditions"] if c["id_raw"] == case.condition]
        # 同義語は項目側の言い方で示す。並びは項目の文に出てくる順、文脈の語はその後
        assert human["later_records"][0]["matched"] == ["再起動", "サスペンド", "Linux"]

    def test_status_report_of_the_wait_is_not_evidence(self, temp_db):
        case = _Goal278()

        found = self._found(case)

        assert ("log", case.status_report) not in found
        assert ("log", case.trial_log) not in found

    def test_own_thread_and_parent_thread_are_left_out(self, temp_db):
        case = _Goal278()

        found = self._found(case)

        for left_out in [("material", case.report), ("material", case.second_hop), ("log", case.thread_log),
                         ("log", case.sibling_topic_log), ("log", case.parent_log), ("log", case.same_session),
                         ("decision", case.before)]:
            assert left_out not in found

    def test_records_without_the_subject_are_left_out(self, temp_db):
        case = _Goal278()

        found = self._found(case)

        assert ("material", case.mac_state) not in found
        assert ("decision", case.restart_noise) not in found

    def test_check_in_overview_and_scan_show_the_same_records(self, temp_db):
        case = _Goal278()
        expected = case.rc_activity

        conn = get_connection()
        try:
            block = goal_service.build_goal_block_for_activity(conn, case.activity)
            waits = we.scan_open_waits(conn)
        finally:
            conn.close()
        section = overview_service.get_overview()["awaiting_human"]

        assert block["later_records"][0]["condition_id_raw"] == case.condition
        assert block["later_records"][0]["records"][0]["id_raw"] == expected
        (item,) = section["goal_human_waiting"]["items"]
        assert item["later_records"][0]["id_raw"] == expected
        assert section["later_records_hint"] == we.HINT
        # 「[未合意] RCの…」の活動は人の返事で止まっているが、後の記録は「サスペンド」と「再起動」
        # （ありふれた語）だけが合う試走ログ1件で、ありふれた語は数えないので挙がらない
        assert [(w["type"], w["id_raw"]) for w in waits] == [("goal_condition", case.condition)]
        assert [r["id_raw"] for r in waits[0]["later_records"]] == [case.rc_activity, case.rc_decision, case.rc_topic]

    def test_open_claude_conditions_get_nothing(self, temp_db):
        case = _Goal278()

        goal = goal_service.get_goal(goal_id=case.goal_id)

        (claude_open,) = [c for c in goal["conditions"] if c["id_raw"] == case.claude_open]
        assert "later_records" not in claude_open

    def test_nothing_is_shown_once_the_goal_is_judged(self, temp_db):
        case = _Goal278()
        goal_service.judge_goal(case.goal_id, "failed", note="別の形で確かめた")

        goal = goal_service.get_goal(goal_id=case.goal_id)

        assert all("later_records" not in c for c in goal["conditions"])
        assert "later_records_hint" not in goal


_SLEEP_RECORDS = json.loads((Path(__file__).parent / "wait_evidence_sleep_records.json").read_text(encoding="utf-8"))
# 本番で人の条件を聞いた時点
_ASKED_AT = "2026-12-01 23:34:15"


class _SleepFailureCase:
    """本番の記録（全文）で、人の条件「朝用スクリプトを実行・再起動し、サスペンド復帰でWi-Fiと再起動が
    正常に動くことを確かめた」に当てたときの状況。記録の作成時刻も本番の値で、質問した時点より
    後の記録は入れない。"""

    RC_TOPIC = ("topic", "Linux機のRemote Control常駐とDuet接続")
    RC_DECISION = ("decision", "systemdでRCのClaudeを常駐しclaude.aiに登録")
    RC_CHECK = ("activity", "[確認] RC経由でLinux機を操作できるか")
    RC_PENDING = ("activity", "[未合意] RCのログイン前起動とスリープの扱い")
    EXPECTED = [RC_DECISION, RC_TOPIC, RC_PENDING]
    LEFT_OUT = [
        # Linuxとありふれた語（再起動・スクリプト）だけが合う
        ("decision", "Linux機の旧cc-memoryを廃止しcalmへ移す"),
        ("activity", "[確認] RC経由でLinux機を操作できるか"),
        ("material", "Xboxパッド(BLE)がLinuxで切断する問題"), ("activity", "[調査] Dota 2の試合中60fps頭打ちを計測"),
        ("material", "X11でKWinのblurをアプリに適用する方法"), ("material", "MCPでskillを配る仕様の調査(12/02)"),
        ("material", "利用状況集計の実装報告と数え方の穴"),
        # Linuxが無い、または主題でない語（検証済など）で合う
        ("activity", "[作業] 一回きりactivityの自動クローズ"),
        ("material", "Claude DesktopをArchに入れる調査(12/02)"),
        # Linuxとスリープが本文の奥にしかない
        ("decision", "goalの質の問題は手入れが主、形だけが従"),
        ("material", "lab輪の人の訂正・指示33件の分類と次案"),
        # サーバーの再起動の話
        ("decision", "restart_serverはinstallPathの最新版から起動する"),
        ("log", "restartの版の修正が実装・コミットされ、壊れたjsonへの耐性を追加依頼中"),
        ("log", "restart_serverをinstallPath基準にする修正: 窓口の確認済み（794bfcd9）"),
        ("log", "skill配布のPR #935を作成、リモートへ載せる手順を用意"),
        # 待ちの状況報告（待ちを言い直している）
        ("log", "状況報告時の確認: bg全終了、対象機へのSSHがタイムアウト"),
    ]

    def __init__(self):
        self._filler()
        conn = get_connection()
        try:
            conn.execute("UPDATE discussion_logs SET created_at = '2026-11-10 00:00:00'")
            conn.execute("UPDATE search_index SET created_at = '2026-11-10 00:00:00' WHERE source_type = 'log'")
            conn.commit()
        finally:
            conn.close()
        self.scratch_topic = _topic("別の話題")
        self.ids: dict[tuple[str, str], int] = {}
        # 話題は先に作る（記録が属する先）
        for rec in _SLEEP_RECORDS:
            if rec["type"] == "topic":
                self._create(rec)
        for rec in _SLEEP_RECORDS:
            if rec["type"] != "topic":
                self._create(rec)
        rc_topic = self.ids[self.RC_TOPIC]
        for key in [self.RC_DECISION, self.RC_CHECK, self.RC_PENDING]:
            add_relation(key[0], self.ids[key], [{"type": "topic", "ids": [rc_topic]}], relation_type="belongs_to")
        for key in [self.RC_CHECK, self.RC_PENDING]:
            add_relation("activity", self.ids[key], [{"type": "decision", "ids": [self.ids[self.RC_DECISION]]}])

        self.activity = _activity("[デバッグ] Linux機のスリープ復帰不具合と掃除", when="2026-11-23 17:56:36")
        goal_service.set_goal(self.activity, {"new": {
            "handle": "linux-box-sleep-bugs",
            "statement": _GOAL_STATEMENT,
            "conditions": [{"statement": _CONDITION_902, "actor": "human"}],
        }})
        conn = get_connection()
        try:
            self.condition = conn.execute("SELECT id FROM goal_conditions WHERE actor = 'human'").fetchone()[0]
        finally:
            conn.close()
        _execute("UPDATE goal_conditions SET updated_at = '2026-11-23 17:56:54' WHERE id = ?", (self.condition,))

    @staticmethod
    def _filler() -> None:
        """本番の語の頻度に近づける。「ユーザー」は全記録の2割超（捨てる語）、「スクリプト」「再起動」は
        5〜20%（ありふれた語）、「Linux」「サスペンド」「Wi-Fi」はありふれない語のまま。"""
        topic_id = _topic("雑多な作業")
        for i in range(0, 300, 10):
            items = []
            for j in range(i, i + 10):
                extra = "スクリプトを直した。" if j % 10 == 0 else ("サーバーを再起動した。" if j % 10 == 1 else "")
                items.append({"topic_id": topic_id, "title": f"雑記{j}",
                              "content": f"ユーザーの依頼で作業{j}をした。{extra}"})
            add_logs(items)

    def _create(self, rec: dict) -> None:
        type_, title, when = rec["type"], rec["title"], rec["created_at"]
        assert when <= _ASKED_AT
        if type_ == "topic":
            new = _topic(title, rec["body"])
        elif type_ == "decision":
            topic_id = self.ids[self.RC_TOPIC] if (type_, title) == self.RC_DECISION else self.scratch_topic
            new = add_decisions([{"topic_id": topic_id, "decision": rec["decision"], "reason": rec["reason"],
                                  "title": title}])["created"][0]["decision_id"]
        elif type_ == "activity":
            new = _activity(title, rec["body"])
        elif type_ == "material":
            new = _material(title, rec["body"])
        else:
            new = add_logs([{"topic_id": self.scratch_topic, "title": title, "content": rec["body"]}])["created"][0]["log_id"]
        _set_created(type_, new, when)
        self.ids[(type_, title)] = new

    def found(self) -> list[tuple[str, str]]:
        """見つかった記録を（種別, 題名）で返す。"""
        back = {(k[0], v): k for k, v in self.ids.items()}
        conn = get_connection()
        try:
            records = we.later_records_for_conditions(conn, [self.condition]).get(self.condition, [])
        finally:
            conn.close()
        return [back[(r["type"], r["id_raw"])] for r in records]


class TestSleepFailureWithProductionRecords:
    """本番DBのコピーで、人の条件に15〜19件の無関係な記録が出ていた件の回帰テスト。"""

    def test_word_frequencies_are_close_to_production(self, temp_db):
        _SleepFailureCase()

        conn = get_connection()
        try:
            index = we._Index(conn)
            assert index.is_stop("ユーザー")
            assert index.is_common("再起動") and not index.is_stop("再起動")
            assert index.is_common("スクリプト") and not index.is_stop("スクリプト")
            assert not index.is_common("Linux")
            assert not index.is_common("サスペンド")
            assert not index.is_common("Wi-Fi")
        finally:
            conn.close()

    def test_only_the_records_about_the_machine_appear(self, temp_db):
        case = _SleepFailureCase()

        found = case.found()

        assert set(found) == set(case.EXPECTED)
        assert len(found) == len(case.EXPECTED)

    def test_none_of_the_unrelated_records_appear(self, temp_db):
        case = _SleepFailureCase()

        found = case.found()

        assert [k for k in case.LEFT_OUT if k in found] == []

    def test_the_subject_word_comes_from_the_activity_title_without_its_mark(self, temp_db):
        case = _SleepFailureCase()

        conn = get_connection()
        try:
            (item,) = we.condition_items(conn, [case.condition])
        finally:
            conn.close()

        assert item.context == "Linux機のスリープ復帰不具合と掃除"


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

    def test_ranks_by_rarity_of_matched_words_then_by_newness_up_to_five(self, temp_db):
        _filler(30)
        t = _topic("t")
        strong = _log(t, "ベンチマークとグラフィックとドライバ", when=_ago(days=3))
        weak = [_log(t, f"ベンチマークとグラフィック{i}", when=_ago(days=4, hours=i)) for i in range(6)]

        records = self._find(self._wait("ベンチマークとグラフィックとドライバ"))

        assert [r["id_raw"] for r in records] == [strong, *weak[:4]]

    def test_paraphrases_in_the_synonym_table_match(self, temp_db):
        _filler(30)
        later = _log(_topic("t"), "ベンチマークの前にスリープを切った")

        (record,) = self._find(self._wait("ベンチマークのあとサスペンドを試す"))

        assert record["id_raw"] == later
        assert record["matched"] == ["ベンチマーク", "サスペンド"]

    def test_paraphrases_that_are_not_split_as_words_match(self, temp_db):
        """「無線LAN」は漢字2字と英字3字に分かれ、語としては取り出せない。"""
        _filler(30)
        later = _log(_topic("t"), "ベンチマークのあとWi-Fiが切れた")

        (record,) = self._find(self._wait("無線LANとベンチマークを確かめる"))

        assert record["id_raw"] == later

    def test_words_in_more_than_a_fifth_of_records_are_ignored(self, temp_db):
        _filler(60)  # 「ユーザー」は全記録に出て、捨てる語の下限（50件）も超える
        _log(_topic("t"), "ユーザーのベンチマーク")

        assert self._find(self._wait("ユーザーのベンチマークを見る")) == []

    def test_common_words_do_not_count_toward_the_two_words(self, temp_db):
        _filler(400)  # 「スクリプト」「再起動」が全記録の5〜20%になるよう母数を作る
        topic_id = _topic("雑多")
        for i in range(0, 60, 10):
            add_logs([{"topic_id": topic_id, "title": f"雑記{j}", "content": f"スクリプトを直しサーバーを再起動した{j}"}
                      for j in range(i, i + 10)])
        t = _topic("t")
        with_two_rare = _log(t, "ベンチマークとレイテンシを取る前に再起動した")
        one_rare = _log(t, "ベンチマークの前に再起動した")
        common_only = _log(t, "スクリプトを書いて再起動した")

        records = self._find(self._wait("スクリプトで再起動してベンチマークとレイテンシを取る"))

        assert [r["id_raw"] for r in records] == [with_two_rare]
        assert one_rare not in [r["id_raw"] for r in records]
        assert common_only not in [r["id_raw"] for r in records]

    def test_a_topic_comes_along_only_with_a_record_that_passed(self, temp_db):
        """話題そのものは「スクリプト（ありふれた語）＋ベンチマーク」しか合わず厳しい規則を通らないが、
        中の記録が通った話題は一緒に出る。通った記録が無い話題は出ない。"""
        _filler(400)
        noise = _topic("雑多")
        for i in range(0, 60, 10):
            add_logs([{"topic_id": noise, "title": f"雑記{j}", "content": f"スクリプトを直しサーバーを再起動した{j}"}
                      for j in range(i, i + 10)])
        carried = _topic("計測", "スクリプトでベンチマークを取る")
        passed = _log(carried, "ベンチマークとレイテンシを取った")
        alone = _topic("別の計測", "スクリプトでベンチマークを取る")
        _log(alone, "ベンチマークの前にスクリプトを書いた")

        records = self._find(self._wait("スクリプトでベンチマークとレイテンシを取る"))

        assert sorted((r["type"], r["id_raw"]) for r in records) == sorted([("log", passed), ("topic", carried)])

    def test_conditions_need_a_subject_word_but_asks_do_not(self, temp_db):
        _filler(30)
        t = _topic("t")
        with_subject = _log(t, "Raspberryでベンチマークとグラフィックを見た")
        without_subject = _log(t, "Macでベンチマークとグラフィックを見た")
        condition = we.WaitItem(key=("goal_condition", 1), text="ベンチマークとグラフィックを見る",
                                context="Raspberryの調子", since=_ago(days=5), thread_activity_ids=(),
                                require_subject=True)
        ask = we.WaitItem(key=("ask", 1), text="ベンチマークとグラフィックを見る", context="Raspberryの調子",
                          since=_ago(days=5), thread_activity_ids=())

        conn = get_connection()
        try:
            found = we.find_later_records(conn, [condition, ask])
        finally:
            conn.close()

        assert [r["id_raw"] for r in found[("goal_condition", 1)]] == [with_subject]
        assert {r["id_raw"] for r in found[("ask", 1)]} == {with_subject, without_subject}

    def test_restating_the_wait_while_waiting_is_not_evidence_but_reporting_it_done_is(self, temp_db):
        _filler(30)
        t = _topic("t")
        waiting = _log(t, "ベンチマークとグラフィックとドライバの確認は、まだユーザーの返答待ち")
        done = _log(t, "ベンチマークとグラフィックとドライバを確かめ、問題なかった")
        partial = _log(t, "ベンチマークとグラフィックは未確認のまま")

        records = self._find(self._wait("ベンチマークとグラフィックとドライバを確かめる"))

        ids = [r["id_raw"] for r in records]
        assert waiting not in ids
        assert done in ids
        assert partial in ids

    def test_words_that_appear_nowhere_do_not_count_toward_restatement(self, temp_db):
        """「マウス」がどの記録にも出ないので、分母は6語でなく5語になり、8割は4語。4語でも言い直しになる。"""
        _filler(30)
        t = _topic("t")
        four = _log(t, "ベンチマークとグラフィックとドライバとモニターは未確認")
        five = _log(t, "ベンチマークとグラフィックとドライバとモニターとケーブルは未確認")

        records = self._find(self._wait("ベンチマークとグラフィックとドライバとモニターとケーブルとマウスを確かめる"))

        ids = [r["id_raw"] for r in records]
        assert four not in ids
        assert five not in ids

    def test_restatement_needs_most_of_the_items_words(self, temp_db):
        """項目の語6つのうち4つ（8割未満）を含む記録は、待ちの語があっても言い直しではない。"""
        _filler(30)
        _log(_topic("昔の話"), "マウスを替えた", when=_ago(days=30))  # 6語ともどこかの記録に出るようにする
        t = _topic("t")
        four = _log(t, "ベンチマークとグラフィックとドライバとモニターは未確認")
        five = _log(t, "ベンチマークとグラフィックとドライバとモニターとケーブルは未確認")

        records = self._find(self._wait("ベンチマークとグラフィックとドライバとモニターとケーブルとマウスを確かめる"))

        ids = [r["id_raw"] for r in records]
        assert four in ids
        assert five not in ids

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


class TestWaitingActivities:
    """人の返事で止まっている活動（実データでは status=pending で作られていた）。"""

    def _waiting(self, status: str = "pending") -> int:
        activity_id = _activity(
            "[未合意] workspaceのsudo pacman許可を外す",
            "workspaceの設定にある `Bash(sudo pacman:*)` の許可を外す。**変更は未合意**（2回聞いたが未回答）。"
            "理由: Remote Controlのサービスはこのフォルダーで動くので、遠隔のセッションにもこの許可が効く",
        )
        if status != "pending":
            update_activity(activity_id, status=status)
        _set_created("activity", activity_id, _ago(days=3))
        return activity_id

    @pytest.mark.parametrize(("title", "description", "waiting"), [
        ("[未合意] 設定を変える", "", True),
        ("[確認] 動くか", "", True),
        ("[作業] 設定を変える", "変更は未合意。2回聞いたが未回答", True),
        ("[作業] 設定を変える", "ブロッカー: ユーザーの承認", True),
        ("[作業] 設定を変える", "ユーザーの返事待ち", True),
        ("[作業] 設定を変える", "設定を変えた", False),
        ("[作業] 確認の手順を書く", "", False),
    ])
    def test_waiting_markers(self, title, description, waiting):
        assert we.is_waiting_activity(title, description) is waiting

    def test_check_in_does_not_move_the_start_of_the_wait(self, temp_db):
        """check_inは活動をin_progressにし最終更新を今へ進めるが、後の記録は見え続ける。"""
        _filler(30)
        activity_id = self._waiting()
        later = _log(_topic("設定の作業"), "Bash(sudo pacman:*) の許可をworkspaceの設定から外した")

        collect_and_assemble(activity_id)
        again = collect_and_assemble(activity_id)

        assert [r["id_raw"] for r in again["control"]["later_records"]] == [later]

    def test_later_records_appear_in_get_activities_and_check_in(self, temp_db):
        _filler(30)
        activity_id = self._waiting()
        later = _log(_topic("設定の作業"), "Bash(sudo pacman:*) の許可をworkspaceの設定から外した")
        _log(_topic("昔の話"), "Bash(sudo pacman:*) の許可をworkspaceに足した", when=_ago(days=10))

        listed = {a["id_raw"]: a for a in get_activities(status="pending", limit=20)["activities"]}
        checked = collect_and_assemble(activity_id)

        assert [r["id_raw"] for r in listed[activity_id]["later_records"]] == [later]
        assert [r["id_raw"] for r in checked["control"]["later_records"]] == [later]
        assert checked["control"]["later_records_hint"] == we.HINT

    def test_in_progress_counts_and_completed_does_not(self, temp_db):
        _filler(30)
        in_progress = self._waiting(status="in_progress")
        completed = self._waiting(status="completed")
        _log(_topic("別"), "Bash(sudo pacman:*) の許可をworkspaceの設定から外した")

        conn = get_connection()
        try:
            found = we.later_records_for_activities(conn, [in_progress, completed])
        finally:
            conn.close()

        assert list(found) == [in_progress]

    def test_activities_without_waiting_markers_get_nothing(self, temp_db):
        _filler(30)
        plain = _activity("[作業] workspaceのsudo pacman許可を外す", "許可を外す作業")
        _log(_topic("別"), "Bash(sudo pacman:*) の許可をworkspaceの設定から外した")

        conn = get_connection()
        try:
            assert we.later_records_for_activities(conn, [plain]) == {}
        finally:
            conn.close()

    def test_periodic_scan_includes_waiting_activities(self, temp_db):
        _filler(30)
        activity_id = self._waiting()
        _log(_topic("別"), "Bash(sudo pacman:*) の許可をworkspaceの設定から外した")

        conn = get_connection()
        try:
            waits = we.scan_open_waits(conn)
        finally:
            conn.close()

        assert [(w["type"], w["id_raw"]) for w in waits] == [("activity", activity_id)]
        assert waits[0]["title"] == "[未合意] workspaceのsudo pacman許可を外す"

    def test_check_in_asks_to_record_a_wait_shown_only_by_marks(self, temp_db):
        activity_id = self._waiting()

        control = collect_and_assemble(activity_id)["control"]

        # 待ちがaskか条件に記録された活動では付かない（下の2件）ことと対で、印だけのときに案内が付く
        assert isinstance(control.get("unrecorded_wait"), str) and control["unrecorded_wait"].strip()

    def test_wait_recorded_as_open_ask_is_not_counted_on_the_activity(self, temp_db):
        _filler(30)
        activity_id = self._waiting()
        ask_service.add_ask("sudo pacman の許可を外してよいか", tags=["domain:test"], blocks=[activity_id], notify=False)
        _log(_topic("別"), "Bash(sudo pacman:*) の許可をworkspaceの設定から外した")

        conn = get_connection()
        try:
            assert we.unrecorded_waiting_activity_ids(conn, [activity_id]) == []
            assert we.later_records_for_activities(conn, [activity_id]) == {}
            types = {w["type"] for w in we.scan_open_waits(conn)}
        finally:
            conn.close()
        control = collect_and_assemble(activity_id)["control"]

        # 待ちはaskの側で突き合わせ、活動は待ちの源として数えない
        assert "activity" not in types
        assert "unrecorded_wait" not in control

    def test_wait_recorded_as_goal_human_condition_is_not_counted_on_the_activity(self, temp_db):
        activity_id = self._waiting()
        goal_service.set_goal(activity_id, {"new": {
            "handle": "g-pacman", "statement": "許可の扱いが決まる",
            "conditions": [{"statement": "いしぞのが許可を外すか決める", "actor": "human"}],
        }})

        conn = get_connection()
        try:
            assert we.unrecorded_waiting_activity_ids(conn, [activity_id]) == []
        finally:
            conn.close()


def _human_answer(decision_id: int) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO asks (kind, question, status, decided_by, chosen, promoted_decision_id, fingerprint,"
            " answer_body, answered_at)"
            " VALUES ('ask', '決めてほしいこと: 上限の区切り', 'promoted', 'human', '月ごと', ?, 'test',"
            " '月ごと', CURRENT_TIMESTAMP)",
            (decision_id,),
        )
        conn.commit()
    finally:
        conn.close()


class TestFindAnswers:
    """項目に結び付かない自由な質問。実際にあった「Linux機のGPU」の聞き方で作る。"""

    def _gpu_records(self) -> dict:
        _filler(30)
        t = _topic("ローカルLLM")
        return {
            "old_decision": _decision(t, "GPU購入前にOllamaで実機検証を先行",
                                      "現有のLinux機(RTX 3060 12GB)で先に試す", when=_ago(days=140)),
            "inkling": _material("Inkling-2-Mini試走: 速度と/v1/messages(11/24)",
                                 "作業用Linux機（RTX 3060 12GB / Ryzen 7 5700X / RAM 32GB）。VRAMは約1GBをデスクトップが使う",
                                 when=_ago(days=8)),
            "qwen": _material("Qwen3.6-35B-A3B試走: 速度と/v1/messages",
                              "作業用Linux機（RTX 3060 12GB）。12GBのVRAMで、最大の構成でも約1.1GBの余りを残せる",
                              when=_ago(hours=5)),
            "mac": _material("Mac mini状態の読み取り結果", "メモリ16GB、VRAMの概念は無い統合メモリ", when=_ago(hours=4)),
            "topic": _topic("GPUを買い足すかの判断", "Linux機のGPUとVRAMの話題", when=_ago(hours=3)),
        }

    def _ask(self, question: str) -> dict:
        conn = get_connection()
        try:
            return we.find_answers(conn, question)
        finally:
            conn.close()

    def test_question_with_only_two_character_words_is_looked_up(self, temp_db):
        _filler(30)
        t = _topic("料金")
        wanted = _decision(t, "課金の上限は月ごとにする", "請求と合わせる")
        _decision(t, "課金の画面は後で作る", "先に本体を作る")

        result = self._ask("課金の上限は毎月でよいか")

        assert result["concepts"] == ["課金", "上限", "毎月"]
        assert [(x["type"], x["id_raw"]) for x in result["records"]] == [("decision", wanted)]
        assert "not_checked" not in result

    def test_human_answered_decision_is_not_buried_under_newer_records(self, temp_db):
        _filler(30)
        topic = _topic("料金")
        answered = _decision(topic, "課金の上限は月ごとにする", "請求と合わせる", when=_ago(days=30))
        newer = [_log(topic, f"課金の上限の調査メモ{i}", when=_ago(hours=i + 1)) for i in range(6)]
        _human_answer(answered)

        records = self._ask("課金の上限はどうする")["records"]

        assert [r["id_raw"] for r in records] == [answered, *newer[:4]]
        assert "human_answer" in records[0]

    def test_replaced_decision_comes_after_the_live_records(self, temp_db):
        _filler(30)
        topic = _topic("料金")
        old = _decision(topic, "課金の上限は月ごとにする", "請求と合わせる", when=_ago(days=1))
        new = _decision(topic, "課金の上限は年ごとにする", "月ごとは細かすぎる", when=_ago(days=30))
        add_relation("decision", new, [{"type": "decision", "ids": [old]}], "supersedes")

        records = self._ask("課金の上限はどうする")["records"]

        assert [r["id_raw"] for r in records] == [new, old]

    def test_two_character_words_match_materials_and_logs_too(self, temp_db):
        _filler(30)
        material = _material("料金の調査", "課金と上限の前例を集めた")
        log = _log(_topic("料金"), "課金の上限を人に確かめる前のメモ")

        result = self._ask("課金の上限はどうする")

        assert {(x["type"], x["id_raw"]) for x in result["records"]} == {("material", material), ("log", log)}

    def test_add_ask_also_says_it_was_not_checked(self, temp_db):
        _decision(_topic("料金"), "課金の上限は月ごとにする", "請求と合わせる")

        created = ask_service.add_ask("これでよいですか", blocks=[_activity("作業")], tags=["domain:test"], notify=False)

        assert created["not_checked"] == we.NOT_CHECKED_HINT

    def test_question_without_usable_words_says_it_was_not_checked(self, temp_db):
        _decision(_topic("料金"), "課金の上限は月ごとにする", "請求と合わせる")

        result = self._ask("これでよいですか")

        assert result["records"] == []
        assert result["not_checked"] == we.NOT_CHECKED_HINT

    def test_returns_matching_records_newest_first(self, temp_db):
        r = self._gpu_records()

        result = self._ask("Linux機のGPUのVRAMは何GBだった？")

        assert result["concepts"] == ["Linux", "GPU", "VRAM"]
        assert [(x["type"], x["id_raw"]) for x in result["records"]] == [
            ("material", r["qwen"]), ("material", r["inkling"]), ("decision", r["old_decision"]),
        ]
        assert "VRAM" in result["records"][0]["excerpt"]

    def test_topics_and_records_without_enough_words_are_left_out(self, temp_db):
        r = self._gpu_records()

        ids = [(x["type"], x["id_raw"]) for x in self._ask("Linux機のGPUのVRAMは何GBだった？")["records"]]

        assert ("topic", r["topic"]) not in ids
        assert ("material", r["mac"]) not in ids

    def test_one_usable_word_is_enough_when_the_question_has_only_one(self, temp_db):
        r = self._gpu_records()

        ids = [x["id_raw"] for x in self._ask("GPUはどうする？")["records"]]

        assert ids == [r["old_decision"]]

    def test_paraphrase_and_status_report_rules_are_shared(self, temp_db):
        _filler(30)
        t = _topic("t")
        answer = _log(t, "Linux機はスリープから普通に戻った。ベンチマークも問題なし", when=_ago(days=1))
        report = _log(t, "Linux機のサスペンドとベンチマークの確認は、まだユーザーの返事待ち", when=_ago(hours=1))

        ids = [x["id_raw"] for x in self._ask("Linux機のサスペンドとベンチマークは大丈夫だった？")["records"]]

        assert ids == [answer]
        assert report not in ids

    def test_common_words_alone_are_not_an_answer(self, temp_db):
        _filler(400)
        topic_id = _topic("雑多")
        for i in range(0, 60, 10):
            add_logs([{"topic_id": topic_id, "title": f"雑記{j}", "content": f"スクリプトを直しサーバーを再起動した{j}"}
                      for j in range(i, i + 10)])
        t = _topic("t")
        with_rare = _log(t, "ベンチマークの前に再起動した")
        common_only = _log(t, "スクリプトを書いて再起動した")

        ids = [x["id_raw"] for x in self._ask("スクリプトで再起動してベンチマークを取った？")["records"]]

        assert with_rare in ids
        assert common_only not in ids

    def test_excerpt_starts_near_the_first_match(self, temp_db):
        _filler(30)
        _log(_topic("t"), "前置き。" * 60 + "Linux機のGPUはVRAM 12GBだった。")

        (record,) = self._ask("Linux機のGPUのVRAMは？")["records"]

        assert record["excerpt"].startswith("…")
        assert "VRAM 12GB" in record["excerpt"]

    def test_retracted_records_are_left_out(self, temp_db):
        r = self._gpu_records()
        retract("material", [r["qwen"]])

        ids = [x["id_raw"] for x in self._ask("Linux機のGPUのVRAMは何GBだった？")["records"]]

        assert r["qwen"] not in ids

    def test_only_ignored_words_return_nothing(self, temp_db):
        _filler(60)

        assert self._ask("ユーザーに確認して実行する？") == {
            "concepts": [], "records": [], "total_count": 0, "not_checked": we.NOT_CHECKED_HINT,
        }

    def test_add_ask_response_carries_the_candidates(self, temp_db):
        r = self._gpu_records()

        created = ask_service.add_ask(question="Linux機のGPUのVRAMは何GBでしたか", blocks=[_activity("待つ")],
                                      tags=["domain:test"])
        nothing = ask_service.add_ask(question="引っ越しの電話はしましたか", blocks=[_activity("待つ2")],
                                      tags=["domain:test"])

        assert created["answer_candidates"][0]["id_raw"] == r["qwen"]
        assert created["answer_candidates_hint"] == we.ANSWER_HINT
        assert "answer_candidates" not in nothing


class TestIndexCounts:
    """語の出現件数（止め語・ありふれた語・珍しさの判定に使う）を、行を取り出さずに数える。"""

    def test_count_equals_the_number_of_records_hits_returns(self, temp_db):
        _SleepFailureCase()
        conn = get_connection()
        try:
            items = we.condition_items(conn, [r[0] for r in conn.execute("SELECT id FROM goal_conditions")])
            concepts = {c for item in items for c in we._concepts(item.text) + we._concepts(item.context)}
            # 同義語の組（言い方ごとの一致を和集合にする）、記録に出ない語、FTSの演算子に見える語も含める
            concepts |= {group[0] for group in we._SYNONYMS}
            concepts |= {"存在しない語", '"quote"', "a*b", "NEAR(x y)", "AND NOT", "OR"}

            counted = {c: we._Index(conn).count(c) for c in concepts}
            fetched = {c: len(we._Index(conn).hits(c)) for c in concepts}
        finally:
            conn.close()

        assert counted == fetched
        assert counted["存在しない語"] == 0
        assert counted["Linux"] > 0


class TestSharedIndexInOverview:
    """get_overview の待ちの節は、goalの条件とask（ページとmetaの保証）で1つの語の索引を共有する。"""

    def _waits(self) -> int:
        """人の条件の待ちと、条件に束縛されていないopenのaskを1件ずつ作る。"""
        _filler(30)
        activity = _activity("ベンチマークの作業")
        goal_service.set_goal(activity, {"new": {"handle": "bench", "statement": "s", "conditions": [
            {"statement": "ベンチマークのグラフィックを人が見た", "actor": "human"},
        ]}})
        _execute("UPDATE goal_conditions SET updated_at = ?", (_ago(days=5),))
        ask_id = ask_service.add_ask(question="ベンチマークのグラフィックを見てもらえますか",
                                     blocks=[_activity("待つ作業")], tags=["domain:test"])["id"]
        _execute("UPDATE asks SET first_seen_at = ? WHERE id = ?", (_ago(days=5), ask_id))
        return ask_id

    def test_the_word_index_is_built_once_per_overview(self, temp_db, monkeypatch):
        self._waits()
        later = _log(_topic("別の話"), "ベンチマークをグラフィックで見た")
        built = []
        original_init = we._Index.__init__

        def spy(self, conn):
            built.append(1)
            original_init(self, conn)

        monkeypatch.setattr(we._Index, "__init__", spy)

        section = overview_service.get_overview()["awaiting_human"]

        assert [r["id_raw"] for r in section["items"][0]["later_records"]] == [later]
        (cond,) = section["goal_human_waiting"]["items"]
        assert [r["id_raw"] for r in cond["later_records"]] == [later]
        assert len(built) == 1

    def test_records_written_after_an_overview_are_seen_by_the_next_call(self, temp_db):
        ask_id = self._waits()
        before = overview_service.get_overview()["awaiting_human"]
        assert "later_records" not in before["items"][0]

        later = _log(_topic("別の話"), "ベンチマークをグラフィックで見た")

        conn = get_connection()
        try:
            found = we.later_records_for_asks(conn, [ask_id])
        finally:
            conn.close()
        assert [r["id_raw"] for r in found[ask_id]] == [later]
        after = overview_service.get_overview()["awaiting_human"]
        assert [r["id_raw"] for r in after["items"][0]["later_records"]] == [later]
