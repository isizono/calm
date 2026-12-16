"""同じテーマの作業を[統合]へ自動で束ねる（auto_bundle_service）と、そのcheck_inへの組み込みのテスト。"""
from datetime import UTC, datetime

import pytest

import src.services.embedding_service as emb
from src import config
from src.db import get_connection
from src.services import auto_bundle_service as svc
from src.services import checkin_notices_service
from src.services.activity_service import add_activity, update_activity

_HEADING = "# 自動で束ねた作業"


@pytest.fixture(autouse=True)
def disable_embedding(monkeypatch):
    monkeypatch.setattr(emb, "_server_initialized", False)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)


@pytest.fixture(autouse=True)
def bundling_on(monkeypatch):
    """conftestが止めている自動の束ねを戻す。"""
    monkeypatch.setattr(config, "AUTO_BUNDLE", True)
    monkeypatch.setattr(config, "AUTO_BUNDLE_MIN", 3)


@pytest.fixture
def conn(temp_db):
    connection = get_connection()
    yield connection
    connection.close()


def _now() -> datetime:
    return datetime.now(UTC)


def _work(title: str, theme: str | None = None, domain: str = "shop") -> int:
    tags = [f"domain:{domain}", "intent:fix"] + ([theme] if theme else [])
    return add_activity(title, "d", tags, check_in=False)["activity_id"]


def _background(n: int = 6, domain: str = "shop") -> None:
    """そのdomainの未完了の作業を増やし、束ねるタグが3分の1を超えないようにする。"""
    for i in range(n):
        _work(f"ほかの作業{i}", theme=f"other{i}", domain=domain)


def _conditions(conn, bundle_id: int) -> list[dict]:
    return [
        dict(r)
        for r in conn.execute(
            """
            SELECT c.bound_id, c.state, c.note FROM goal_conditions c
            JOIN goal_activities ga ON ga.goal_id = c.goal_id
            WHERE ga.activity_id = ? ORDER BY c.bound_id
            """,
            (bundle_id,),
        )
    ]


def _status(conn, activity_id: int) -> str:
    return conn.execute(
        "SELECT status FROM activities WHERE id = ?", (activity_id,)
    ).fetchone()["status"]


def _close(activity_id: int, status: str) -> None:
    assert "error" not in update_activity(activity_id, status=status)


def test_three_works_with_one_theme_are_bundled(conn):
    _background()
    children = [_work(f"ログイン{i}", "auth") for i in range(3)]

    [made] = svc.bundle_with_conn(conn, _now())

    assert made["created"] is True
    assert made["title"] == "[統合] auth"
    assert [c["bound_id"] for c in _conditions(conn, made["id"])] == children
    tags = {
        (r["namespace"], r["name"])
        for r in conn.execute(
            "SELECT t.namespace, t.name FROM activity_tags at JOIN tags t ON t.id = at.tag_id "
            "WHERE at.activity_id = ?",
            (made["id"],),
        )
    }
    assert tags == {("domain", "shop"), ("intent", "discuss"), ("", "auth"), ("", "auto-bundle")}
    assert ("", "orch") not in tags


def test_two_works_are_not_enough(conn):
    _background()
    for i in range(2):
        _work(f"ログイン{i}", "auth")

    assert svc.bundle_with_conn(conn, _now()) == []


def test_a_theme_that_covers_most_of_the_domain_is_not_bundled(conn):
    _background(n=2)
    for i in range(3):
        _work(f"ログイン{i}", "auth")

    assert svc.bundle_with_conn(conn, _now()) == []


def test_themes_are_not_mixed_across_domains(conn):
    _background(domain="shop")
    _background(domain="home")
    for i in range(2):
        _work(f"ログイン{i}", "auth", domain="shop")
        _work(f"鍵{i}", "auth", domain="home")

    assert svc.bundle_with_conn(conn, _now()) == []


def test_bundled_works_are_not_bundled_again(conn):
    _background()
    for i in range(3):
        _work(f"ログイン{i}", "auth")
    svc.bundle_with_conn(conn, _now())

    assert svc.bundle_with_conn(conn, _now()) == []


def test_a_new_work_joins_the_open_bundle_of_its_theme(conn):
    _background()
    for i in range(3):
        _work(f"ログイン{i}", "auth")
    [made] = svc.bundle_with_conn(conn, _now())
    late = _work("パスワード再設定", "auth")

    [added] = svc.bundle_with_conn(conn, _now())

    assert (added["id"], added["created"], added["children"]) == (
        made["id"],
        False,
        ["パスワード再設定"],
    )
    assert late in [c["bound_id"] for c in _conditions(conn, made["id"])]


