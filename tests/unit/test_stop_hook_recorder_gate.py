"""hooks/stop_hook.py::_handle_nudges が、記録役が付いていても催促を止めないことのユニットテスト

record_missing(record系ツール未呼出)・follow_up_after_decision(decision単独呼出)・
logs_sparse(topic scopeの遅延hint)の3種類のnudgeが、記録役が生きているセッション
でも生成されることを検証する。記録は話している本人がその場で書くのが本筋で、
記録役は長い作業の引き継ぎの補助に限るため。目印ファイルはwrite_markerで実際に
置き、起動時刻の取得(psutil、外部境界)だけをmonkeypatchする。
"""
import os

import psutil
import pytest

import hooks.stop_hook as stop_hook
from hooks.hook_state import HookState
from hooks.recorder_marker import write_marker
from src.infra import process_signature
from src.services.topic_service import add_topic
from tests.helpers import add_decision

_DOMAIN_TAG = "domain:stop-hook-recorder-gate-test"


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
    return tmp_path


class _FakeState:
    """HookState.append_eventsだけを差し替えて生成イベントを捕捉するダブル。"""

    def __init__(self):
        self.appended: list[dict] = []

    def append_events(self, events):
        self.appended.extend(events)


def _seed_topic_with_sparse_logs() -> int:
    """decision1件・log0件のtopicを作り、logs_sparse hintが出る状態にする。"""
    topic = add_topic(title="t", description="d", tags=[_DOMAIN_TAG])
    add_decision(decision="d", reason="r", topic_id=topic["topic_id"])
    return topic["topic_id"]


class _FakeProcess:
    def __init__(self, signature: str):
        self._signature = signature

    def create_time(self):
        return self._signature


def _fake_ps(lstart_output: str, returncode: int = 0):
    """process_signature.psutil.Processをモックするfactoryを返す(旧ps実装の
    exit code慣習を踏襲した引数名のまま残す)。"""
    signature = lstart_output.strip()

    def fake_process(pid):
        if returncode != 0 or not signature:
            raise psutil.NoSuchProcess(pid)
        return _FakeProcess(signature)

    return fake_process


def _attach_recorder(monkeypatch, session_id: str) -> None:
    """write_markerで実際に目印ファイルを置き、以降の起動時刻取得も同じ値を
    返すようにして、自プロセス(os.getpid())を記録役として生存させる。"""
    monkeypatch.setattr(
        process_signature.psutil, "Process", _fake_ps("Thu Jul 24 09:32:04 2026\n")
    )
    write_marker(session_id, os.getpid())


class TestRecordMissingNotSuppressed:
    def test_generated_while_recorder_attached(self, temp_db, state_dir, monkeypatch):
        _attach_recorder(monkeypatch, "main-session")
        # turn1でcheck_in、turn2以降記録なしのままturn4に到達(_NUDGE_INTERVAL=2の倍数)
        events = [{"e": "tool", "name": "check_in", "turn": 1, "activity_id": 1}]
        state = _FakeState()

        stop_hook._handle_nudges(state, events, 4, session_id="main-session")

        types = {e["type"] for e in state.appended if e["e"] == "nudge"}
        assert types == {"record_missing"}


class TestFollowUpAndLogsSparseNotSuppressed:
    """add_decisions単独呼出は同一turnでfollow_up_after_decisionとlogs_sparseを両方誘発する。"""

    def test_generated_while_recorder_attached(self, temp_db, state_dir, monkeypatch):
        topic_id = _seed_topic_with_sparse_logs()
        _attach_recorder(monkeypatch, "main-session")
        events = [{"e": "tool", "name": "add_decisions", "turn": 3, "topic_ids": [topic_id]}]
        state = _FakeState()

        stop_hook._handle_nudges(state, events, current_turn=3, session_id="main-session")

        types = {e["type"] for e in state.appended if e["e"] == "nudge"}
        assert types == {"follow_up_after_decision", "logs_sparse"}
