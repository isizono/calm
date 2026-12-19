"""つながった作業を[統合]へ自動で束ねる（auto_bundle_service）と、そのcheck_inへの組み込みのテスト。"""

from datetime import UTC, datetime

import pytest

import src.services.embedding_service as emb
from src import config
from src.db import get_connection
from src.services import auto_bundle_service as svc
from src.services import checkin_notices_service
from src.services.activity_service import add_activity, update_activity
from src.services.material_service import add_material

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


def _work(title: str, domain: str = "shop") -> int:
    return add_activity(title, "d", [f"domain:{domain}", "intent:fix"], check_in=False)[
        "activity_id"
    ]


def _share(title: str, activity_ids: list[int]) -> int:
    """作業たちが共有する資材を1つ作る。"""
    result = add_material(
        title,
        "本文",
        ["domain:shop"],
        "test",
        related=[{"type": "activity", "ids": activity_ids}],
    )
    return result["material_id"]


def _linked(n: int = 3, prefix: str = "ログイン", records: int = 2) -> list[int]:
    """同じ資材をrecords件ずつ共有する作業をn個作る。"""
    ids = [_work(f"{prefix}{i}") for i in range(n)]
    for r in range(records):
        _share(f"{prefix}の設計{r}", ids)
    return ids


def _depend(conn, dependent: int, dependency: int) -> None:
    conn.execute(
        "INSERT INTO activity_dependencies (dependent_id, dependency_id) VALUES (?, ?)",
        (dependent, dependency),
    )
    conn.commit()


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


def test_three_works_sharing_records_are_bundled(conn):
    children = _linked()

    [made] = svc.bundle_with_conn(conn, _now())

    assert made["created"] is True
    assert made["title"].startswith("[統合] ログインの設計")
    assert [c["bound_id"] for c in _conditions(conn, made["id"])] == children
    assert all(c["state"] == "open" for c in _conditions(conn, made["id"]))
    assert all("ログインの設計" in c["note"] for c in _conditions(conn, made["id"]))
    tags = {
        (r["namespace"], r["name"])
        for r in conn.execute(
            "SELECT t.namespace, t.name FROM activity_tags at JOIN tags t ON t.id = at.tag_id "
            "WHERE at.activity_id = ?",
            (made["id"],),
        )
    }
    assert {("domain", "shop"), ("", "auto-bundle")} <= tags
    assert ("", "orch") not in tags


def test_one_shared_record_is_not_enough(conn):
    _linked(records=1)

    assert svc.bundle_with_conn(conn, _now()) == []


def test_two_linked_works_are_not_enough(conn):
    _linked(n=2)

    assert svc.bundle_with_conn(conn, _now()) == []


def test_two_works_with_a_dependency_are_bundled(conn):
    first, second = _work("土台"), _work("土台の上")
    _depend(conn, second, first)

    [made] = svc.bundle_with_conn(conn, _now())

    assert [c["bound_id"] for c in _conditions(conn, made["id"])] == [first, second]
    assert "依存" in made["reason"]


def test_a_record_shared_by_many_works_does_not_link_them(conn):
    ids = [_work(f"作業{i}") for i in range(svc.HUB_LIMIT + 1)]
    _share("みんなが見る手引き", ids)
    _share("みんなが見る規約", ids)

    assert svc.bundle_with_conn(conn, _now()) == []


def test_stale_works_are_not_bundled(conn):
    ids = _linked()
    conn.execute(
        f"UPDATE activities SET updated_at = datetime('now', '-{svc.STALE_DAYS + 1} days') "
        f"WHERE id IN ({','.join('?' * len(ids))})",
        ids,
    )
    conn.commit()

    assert svc.bundle_with_conn(conn, _now()) == []


def test_a_group_without_recent_work_is_not_bundled(conn):
    ids = _linked()
    conn.execute(
        f"UPDATE activities SET updated_at = datetime('now', '-{config.AUTO_BUNDLE_RECENT_DAYS + 1} days') "
        f"WHERE id IN ({','.join('?' * len(ids))})",
        ids,
    )
    conn.commit()

    assert svc.bundle_with_conn(conn, _now()) == []


def test_bundled_works_are_not_bundled_again(conn):
    _linked()
    svc.bundle_with_conn(conn, _now())

    assert svc.bundle_with_conn(conn, _now()) == []


def test_a_new_linked_work_joins_the_open_bundle(conn):
    children = _linked()
    [made] = svc.bundle_with_conn(conn, _now())
    newcomer = _work("ログインの追加")
    for r in range(2):
        add_material(
            f"追加の資料{r}",
            "本文",
            ["domain:shop"],
            "test",
            related=[{"type": "activity", "ids": [children[0], newcomer]}],
        )

    [joined] = svc.bundle_with_conn(conn, _now())

    assert (joined["id"], joined["created"], joined["children"]) == (
        made["id"],
        False,
        ["ログインの追加"],
    )
    assert newcomer in [c["bound_id"] for c in _conditions(conn, made["id"])]