def test_bundles_and_orch_works_are_not_counted_as_children(conn):
    _background()
    for i in range(2):
        _work(f"ログイン{i}", "auth")
    add_activity("[統合] 認証まわり", "d", ["domain:shop", "intent:discuss", "auth"], check_in=False)
    add_activity("認証の束ね役", "d", ["domain:shop", "intent:discuss", "auth", "orch"], check_in=False)

    assert svc.bundle_with_conn(conn, _now()) == []


def test_stale_works_are_not_bundled(conn):
    _background()
    for i in range(3):
        wid = _work(f"ログイン{i}", "auth")
        conn.execute(
            "UPDATE activities SET updated_at = datetime('now', '-30 days') WHERE id = ?", (wid,)
        )
        # 次のadd_activityは別の接続で書くので、書き込みのロックをここで離す
        conn.commit()

    assert svc.bundle_with_conn(conn, _now()) == []


def test_at_most_two_new_bundles_per_call(conn):
    _background(n=12)
    for theme in ("auth", "search", "ui"):
        for i in range(3):
            _work(f"{theme}{i}", theme)

    assert len(svc.bundle_with_conn(conn, _now())) == 2
    assert len(svc.bundle_with_conn(conn, _now())) == 1


def test_switched_off_does_nothing(conn, monkeypatch):
    monkeypatch.setattr(config, "AUTO_BUNDLE", False)
    _background()
    for i in range(3):
        _work(f"ログイン{i}", "auth")

    assert svc.bundle_with_conn(conn, _now()) == []


def test_bundle_closes_itself_when_every_child_closed(conn):
    _background()
    children = [_work(f"ログイン{i}", "auth") for i in range(3)]
    [made] = svc.bundle_with_conn(conn, _now())
    _close(children[0], "completed")
    _close(children[1], "shelved")

    assert svc.settle_with_conn(conn, _now()) == []
    assert [c["state"] for c in _conditions(conn, made["id"])] == ["satisfied", "waived", "open"]

    _close(children[2], "completed")
    [closed] = svc.settle_with_conn(conn, _now())

    assert (closed["id"], closed["status"]) == (made["id"], "completed")
    assert _status(conn, made["id"]) == "completed"


def test_bundle_of_only_shelved_children_is_shelved(conn):
    _background()
    children = [_work(f"ログイン{i}", "auth") for i in range(3)]
    [made] = svc.bundle_with_conn(conn, _now())
    for child in children:
        _close(child, "shelved")

    [closed] = svc.settle_with_conn(conn, _now())

    assert closed["status"] == "shelved"
    row = conn.execute(
        "SELECT status, closed_by FROM activities WHERE id = ?", (made["id"],)
    ).fetchone()
    assert (row["status"], row["closed_by"]) == ("shelved", "auto")


def test_the_bundle_being_checked_in_is_not_closed(conn):
    _background()
    children = [_work(f"ログイン{i}", "auth") for i in range(3)]
    [made] = svc.bundle_with_conn(conn, _now())
    for child in children:
        _close(child, "completed")

    assert svc.settle_with_conn(conn, _now(), exclude_id=made["id"]) == []
    assert _status(conn, made["id"]) == "pending"


def test_shelving_the_bundle_releases_its_children_for_good(conn):
    _background()
    children = [_work(f"ログイン{i}", "auth") for i in range(3)]
    [made] = svc.bundle_with_conn(conn, _now())
    _close(made["id"], "shelved")

    svc.settle_with_conn(conn, _now())

    assert {c["state"] for c in _conditions(conn, made["id"])} == {"waived"}
    assert _status(conn, made["id"]) == "shelved"
    assert all(_status(conn, c) == "pending" for c in children)
    assert svc.bundle_with_conn(conn, _now()) == []


def test_check_in_shows_what_was_bundled_once(temp_db):
    _background()
    for i in range(3):
        _work(f"ログイン{i}", "auth")

    result = {"anchor": {"activity": {"id_raw": None}}}
    checkin_notices_service.attach_checkin_extras(result)
    notices = result["env"].get("notices", "")

    assert _HEADING in notices
    assert "[統合] auth（作った: 3件）" in notices

    again = {"anchor": {"activity": {"id_raw": None}}}
    checkin_notices_service.attach_checkin_extras(again)
    assert _HEADING not in again["env"].get("notices", "")


def test_check_in_continues_when_bundling_fails(temp_db, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("broken")

    monkeypatch.setattr(checkin_notices_service.auto_bundle_service, "bundle_with_conn", boom)
    _background()
    for i in range(3):
        _work(f"ログイン{i}", "auth")

    result = {"anchor": {"activity": {"id_raw": None}}}
    checkin_notices_service.attach_checkin_extras(result)

    assert _HEADING not in result["env"].get("notices", "")
