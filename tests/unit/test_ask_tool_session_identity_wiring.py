"""ask系ツール（main.py）のsession_id解決 配線のunit test。

add_askと、resolve_askのanswer/triage/withdrawが、caller_session_idの
解決を`_current_session_id()`（MCP接続単位のephemeral ID）ではなく
`get_caller_session_id()`（server再起動をまたいで安定な恒久ID）に
委ねていることを検証する。ask_service自体のロジックはtests/unit/test_ask_service.pyが
担うためここでは扱わない。
"""
from unittest.mock import MagicMock

import pytest

import src.main as main_module


@pytest.fixture(autouse=True)
def _fixed_caller_session_id(monkeypatch):
    monkeypatch.setattr(main_module, "get_caller_session_id", lambda: "sess-1")


class TestAddAskUsesStableSessionIdentity:
    def test_passes_resolved_identity_as_session_id(self, monkeypatch):
        stub = MagicMock(return_value={"id": 1, "deduped": False})
        monkeypatch.setattr(main_module.ask_service, "add_ask", stub)

        main_module.add_ask(
            "並び順の直しができた。", blocks=[1], tags=["domain:test"], ask_type="merge", to="human",
            decide="検索の並び順の直しをマージしてよいか", choices=["する", "しない"],
            effects=["新しい順に出る", "今のまま"], recommended="する", reason="戻せる",
        )

        assert stub.call_args.kwargs["session_id"] == "sess-1"


class TestAnswerAskUsesStableSessionIdentity:
    def test_passes_resolved_identity_as_session_id(self, monkeypatch):
        stub = MagicMock(return_value={"id": 1, "status": "answered"})
        monkeypatch.setattr(main_module.ask_service, "answer_ask", stub)

        main_module.resolve_ask(1, "answer", answer_body="answer body")

        assert stub.call_args.kwargs["session_id"] == "sess-1"

    def test_tool_answer_leaves_chooser_unknown(self, monkeypatch):
        """ツールで答えたaskは、Claudeが人の答えを書き写したのか自分で選んだのか分からない。"""
        stub = MagicMock(return_value={"id": 1, "status": "answered"})
        monkeypatch.setattr(main_module.ask_service, "answer_ask", stub)

        main_module.resolve_ask(1, "answer", answer_body="answer body")

        assert stub.call_args.kwargs.get("decided_by") is None


class TestTriageAskUsesStableSessionIdentity:
    def test_passes_resolved_identity_as_session_id(self, monkeypatch):
        stub = MagicMock(return_value={"id": 1, "status": "dismissed"})
        monkeypatch.setattr(main_module.ask_service, "triage_ask", stub)

        main_module.resolve_ask(1, "triage", verdict="dismiss", dismiss_reason="not needed")

        assert stub.call_args.kwargs["session_id"] == "sess-1"


class TestWithdrawAskUsesStableSessionIdentity:
    def test_passes_resolved_identity_as_session_id(self, monkeypatch):
        stub = MagicMock(return_value={"id": 1, "status": "withdrawn"})
        monkeypatch.setattr(main_module.ask_service, "withdraw_ask", stub)

        main_module.resolve_ask(1, "withdraw", reason="mistake")

        assert stub.call_args.kwargs["session_id"] == "sess-1"
