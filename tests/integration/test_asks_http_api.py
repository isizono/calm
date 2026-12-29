"""asks ダッシュボード向けHTTP API（/api/asks, /api/asks/{id}/answer）の統合テスト

MCPプロトコル外のプレーンHTTPエンドポイントを、ルーティングを経由せず対象の
custom_route関数を直接呼び出して検証する（tests/unit/test_health_endpoint.py と
同じ、Starlette Requestスタブ + asyncio.run による直接呼び出しパターン）。

CORSプリフライト（OPTIONS）はcustom_route関数の直接呼び出しでは経由しない
ASGIミドルウェア層の挙動のため、_build_cors_middlewareが組み立てる設定を
実際にStarletteアプリへ適用し、starlette.testclient.TestClientで検証する。
"""
import asyncio
import json

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from src.main import (
    _build_cors_middleware,
    _build_trusted_host_middleware,
    http_answer_ask,
    http_dismiss_ask,
    http_get_asks,
    http_withdraw_ask,
)
from src.services import ask_service as ak
from src.services.activity_service import add_activity


def _make_activity(title: str = "a1") -> int:
    return add_activity(title=title, description="d", tags=["domain:test"], check_in=False)[
        "activity_id"
    ]


def _make_get_request(query_string: bytes = b"", origin: str | None = None) -> Request:
    headers = [(b"origin", origin.encode())] if origin is not None else []
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/asks",
        "headers": headers,
        "query_string": query_string,
    }
    return Request(scope)


def _make_post_request(ask_id, body: bytes, origin: str | None = None) -> Request:
    headers = [(b"content-type", b"application/json")]
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    scope = {
        "type": "http",
        "method": "POST",
        "path": f"/api/asks/{ask_id}/answer",
        "headers": headers,
        "query_string": b"",
        "path_params": {"ask_id": str(ask_id)},
    }

    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    return Request(scope, receive)


class TestHttpGetAsks:
    def test_returns_open_asks_by_default(self, temp_db):
        act = _make_activity()
        ak.add_ask("should we do X?", tags=["domain:test"], blocks=[act])

        response = asyncio.run(http_get_asks(_make_get_request()))
        assert response.status_code == 200
        body = json.loads(response.body)
        assert body["total_count"] == 1
        assert body["asks"][0]["question"] == "should we do X?"
        assert body["asks"][0]["status"] == "open"

    def test_status_query_param_filters(self, temp_db):
        act = _make_activity()
        add_result = ak.add_ask("should we do X?", tags=["domain:test"], blocks=[act])
        ak.answer_ask(add_result["id"], "yes")

        response = asyncio.run(http_get_asks(_make_get_request(query_string=b"status=answered")))
        body = json.loads(response.body)
        assert body["total_count"] == 1
        assert body["asks"][0]["status"] == "answered"

        response_open = asyncio.run(http_get_asks(_make_get_request(query_string=b"status=open")))
        assert json.loads(response_open.body)["total_count"] == 0

    def test_invalid_status_returns_400(self, temp_db):
        response = asyncio.run(http_get_asks(_make_get_request(query_string=b"status=bogus")))
        assert response.status_code == 400
        body = json.loads(response.body)
        assert body["error"]["code"] == "VALIDATION_ERROR"

    def test_choices_included_in_response(self, temp_db):
        act = _make_activity()
        ak.add_ask("pick one", tags=["domain:test"], blocks=[act], choices=["A案", "B案"])

        response = asyncio.run(http_get_asks(_make_get_request()))
        body = json.loads(response.body)
        assert body["asks"][0]["choices"] == ["A案", "B案"]

    def test_limit_and_offset_query_params_are_passed_through(self, temp_db, monkeypatch):
        captured = {}

        def _fake_get_asks(**kwargs):
            captured.update(kwargs)
            return {"asks": [], "total_count": 0}

        monkeypatch.setattr(ak, "get_asks", _fake_get_asks)

        response = asyncio.run(
            http_get_asks(_make_get_request(query_string=b"status=open&limit=5&offset=10"))
        )
        assert response.status_code == 200
        assert captured == {"status": "open", "limit": 5, "offset": 10}

    def test_limit_and_offset_omitted_when_not_specified(self, temp_db, monkeypatch):
        captured = {}

        def _fake_get_asks(**kwargs):
            captured.update(kwargs)
            return {"asks": [], "total_count": 0}

        monkeypatch.setattr(ak, "get_asks", _fake_get_asks)

        response = asyncio.run(http_get_asks(_make_get_request(query_string=b"status=open")))
        assert response.status_code == 200
        assert captured == {"status": "open"}
        assert "limit" not in captured
        assert "offset" not in captured

    def test_non_integer_limit_returns_400(self, temp_db):
        response = asyncio.run(
            http_get_asks(_make_get_request(query_string=b"limit=abc"))
        )
        assert response.status_code == 400
        body = json.loads(response.body)
        assert body["error"]["code"] == "VALIDATION_ERROR"

    def test_non_integer_offset_returns_400(self, temp_db):
        response = asyncio.run(
            http_get_asks(_make_get_request(query_string=b"offset=xyz"))
        )
        assert response.status_code == 400
        body = json.loads(response.body)
        assert body["error"]["code"] == "VALIDATION_ERROR"

    def test_limit_beyond_open_count_actually_limits_results(self, temp_db):
        act = _make_activity()
        for i in range(3):
            ak.add_ask(f"question {i}", tags=["domain:test"], blocks=[act])

        response = asyncio.run(
            http_get_asks(_make_get_request(query_string=b"limit=2"))
        )
        body = json.loads(response.body)
        assert body["total_count"] == 3
        assert len(body["asks"]) == 2

    def test_database_error_message_is_generalized(self, temp_db, monkeypatch):
        def _fake_get_asks(**kwargs):
            return {"error": {"code": "DATABASE_ERROR", "message": "no such table: asks_secret_internal"}}

        monkeypatch.setattr(ak, "get_asks", _fake_get_asks)

        response = asyncio.run(http_get_asks(_make_get_request()))
        assert response.status_code == 500
        body = json.loads(response.body)
        assert body["error"]["code"] == "DATABASE_ERROR"
        assert body["error"]["message"] == "internal error"
        assert "asks_secret_internal" not in body["error"]["message"]


