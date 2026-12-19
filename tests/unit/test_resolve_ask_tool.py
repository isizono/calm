"""resolve_ask（ask系4ツールの統合版、main.py）のaction振り分けと引数検証のunit test。

各actionが対応するask_serviceの関数へ正しく委譲されること、actionに属さない引数や
actionの必須引数の欠落がVALIDATION_ERRORになることを検証する。ask_service自体の
ロジックはtests/unit/test_ask_service.pyが担う。
"""
import inspect
from unittest.mock import MagicMock

import pytest

import src.main as main_module


@pytest.fixture(autouse=True)
def _fixed_caller_session_id(monkeypatch):
    monkeypatch.setattr(main_module, "get_caller_session_id", lambda: "sess-1")


def _stub(monkeypatch, name, result=None):
    stub = MagicMock(return_value=result or {"id": 1})
    monkeypatch.setattr(main_module.ask_service, name, stub)
    return stub


def _assert_validation_error(result, fragment):
    assert result["error"]["code"] == "VALIDATION_ERROR"
    assert fragment in result["error"]["message"]


def test_answer_delegates_to_answer_ask(monkeypatch):
    stub = _stub(monkeypatch, "answer_ask")
    main_module.resolve_ask(3, "answer", answer_body="はい")
    assert stub.call_args.args == (3, "はい")


def test_triage_passes_verdict_and_decision_fields(monkeypatch):
    stub = _stub(monkeypatch, "triage_ask")
    main_module.resolve_ask(
        3, "triage", verdict="promote", decision="d", reason="r", title="t", tags=["x"], topic_id=9
    )
    assert stub.call_args.args == (3, "promote")
    kwargs = stub.call_args.kwargs
    assert (kwargs["decision"], kwargs["reason"], kwargs["title"]) == ("d", "r", "t")
    assert (kwargs["tags"], kwargs["topic_id"]) == (["x"], 9)


def test_triage_dismiss_passes_dismiss_reason(monkeypatch):
    stub = _stub(monkeypatch, "triage_ask")
    main_module.resolve_ask(3, "triage", verdict="dismiss", dismiss_reason="前提が変わった")
    assert stub.call_args.args == (3, "dismiss")
    assert stub.call_args.kwargs["dismiss_reason"] == "前提が変わった"


def test_action_arg_table_covers_exactly_the_signature():
    """actionごとの許可引数表(_RESOLVE_ASK_ARGS)の和集合がシグネチャの引数と一致すること。

    表から漏れた引数はどのactionでも「他actionの引数」として拒否され、表にだけある名前は
    検査されないため、両者のずれを導出型で検出する。"""
    params = set(inspect.signature(main_module.resolve_ask).parameters) - {"ask_id", "action"}
    assert set().union(*main_module._RESOLVE_ASK_ARGS.values()) == params


def test_withdraw_delegates_reason(monkeypatch):
    stub = _stub(monkeypatch, "withdraw_ask")
    main_module.resolve_ask(3, "withdraw", reason="誤って積んだ")
    assert stub.call_args.args == (3, "誤って積んだ")
    assert stub.call_args.kwargs["obsolete"] is False


def test_withdraw_passes_obsolete(monkeypatch):
    stub = _stub(monkeypatch, "withdraw_ask")
    main_module.resolve_ask(3, "withdraw", reason="止めた作業が全部閉じた", obsolete=True)
    assert stub.call_args.kwargs["obsolete"] is True


def test_reopen_delegates(monkeypatch):
    stub = _stub(monkeypatch, "reopen_ask", {"id": 3, "status": "open"})
    assert main_module.resolve_ask(3, "reopen") == {"id": 3, "status": "open"}
    stub.assert_called_once_with(3, session_id="sess-1")


def test_unsubscribe_delegates(monkeypatch):
    stub = _stub(monkeypatch, "unsubscribe_ask", {"id": 3, "notify_wanted": False})
    assert main_module.resolve_ask(3, "unsubscribe") == {"id": 3, "notify_wanted": False}
    stub.assert_called_once_with(3)


@pytest.mark.parametrize(
    "action,fragment",
    [("answer", "answer_body"), ("triage", "verdict"), ("withdraw", "reason")],
)
def test_missing_required_argument_is_rejected(monkeypatch, action, fragment):
    for name in ("answer_ask", "triage_ask", "withdraw_ask"):
        _stub(monkeypatch, name)
    result = main_module.resolve_ask(3, action)
    _assert_validation_error(result, fragment)


@pytest.mark.parametrize(
    "action,kwargs,fragment",
    [
        ("answer", {"answer_body": "a", "reason": "r"}, "reason"),
        ("withdraw", {"reason": "r", "dismiss_reason": "x"}, "dismiss_reason"),
        ("unsubscribe", {"answer_body": "a"}, "answer_body"),
        ("answer", {"answer_body": "a", "obsolete": True}, "obsolete"),
        ("reopen", {"reason": "r"}, "reason"),
        ("triage", {"verdict": "dismiss", "answer_body": "a"}, "answer_body"),
    ],
)
def test_argument_of_another_action_is_rejected(monkeypatch, action, kwargs, fragment):
    stubs = [
        _stub(monkeypatch, name)
        for name in ("answer_ask", "triage_ask", "withdraw_ask", "reopen_ask", "unsubscribe_ask")
    ]
    result = main_module.resolve_ask(3, action, **kwargs)
    _assert_validation_error(result, fragment)
    assert all(not stub.called for stub in stubs)


def test_unknown_action_is_rejected():
    _assert_validation_error(main_module.resolve_ask(3, "promote"), "Invalid action")
