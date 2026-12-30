"""止まった作業の自動クローズ（oneoff_autoclose_service の stale 側）の単体テスト。

一回きりの判定と共有する条件（domainの見方・goal・依存・関連・ask・閉じ方・競合）は
test_oneoff_autoclose_service.py が見る。ここでは止まった作業だけの違い
（intentと統合を問わない・pendingも見る・pinで残す・日数・理由の書き方）を見る。
"""
from datetime import timedelta

import pytest

import src.services.embedding_service as emb
from src import config
from src.db import get_connection
from src.services import goal_service
from src.services import oneoff_autoclose_service as svc
from src.services.pin_service import add_pin
from tests.aging import age_work
from tests.unit.test_oneoff_autoclose_service import NOW, _activity, _ask, _row

DAYS = 30
WORK = ["domain:chat", "intent:fix"]
# domain:chat を「続いているプロジェクトでない」domainにするための相談
TALK = ["domain:chat", "intent:discuss"]


@pytest.fixture(autouse=True)
def disable_embedding(monkeypatch):
    monkeypatch.setattr(emb, "_server_initialized", False)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)


@pytest.fixture
def conn(temp_db):
    connection = get_connection()
    yield connection
    connection.close()


def _ago(**delta) -> str:
    return (NOW - timedelta(**delta)).strftime("%Y-%m-%d %H:%M:%S")


def _talkers(n: int = 4) -> None:
    for i in range(n):
        _activity(title=f"雑談{i}", tags=TALK, status="completed")


def _age(activity_id: int, days: int = DAYS, heartbeat=None) -> None:
    c = get_connection()
    try:
        c.execute(
            "UPDATE activities SET last_heartbeat_at = ?, created_at = ? WHERE id = ?",
            (heartbeat, _ago(days=days), activity_id),
        )
        age_work(c, activity_id, max(_ago(days=days), heartbeat or ""), touched=_ago(days=days))
        c.commit()
    finally:
        c.close()


def _ids(conn, days=DAYS) -> list[int]:
    return [c["id"] for c in svc.find_stale_work_with_conn(conn, NOW, days)]


def test_work_idle_for_30_days_in_a_non_project_domain_is_selected(conn):
    _talkers()
    target = _activity(title="棚を組み立てる", tags=WORK)
    _age(target)

    found = svc.find_stale_work_with_conn(conn, NOW, DAYS)

    assert found == [
        {
            "id": target,
            "title": "棚を組み立てる",
            "status": "shelved",
            "evidence": "成果の記録なし",
            "idle_days": DAYS,
            "kind": "stale",
        }
    ]


@pytest.mark.parametrize(("days", "selected"), [(DAYS, True), (DAYS - 1, False)])
def test_idle_days_reach_the_threshold(conn, days, selected):
    _talkers()
    target = _activity(title="棚を組み立てる", tags=WORK)
    _age(target, days=days)

    assert _ids(conn) == ([target] if selected else [])


def test_recent_heartbeat_keeps_it(conn):
    _talkers()
    target = _activity(title="棚を組み立てる", tags=WORK)
    _age(target, heartbeat=_ago(days=3))

    assert _ids(conn) == []


@pytest.mark.parametrize(
    ("status", "selected"),
    [
        ("in_progress", True),
        ("pending", True),
        ("snoozed", True),  # 寝かせた日から30日経っているので期限切れ
        ("shelved", False),
        ("completed", False),
    ],
)
def test_in_progress_pending_and_expired_snoozed_are_selected(conn, status, selected):
    _talkers()
    target = _activity(title="棚を組み立てる", tags=WORK, status=status)
    _age(target)

    assert _ids(conn) == ([target] if selected else [])


def test_intent_and_orch_do_not_matter(conn):
    _talkers(n=8)
    ids = [
        _activity(title="[統合] 家の片付け", tags=WORK),
        _activity(title="何か", tags=["domain:chat", "intent:review"]),
        _activity(title="統合タグ", tags=[*WORK, "orch"]),
    ]
    for i in ids:
        _age(i)

    assert _ids(conn) == ids


def test_project_domain_is_kept(conn):
    """作る仕事が4分の1以上のdomain（CALM開発のようなもの）の作業は残す。"""
    target = _activity(title="機能を作る", tags=["domain:calm", "intent:fix"])
    _activity(title="相談", tags=["domain:calm", "intent:discuss"], status="completed")
    _age(target)

    assert _ids(conn) == []


def test_pinned_work_is_kept(conn):
    _talkers()
    target = _activity(title="棚を組み立てる", tags=WORK)
    other = _activity(title="起点", tags=TALK, status="completed")
    assert "error" not in add_pin("activity", other, "activity", target)
    _age(target)

    assert _ids(conn) == []


