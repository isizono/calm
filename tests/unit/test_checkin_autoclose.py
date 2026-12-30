"""check_inのenv.noticesの自動クローズ節のテスト

判定と閉じ方そのものは test_oneoff_autoclose_service.py が見る。ここではcheck_inへの
組み込み（一覧より前に閉じる・1回だけ出す・予算・無効化・check_in中の作業は閉じない・
失敗してもcheck_inが続く）を見る。
"""
import pytest

import src.services.embedding_service as emb
from src import config
from src.db import get_connection
from src.services import checkin_notices_service
from src.services.activity_service import add_activity, update_activity

_HEADING = "# 自動で閉じたアクティビティ"
_LIST_HEADING = "# アクティビティ一覧"


@pytest.fixture(autouse=True)
def disable_embedding(monkeypatch):
    monkeypatch.setattr(emb, "_server_initialized", False)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)


def _stale_oneoff(title: str, days: int = 20) -> int:
    activity_id = add_activity(title, "d", ["domain:chat", "intent:discuss"], check_in=False)[
        "activity_id"
    ]
    assert "error" not in update_activity(activity_id, status="in_progress")
    _execute(
        "UPDATE activities SET updated_at = datetime('now', ?), created_at = datetime('now', ?), "
        "resumed_at = NULL WHERE id = ?",
        (f"-{days} days", f"-{days} days", activity_id),
    )
    return activity_id


def _build(activity_id: int | None = None) -> str:
    """呼び出し元を特定できないcheck_inが受け取るnoticesとdashboardを連結して返す。"""
    result = {"anchor": {"activity": {"id_raw": activity_id}}}
    checkin_notices_service.attach_checkin_extras(result)
    return "\n".join(result["env"].get(key, "") for key in ("notices", "dashboard"))


def _execute(sql: str, params=()) -> None:
    conn = get_connection()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _status(activity_id: int) -> str:
    conn = get_connection()
    try:
        return conn.execute(
            "SELECT status FROM activities WHERE id = ?", (activity_id,)
        ).fetchone()["status"]
    finally:
        conn.close()


def test_closed_ones_are_shown_once_before_the_list_and_leave_it(temp_db):
    stale = _stale_oneoff("観葉植物の相談")
    _stale_oneoff("まだ動いている相談", days=2)

    first = _build()
    second = _build()

    heading, listing = first.index(_HEADING), first.index(_LIST_HEADING)
    assert heading < listing
    assert f"- #{stale} 観葉植物の相談（shelved）" in first[heading:listing]
    assert "観葉植物の相談" not in first[listing:]
    assert "まだ動いている相談" in first[listing:]
    assert _status(stale) == "shelved"
    assert _HEADING not in second


def test_nothing_is_shown_when_nothing_closed(temp_db):
    _stale_oneoff("新しい相談", days=2)

    assert _HEADING not in _build()


def test_zero_days_disables(temp_db, monkeypatch):
    stale = _stale_oneoff("観葉植物の相談")
    monkeypatch.setattr(config, "ONEOFF_AUTOCLOSE_DAYS", 0)

    assert _HEADING not in _build()
    assert _status(stale) == "in_progress"


def test_many_closed_ones_fit_in_the_budget_with_the_rest_counted(temp_db):
    ids = [_stale_oneoff(f"{i:02d}" + "長い題の相談" * 5) for i in range(30)]

    conn = get_connection()
    try:
        text = checkin_notices_service._build_oneoff_autoclose_section(conn)
    finally:
        conn.close()

    assert len(text) <= config.INJECTION_BUDGET_ONEOFF_AUTOCLOSE_CHARS
    shown = text.count("（shelved）")
    assert 0 < shown < 30
    assert text.endswith(f"\n他{30 - shown}件\n")
    assert {_status(i) for i in ids} == {"shelved"}


def test_partial_failure_shows_only_the_closed_and_check_in_continues(temp_db):
    broken, ok = _stale_oneoff("閉じられない相談"), _stale_oneoff("閉じられる相談")
    _execute(
        f"CREATE TRIGGER fail_one BEFORE UPDATE ON activities WHEN OLD.id = {broken} "
        "BEGIN SELECT RAISE(ABORT, 'broken'); END"
    )

    text = _build()

    section = text[text.index(_HEADING) : text.index(_LIST_HEADING)]
    assert "閉じられる相談（shelved）" in section
    assert "閉じられない相談" not in section
    assert (_status(broken), _status(ok)) == ("in_progress", "shelved")


def test_check_in_continues_when_selection_itself_fails(temp_db):
    stale = _stale_oneoff("観葉植物の相談")
    _execute("ALTER TABLE ask_blocks RENAME TO ask_blocks_gone")

    text = _build()

    assert _LIST_HEADING in text
    assert _HEADING not in text
    assert _status(stale) == "in_progress"


# --- 止まった作業・開発の作業 ---------------------------------------------------


def _stale_work(title: str, days: int = 40, status: str = "pending") -> int:
    for i in range(4):  # domain:chat を「続いているプロジェクトでない」domainにする
        add_activity(f"雑談{i}", "d", ["domain:chat", "intent:discuss"], check_in=False)
    activity_id = add_activity(title, "d", ["domain:chat", "intent:fix"], check_in=False)[
        "activity_id"
    ]
    if status != "pending":
        assert "error" not in update_activity(activity_id, status=status)
    _execute(
        "UPDATE activities SET updated_at = datetime('now', ?), created_at = datetime('now', ?), "
        "resumed_at = NULL WHERE id = ?",
        (f"-{days} days", f"-{days} days", activity_id),
    )
    return activity_id


