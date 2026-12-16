"""session_notes_service のユニットテスト（実DB）。

台帳の行は session_ledger_service の書き込み関数と時刻をずらす直接のUPDATEで、
目印は session_marks に直接入れて作る。積む（match_and_queue）・届ける（deliver）を
実際に通し、同じ組で1回だけ・1回2件・1日5件・動いていない相手・終わった相手・
急ぎのask・接続IDの無いリモート・リモートの引き継ぎ・別の接続の書き込みの検知を確かめる。
"""
import contextlib
import re
import sqlite3

import pytest

from src.db import get_connection
from src.services import (
    ask_service,
    session_ledger_service,
    session_marks_service,
    session_notes_service,
)
from src.services.activity_service import add_activity
from src.services.session_notes_service import PendingIndex
from src.services.topic_service import add_topic


@pytest.fixture(autouse=True)
def _no_embedding(disable_embedding):
    """embedding呼び出しを無効化する"""


@pytest.fixture(autouse=True)
def _fresh_index(monkeypatch):
    monkeypatch.setattr(session_notes_service, "_index", PendingIndex())


def _activity(title: str, tags: list[str] | None = None) -> int:
    topic = add_topic(title=f"topic of {title}", description="d", tags=["domain:test"])["topic_id"]
    return add_activity(
        title=title, description="d", tags=tags or ["domain:test"],
        related=[{"type": "topic", "ids": [topic]}], check_in=False,
    )["activity_id"]


def _session(
    session_id: str,
    activity_id: int | None,
    *,
    harness: str = "claude_code",
    host: str | None = "mac-mini",
    kind: str = "bridge",
    moved_minutes_ago: int = 0,
) -> None:
    session_ledger_service.touch_tool_calls([(session_id, kind)])
    if activity_id is not None:
        session_ledger_service.record_checkin(session_id, activity_id)
    with contextlib.closing(get_connection()) as conn:
        conn.execute(
            "UPDATE sessions SET harness = ?, host = ?, last_tool_call_at = datetime('now', ?), "
            "last_checkin_at = CASE WHEN last_checkin_at IS NULL THEN NULL ELSE datetime('now', ?) END "
            "WHERE session_id = ?",
            (harness, host, f"-{moved_minutes_ago} minutes", f"-{moved_minutes_ago} minutes", session_id),
        )
        conn.commit()


def _sql(sql: str, params: tuple = ()) -> list[tuple]:
    with contextlib.closing(get_connection()) as conn:
        rows = [tuple(r) for r in conn.execute(sql, params).fetchall()]
        conn.commit()
        return rows


def _files(session_id: str, *paths: str, activity_id: int | None = None) -> None:
    rows = [("repo", "isizono/calm", "isizono/calm")] + [("file", f"isizono/calm:{p}", p) for p in paths]
    with contextlib.closing(get_connection()) as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO session_marks (session_id, activity_id, kind, fingerprint, label) "
            "VALUES (?, ?, ?, ?, ?)",
            [(session_id, activity_id, *r) for r in rows],
        )
        conn.commit()


def _resource(session_id: str, name: str) -> None:
    _sql(
        "INSERT OR IGNORE INTO session_marks (session_id, kind, fingerprint, label) VALUES (?, 'resource', ?, ?)",
        (session_id, f"res:{name}", name),
    )


def _counters() -> dict[tuple[str, str], int]:
    return {(c["harness"], c["name"]): c["count"] for c in session_marks_service.get_counters()}


