"""peer_matching のユニットテスト。

grade は目印の並びだけで決まる純関数なので、条件ごとに直接確かめる。
よく触るファイル・ありふれたエラーの近似、orchの親子の除外、動いていない相手の除外は
実DB（台帳と目印の表）に行を作って match_peers を通して確かめる。
"""
import contextlib

import pytest

from src.db import get_connection
from src.services import goal_service, peer_matching, session_ledger_service
from src.services.activity_service import add_activity
from src.services.peer_matching import MEDIUM, STRONG, Match, grade
from src.services.topic_service import add_topic

REPO = "isizono/calm"


def _f(path: str) -> tuple[str, str, str]:
    return ("file", f"{REPO}:{path}", path)


def _strengths(matches: list[Match]) -> list[tuple[str, str]]:
    return [(m.strength, m.kind) for m in matches]


class TestGrade:
    def test_two_shared_files_are_strong_with_count_label(self):
        mine = [_f("src/a.py"), _f("src/b.py"), _f("src/c.py")]
        theirs = [_f("src/b.py"), _f("src/a.py"), _f("docs/x.md")]
        matches = grade(mine, theirs, self_activity=1, peer_activity=2)
        assert matches == [Match(STRONG, "file", REPO, "2件（src/a.py ほか）")]

    def test_one_shared_file_is_medium(self):
        matches = grade([_f("src/a.py")], [_f("src/a.py")], self_activity=1, peer_activity=2)
        assert matches == [Match(MEDIUM, "file", REPO, "src/a.py")]

    def test_hot_files_do_not_count_toward_strong(self):
        mine = [_f("src/main.py"), _f("src/a.py")]
        theirs = [_f("src/main.py"), _f("src/a.py")]
        hot = {f"{REPO}:src/main.py"}
        matches = grade(mine, theirs, self_activity=1, peer_activity=2, hot_files=hot)
        assert _strengths(matches) == [(MEDIUM, "file")]
        # よく触るファイルを除いても2件残れば強
        mine.append(_f("src/b.py"))
        theirs.append(_f("src/b.py"))
        matches = grade(mine, theirs, self_activity=1, peer_activity=2, hot_files=hot)
        assert matches == [Match(STRONG, "file", REPO, "2件（src/a.py ほか）")]

    def test_files_in_different_repos_do_not_add_up(self):
        mine = [_f("src/a.py"), ("file", "other/repo:src/a.py", "src/a.py")]
        theirs = list(mine)
        assert _strengths(grade(mine, theirs, self_activity=None, peer_activity=None)) == [
            (MEDIUM, "file"), (MEDIUM, "file"),
        ]

    def test_error_is_strong_unless_common(self):
        err = ("error", "0123456789abcdef", "ValueError: <str>")
        assert grade([err], [err], self_activity=1, peer_activity=2) == [
            Match(STRONG, "error", "0123456789abcdef", "ValueError: <str>")
        ]
        assert _strengths(
            grade([err], [err], self_activity=1, peer_activity=2, common_errors={"0123456789abcdef"})
        ) == [(MEDIUM, "error")]

    def test_resource_is_strong(self):
        res = ("resource", "res:prod-db", "prod-db")
        assert _strengths(grade([res], [res], self_activity=None, peer_activity=None)) == [(STRONG, "resource")]

    def test_same_activity_is_strong(self):
        matches = grade([], [], self_activity=7, peer_activity=7, peer_activity_title="見回りの試走")
        assert matches == [Match(STRONG, "activity", "7", "見回りの試走")]

    def test_same_branch_and_near_topic_are_medium(self):
        br = ("branch", f"{REPO}:main", "main")
        matches = grade([br], [br], self_activity=1, peer_activity=2, near_topic=True)
        assert _strengths(matches) == [(MEDIUM, "branch"), (MEDIUM, "topic")]

    def test_repo_only_is_weak_and_returns_nothing(self):
        repo = ("repo", REPO, REPO)
        assert grade([repo], [repo], self_activity=1, peer_activity=2) == []

    def test_strong_matches_come_first(self):
        br = ("branch", f"{REPO}:main", "main")
        res = ("resource", "res:x", "x")
        assert _strengths(grade([br, res], [br, res], self_activity=1, peer_activity=2)) == [
            (STRONG, "resource"), (MEDIUM, "branch"),
        ]


@pytest.fixture(autouse=True)
def _no_embedding(disable_embedding):
    """embedding呼び出しを無効化する"""


def _topic(title: str) -> int:
    return add_topic(title=title, description="d", tags=["domain:test"])["topic_id"]


def _activity(title: str, topic_id: int | None = None) -> int:
    # 既定ではトピックを作業ごとに分ける（同じトピックの作業は「中」の一致になるため）
    topic_id = topic_id if topic_id is not None else _topic(f"topic of {title}")
    return add_activity(
        title=title, description="d", tags=["domain:test"],
        related=[{"type": "topic", "ids": [topic_id]}], check_in=False,
    )["activity_id"]


def _session(session_id: str, activity_id: int | None, *, moved_minutes_ago: int = 0) -> None:
    session_ledger_service.touch_tool_calls([(session_id, "bridge")])
    if activity_id is not None:
        session_ledger_service.record_checkin(session_id, activity_id)
    with contextlib.closing(get_connection()) as conn:
        conn.execute(
            "UPDATE sessions SET last_tool_call_at = datetime('now', ?), "
            "last_checkin_at = CASE WHEN last_checkin_at IS NULL THEN NULL ELSE datetime('now', ?) END, "
            "last_heartbeat_at = CURRENT_TIMESTAMP WHERE session_id = ?",
            (f"-{moved_minutes_ago} minutes", f"-{moved_minutes_ago} minutes", session_id),
        )
        conn.commit()


