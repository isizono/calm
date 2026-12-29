"""版に入った直しを、動いたか確かめるまで追う。"""
from datetime import UTC, date, datetime, timedelta

import pytest

import src.main as main
from src import beta
from src.db import get_connection
from src.services import checkin_notices_service, fix_check_service
from src.services.activity_service import add_activity

NOW = datetime(2026, 12, 29, 3, 0, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.fixture
def conn(temp_db, disable_embedding):
    connection = get_connection(load_vec=False)
    yield connection
    connection.close()


@pytest.fixture
def activity(conn):
    return add_activity(
        title="棚卸し", description="d", tags=["domain:fruit", "intent:investigate"], check_in=False)["activity_id"]


def _ship(root, *names):
    folder = root / fix_check_service.CHECKS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / f"{name}.yaml").write_text(f"fixes: {name}を直した\ntrace: 跡\ntry: 試す\n", encoding="utf-8")
    return root


def _start(conn, root, version, now=NOW):
    fix_check_service.record_startup(conn, root, version, now)


def _notice(conn, now=NOW, session="s1"):
    return fix_check_service.claim_notice(conn, session, now)


def _names(conn, now=NOW):
    return [c["name"] for c in fix_check_service.list_open(conn, now)["checks"]]


def _versions(conn):
    return [r["version"] for r in conn.execute("SELECT version FROM server_versions ORDER BY id")]


def test_a_version_is_recorded_only_when_it_changes(conn, tmp_path):
    for version in ("v1", "v1", "v2", "v1"):
        _start(conn, tmp_path, version)
    assert _versions(conn) == ["v1", "v2", "v1"]


def test_fixes_that_came_with_a_new_version_are_announced_to_one_window_once(conn, activity, tmp_path):
    _start(conn, _ship(tmp_path, "a"), "v1")
    assert "直しが1件" in _notice(conn)
    _start(conn, _ship(tmp_path, "b", "c"), "v2", NOW + DAY)
    line = _notice(conn, NOW + DAY)
    assert "版 v2" in line and "直しが2件" in line and "check_fixes()" in line
    assert line.count("\n") == 1
    assert _notice(conn, NOW + DAY, session="s2") == ""


def test_restarting_the_same_version_announces_nothing_new(conn, activity, tmp_path):
    _start(conn, _ship(tmp_path, "a"), "v1")
    _notice(conn)
    _start(conn, tmp_path, "v1", NOW + DAY)
    assert _notice(conn, NOW + DAY) == ""


def test_a_new_user_is_not_asked_about_fixes_that_were_there_from_the_start(conn, tmp_path):
    _start(conn, _ship(tmp_path, "a"), "v1")
    assert _names(conn) == [] and _notice(conn) == ""
    _start(conn, _ship(tmp_path, "b"), "v2")
    assert _names(conn) == ["b"]


def test_a_fix_without_a_trace_comes_back_daily_after_14_days(conn, activity, tmp_path):
    _start(conn, _ship(tmp_path, "a"), "v1")
    _notice(conn)
    assert _notice(conn, NOW + 13 * DAY) == ""
    assert "14日たっても動いた跡の無い直しが1件" in _notice(conn, NOW + 14 * DAY)
    assert _notice(conn, NOW + 14 * DAY) == ""
    assert "1件" in _notice(conn, NOW + 15 * DAY)


def test_scoped_windows_do_not_take_the_notice(conn, activity, tmp_path):
    _start(conn, _ship(tmp_path, "a"), "v1")
    conn.execute(
        "INSERT INTO sessions (session_id, id_kind, mode) VALUES ('h', 'bridge', 'headless')")
    assert _notice(conn, session="h") == ""
    assert "1件" in _notice(conn, session="s1")


@pytest.mark.parametrize("result", ["worked", "not_working", "not_applicable"])
def test_a_checked_fix_does_not_come_back(conn, activity, tmp_path, result):
    _start(conn, _ship(tmp_path, "a"), "v1")
    out = fix_check_service.record_result(conn, "a", result, "応答に跡があるか見た", "s1", NOW)
    assert out["remaining"] == 0
    assert _notice(conn, NOW + 30 * DAY) == ""


def test_a_fix_that_does_not_work_is_left_as_a_signal(conn, activity, tmp_path):
    _start(conn, _ship(tmp_path, "a"), "v1")
    out = fix_check_service.record_result(conn, "a", "not_working", "まだ空が返る", "s1", NOW)
    row = conn.execute("SELECT * FROM signal_events WHERE id = ?", (out["signal_id"],)).fetchone()
    assert (row["kind"], row["detail"]) == ("friction", "まだ空が返る") and "aを直した" in row["summary"]


def test_a_fix_that_cannot_be_checked_yet_comes_back_14_days_later_with_the_reason(conn, activity, tmp_path):
    _start(conn, _ship(tmp_path, "a"), "v1")
    later = NOW + 10 * DAY
    fix_check_service.record_result(conn, "a", "not_yet", "Windowsでしか試せない", "s1", later)
    assert _notice(conn, later + 13 * DAY) == "" and _names(conn, later + 13 * DAY) == []
    assert fix_check_service.summary(conn, later + 13 * DAY) is None
    assert "1件" in _notice(conn, later + 14 * DAY)
    assert fix_check_service.list_open(conn, later + 14 * DAY)["checks"][0]["last_note"] == "Windowsでしか試せない"