class TestHttpAnswerAsk:
    def test_valid_answer_transitions_to_answered(self, temp_db):
        act = _make_activity()
        add_result = ak.add_ask("should we do X?", tags=["domain:test"], blocks=[act])
        ask_id = add_result["id"]

        response = asyncio.run(
            http_answer_ask(
                _make_post_request(ask_id, json.dumps({"answer_body": "yes, do it"}).encode())
            )
        )
        assert response.status_code == 200
        body = json.loads(response.body)
        assert body["status"] == "answered"
        assert body["id"] == ask_id

        listed = ak.get_asks(status="answered")
        assert listed["asks"][0]["answer_body"] == "yes, do it"
        # ダッシュボードで答えるのは人なので、選んだのは人として残る
        assert listed["asks"][0]["decided_by"] == "human"

    def test_nonexistent_ask_id_returns_400(self, temp_db):
        response = asyncio.run(
            http_answer_ask(_make_post_request(999999, json.dumps({"answer_body": "yes"}).encode()))
        )
        assert response.status_code == 400
        body = json.loads(response.body)
        assert body["error"]["code"] == "VALIDATION_ERROR"

    def test_invalid_json_body_returns_400(self, temp_db):
        response = asyncio.run(http_answer_ask(_make_post_request(1, b"not json")))
        assert response.status_code == 400
        body = json.loads(response.body)
        assert body["error"]["code"] == "VALIDATION_ERROR"

    def test_non_object_json_body_returns_400(self, temp_db):
        act = _make_activity()
        add_result = ak.add_ask("should we do X?", tags=["domain:test"], blocks=[act])
        ask_id = add_result["id"]

        for payload in [b"null", b"[1,2,3]", b'"just a string"', b"42"]:
            response = asyncio.run(http_answer_ask(_make_post_request(ask_id, payload)))
            assert response.status_code == 400, payload
            body = json.loads(response.body)
            assert body["error"]["code"] == "VALIDATION_ERROR"

    def test_non_string_answer_body_returns_400(self, temp_db):
        act = _make_activity()
        add_result = ak.add_ask("should we do X?", tags=["domain:test"], blocks=[act])

        response = asyncio.run(
            http_answer_ask(
                _make_post_request(add_result["id"], json.dumps({"answer_body": 123}).encode())
            )
        )
        assert response.status_code == 400
        body = json.loads(response.body)
        assert body["error"]["code"] == "VALIDATION_ERROR"

    def test_database_error_message_is_generalized(self, temp_db, monkeypatch):
        def _fake_answer_ask(ask_id, answer_body, session_id=None, decided_by=None):
            return {
                "error": {
                    "code": "DATABASE_ERROR",
                    "message": "sqlite3.OperationalError: disk I/O error at /secret/path/db.sqlite",
                }
            }

        monkeypatch.setattr(ak, "answer_ask", _fake_answer_ask)

        response = asyncio.run(
            http_answer_ask(_make_post_request(1, json.dumps({"answer_body": "yes"}).encode()))
        )
        assert response.status_code == 500
        body = json.loads(response.body)
        assert body["error"]["code"] == "DATABASE_ERROR"
        assert body["error"]["message"] == "internal error"
        assert "/secret/path/db.sqlite" not in body["error"]["message"]