def test_children_of_a_tree_count_as_their_top(conn):
    """木の中の子のつながりは、その頂点のつながりとして数え、子だけを抜き出さない。"""
    top, child = _work("親の作業"), _work("子の作業")
    goal = conn.execute(
        "INSERT INTO goals (handle, statement) VALUES ('tree', 's')"
    ).lastrowid
    conn.execute(
        "INSERT INTO goal_activities (activity_id, goal_id) VALUES (?, ?)", (top, goal)
    )
    conn.execute(
        "INSERT INTO goal_conditions (goal_id, statement, actor, state, bound_type, bound_id) "
        "VALUES (?, 's', 'claude', 'open', 'activity', ?)",
        (goal, child),
    )
    conn.commit()
    others = [_work(f"ほか{i}") for i in range(2)]
    for r in range(2):
        _share(f"共有{r}", [child, *others])

    [made] = svc.bundle_with_conn(conn, _now())

    assert sorted(c["bound_id"] for c in _conditions(conn, made["id"])) == sorted(
        [top, *others]
    )


def test_a_hand_made_bundle_is_left_alone(conn):
    hand = _work("[統合] 手で立てた束")
    ids = [hand, *[_work(f"ログイン{i}") for i in range(3)]]
    for r in range(2):
        _share(f"ログインの設計{r}", ids)

    assert svc.bundle_with_conn(conn, _now()) == []


def test_orch_works_are_not_taken_as_children(conn):
    orch = add_activity(
        "取りまとめ", "d", ["domain:shop", "intent:fix", "orch"], check_in=False
    )["activity_id"]
    ids = [orch, _work("a"), _work("b")]
    for r in range(2):
        _share(f"共有{r}", ids)

    assert svc.bundle_with_conn(conn, _now()) == []


def test_at_most_two_new_bundles_per_call(conn):
    for prefix in ("auth", "search", "ui"):
        _linked(prefix=prefix)

    assert len(svc.bundle_with_conn(conn, _now())) == 2
    assert len(svc.bundle_with_conn(conn, _now())) == 1


def test_switched_off_does_nothing(conn, monkeypatch):
    monkeypatch.setattr(config, "AUTO_BUNDLE", False)
    _linked()

    assert svc.bundle_with_conn(conn, _now()) == []


def test_bundle_closes_itself_when_every_child_closed(conn):
    children = _linked()
    [made] = svc.bundle_with_conn(conn, _now())
    _close(children[0], "completed")
    _close(children[1], "shelved")

    assert svc.settle_with_conn(conn, _now()) == []
    assert [c["state"] for c in _conditions(conn, made["id"])] == [
        "satisfied",
        "waived",
        "open",
    ]

    _close(children[2], "completed")
    [closed] = svc.settle_with_conn(conn, _now())

    assert (closed["id"], closed["status"]) == (made["id"], "completed")
    assert _status(conn, made["id"]) == "completed"


def test_bundle_of_only_shelved_children_is_shelved(conn):
    children = _linked()
    [made] = svc.bundle_with_conn(conn, _now())
    for child in children:
        _close(child, "shelved")

    [closed] = svc.settle_with_conn(conn, _now())

    assert closed["status"] == "shelved"
    row = conn.execute(
        "SELECT status, closed_by FROM activities WHERE id = ?", (made["id"],)
    ).fetchone()
    assert (row["status"], row["closed_by"]) == ("shelved", "auto")


def test_a_bundle_left_with_one_open_child_lets_it_go(conn):
    children = _linked()
    [made] = svc.bundle_with_conn(conn, _now())
    _close(children[0], "shelved")
    _close(children[1], "shelved")

    [closed] = svc.settle_with_conn(conn, _now())

    assert closed["status"] == "shelved"
    last = _conditions(conn, made["id"])[2]
    assert (last["state"], last["note"]) == ("waived", svc._LONELY_NOTE)
    assert _status(conn, children[2]) == "pending"


def test_a_bundle_with_a_completed_child_keeps_its_last_child(conn):
    children = _linked()
    [made] = svc.bundle_with_conn(conn, _now())
    _close(children[0], "completed")
    _close(children[1], "shelved")

    assert svc.settle_with_conn(conn, _now()) == []
    assert _conditions(conn, made["id"])[2]["state"] == "open"


def test_the_bundle_being_checked_in_is_not_closed(conn):
    children = _linked()
    [made] = svc.bundle_with_conn(conn, _now())
    for child in children:
        _close(child, "completed")

    assert svc.settle_with_conn(conn, _now(), exclude_id=made["id"]) == []
    assert _status(conn, made["id"]) == "pending"


def test_shelving_the_bundle_releases_its_children_for_good(conn):
    children = _linked()
    [made] = svc.bundle_with_conn(conn, _now())
    _close(made["id"], "shelved")

    svc.settle_with_conn(conn, _now())

    assert {c["state"] for c in _conditions(conn, made["id"])} == {"waived"}
    assert _status(conn, made["id"]) == "shelved"
    assert all(_status(conn, c) == "pending" for c in children)
    assert svc.bundle_with_conn(conn, _now()) == []


def test_check_in_shows_what_was_bundled_once(temp_db):
    _linked()

    result = {"anchor": {"activity": {"id_raw": None}}}
    checkin_notices_service.attach_checkin_extras(result)
    notices = result["env"].get("notices", "")

    assert _HEADING in notices
    assert "（作った: 3件。資材「ログインの設計" in notices

    again = {"anchor": {"activity": {"id_raw": None}}}
    checkin_notices_service.attach_checkin_extras(again)
    assert _HEADING not in again["env"].get("notices", "")


def test_check_in_continues_when_bundling_fails(temp_db, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("broken")

    monkeypatch.setattr(
        checkin_notices_service.auto_bundle_service, "bundle_with_conn", boom
    )
    _linked()

    result = {"anchor": {"activity": {"id_raw": None}}}
    checkin_notices_service.attach_checkin_extras(result)

    assert _HEADING not in result["env"].get("notices", "")