class TestQueueAndDeliver:
    def test_two_shared_files_are_delivered_once_with_plain_words(self, temp_db):
        mine, theirs = _activity("共有意識の実装"), _activity("見回りの試走")
        _session("cc", mine)
        _session("codex", theirs, harness="codex", host="Mac mini", moved_minutes_ago=12)
        _files("codex", "src/work_board/patrol.py", "src/b.py")
        _files("cc", "src/work_board/patrol.py", "src/b.py")

        assert session_notes_service.match_and_queue("cc") == 1
        assert session_notes_service.get_index().has("cc")
        notes = session_notes_service.deliver("cc")
        assert [n["text"] for n in notes] == [
            "共有意識: Codexのセッション（Mac mini）が「見回りの試走」で同じファイル2件（src/b.py ほか）を"
            "変更中。12分前に動いた。中身はその作業の記録へ。"
        ]
        # 届けたら集合から外れ、同じ組はもう積まない
        assert not session_notes_service.get_index().has("cc")
        assert session_notes_service.match_and_queue("cc") == 0
        assert session_notes_service.deliver("cc") == []
        session_notes_service.flush_match_counts()
        counters = _counters()
        assert counters[("claude_code", "notes_queued")] == 1
        assert counters[("claude_code", "notes_delivered")] == 1
        assert counters[("claude_code", "matched_strong")] == 2

    def test_same_pair_does_not_ring_again_after_reconnect(self, temp_db):
        mine, theirs = _activity("A"), _activity("B")
        _session("old-conn", mine, kind="ephemeral", harness=None, host=None)
        _session("peer", theirs)
        _resource("old-conn", "prod-db")
        _resource("peer", "prod-db")
        assert session_notes_service.match_and_queue("old-conn") == 1
        # 同じ作業に新しい接続IDでつなぎ直しても、組は作業で数えるので鳴り直さない
        _session("new-conn", mine, kind="ephemeral", harness=None, host=None)
        _resource("new-conn", "prod-db")
        assert session_notes_service.match_and_queue("new-conn") == 0

    def test_two_per_response_and_five_per_day(self, temp_db):
        mine = _activity("mine")
        _session("me", mine)
        for i in range(7):
            peer_act = _activity(f"peer work {i}")
            _session(f"p{i}", peer_act, harness="codex")
            _resource(f"p{i}", f"bucket-{i}")
            _resource("me", f"bucket-{i}")
        assert session_notes_service.match_and_queue("me") == 7
        sizes = []
        for _ in range(4):
            sizes.append(len(session_notes_service.deliver("me")))
        assert sizes == [2, 2, 1, 0]
        assert not session_notes_service.get_index().has("me")
        # 日の上限を超えた2件は届けずに閉じた（名簿の理由にだけ出る）
        assert _sql(
            "SELECT COUNT(*) FROM session_notes WHERE recipient_session_id = 'me' AND capped_at IS NOT NULL"
        ) == [(2,)]

    def test_peer_idle_for_an_hour_is_not_queued(self, temp_db):
        _session("me", _activity("A"))
        _session("idle", _activity("B"), moved_minutes_ago=70)
        _resource("me", "q")
        _resource("idle", "q")
        assert session_notes_service.match_and_queue("me") == 0

    def test_ended_peer_is_delivered_as_just_before(self, temp_db):
        _session("me", _activity("A"))
        _session("peer", _activity("B"), harness="codex", host=None)
        _resource("me", "prod-db")
        _resource("peer", "prod-db")
        _resource("peer", "staging-db")
        assert session_notes_service.match_and_queue("me") == 1
        session_ledger_service.mark_ended("peer", "unregister")
        [note] = session_notes_service.deliver("me")
        assert note["text"] == (
            "共有意識: Codexのセッションが「B」で同じ外部リソース（prod-db）を触っている。"
            "さっきまで動いていた（今は止まっている）。中身はその作業の記録へ。"
        )
        # 終わった相手については新しく積まない
        _session("me2", _activity("C"))
        _resource("me2", "staging-db")
        assert session_notes_service.match_and_queue("me2") == 0

    def test_same_activity_checkin_is_strong(self, temp_db):
        work = _activity("同じ作業")
        _session("me", work)
        _session("peer", work, harness="codex", moved_minutes_ago=3)
        assert session_notes_service.match_and_queue("me") == 1
        [note] = session_notes_service.deliver("me")
        assert "「同じ作業」で同じ作業にcheck_inしている。3分前に動いた。" in note["text"]