def test_fixes_missing_from_the_running_version_are_not_asked_about(conn, activity, tmp_path):
    _start(conn, _ship(tmp_path / "new", "a", "b"), "v2")
    _start(conn, _ship(tmp_path / "old", "a"), "v1")
    assert _names(conn) == ["a"]
    with pytest.raises(LookupError):
        fix_check_service.record_result(conn, "b", "worked", "見た", None, NOW)


def test_an_unreadable_file_does_not_stop_the_others(conn, activity, tmp_path):
    _ship(tmp_path, "a", "b")
    (tmp_path / fix_check_service.CHECKS_DIR / "b.yaml").write_text("fixes: [", encoding="utf-8")
    (tmp_path / fix_check_service.CHECKS_DIR / "c.yaml").write_text("fixes: だけ\n", encoding="utf-8")
    _start(conn, tmp_path, "v1")
    assert _names(conn) == ["a"]


def test_a_beta_feature_in_use_is_asked_about_after_its_review_date(conn, activity, tmp_path, monkeypatch):
    monkeypatch.setitem(beta.BETA_REVIEW_ON, "panes", date(2027, 1, 10))
    monkeypatch.setitem(beta.BETA_REVIEW_ON, "idle-sweep", date(2027, 1, 10))
    monkeypatch.setenv("CALM_BETA", "panes,recorder")
    _start(conn, tmp_path, "v1")
    on_the_day, after = datetime(2027, 1, 10, 23, tzinfo=UTC), datetime(2027, 1, 11, tzinfo=UTC)
    assert _notice(conn, on_the_day) == ""
    assert "見直し日を過ぎた試しの機能が1件" in _notice(conn, after)
    assert _names(conn, after) == ["beta:panes:2027-01-10"]
    fix_check_service.record_result(conn, "beta:panes:2027-01-10", "worked", "毎日使っている", "s1", after)
    assert _notice(conn, after + 30 * DAY) == ""
    monkeypatch.setitem(beta.BETA_REVIEW_ON, "panes", date(2027, 3, 1))
    assert "1件" in _notice(conn, after + 60 * DAY)


def test_overview_counts_without_taking_the_notice(conn, activity, tmp_path):
    assert "fix_checks" not in main.get_overview()
    _start(conn, _ship(tmp_path, "a"), "v1", datetime.now(UTC) - 20 * DAY)
    counts = main.get_overview()["fix_checks"]
    assert (counts["open_count"], counts["overdue_count"]) == (1, 1)
    assert "1件" in _notice(conn, datetime.now(UTC))


def test_from_check_in_to_a_recorded_result(conn, activity, tmp_path):
    _start(conn, _ship(tmp_path, *(f"f{i:02}" for i in range(11))), "v1", datetime.now(UTC))
    assert "直しが11件" in main.check_in(activity)["env"]["notices"]
    listed = main.check_fixes()
    assert listed["total_count"] == 11 and len(listed["checks"]) == 3
    assert next(iter(listed)) == "coverage_line"
    first = listed["checks"][0]
    assert (first["fixes"], first["trace"], first["try"]) == ("f00を直した", "跡", "試す")
    assert main.check_fixes("f00", "worked", "応答で見た")["remaining"] == 10
    assert "f00" not in [c["name"] for c in main.check_fixes()["checks"]]


@pytest.mark.parametrize(("args", "code"), [
    ((None, "worked", "見た"), "VALIDATION_ERROR"),
    (("a", None, "見た"), "VALIDATION_ERROR"),
    (("a", "worked", " "), "VALIDATION_ERROR"),
    (("zzz", "worked", "見た"), "NOT_FOUND"),
])
def test_incomplete_results_are_refused(conn, activity, tmp_path, args, code):
    _start(conn, _ship(tmp_path, "a"), "v1")
    assert main.check_fixes(*args)["error"]["code"] == code


def test_startup_records_the_running_version_and_its_fixes(conn, activity):
    main.run_startup_tasks(heal_habit_projection=False)
    assert _versions(conn) == [checkin_notices_service.server_version]
    assert _names(conn, datetime.now(UTC))


def test_old_server_notice_counts_the_fixes_it_is_missing(conn, activity, tmp_path, monkeypatch):
    old, new = _ship(tmp_path / "v1", "a"), _ship(tmp_path / "v2", "a", "b", "c")
    _start(conn, old, "v1")
    monkeypatch.setattr(checkin_notices_service, "_PROJECT_ROOT", old)
    monkeypatch.setattr(checkin_notices_service, "resolve_installed_plugin_root", lambda root: new)
    assert "まだ動いていない直し2件" in checkin_notices_service._build_version_check_section(None)


def test_checkout_updated_after_startup_is_noticed(conn, activity, tmp_path, monkeypatch):
    root = _ship(tmp_path, "a")
    _start(conn, root, "git abc")
    monkeypatch.setattr(checkin_notices_service, "server_version", "git abc")
    monkeypatch.setattr(checkin_notices_service, "_PROJECT_ROOT", root)
    monkeypatch.setattr(checkin_notices_service, "resolve_installed_plugin_root", lambda _root: None)
    assert checkin_notices_service._build_version_check_section(None) == ""
    folder = root / fix_check_service.CHECKS_DIR
    (folder / "broken.yaml").write_text("fixes: だけ\n", encoding="utf-8")
    assert checkin_notices_service._build_version_check_section(None) == ""
    _ship(tmp_path, "b")
    assert "直し1件がまだ動いていない" in checkin_notices_service._build_version_check_section(None)