def _mark(session_id: str, kind: str, fp: str, label: str, activity_id: int | None = None) -> None:
    with contextlib.closing(get_connection()) as conn:
        conn.execute(
            "INSERT INTO session_marks (session_id, activity_id, kind, fingerprint, label) VALUES (?, ?, ?, ?, ?)",
            (session_id, activity_id, kind, fp, label),
        )
        conn.commit()


def _files(session_id: str, *paths: str) -> None:
    _mark(session_id, "repo", REPO, REPO)
    for p in paths:
        _mark(session_id, "file", f"{REPO}:{p}", p)


def _peers(session_id: str, activity_id: int | None) -> dict[str, list[tuple[str, str]]]:
    with contextlib.closing(get_connection()) as conn:
        peers = peer_matching.match_peers(conn, self_session_id=session_id, self_activity_id=activity_id)
    return {p.session_id: _strengths(p.matches) for p in peers}


class TestMatchPeers:
    def test_hot_file_approximation_downgrades_main_py(self, temp_db):
        a, b = _activity("A"), _activity("B")
        _session("me", a)
        _session("peer", b)
        _files("me", "src/main.py", "src/x.py")
        _files("peer", "src/main.py", "src/x.py")
        # 他のセッションが少ないうちは近似しない（2件の重なりで強）
        assert _peers("me", a) == {"peer": [(STRONG, "file")]}
        # 2つ以外の5セッションがみなsrc/main.pyを触っている → よく触るファイル
        for i in range(5):
            _files(f"old-{i}", "src/main.py")
        with contextlib.closing(get_connection()) as conn:
            assert peer_matching.hot_files(conn, {f"{REPO}:src/main.py", f"{REPO}:src/x.py"}, "me") == {
                f"{REPO}:src/main.py"
            }
        # 数えるのはsrc/x.pyだけになり、1件の重なり（中）
        assert _peers("me", a) == {"peer": [(MEDIUM, "file")]}
        _mark("me", "file", f"{REPO}:src/y.py", "src/y.py")
        _mark("peer", "file", f"{REPO}:src/y.py", "src/y.py")
        assert _peers("me", a) == {"peer": [(STRONG, "file")]}

    def test_hot_file_needs_enough_sessions(self, temp_db):
        for i in range(5):
            _files(f"s{i}", "src/main.py")
        with contextlib.closing(get_connection()) as conn:
            # 自分と相手を除くと4セッション（5未満）なので近似しない
            assert peer_matching.hot_files(conn, {f"{REPO}:src/main.py"}, "s0") == set()

    def test_common_error_is_downgraded(self, temp_db):
        a, b, c, d = (_activity(x) for x in "ABCD")
        _session("me", a)
        _session("peer", b)
        fp = "00ff00ff00ff00ff"
        _mark("me", "error", fp, "TimeoutError", a)
        _mark("peer", "error", fp, "TimeoutError", b)
        assert _peers("me", a) == {"peer": [(STRONG, "error")]}
        _mark("third", "error", fp, "TimeoutError", c)
        _mark("fourth", "error", fp, "TimeoutError", d)
        assert _peers("me", a) == {"peer": [(MEDIUM, "error")]}

    def test_orch_parent_and_child_are_excluded(self, temp_db):
        parent, child, other = _activity("orch"), _activity("child"), _activity("other")
        result = goal_service.set_goal(parent, {"new": {
            "handle": "orch-x", "statement": "子が済む",
            "conditions": [{"statement": "子", "actor": "claude", "bound": {"type": "activity", "id": child}}],
        }})
        assert "error" not in result, result
        _session("orch", parent)
        _session("child", child)
        _session("other", other)
        for sid in ("orch", "child", "other"):
            _mark(sid, "resource", "res:prod-db", "prod-db")
        assert _peers("orch", parent) == {"other": [(STRONG, "resource")]}
        assert _peers("child", child) == {"other": [(STRONG, "resource")]}

    def test_peer_idle_for_an_hour_or_ended_is_excluded(self, temp_db):
        _session("me", None)
        _session("idle", None, moved_minutes_ago=61)
        _session("ended", None)
        _session("fresh", None, moved_minutes_ago=59)
        session_ledger_service.mark_ended("ended", "unregister")
        for sid in ("me", "idle", "ended", "fresh"):
            _mark(sid, "resource", "res:q", "q")
        assert _peers("me", None) == {"fresh": [(STRONG, "resource")]}

    def test_urgent_tags_any_namespace(self, temp_db):
        t = _topic("t")
        a = add_activity(title="障害対応", description="d", tags=["domain:test", "outage"],
                         related=[{"type": "topic", "ids": [t]}], check_in=False)["activity_id"]
        b = _activity("普通", t)
        with contextlib.closing(get_connection()) as conn:
            assert peer_matching.urgent_activities(conn, {a, b}) == {a}
        assert peer_matching.is_urgent_tag("domain:incident")
        assert peer_matching.is_urgent_tag("障害")
        assert not peer_matching.is_urgent_tag("domain:calm")
