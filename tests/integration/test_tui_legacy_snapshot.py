"""前の版のサーバー（/api/board が無い）向けに、TUIが作業とaskの一覧から手元で組み立てる
スナップショットが、今のサーバーの /api/board と同じ中身になることの統合テスト。

前の版の一覧を、今のサーバーの一覧から後で足した項目（is_orch・unblocks・session・sessions）を
抜いたもので代える。"""
from src.cli.core import compat
from src.db import get_connection
from src.services import ask_service, goal_service, work_board_service
from src.services.activity_service import add_activity, update_activity

_ADDED_FIELDS = ("is_orch", "unblocks", "session", "sessions")


def _activity(title: str, status: str | None = None, tags: list[str] | None = None) -> int:
    aid = add_activity(title=title, description="d", tags=tags or ["domain:test"], check_in=False)["activity_id"]
    if status:
        update_activity(aid, status=status)
    return aid


def _depend(dependent: int, dependency: int) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO activity_dependencies (dependent_id, dependency_id) VALUES (?, ?)", (dependent, dependency)
        )
        conn.commit()
    finally:
        conn.close()


def _world() -> dict[str, int]:
    orch = _activity("[統合] 設計を見直す", status="in_progress")
    tagged = _activity("まとめ役（タグ）", status="in_progress", tags=["domain:test", "orch"])
    criteria = _activity("試験範囲を決める", status="in_progress")
    cores = _activity("タグの数")
    after = _activity("タグの後片付け")
    done = _activity("済んだ下調べ", status="completed")
    alone = _activity("ひとりの作業", status="in_progress")
    goal_service.set_goal(orch, {"new": {"handle": "rt", "statement": "s", "conditions": [
        {"statement": "基準", "actor": "claude", "bound": {"type": "activity", "id": criteria}},
        {"statement": "核", "actor": "claude", "bound": {"type": "activity", "id": cores}},
        {"statement": "後片付け", "actor": "claude", "bound": {"type": "activity", "id": after}},
        {"statement": "まとめ", "actor": "claude", "bound": {"type": "activity", "id": tagged}},
    ]}})
    _depend(cores, criteria)
    _depend(after, cores)
    _depend(alone, done)
    return {"orch": orch, "tagged": tagged, "criteria": criteria, "cores": cores, "after": after, "alone": alone}


def _legacy_inputs() -> tuple[dict, dict, int]:
    board = work_board_service.get_work_board()
    for act in board["activities"]:
        for key in _ADDED_FIELDS:
            act.pop(key, None)
    asks = ask_service.get_asks(status="open", limit=100)
    triage = ask_service.get_asks(triage_pending_only=True, limit=1)["total_count"]
    return board, asks, triage


def test_legacy_snapshot_matches_the_server_snapshot(temp_db):
    ids = _world()
    ask_service.add_ask(
        "E2Eの基準はどちらで進める？", blocks=[ids["criteria"]], tags=["domain:test"],
        context="全経路は時間がかかる", choices=["全経路を通す", "主要3経路だけ"],
    )
    ask_service.add_ask("ひとりの作業はどうする？", blocks=[ids["alone"]], tags=["domain:test"])
    ask_service.add_ask("どの作業も止めない問い", blocks=None, tags=["domain:test"])
    answered = ask_service.add_ask("後片付けの範囲は？", blocks=[ids["after"]], tags=["domain:test"])["id"]
    ask_service.answer_ask(answered, "はい", decided_by="human")

    conn = get_connection()
    try:
        server = work_board_service.build_snapshot_with_conn(conn)
    finally:
        conn.close()
    legacy = compat.build_snapshot(*_legacy_inputs())

    assert legacy[compat.LEGACY_KEY] is True
    assert legacy["ask_counts"] == server["ask_counts"]
    assert server["ask_counts"]["open"] >= 2 and server["ask_counts"]["triage"] == 1
    server_acts = {a["id"]: a for a in server["activities"]}
    legacy_acts = {a["id"]: a for a in legacy["activities"]}
    assert server_acts.keys() == legacy_acts.keys()
    for aid, act in server_acts.items():
        mine = legacy_acts[aid]
        assert (mine["is_orch"], mine["unblocks"]) == (act["is_orch"], act["unblocks"]), aid
        assert mine["session"] is None and mine["sessions"] == []
    assert legacy_acts[ids["orch"]]["is_orch"] and legacy_acts[ids["tagged"]]["is_orch"]
    assert legacy_acts[ids["criteria"]]["unblocks"] == 2
    server_asks = {a["id_raw"]: a for a in server["asks"]}
    legacy_asks = {a["id_raw"]: a for a in legacy["asks"]}
    assert server_asks.keys() == legacy_asks.keys()
    for ask_id, ask in server_asks.items():
        mine = legacy_asks[ask_id]
        for key in ("unblocks", "unblocks_ids", "path", "version"):
            assert mine[key] == ask[key], (ask_id, key)


def test_ask_version_is_the_servers(temp_db):
    for args in (("問い", "背景", ["A", "B"]), ("問い", None, None), ("問い", "背景", '["A", "B"]'), (None, "", "壊れた")):
        assert compat.ask_version(*args) == ask_service.ask_version(*args)


def test_withdrawn_asks_and_closed_work_stay_out(temp_db):
    ids = _world()
    gone = ask_service.add_ask("もう要らない問い", blocks=[ids["alone"]], tags=["domain:test"])["id"]
    ask_service.withdraw_ask(gone, "要らなくなった")

    legacy = compat.build_snapshot(*_legacy_inputs())

    assert [a["id_raw"] for a in legacy["asks"]] == []
    assert legacy["ask_counts"]["open"] == 0
