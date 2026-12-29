"""check_inのたびに裏で動く片付けを、実際のサーバープロセスにcheck_inを投げて確かめる。

片付けは3つある。止まった作業の自動クローズ（一回きりの相談・止まった作業・止まった開発の
作業）、同じ記録を使う・依存でつながる作業の[統合]への自動の束ね、子が全部閉じた束の片付け。どれも
check_inの中で黙って動くので、既定の設定のまま起動したサーバーで、記録が0件に近い環境と
古い作業が大量に溜まった環境の両方を回し、DBに残った結果と返ってきた知らせを見る。

記録はテストのプロセスで一時DBに作り、時刻だけSQLで古くする。サーバーはそのDBを
指して別プロセスで起動し、MCPのstdioでツールを呼ぶ。embeddingサーバーだけは
外部境界として切る（_stdio_server_without_embedding.py）。
"""
import asyncio
import json
import os
import re
import sys
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

import src.services.embedding_service as emb
from src.db import get_connection
from src.services.activity_service import add_activity, update_activity
from src.services.material_service import add_material

_ROOT = Path(__file__).resolve().parents[2]
_DRIVER = Path(__file__).with_name("_stdio_server_without_embedding.py")

_CLOSED_HEADING = "# 自動で閉じたアクティビティ"
_BUNDLE_HEADING = "# 自動で束ねた作業"

# 実行環境の設定を持ち込まない（既定の設定で動くことを見る）。DBのパスは別に渡す
_DROPPED_ENV_PREFIXES = ("CALM_", "CCM_", "CC_MEMORY_", "OW_", "CLAUDE_CONFIG_DIR")


@pytest.fixture(autouse=True)
def _no_embedding_in_test_process(monkeypatch):
    monkeypatch.setattr(emb, "_server_initialized", False)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)


def _server_env(db_path: str, tmp_path: Path, **overrides: str) -> dict:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(_DROPPED_ENV_PREFIXES)
    }
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env.update(
        {
            "HOME": str(home),
            "DISCUSSION_DB_PATH": db_path,
            "CALM_DB_PATH": db_path,
            "CALM_HABITS_RULES_PATH": str(tmp_path / "habits.md"),
            **overrides,
        }
    )
    return env


async def _session(env: dict, calls: list[tuple[str, dict]]) -> list[dict]:
    """1つのサーバープロセスに順にツールを呼び、各応答のdictを返す。"""
    transport = StdioTransport(
        command=sys.executable, args=[str(_DRIVER)], env=env, cwd=str(_ROOT)
    )
    results = []
    async with Client(transport, timeout=120, init_timeout=120) as client:
        for name, arguments in calls:
            response = await client.call_tool(name, arguments)
            results.append(json.loads(response.content[0].text))
    return results


def _run(env: dict, *calls: tuple[str, dict]) -> list[dict]:
    return asyncio.run(_session(env, list(calls)))


def _check_in(activity_id: int) -> tuple[str, dict]:
    return ("check_in", {"activity_id": activity_id})


def _notices(result: dict) -> str:
    assert "error" not in result, result
    return result.get("env", {}).get("notices", "")


def _make(title: str, tags: list[str], *, status: str | None = None, days_ago: int = 0) -> int:
    activity_id = add_activity(title, "d", tags, check_in=False)["activity_id"]
    if status:
        assert "error" not in update_activity(activity_id, status=status)
    if days_ago:
        _execute(
            "UPDATE activities SET updated_at = datetime('now', ?), created_at = datetime('now', ?), "
            "resumed_at = NULL WHERE id = ?",
            (f"-{days_ago} days", f"-{days_ago} days", activity_id),
        )
    return activity_id


def _execute(sql: str, params=()) -> None:
    conn = get_connection()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _rows(sql: str, params=()) -> list[dict]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _state(ids: list[int]) -> dict[int, tuple[str, str | None]]:
    placeholders = ",".join("?" * len(ids))
    return {
        r["id"]: (r["status"], r["closed_by"])
        for r in _rows(
            f"SELECT id, status, closed_by FROM activities WHERE id IN ({placeholders})", ids
        )
    }