@pytest.fixture
def stale_on(monkeypatch):
    """conftestが止めている止まった作業の自動クローズを、既定の日数で戻す。"""
    monkeypatch.setattr(config, "STALE_AUTOCLOSE_DAYS", 30)


@pytest.fixture
def project_on(monkeypatch):
    """conftestが止めている開発の作業の自動クローズを、既定の日数で戻す。"""
    monkeypatch.setattr(config, "PROJECT_STALE_DAYS", 60)


def _project_work(title: str, days: int, domain: str = "shop") -> int:
    activity_id = add_activity(
        title, "d", [f"domain:{domain}", "intent:fix"], check_in=False
    )["activity_id"]
    _execute(
        "UPDATE activities SET updated_at = datetime('now', ?), created_at = datetime('now', ?), "
        "resumed_at = NULL WHERE id = ?",
        (f"-{days} days", f"-{days} days", activity_id),
    )
    return activity_id


def test_stale_work_is_closed_and_shown(temp_db, stale_on):
    oneoff = _stale_oneoff("観葉植物の相談")
    work = _stale_work("棚を組み立てる")
    fresh = _stale_work("まだ動いている作業", days=5)

    text = _build()

    section = text[text.index(_HEADING) : text.index(_LIST_HEADING)]
    assert f"- #{oneoff} 観葉植物の相談（shelved）" in section
    assert f"- #{work} 棚を組み立てる（shelved）" in section
    assert "まだ動いている作業" not in section
    assert (_status(oneoff), _status(work), _status(fresh)) == ("shelved", "shelved", "pending")


def test_stale_work_zero_days_disables(temp_db, monkeypatch):
    monkeypatch.setattr(config, "STALE_AUTOCLOSE_DAYS", 0)
    target = _stale_work("棚を組み立てる")

    _build()

    assert _status(target) == "pending"


def test_stale_work_failure_still_shows_the_closed_oneoffs(temp_db, monkeypatch, stale_on):
    oneoff = _stale_oneoff("観葉植物の相談")

    def boom(*_args, **_kwargs):
        raise RuntimeError("broken")

    monkeypatch.setattr(
        checkin_notices_service.oneoff_autoclose_service, "close_stale_work_with_conn", boom
    )

    text = _build()

    assert f"- #{oneoff} 観葉植物の相談（shelved）" in text[text.index(_HEADING) :]


def test_note_says_one_offs_only_when_only_one_offs_were_closed(temp_db, stale_on):
    _stale_oneoff("観葉植物の相談")

    text = _build()

    assert "一回きりの相談・調査を閉じた" in text[text.index(_HEADING) :]


def test_note_does_not_say_one_offs_only_when_stale_work_was_closed(temp_db, monkeypatch, stale_on):
    _stale_oneoff("観葉植物の相談")
    _stale_work("棚を組み立てる")

    text = _build()

    section = text[text.index(_HEADING) :]
    assert "棚を組み立てる" in section
    assert "一回きりの相談・調査を閉じた" not in section


def test_the_activity_being_checked_in_is_never_closed(temp_db):
    current = _stale_oneoff("再開する相談")
    other = _stale_oneoff("止まった相談")

    text = _build(current)

    assert (_status(current), _status(other)) == ("in_progress", "shelved")
    assert "再開する相談（shelved）" not in text


def test_the_work_being_checked_in_is_never_closed_as_stale(temp_db, monkeypatch, stale_on):
    current = _stale_work("再開する作業", status="in_progress")

    text = _build(current)

    assert _status(current) == "in_progress"
    assert _HEADING not in text


def test_stale_work_closes_without_any_beta(temp_db, monkeypatch, stale_on):
    monkeypatch.delenv("CALM_BETA", raising=False)
    target = _stale_work("棚を組み立てる")

    _build()

    assert _status(target) == "shelved"


def test_project_work_is_closed_after_the_project_days(temp_db, project_on):
    for i in range(3):  # domain:shop を作る仕事が続くdomainにする
        _project_work(f"動いている実装{i}", days=1)
    old = _project_work("止まった実装", days=70)
    mid = _project_work("少し止まった実装", days=40)

    text = _build()

    assert f"- #{old} 止まった実装（shelved）" in text[text.index(_HEADING) :]
    assert (_status(old), _status(mid)) == ("shelved", "pending")


def test_project_work_zero_days_disables(temp_db, monkeypatch):
    monkeypatch.setattr(config, "PROJECT_STALE_DAYS", 0)
    old = _project_work("止まった実装", days=70)

    _build()

    assert _status(old) == "pending"


def test_keep_domains_are_never_closed_as_stale(temp_db, monkeypatch, stale_on, project_on):
    monkeypatch.setattr(config, "AUTOCLOSE_KEEP_DOMAINS", frozenset({"shop"}))
    old = _project_work("止まった実装", days=70)

    _build()

    assert _status(old) == "pending"


def test_project_failure_still_shows_the_closed_oneoffs(temp_db, monkeypatch, project_on):
    oneoff = _stale_oneoff("観葉植物の相談")

    def boom(*_args, **_kwargs):
        raise RuntimeError("broken")

    monkeypatch.setattr(
        checkin_notices_service.oneoff_autoclose_service,
        "close_project_stale_work_with_conn",
        boom,
    )

    text = _build()

    assert f"- #{oneoff} 観葉植物の相談（shelved）" in text[text.index(_HEADING) :]