class TestOriginCheck:
    """CSRF対策のOriginヘッダチェック（_check_origin）をGET/POST両エンドポイントで検証する。"""

    def test_get_allowed_origin_localhost_with_port_passes(self, temp_db):
        response = asyncio.run(
            http_get_asks(_make_get_request(origin="http://localhost:3000"))
        )
        assert response.status_code == 200

    def test_get_allowed_origin_127_0_0_1_passes(self, temp_db):
        response = asyncio.run(
            http_get_asks(_make_get_request(origin="http://127.0.0.1:8080"))
        )
        assert response.status_code == 200

    def test_get_disallowed_origin_returns_403(self, temp_db):
        response = asyncio.run(
            http_get_asks(_make_get_request(origin="https://evil.example.com"))
        )
        assert response.status_code == 403
        body = json.loads(response.body)
        assert body["error"]["code"] == "FORBIDDEN"

    def test_get_missing_origin_header_passes(self, temp_db):
        response = asyncio.run(http_get_asks(_make_get_request()))
        assert response.status_code == 200

    def test_post_allowed_origin_passes(self, temp_db):
        act = _make_activity()
        add_result = ak.add_ask("should we do X?", tags=["domain:test"], blocks=[act])

        response = asyncio.run(
            http_answer_ask(
                _make_post_request(
                    add_result["id"],
                    json.dumps({"answer_body": "yes"}).encode(),
                    origin="http://localhost:5173",
                )
            )
        )
        assert response.status_code == 200

    def test_post_disallowed_origin_returns_403_and_does_not_answer(self, temp_db):
        act = _make_activity()
        add_result = ak.add_ask("should we do X?", tags=["domain:test"], blocks=[act])

        response = asyncio.run(
            http_answer_ask(
                _make_post_request(
                    add_result["id"],
                    json.dumps({"answer_body": "yes"}).encode(),
                    origin="https://evil.example.com",
                )
            )
        )
        assert response.status_code == 403
        body = json.loads(response.body)
        assert body["error"]["code"] == "FORBIDDEN"

        # 403で拒否された時点でask_service.answer_askは呼ばれておらず、askはopenのまま
        listed = ak.get_asks(status="open")
        assert listed["asks"][0]["id_raw"] == add_result["id"]

    def test_post_missing_origin_header_passes(self, temp_db):
        act = _make_activity()
        add_result = ak.add_ask("should we do X?", tags=["domain:test"], blocks=[act])

        response = asyncio.run(
            http_answer_ask(
                _make_post_request(add_result["id"], json.dumps({"answer_body": "yes"}).encode())
            )
        )
        assert response.status_code == 200


def _make_cors_test_client() -> TestClient:
    """_build_cors_middlewareの設定を実際のStarletteアプリへ適用したテストクライアント。"""

    async def dummy_endpoint(request):
        return PlainTextResponse("ok")

    app = Starlette(
        routes=[
            Route("/api/asks", dummy_endpoint, methods=["GET"]),
            Route("/api/asks/{ask_id}/answer", dummy_endpoint, methods=["POST"]),
        ],
        middleware=[_build_cors_middleware()],
    )
    return TestClient(app)


