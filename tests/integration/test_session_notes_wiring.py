"""知らせ（共有意識）を、実際のMCPサーバー（src.main.mcp のHTTPアプリ）経由で通す統合テスト。

- Claude Code役とCodex役の2セッションが同じファイルを2件変更すると、後から来た方の
  次の呼び出しに1回だけ載る
- リモート役（Mcp-Session-Id あり）は、同じ作業へのcheck_inの後の次の呼び出しに載る
- リモート役（接続IDなし）は、その作業へのcheck_inの応答に、作業・日付ごとに1回だけ載る
- 別のプロセスのサーバーが積んだ知らせ（DBを共有する別の接続で書く）も、data_version の
  変化で気づいて届く

突き合わせは応答の外の別スレッドで走るので、セッション台帳の recorder を flush してから呼ぶ。
"""
import json
import sqlite3

import pytest
from starlette.testclient import TestClient

import src.main as main_module
from src.infra.marks_protocol import MARKS_HEADER, encode_header
from src.middleware import session_touch_middleware
from src.services import session_notes_service
from src.services.activity_service import add_activity
from src.services.session_notes_service import PendingIndex
from src.services.topic_service import add_topic

_HEADERS = {"content-type": "application/json", "accept": "application/json, text/event-stream"}


@pytest.fixture(autouse=True)
def _auto_disable_embedding(disable_embedding):
    """このファイル内の全テストでembedding呼び出しを無効化する"""


@pytest.fixture
def clock(monkeypatch):
    """知らせの集合の確かめ（1秒に1回まで）を、テストが進める時計で動かす。"""
    now = [1000.0]
    monkeypatch.setattr(session_notes_service, "_index", PendingIndex(clock=lambda: now[0]))
    return now


@pytest.fixture
def client(temp_db, clock):
    app = main_module.mcp.http_app(stateless_http=main_module.HTTP_STATELESS)
    with TestClient(app) as c:
        yield c


def _call(client, name, arguments, headers) -> dict:
    r = client.post(
        "/mcp",
        headers={**_HEADERS, **headers},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": arguments}},
    )
    assert r.status_code == 200, r.text
    body = r.text
    if not body.lstrip().startswith("{"):
        body = next(ln[5:] for ln in body.splitlines() if ln.startswith("data:"))
    return json.loads(body)["result"]


def _notes(result: dict) -> list[str]:
    return [c["text"] for c in result["content"] if c["text"].startswith("共有意識")]


def _flush() -> None:
    session_touch_middleware.get_recorder().flush()


def _marks(harness: str, host: str, files: list[str]) -> str:
    return encode_header({"v": 1, "harness": harness, "host": host, "repo": "isizono/calm",
                          "branch": f"work-{harness}", "files": files, "cwd_miss": 0})


def _activity(title: str) -> int:
    topic = add_topic(title=f"topic of {title}", description="d", tags=["domain:test"])["topic_id"]
    return add_activity(
        title=title, description="d", tags=["domain:test"],
        related=[{"type": "topic", "ids": [topic]}], check_in=False,
    )["activity_id"]


def test_two_runtimes_changing_two_same_files_notify_the_later_one_once(client):
    cc = {"x-calm-bridge-session-id": "it-cc"}
    codex = {"x-calm-bridge-session-id": "it-codex"}
    _call(client, "check_in", {"activity_id": _activity("見回りの試走")}, cc)
    _call(client, "roll_dice", {"sides": 6},
          {**cc, MARKS_HEADER: _marks("claude_code", "mac-mini", ["src/work_board/patrol.py", "src/x.py"])})
    _flush()
    _call(client, "roll_dice", {"sides": 6},
          {**codex, MARKS_HEADER: _marks("codex", "devbox", ["src/x.py", "src/work_board/patrol.py"])})
    _flush()

    first = _call(client, "roll_dice", {"sides": 6}, codex)
    assert _notes(first) == [
        "共有意識: Claude Codeのセッション（mac-mini）が「見回りの試走」で同じファイル2件"
        "（src/work_board/patrol.py ほか）を変更中。1分以内に動いた。中身はその作業の記録へ。"
    ]
    assert first["structuredContent"]["shared_awareness"][0]["kind"] == "file"
    _flush()
    assert _notes(_call(client, "roll_dice", {"sides": 6}, codex)) == []
    assert _notes(_call(client, "roll_dice", {"sides": 6}, cc)) == []


def test_remote_with_connection_id_is_notified_after_checkin(client):
    work = _activity("同じ作業")
    _call(client, "check_in", {"activity_id": work}, {"x-calm-bridge-session-id": "it-local"})
    _flush()
    remote = {"mcp-session-id": "it-remote-conn"}
    checked = _call(client, "check_in", {"activity_id": work}, remote)
    assert _notes(checked) == []  # 応答の経路では突き合わせない
    _flush()
    assert _notes(_call(client, "roll_dice", {"sides": 6}, remote)) == [
        "共有意識: 別のセッションが「同じ作業」で同じ作業にcheck_inしている。1分以内に動いた。中身はその作業の記録へ。"
    ]


def test_remote_without_connection_id_gets_notes_in_checkin_once_a_day(client):
    work = _activity("接続IDの無い作業")
    _call(client, "check_in", {"activity_id": work}, {"x-calm-bridge-session-id": "it-local-2"})
    _flush()
    first = _call(client, "check_in", {"activity_id": work}, {})
    assert _notes(first) == [
        "共有意識: 別のセッションが「接続IDの無い作業」で同じ作業にcheck_inしている。1分以内に動いた。中身はその作業の記録へ。"
    ]
    assert _notes(_call(client, "check_in", {"activity_id": work}, {})) == []


def test_note_queued_by_another_server_process_is_noticed_via_data_version(client, clock, temp_db):
    bridge = {"x-calm-bridge-session-id": "it-far"}
    _call(client, "roll_dice", {"sides": 6}, bridge)
    _flush()
    # 別のプロセスのサーバー役: DBを共有する別の接続で、この宛先に知らせを積む
    other = sqlite3.connect(temp_db)
    other.execute("INSERT INTO sessions (session_id, id_kind, harness, host, last_tool_call_at) "
                  "VALUES ('it-other', 'ephemeral', 'codex', 'cloud', CURRENT_TIMESTAMP)")
    other.execute(
        "INSERT INTO session_notes (recipient_session_id, peer_session_id, strength, kind, fingerprint, "
        "label, pair_key) VALUES ('it-far', 'it-other', 'strong', 'resource', 'res:prod-db', 'prod-db', 'x')"
    )
    other.commit()
    other.close()
    # 前の確かめから1秒経つまでは気づかない（ツール呼び出しのたびにDBを見ない）
    assert _notes(_call(client, "roll_dice", {"sides": 6}, bridge)) == []
    clock[0] += 1.5
    assert _notes(_call(client, "roll_dice", {"sides": 6}, bridge)) == [
        "共有意識: Codexのセッション（cloud）が同じ外部リソース（prod-db）を触っている。1分以内に動いた。"
    ]