class TestUrgent:
    def test_urgent_match_files_one_ask(self, temp_db):
        mine = _activity("決済の障害調査", tags=["domain:test", "incident"])
        theirs = _activity("決済APIの修正")
        _session("me", mine)
        _session("peer", theirs, harness="codex")
        _resource("me", "payments-api")
        _resource("peer", "payments-api")
        assert session_notes_service.match_and_queue("me") == 1
        asks = ask_service.get_asks(status="open")["asks"]
        assert len(asks) == 1
        question = asks[0]["question"]
        assert "「決済の障害調査」と「決済APIの修正」" in question
        assert not re.search(r"\d", question)
        [note] = session_notes_service.deliver("me")
        assert note["text"].startswith("共有意識（急ぎ）: ")
        # 同じ組はもう積まないので、askも増えない
        assert session_notes_service.match_and_queue("me") == 0
        assert len(ask_service.get_asks(status="open")["asks"]) == 1
        assert _counters()[("claude_code", "urgent_asks")] == 1

    def test_urgent_tag_on_the_source_log(self, temp_db):
        _session("me", _activity("A"))
        _session("peer", _activity("B"))
        _resource("peer", "prod-db")
        queued = session_notes_service.after_log_marks("me", ["prod-db が落ちた"], ["domain:test", "res:prod-db", "outage"])
        assert queued == 1
        assert _sql("SELECT urgent FROM session_notes") == [(1,)]


class TestRemote:
    def test_anon_checkin_gets_notes_once_per_activity_and_day(self, temp_db):
        work = _activity("共有の作業")
        _session("cc", work)
        _files("cc", "src/a.py", "src/b.py", activity_id=work)
        _session("codex", _activity("別の作業"), harness="codex", host="box")
        _files("codex", "src/a.py", "src/b.py")
        notes = session_notes_service.anon_notes_for_checkin(work)
        assert [n["text"] for n in notes] == [
            "共有意識: Claude Codeのセッション（mac-mini）が「共有の作業」で同じ作業にcheck_inしている。"
            "1分以内に動いた。中身はその作業の記録へ。",
            "共有意識: Codexのセッション（box）が「別の作業」で同じファイル2件（src/a.py ほか）を変更中。"
            "1分以内に動いた。中身はその作業の記録へ。",
        ]
        assert session_notes_service.anon_notes_for_checkin(work) == []

    def test_pending_notes_move_to_new_remote_row_of_same_activity(self, temp_db):
        work = _activity("A")
        _session("old-remote", work, kind="ephemeral")
        _session("peer", _activity("B"))
        _resource("old-remote", "q")
        _resource("peer", "q")
        assert session_notes_service.match_and_queue("old-remote") == 1
        # 古い接続の行が1時間動かず期限切れ → 同じ作業にcheck_inした新しい行へ引き継ぐ
        _sql("UPDATE sessions SET last_tool_call_at = datetime('now', '-2 hours'), "
             "last_checkin_at = datetime('now', '-2 hours') WHERE session_id = 'old-remote'")
        _session("new-remote", work, kind="ephemeral")
        assert session_notes_service.takeover_remote_notes("new-remote", work) == 1
        assert len(session_notes_service.deliver("new-remote")) == 1


    def test_reconnect_notes_move_once_the_old_row_expires(self, temp_db):
        work = _activity("A")
        _session("old-remote", work, kind="ephemeral", harness=None, host=None)
        _session("peer", _activity("B"))
        _resource("old-remote", "q")
        _resource("peer", "q")
        assert session_notes_service.match_and_queue("old-remote") == 1
        # つなぎ直した直後のcheck_inでは、古い行はまだ生きて見えるので引き継がれない
        _session("new-remote", work, kind="ephemeral", harness=None, host=None)
        session_notes_service.on_checkin("new-remote")
        assert session_notes_service.deliver("new-remote") == []
        # 古い行が期限切れになったら、掃除のついでに同じ作業の新しい行へ引き継ぐ
        _sql("UPDATE sessions SET last_tool_call_at = datetime('now', '-2 hours'), "
             "last_checkin_at = datetime('now', '-2 hours') WHERE session_id = 'old-remote'")
        assert session_notes_service.takeover_expired_remote_notes() == 1
        assert session_notes_service.get_index().has("new-remote")
        assert len(session_notes_service.deliver("new-remote")) == 1
        assert session_notes_service.takeover_expired_remote_notes() == 0

    def test_takeover_never_hands_a_note_to_the_peer_it_is_about(self, temp_db):
        work = _activity("同じ作業")
        _session("old-remote", work, kind="ephemeral", harness=None, host=None)
        _session("peer-remote", work, kind="ephemeral", harness=None, host="laptop")
        assert session_notes_service.match_and_queue("old-remote") == 1
        _sql("UPDATE sessions SET last_tool_call_at = datetime('now', '-2 hours'), "
             "last_checkin_at = datetime('now', '-2 hours') WHERE session_id = 'old-remote'")
        # 知らせの相手自身が同じ作業にcheck_inしても、自分のことを知らされない
        assert session_notes_service.takeover_remote_notes("peer-remote", work) == 0
        _sql("UPDATE sessions SET host = NULL WHERE session_id = 'peer-remote'")
        assert session_notes_service.takeover_expired_remote_notes() == 0
        assert _sql("SELECT recipient_session_id FROM session_notes") == [("old-remote",)]

    def test_launcher_checkin_does_not_take_remote_notes(self, temp_db):
        work = _activity("A")
        _session("old-remote", work, kind="ephemeral")
        _session("peer", _activity("B"))
        _resource("old-remote", "q")
        _resource("peer", "q")
        assert session_notes_service.match_and_queue("old-remote") == 1
        _sql("UPDATE sessions SET last_tool_call_at = datetime('now', '-2 hours'), "
             "last_checkin_at = datetime('now', '-2 hours') WHERE session_id = 'old-remote'")
        _session("launcher", work)
        session_notes_service.on_checkin("launcher")
        assert _sql("SELECT recipient_session_id FROM session_notes") == [("old-remote",)]


