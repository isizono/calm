"""scripts/waive_closed_goal_leftovers.py のテスト

judge_goal が残りの条件を見送るようになる前に判定したgoalには、openの条件が残っている。
その旧データは今の書き込み経路では作れないので、判定したあとで条件をopenに戻して作る。
スクリプトの main を in-process で呼び、既定では書き換えないこと、--apply で書き換える前に
スナップショットを取ること、差し戻しで戻る形で見送り、判定者でなくスクリプトが閉じたと
分かること（判定時に閉じたものと見分けられること）を確かめる。
"""
import sqlite3

from scripts.waive_closed_goal_leftovers import main
from src.db import get_connection
from src.services import goal_service as gs
from src.services.activity_service import add_activity
from src.services.backup_service import snapshot_dir_for


def _goal(handle: str, *, judged_by: str | None = None) -> tuple[int, int]:
    """人の条件1件のgoal。judged_byを渡すとfailedで判定し、条件を判定前のopenに戻す。"""
    act = add_activity(title=handle, description="d", tags=["domain:test"], check_in=False)["activity_id"]
    goal_id = gs.set_goal(act, {"new": {
        "handle": handle, "statement": "終わり",
        "conditions": [{"statement": f"{handle}の人の条件", "actor": "human"}],
    }})["goal_id_raw"]
    conn = get_connection()
    try:
        cond_id = conn.execute("SELECT id FROM goal_conditions WHERE goal_id = ?", (goal_id,)).fetchone()["id"]
    finally:
        conn.close()
    if judged_by is not None:
        gs.judge_goal(goal_id, "failed", note="やめる", judged_by=judged_by)
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE goal_conditions SET state = 'open', note = NULL, checked_at = NULL, checked_by = NULL "
                "WHERE id = ?",
                (cond_id,),
            )
            conn.commit()
        finally:
            conn.close()
    return goal_id, cond_id


def _cond(cond_id: int):
    conn = get_connection()
    try:
        return conn.execute("SELECT * FROM goal_conditions WHERE id = ?", (cond_id,)).fetchone()
    finally:
        conn.close()


def test_default_only_lists_and_changes_nothing(temp_db, capsys):
    _, cond = _goal("old-judged", judged_by="session")

    assert main(["--db-path", temp_db]) == 0

    assert _cond(cond)["state"] == "open"
    assert not snapshot_dir_for(temp_db, "manual").exists()
    assert "old-judged" in capsys.readouterr().out


def test_apply_takes_snapshot_then_waives_as_the_script(temp_db):
    _, by_session = _goal("judged-by-session", judged_by="session")
    _, by_human = _goal("judged-by-human", judged_by="human")
    _, unjudged = _goal("still-open")

    assert main(["--db-path", temp_db, "--apply"]) == 0

    snapshots = sorted(snapshot_dir_for(temp_db, "manual").glob("*.db"))
    assert len(snapshots) == 1
    snap = sqlite3.connect(snapshots[0])
    try:
        # スナップショットは書き換える前の状態
        states = {r[0]: r[1] for r in snap.execute("SELECT id, state FROM goal_conditions")}
    finally:
        snap.close()
    assert (states[by_session], states[by_human]) == ("open", "open")

    # 判定者が閉じたのではないので、判定者が人でも確認の主体はclaude
    assert [(_cond(c)["state"], _cond(c)["checked_by"]) for c in (by_session, by_human)] == [
        ("waived", "claude"), ("waived", "claude"),
    ]
    assert _cond(unjudged)["state"] == "open"


def test_script_waive_is_told_apart_from_judge_waive(temp_db):
    judged_now, judged_cond = _goal("judged-now")
    gs.judge_goal(judged_now, "failed", note="やめる")
    _, leftover_cond = _goal("judged-before", judged_by="session")

    main(["--db-path", temp_db, "--apply"])

    leftover_note = _cond(leftover_cond)["note"]
    # 保守スクリプトで閉じた印で始まり、判定時に見送った条件の note とは違う
    assert leftover_note is not None
    assert leftover_note.startswith(gs._LEFTOVER_WAIVE_NOTE)
    assert not (_cond(judged_cond)["note"] or "").startswith(gs._LEFTOVER_WAIVE_NOTE)


def test_waived_leftover_returns_to_open_on_reopen(temp_db):
    goal_id, cond = _goal("reopen-later", judged_by="session")
    main(["--db-path", temp_db, "--apply"])

    gs.update_goal(goal_id, reopen_reason="まだ続ける")

    row = _cond(cond)
    # 見送ったときの確認の主体・時刻は、開き直した条件には当てはまらないので残さない
    assert (row["state"], row["note"], row["checked_at"], row["checked_by"]) == ("open", None, None, None)