def test_work_blocked_by_an_open_ask_is_kept(conn):
    _talkers()
    target = _activity(title="棚を組み立てる", tags=WORK)
    _ask(target)
    _age(target)

    assert _ids(conn) == []


@pytest.mark.parametrize("status", ["in_progress", "pending"])
def test_closing_writes_the_reason_and_auto(conn, status):
    _talkers()
    target = _activity(title="棚を組み立てる", tags=WORK, status=status)
    _age(target)

    closed = svc.close_stale_work_with_conn(conn, NOW, DAYS)

    assert [c["id"] for c in closed] == [target]
    row = _row(target)
    assert (row["status"], row["closed_by"]) == ("shelved", "auto")
    assert row["closed_reason"] == f"{DAYS}日動きが無かったため自動で閉じた（途中: 成果の記録なし）"


@pytest.mark.parametrize("days", [0, -1])
def test_zero_or_negative_days_disables(conn, days):
    _talkers()
    target = _activity(title="棚を組み立てる", tags=WORK)
    _age(target)

    assert svc.close_stale_work_with_conn(conn, NOW, days) == []
    assert _row(target)["status"] == "in_progress"


def test_oneoff_closer_does_not_take_pending_or_work(conn):
    """一回きりの側は今までどおり、相談・調査のin_progressだけを閉じる。"""
    _talkers()
    work = _activity(title="棚を組み立てる", tags=WORK)
    pending_talk = _activity(title="保留の相談", tags=TALK, status="pending")
    for i in (work, pending_talk):
        _age(i)

    assert svc.close_stale_oneoffs_with_conn(conn, NOW, 14) == []
    assert {_row(i)["status"] for i in (work, pending_talk)} == {"in_progress", "pending"}


def test_candidate_touched_after_selection_is_not_closed(conn):
    """判定のあとにcheck_in等で触られた行は閉じない（pendingでも同じ）。"""
    _talkers()
    target = _activity(title="棚を組み立てる", tags=WORK, status="pending")
    _age(target)
    candidates = svc.find_stale_work_with_conn(conn, NOW, DAYS)
    _age(target, days=1)

    assert svc.close_candidates_with_conn(conn, candidates, NOW, DAYS) == []
    assert _row(target)["status"] == "pending"


@pytest.mark.parametrize(("snoozed_days_ago", "selected"), [(4, False), (5, True)])
def test_snoozed_is_selected_only_after_the_snooze_runs_out(
    conn, monkeypatch, snoozed_days_ago, selected
):
    """閾値が寝かせる期間より短くても、期限前のsnoozedは閉じない。"""
    monkeypatch.setattr(config, "SNOOZE_DURATION_DAYS", 5)
    _talkers()
    target = _activity(title="棚を組み立てる", tags=WORK, status="snoozed")
    _age(target, days=snoozed_days_ago)

    assert _ids(conn, days=1) == ([target] if selected else [])
    closed = svc.close_stale_work_with_conn(conn, NOW, 1)
    assert [c["id"] for c in closed] == ([target] if selected else [])
    assert _row(target)["status"] == ("shelved" if selected else "snoozed")


@pytest.mark.parametrize(("judged", "selected"), [(False, False), (True, True)])
def test_member_of_an_open_goal_is_kept(conn, judged, selected):
    _talkers()
    target = _activity(title="棚を組み立てる", tags=WORK)
    result = goal_service.set_goal(
        target,
        {
            "new": {
                "handle": "g",
                "statement": "棚が立つ",
                "conditions": [{"statement": "c", "actor": "claude"}],
            }
        },
    )
    assert "error" not in result, result
    if judged:  # 判定済みのgoalに残った作業（判定の後で開き直したもの）は対象に戻る
        c = get_connection()
        try:
            c.execute(
                "UPDATE goals SET closed = 1, verdict = 'achieved', judged_at = ?, judged_by = 'human'"
                " WHERE id = ?",
                (_ago(days=40), result["goal_id_raw"]),
            )
            c.commit()
        finally:
            c.close()
    _age(target)

    assert _ids(conn) == ([target] if selected else [])


def test_snoozed_row_still_within_its_snooze_is_not_closed_by_a_stale_candidate(conn):
    """閉じる側もsnoozeの期限を見る（判定のあとで寝かせ直された場合など）。"""
    _talkers()
    target = _activity(title="棚を組み立てる", tags=WORK, status="snoozed")
    _age(target, days=2)
    candidate = {
        "id": target,
        "title": "棚を組み立てる",
        "status": "shelved",
        "evidence": "成果の記録なし",
        "idle_days": 2,
        "kind": "stale",
    }

    assert svc.close_candidates_with_conn(conn, [candidate], NOW, 1) == []
    assert _row(target)["status"] == "snoozed"