class TestFailures:
    def test_match_failure_is_counted(self, temp_db, monkeypatch):
        from src.services import peer_matching

        _session("me", _activity("A"))

        def boom(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(peer_matching, "match_peers", boom)
        with pytest.raises(sqlite3.OperationalError):
            session_notes_service.match_and_queue("me")
        assert _counters()[("claude_code", "match_failed")] == 1


class TestPendingIndex:
    def test_discard_racing_a_new_note_is_repaired_on_the_next_check(self, temp_db):
        now = [100.0]
        index = PendingIndex(check_sec=1.0, clock=lambda: now[0])
        other = sqlite3.connect(temp_db)
        other.execute(
            "INSERT INTO session_notes (recipient_session_id, peer_session_id, strength, kind, fingerprint, "
            "label, pair_key) VALUES ('me', 'p', 'strong', 'resource', 'res:x', 'x', 'k1')"
        )
        other.commit()
        other.close()
        # 積んだ側が add() した直後に、前の届けを終えた側が discard() した（DBは変わっていない）
        assert index.has("me")
        index.add("me")
        index.discard("me")
        assert not index.has("me")
        now[0] += 1.1
        assert index.has("me")


    def test_notices_writes_from_another_connection_at_most_once_per_interval(self, temp_db):
        now = [100.0]
        index = PendingIndex(check_sec=1.0, clock=lambda: now[0])
        assert not index.has("far")
        # 別のプロセスのサーバー役: 別の接続で知らせを積む
        other = sqlite3.connect(temp_db)
        other.execute(
            "INSERT INTO session_notes (recipient_session_id, peer_session_id, strength, kind, fingerprint, "
            "label, pair_key) VALUES ('far', 'p', 'strong', 'resource', 'res:x', 'x', 'k1')"
        )
        other.commit()
        now[0] += 0.5
        assert not index.has("far")  # 1秒経つまでは確かめない
        now[0] += 0.6
        assert index.has("far")
        other.execute("UPDATE session_notes SET delivered_at = CURRENT_TIMESTAMP")
        other.commit()
        other.close()
        now[0] += 1.1
        assert not index.has("far")
