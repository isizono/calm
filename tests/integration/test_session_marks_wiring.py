"""目印の書き口を、実際のMCPサーバー（src.main.mcp のHTTPアプリ）経由で通す統合テスト。

launcher役として起動器ヘッダーと目印ヘッダーを付けてツールを呼ぶと目印の表に行ができ、
add_logs でエラーや外部リソースを含むログを書くとその目印ができることを確かめる。
書き込みは応答の外の別スレッドで走るので、セッション台帳の recorder を flush してから見る。
"""
import json

import pytest
from starlette.testclient import TestClient

import src.main as main_module
from src.db import get_connection
from src.infra.marks_protocol import MARKS_HEADER, encode_header
from src.middleware import session_touch_middleware
from src.services import session_marks_service
from src.services.topic_service import add_topic

_HEADERS = {"content-type": "application/json", "accept": "application/json, text/event-stream"}


@pytest.fixture(autouse=True)
def _auto_disable_embedding(disable_embedding):
    """このファイル内の全テストでembedding呼び出しを無効化する"""


@pytest.fixture
def client(temp_db):
    app = main_module.mcp.http_app(stateless_http=main_module.HTTP_STATELESS)
    with TestClient(app) as c:
        yield c


def _call(client, name, arguments, headers):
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


def _flush() -> None:
    session_touch_middleware.get_recorder().flush()


def _marks(session_id: str) -> list[tuple[str, str]]:
    return sorted((m["kind"], m["label"]) for m in session_marks_service.get_session_marks(session_id))


def _header(**over) -> str:
    payload = {"v": 1, "harness": "codex", "host": "remote-box", "repo": "isizono/calm",
               "branch": "shared-awareness", "files": ["src/launcher.py", ".env"], "cwd_miss": 2}
    payload.update(over)
    return encode_header(payload)


def test_launcher_header_creates_marks_and_fills_ledger_row(client, monkeypatch):
    # 同じセッションの目印の書き込みは既定で10秒に1回までなので、続けて送る変化を書かせる
    from src.middleware import session_marks_middleware

    monkeypatch.setattr(session_marks_middleware, "MIN_APPLY_INTERVAL_SEC", 0.0)
    bridge = {"x-calm-bridge-session-id": "wiring-bridge-1"}
    _call(client, "roll_dice", {"sides": 6}, {**bridge, MARKS_HEADER: _header()})
    _flush()

    assert _marks("wiring-bridge-1") == [
        ("branch", "shared-awareness"),
        ("file", "src/launcher.py"),
        ("repo", "isizono/calm"),
    ]
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id_kind, harness, host FROM sessions WHERE session_id = 'wiring-bridge-1'"
        ).fetchone()
    finally:
        conn.close()
    assert tuple(row) == ("bridge", "codex", "remote-box")
    counters = {(c["harness"], c["name"]): c["count"] for c in session_marks_service.get_counters()}
    assert counters == {("codex", "marks_written"): 3, ("codex", "cwd_unavailable"): 2}

    # 次の呼び出しで変更中のファイルが変われば、集合ごと置き換わる
    _call(client, "roll_dice", {"sides": 6}, {**bridge, MARKS_HEADER: _header(files=["docs/setup.md"])})
    _flush()
    assert ("file", "docs/setup.md") in _marks("wiring-bridge-1")
    assert ("file", "src/launcher.py") not in _marks("wiring-bridge-1")


def test_add_logs_creates_error_and_resource_marks(client):
    topic = add_topic(title="目印の統合テスト", description="d", tags=["domain:test"])
    bridge = {"x-calm-bridge-session-id": "wiring-bridge-2"}
    result = _call(
        client,
        "add_logs",
        {"items": [
            {"topic_id": topic["topic_id"],
             "content": "デプロイで落ちた\nValueError: port could not be cast to integer: '80a'\n"
                        "arn:aws:cloudformation:us-east-1:123456789012:stack/app-prod/1a2b3c4d-1234-5678-9abc-def012345678",
             "tags": ["domain:test", "res:prod-db"]},
            {"topic_id": 999999, "content": "TypeError: このitemは書けない"},
        ]},
        bridge,
    )
    assert len(result["structuredContent"]["created"]) == 1, result
    _flush()

    assert _marks("wiring-bridge-2") == [
        ("error", "ValueError: port could not be cast to integer: <str>"),
        ("resource", "AWS cloudformation stack/app-prod"),
        ("resource", "prod-db"),
    ]
    conn = get_connection()
    try:
        stored = [tuple(r) for r in conn.execute("SELECT fingerprint, label FROM session_marks")]
    finally:
        conn.close()
    assert not any("123456789012" in fp or "80a" in label for fp, label in stored)