def _bundles() -> list[dict]:
    return _rows(
        "SELECT id, title, status, closed_by FROM activities WHERE title LIKE '[統合]%' ORDER BY id"
    )


def _bound_ids(bundle_id: int) -> list[int]:
    return [
        r["bound_id"]
        for r in _rows(
            """
            SELECT c.bound_id FROM goal_conditions c
            JOIN goal_activities ga ON ga.goal_id = c.goal_id
            WHERE ga.activity_id = ? ORDER BY c.bound_id
            """,
            (bundle_id,),
        )
    ]


def _shop_background(n: int = 6) -> list[int]:
    """shopを作る仕事が続くdomainにする。"""
    return [
        _make(f"ほかの作業{i}", ["domain:shop", "intent:fix", f"other{i}"])
        for i in range(n)
    ]


def _linked_auth() -> list[int]:
    """ログインの設計の資材を2件ずつ共有する、束ねられるはずの作業を3つ作る。"""
    auth = [_make(f"ログイン{i}", ["domain:shop", "intent:fix"]) for i in range(3)]
    for r in range(2):
        add_material(
            f"ログインの設計{r}",
            "本文",
            ["domain:shop"],
            "test",
            related=[{"type": "activity", "ids": auth}],
        )
    return auth


def test_check_in_with_almost_no_records_changes_nothing(temp_db, tmp_path):
    target = _make("最初の作業", ["domain:shop", "intent:fix"])

    [first, second] = _run(
        _server_env(temp_db, tmp_path), _check_in(target), _check_in(target)
    )

    for result in (first, second):
        assert _CLOSED_HEADING not in _notices(result)
        assert _BUNDLE_HEADING not in _notices(result)
    assert _rows("SELECT id, status FROM activities") == [
        {"id": target, "status": "in_progress"}
    ]
    assert _rows("SELECT COUNT(*) AS n FROM goals") == [{"n": 0}]


def test_large_backlog_is_thinned_and_linked_works_are_bundled_in_one_check_in(temp_db, tmp_path):
    # 閉じるもの
    old_talks = [
        _make(f"昔の相談{i}", ["domain:chat", "intent:discuss"], status="in_progress", days_ago=20)
        for i in range(60)
    ]
    old_chores = [
        _make(f"止まった直し{i}", ["domain:chat", "intent:fix"], status="pending", days_ago=40)
        for i in range(8)
    ]
    old_builds = [
        _make(f"止まった開発{i}", ["domain:shop", "intent:fix"], status="pending", days_ago=70)
        for i in range(30)
    ]
    # 残すもの
    fresh_talks = [
        _make(f"最近の相談{i}", ["domain:chat", "intent:discuss"], status="in_progress", days_ago=5)
        for i in range(5)
    ]
    resting_builds = [
        _make(f"寝ている開発{i}", ["domain:shop", "intent:fix"], status="pending", days_ago=40)
        for i in range(10)
    ]
    kept_domain = [
        _make(f"CALMの開発{i}", ["domain:calm", "intent:fix"], status="pending", days_ago=70)
        for i in range(5)
    ]
    background = _shop_background()
    # 束ねるもの
    auth = _linked_auth()
    target = _make("今の作業", ["domain:shop", "intent:fix"])
    env = _server_env(temp_db, tmp_path, CALM_AUTOCLOSE_KEEP_DOMAINS="calm")

    [first, second] = _run(env, _check_in(target), _check_in(target))

    closed = old_talks + old_chores + old_builds
    assert set(_state(closed).values()) == {("shelved", "auto")}
    kept = fresh_talks + resting_builds + kept_domain + background + auth
    assert {status for status, _ in _state(kept).values()} <= {"pending", "in_progress"}
    assert _state([target]) == {target: ("in_progress", None)}

    [bundle] = _bundles()
    assert bundle["title"].startswith("[統合] ログインの設計")
    assert _bound_ids(bundle["id"]) == auth

    notices = _notices(first)
    closed_part = notices.split(_CLOSED_HEADING, 1)[1].split("\n# ", 1)[0]
    listed = [line for line in closed_part.splitlines() if line.startswith("- ")]
    [rest] = re.findall(r"他(\d+)件", closed_part)
    assert len(listed) + int(rest) == len(closed)
    bundle_part = notices.split(_BUNDLE_HEADING, 1)[1]
    assert "[統合] ログインの設計" in bundle_part
    assert "（作った: 3件。資材「ログインの設計" in bundle_part

    # 2回目は閉じるものも束ねるものも残っていない
    assert _CLOSED_HEADING not in _notices(second)
    assert _BUNDLE_HEADING not in _notices(second)
    assert len(_bundles()) == 1