def test_failure_is_signaled_under_the_stale_source(conn):
    _talkers(n=8)
    first, broken = (_activity(title=f"作業{i}", tags=WORK) for i in range(2))
    for activity_id in (first, broken):
        _age(activity_id)
    conn.execute(
        f"CREATE TRIGGER fail_one BEFORE UPDATE ON activities WHEN OLD.id = {broken} "
        "BEGIN SELECT RAISE(ABORT, 'broken'); END"
    )
    conn.commit()

    assert [c["id"] for c in svc.close_stale_work_with_conn(conn, NOW, DAYS)] == [first]
    rows = conn.execute("SELECT kind, source, summary FROM signal_events").fetchall()
    assert [tuple(r) for r in rows] == [("machine_error", "hook:stale_autoclose", "止まった作業の自動クローズに失敗")]


def test_unexpected_error_still_returns_what_was_closed(conn, monkeypatch):
    _talkers(n=8)
    first, second = (_activity(title=f"作業{i}", tags=WORK) for i in range(2))
    for activity_id in (first, second):
        _age(activity_id)
    candidates = svc.find_stale_work_with_conn(conn, NOW, DAYS)
    real_cutoff = svc.cutoff
    calls = {"n": 0}

    def flaky_cutoff(now, days):
        if days == svc.TOUCH_GRACE_DAYS:
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("boom")
        return real_cutoff(now, days)

    monkeypatch.setattr(svc, "cutoff", flaky_cutoff)

    assert [c["id"] for c in svc.close_candidates_with_conn(conn, candidates, NOW, DAYS)] == [first]


# --- 開発の作業（続いているプロジェクトのdomain）と、閉じないdomain -----------------

BUILD = ["domain:shop", "intent:fix"]


def _project_ids(conn, days=60) -> list[int]:
    return [c["id"] for c in svc.find_project_stale_work_with_conn(conn, NOW, days)]


def test_project_work_is_left_to_the_project_pass(conn):
    target = _activity(title="決済を直す", tags=BUILD)
    _age(target, days=70)

    assert target not in _ids(conn)
    assert _project_ids(conn) == [target]


def test_project_pass_leaves_non_project_domains_alone(conn):
    _talkers()
    target = _activity(title="棚を組み立てる", tags=WORK)
    _age(target, days=70)

    assert _project_ids(conn) == []


def test_project_pass_waits_for_its_own_days(conn):
    target = _activity(title="決済を直す", tags=BUILD)
    _age(target, days=40)

    assert _project_ids(conn) == []


def test_project_pass_marks_its_kind(conn):
    target = _activity(title="決済を直す", tags=BUILD)
    _age(target, days=70)

    [found] = svc.find_project_stale_work_with_conn(conn, NOW, 60)

    assert found["kind"] == "project"


def test_keep_domains_are_left_by_both_passes(conn, monkeypatch):
    monkeypatch.setattr(config, "AUTOCLOSE_KEEP_DOMAINS", frozenset({"shop", "chat"}))
    _talkers()
    work = _activity(title="棚を組み立てる", tags=WORK)
    build = _activity(title="決済を直す", tags=BUILD)
    _age(work, days=70)
    _age(build, days=70)

    assert _ids(conn) == []
    assert _project_ids(conn) == []


def _bind(handle: str, activity_id: int) -> None:
    c = get_connection()
    try:
        goal_id = c.execute(
            "INSERT INTO goals (handle, statement) VALUES (?, '束')", (handle,)
        ).lastrowid
        c.execute(
            "INSERT INTO goal_conditions (goal_id, statement, actor, bound_type, bound_id) "
            "VALUES (?, '閉じている', 'claude', 'activity', ?)",
            (goal_id, activity_id),
        )
        c.commit()
    finally:
        c.close()


def test_work_bound_by_an_automatic_bundle_can_still_close(conn):
    _talkers()
    target = _activity(title="棚を組み立てる", tags=WORK)
    _age(target)
    _bind(f"{svc.AUTO_BUNDLE_HANDLE_PREFIX}1", target)

    assert _ids(conn) == [target]


def test_work_bound_by_another_goal_is_kept(conn):
    _talkers()
    target = _activity(title="棚を組み立てる", tags=WORK)
    _age(target)
    _bind("shelf-goal", target)

    assert _ids(conn) == []