class TestCorsPreflight:
    """_build_cors_middlewareが組み立てるCORS設定をプリフライト（OPTIONS）で検証する。"""

    def test_preflight_from_allowed_origin_gets_cors_headers(self):
        client = _make_cors_test_client()
        response = client.options(
            "/api/asks",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == "http://localhost:3000"
        assert "GET" in response.headers["access-control-allow-methods"]
        assert "POST" in response.headers["access-control-allow-methods"]

    def test_preflight_from_disallowed_origin_is_rejected(self):
        client = _make_cors_test_client()
        response = client.options(
            "/api/asks",
            headers={
                "Origin": "https://evil.example.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        # starlette CORSMiddlewareは許可外オリジンのプリフライトを400で拒否し、
        # Access-Control-Allow-Originヘッダを付与しない
        assert response.status_code == 400
        assert "access-control-allow-origin" not in response.headers

    def test_actual_request_from_disallowed_origin_omits_cors_header(self):
        client = _make_cors_test_client()
        response = client.get("/api/asks", headers={"Origin": "https://evil.example.com"})
        # CORSMiddlewareはブラウザ側のJS実行をブロックする仕組みであり、リクエスト自体は
        # サーバーに到達し200を返す。ブラウザはAllow-Originヘッダが無いレスポンスの内容を
        # スクリプトから読み取れずブロックする（アプリ層のOrigin拒否は_check_origin側が担う）
        assert response.status_code == 200
        assert "access-control-allow-origin" not in response.headers


def _make_host_check_test_client() -> TestClient:
    """本番と同じHost検証+CORSのミドルウェアスタックを実エンドポイントに適用したテスト
    クライアント。custom_route関数の直接呼び出しはASGIミドルウェアを経由しないため、
    Hostヘッダ検証（TrustedHostMiddleware）はこの経路でしか検証できない。

    StarletteのTestClientは既定でHostヘッダに"testserver"を送るため、各テストで
    許可/拒否したいホスト名をheaders={"Host": ...}で明示的に上書きする。
    """
    app = Starlette(
        routes=[
            Route("/api/asks", http_get_asks, methods=["GET"]),
            Route("/api/asks/{ask_id}/answer", http_answer_ask, methods=["POST"]),
        ],
        middleware=[_build_trusted_host_middleware(), _build_cors_middleware()],
    )
    return TestClient(app)


class TestHostCheck:
    """DNS rebinding対策のHostヘッダ検証（TrustedHostMiddleware）を検証する。"""

    def test_get_allowed_host_localhost_passes(self, temp_db):
        client = _make_host_check_test_client()
        response = client.get("/api/asks", headers={"Host": "localhost"})
        assert response.status_code == 200

    def test_get_allowed_host_localhost_with_port_passes(self, temp_db):
        client = _make_host_check_test_client()
        response = client.get("/api/asks", headers={"Host": "localhost:3000"})
        assert response.status_code == 200

    def test_get_allowed_host_127_0_0_1_with_port_passes(self, temp_db):
        client = _make_host_check_test_client()
        response = client.get("/api/asks", headers={"Host": "127.0.0.1:8080"})
        assert response.status_code == 200

    def test_get_disallowed_host_returns_400(self, temp_db):
        client = _make_host_check_test_client()
        response = client.get("/api/asks", headers={"Host": "evil.com"})
        assert response.status_code == 400

    def test_get_disallowed_host_with_port_returns_400(self, temp_db):
        client = _make_host_check_test_client()
        response = client.get("/api/asks", headers={"Host": "evil.com:8080"})
        assert response.status_code == 400

    def test_post_allowed_host_passes(self, temp_db):
        client = _make_host_check_test_client()
        act = _make_activity()
        add_result = ak.add_ask("should we do X?", tags=["domain:test"], blocks=[act])

        response = client.post(
            f"/api/asks/{add_result['id']}/answer",
            json={"answer_body": "yes"},
            headers={"Host": "localhost"},
        )
        assert response.status_code == 200
        assert response.json()["status"] == "answered"

    def test_post_disallowed_host_returns_400_and_does_not_answer(self, temp_db):
        client = _make_host_check_test_client()
        act = _make_activity()
        add_result = ak.add_ask("should we do X?", tags=["domain:test"], blocks=[act])

        response = client.post(
            f"/api/asks/{add_result['id']}/answer",
            json={"answer_body": "yes"},
            headers={"Host": "evil.com"},
        )
        assert response.status_code == 400

        # 400で拒否された時点でask_service.answer_askは呼ばれておらず、askはopenのまま
        listed = ak.get_asks(status="open")
        assert listed["asks"][0]["id_raw"] == add_result["id"]

    def test_post_disallowed_host_with_port_returns_400_and_does_not_answer(self, temp_db):
        client = _make_host_check_test_client()
        act = _make_activity()
        add_result = ak.add_ask("should we do X?", tags=["domain:test"], blocks=[act])

        response = client.post(
            f"/api/asks/{add_result['id']}/answer",
            json={"answer_body": "yes"},
            headers={"Host": "evil.com:9999"},
        )
        assert response.status_code == 400

        listed = ak.get_asks(status="open")
        assert listed["asks"][0]["id_raw"] == add_result["id"]


def _answered_ask(question: str = "q?") -> int:
    act = _make_activity()
    ask_id = ak.add_ask(question, tags=["domain:test"], blocks=[act])["id"]
    assert "error" not in ak.answer_ask(ask_id, "ok")
    return ask_id


class TestHttpGetAsksBoardFilters:
    """askボードが使う絞り込み（triage_pending_only・kind）。"""

    def test_triage_pending_only_returns_answered_untriaged_asks_only(self, temp_db):
        act = _make_activity()
        open_id = ak.add_ask("still open", tags=["domain:test"], blocks=[act])["id"]
        pending_id = _answered_ask("answered, not triaged")
        dismissed_id = _answered_ask("answered and dismissed")
        assert "error" not in ak.triage_ask(dismissed_id, "dismiss", dismiss_reason="done")

        response = asyncio.run(http_get_asks(_make_get_request(b"triage_pending_only=true")))
        assert response.status_code == 200
        ids = [a["id_raw"] for a in json.loads(response.body)["asks"]]
        assert ids == [pending_id]
        assert open_id not in ids

    def test_invalid_triage_pending_only_returns_400(self, temp_db):
        response = asyncio.run(http_get_asks(_make_get_request(b"triage_pending_only=maybe")))
        assert response.status_code == 400
        assert json.loads(response.body)["error"]["code"] == "VALIDATION_ERROR"

    def test_kind_filters_meta_asks(self, temp_db):
        act = _make_activity()
        ak.add_ask("normal ask", tags=["domain:test"], blocks=[act])
        meta_id = ak.add_ask("meta ask", tags=["domain:test"], blocks=[act], kind="meta")["id"]

        response = asyncio.run(http_get_asks(_make_get_request(b"kind=meta")))
        assert response.status_code == 200
        assert [a["id_raw"] for a in json.loads(response.body)["asks"]] == [meta_id]


def _post(route, ask_id, payload: dict | bytes):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return asyncio.run(route(_make_post_request(ask_id, body)))


class TestHttpWithdrawAsk:
    def test_open_ask_is_withdrawn_with_reason(self, temp_db):
        act = _make_activity()
        ask_id = ak.add_ask("drop me", tags=["domain:test"], blocks=[act])["id"]

        response = _post(http_withdraw_ask, ask_id, {"reason": "no longer needed"})
        assert response.status_code == 200
        assert json.loads(response.body)["status"] == "withdrawn"
        listed = ak.get_asks(status="withdrawn")["asks"]
        assert [(a["id_raw"], a["withdraw_reason"]) for a in listed] == [(ask_id, "no longer needed")]

    def test_answered_ask_cannot_be_withdrawn(self, temp_db):
        ask_id = _answered_ask()
        response = _post(http_withdraw_ask, ask_id, {"reason": "x"})
        assert response.status_code == 400
        assert json.loads(response.body)["error"]["code"] == "VALIDATION_ERROR"
        assert ak.get_asks(ids=[ask_id], status="null")["asks"][0]["status"] == "answered"

    def test_missing_reason_returns_400(self, temp_db):
        act = _make_activity()
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[act])["id"]
        response = _post(http_withdraw_ask, ask_id, {})
        assert response.status_code == 400
        assert json.loads(response.body)["error"]["code"] == "VALIDATION_ERROR"

    def test_non_integer_path_id_returns_400(self, temp_db):
        response = _post(http_withdraw_ask, "abc", {"reason": "x"})
        assert response.status_code == 400
        assert json.loads(response.body)["error"]["code"] == "VALIDATION_ERROR"


class TestHttpDismissAsk:
    def test_answered_ask_is_dismissed(self, temp_db):
        ask_id = _answered_ask()
        response = _post(http_dismiss_ask, ask_id, {"dismiss_reason": "settled elsewhere"})
        assert response.status_code == 200
        ask = ak.get_asks(ids=[ask_id], status="null")["asks"][0]
        assert (ask["status"], ask["triage"], ask["triage_reason"]) == (
            "dismissed",
            "dismiss",
            "settled elsewhere",
        )

    def test_open_ask_cannot_be_dismissed(self, temp_db):
        act = _make_activity()
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[act])["id"]
        response = _post(http_dismiss_ask, ask_id, {"dismiss_reason": "x"})
        assert response.status_code == 400
        assert json.loads(response.body)["error"]["code"] == "VALIDATION_ERROR"
        assert ak.get_asks(ids=[ask_id], status="null")["asks"][0]["status"] == "open"

    def test_invalid_json_returns_400(self, temp_db):
        ask_id = _answered_ask()
        response = _post(http_dismiss_ask, ask_id, b"{not json")
        assert response.status_code == 400
        assert json.loads(response.body)["error"]["code"] == "VALIDATION_ERROR"


class TestBoardRoutesOriginCheck:
    """状態を変える取り下げ・見送りも、許可外のOriginを断って何も変えない。"""

    def test_withdraw_from_disallowed_origin_returns_403_and_keeps_ask_open(self, temp_db):
        act = _make_activity()
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[act])["id"]
        request = _make_post_request(ask_id, json.dumps({"reason": "x"}).encode(), origin="http://evil.example.com")
        response = asyncio.run(http_withdraw_ask(request))
        assert response.status_code == 403
        assert json.loads(response.body)["error"]["code"] == "FORBIDDEN"
        assert ak.get_asks(ids=[ask_id], status="null")["asks"][0]["status"] == "open"

    def test_dismiss_from_disallowed_origin_returns_403_and_keeps_ask_untriaged(self, temp_db):
        ask_id = _answered_ask()
        request = _make_post_request(
            ask_id, json.dumps({"dismiss_reason": "x"}).encode(), origin="http://evil.example.com"
        )
        response = asyncio.run(http_dismiss_ask(request))
        assert response.status_code == 403
        assert json.loads(response.body)["error"]["code"] == "FORBIDDEN"
        ask = ak.get_asks(ids=[ask_id], status="null")["asks"][0]
        assert (ask["status"], ask["triage"]) == ("answered", None)


def test_for_human_and_order_reach_the_listing(temp_db):
    aid = _make_activity()
    plain = ak.add_ask("ふつう", [aid], ["domain:test"])["id"]
    undo = ak.add_ask("戻せない", [aid], ["domain:test"], stakes=["irreversible"])["id"]
    minor = ak.add_ask("小さい", [aid], ["domain:test"], stakes=[], recommended="x")["id"]
    ak.add_ask("ふつう", [aid], ["domain:test"])

    def listed(query: bytes):
        response = asyncio.run(http_get_asks(_make_get_request(query)))
        return response.status_code, json.loads(response.body)

    status, body = listed(b"status=open&for_human=true&order=importance")
    assert status == 200
    assert [a["id_raw"] for a in body["asks"]] == [undo, plain]
    assert body["human_waiting"]["total"] == 2

    status, body = listed(b"status=open")
    assert {a["id_raw"] for a in body["asks"]} == {plain, undo, minor}
    assert "human_waiting" not in body

    assert listed(b"for_human=maybe")[0] == 400
    assert listed(b"order=sideways")[0] == 400