def test_bundle_is_completed_once_all_its_children_are_completed(temp_db, tmp_path):
    _shop_background()
    auth = _linked_auth()
    target = _make("今の作業", ["domain:shop", "intent:fix"])
    env = _server_env(temp_db, tmp_path)

    results = _run(
        env,
        _check_in(target),
        *[("update_activity", {"activity_id": a, "status": "completed"}) for a in auth],
        _check_in(target),
        _check_in(target),
    )

    [bundle] = _bundles()
    assert (bundle["status"], bundle["closed_by"]) == ("completed", "goal_judge")
    assert _rows(
        "SELECT state FROM goal_conditions c JOIN goal_activities ga ON ga.goal_id = c.goal_id "
        "WHERE ga.activity_id = ?",
        (bundle["id"],),
    ) == [{"state": "satisfied"}] * 3
    settled_notice = _notices(results[4])
    assert "[統合] ログインの設計" in settled_notice.split(_BUNDLE_HEADING, 1)[1]
    assert "（子が全部閉じたので完了にした）" in settled_notice
    assert _BUNDLE_HEADING not in _notices(results[5])


def test_bundle_shelved_by_hand_lets_its_children_go_for_good(temp_db, tmp_path):
    _shop_background()
    auth = _linked_auth()
    target = _make("今の作業", ["domain:shop", "intent:fix"])
    env = _server_env(temp_db, tmp_path)

    [first] = _run(env, _check_in(target))
    [bundle] = _bundles()
    assert "error" not in update_activity(bundle["id"], status="shelved")
    later = _run(env, _check_in(target), _check_in(target))

    assert [b["id"] for b in _bundles()] == [bundle["id"]]
    assert _state([bundle["id"]]) == {bundle["id"]: ("shelved", None)}
    assert {status for status, _ in _state(auth).values()} == {"pending"}
    assert _rows(
        "SELECT closed FROM goals WHERE handle = ?", (f"auto-bundle-{bundle['id']}",)
    ) == [{"closed": 1}]
    assert _BUNDLE_HEADING in _notices(first)
    for result in later:
        assert _BUNDLE_HEADING not in _notices(result)


def test_switches_leave_stale_work_and_linked_works_alone(temp_db, tmp_path):
    old_talk = _make("昔の相談", ["domain:chat", "intent:discuss"], status="in_progress", days_ago=20)
    for i in range(4):
        _make(f"雑談{i}", ["domain:chat", "intent:discuss"])
    old_chore = _make("止まった直し", ["domain:chat", "intent:fix"], status="pending", days_ago=40)
    old_build = _make("止まった開発", ["domain:shop", "intent:fix"], status="pending", days_ago=70)
    _shop_background()
    auth = _linked_auth()
    target = _make("今の作業", ["domain:shop", "intent:fix"])
    env = _server_env(
        temp_db,
        tmp_path,
        CALM_AUTO_BUNDLE="0",
        CALM_STALE_AUTOCLOSE_DAYS="0",
        CALM_PROJECT_STALE_DAYS="0",
    )

    [result] = _run(env, _check_in(target))

    # 一回きりの相談の自動クローズは切り替えの外なので閉じる
    assert _state([old_talk]) == {old_talk: ("shelved", "auto")}
    assert _state([old_chore, old_build]) == {
        old_chore: ("pending", None),
        old_build: ("pending", None),
    }
    assert {status for status, _ in _state(auth).values()} == {"pending"}
    assert _bundles() == []
    assert _BUNDLE_HEADING not in _notices(result)
