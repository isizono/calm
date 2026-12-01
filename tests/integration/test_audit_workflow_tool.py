"""audit_workflow MCPツールと日次ジョブの配線テスト。

検出器の境界や前回比はtests/unit/test_workflow_audit_service.pyが持つ。ここでは
MCPの引数検証を通る呼び出し、session_idの受け渡し、ジョブのCLIと定義の整合を検証する。
"""
import asyncio
import plistlib
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP

from scripts import audit_workflow_daily as daily
from src.db import get_connection
from src.main import mcp
from src.services import workflow_audit_service as wa
from src.services.activity_service import add_activity, update_activity

REPO_ROOT = Path(__file__).resolve().parents[2]
OPS_DIR = REPO_ROOT / "ops" / "workflow-audit"


@pytest.fixture(autouse=True)
def _isolate(disable_embedding, tmp_path, monkeypatch):
    log = tmp_path / "preblock_hook.jsonl"
    log.write_text("", encoding="utf-8")
    monkeypatch.setattr(wa, "PREBLOCK_LOG_PATH", log)


def _call(arguments: dict) -> dict:
    async def run():
        async with Client(mcp) as client:
            return (await client.call_tool("audit_workflow", arguments)).structured_content

    return asyncio.run(run())


def _stale_activity() -> None:
    activity_id = add_activity(title="停滞", description="d", tags=["domain:test"], check_in=False)["activity_id"]
    update_activity(activity_id, status="in_progress")
    conn = get_connection()
    try:
        conn.execute("UPDATE activities SET updated_at = datetime('now', '-10 days') WHERE id = ?", (activity_id,))
        conn.commit()
    finally:
        conn.close()


def _material_count() -> int:
    conn = get_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM materials").fetchone()[0]
    finally:
        conn.close()


def test_tool_defaults_to_read_only(temp_db):
    _stale_activity()

    result = _call({})

    assert [f["detector"] for f in result["findings"]] == ["stale_in_progress"]
    assert "recorded" not in result
    assert _material_count() == 0


def test_tool_passes_days_detectors_and_record(temp_db):
    _stale_activity()

    result = _call({"days": 30, "detectors": ["stale_in_progress"], "record": True})

    assert result["window"]["days"] == 30
    assert result["findings"] == []
    assert result["skipped"] == []
    assert _material_count() == 1


def test_tool_surfaces_validation_error(temp_db):
    assert _call({"detectors": ["typo"]})["error"]["code"] == "INVALID_PARAMETER"


class TestDailyJob:
    def test_prints_summary_without_record_titles_and_writes_nothing_by_default(self, temp_db, capsys):
        _stale_activity()

        assert daily.main([], target=mcp) == 0

        out = capsys.readouterr().out
        assert "[low] stale_in_progress 1件 (前回なし)" in out
        assert "停滞" not in out.replace("停滞とみなす", "")
        assert _material_count() == 0

    def test_record_flag_saves_the_result(self, temp_db, capsys):
        assert daily.main(["--record"], target=mcp) == 0

        assert "記録した（signal 0件）" in capsys.readouterr().out
        assert _material_count() == 1

    def test_partial_save_is_reported_as_failure_not_success(self, temp_db, capsys):
        """資材は残ったがsignalに積めなかったとき、ログだけ見ても失敗と分かる。"""
        assert daily.main(["--record"], target=mcp) == 0
        capsys.readouterr()
        _stale_activity()
        conn = get_connection()
        try:
            conn.execute("CREATE TRIGGER reject BEFORE INSERT ON signal_events BEGIN SELECT RAISE(ABORT, 'rejected'); END")
            conn.commit()
        finally:
            conn.close()

        assert daily.main(["--record"], target=mcp) == 1

        captured = capsys.readouterr()
        assert "記録した" not in captured.out
        assert "rejected" in captured.err
        assert _material_count() == 2

    def test_tool_error_is_exit_code_1(self, temp_db, capsys):
        assert daily.main(["--days", "0"], target=mcp) == 1
        assert "INVALID_PARAMETER" in capsys.readouterr().err

    def test_old_server_without_the_tool_is_exit_code_2(self, capsys):
        assert daily.main([], target=FastMCP("old")) == 2
        assert "audit_workflow が無い" in capsys.readouterr().err

    def test_unreachable_server_is_exit_code_2_and_creates_no_db(self, tmp_path, monkeypatch, capsys):
        db = tmp_path / "none.db"
        monkeypatch.setenv("CALM_DB_PATH", str(db))

        assert daily.main(["--record", "--url", "http://127.0.0.1:1/mcp"]) == 2

        assert capsys.readouterr().err.startswith("audit_workflow を呼べなかった")
        assert not db.exists()


class TestJobDefinitions:
    """定義の雛形が、実在するスクリプトと受け付ける引数を指していること。"""

    def _assert_runs_the_script(self, argv: list[str]) -> None:
        assert argv[0] == "@CALM_ROOT@/.venv/bin/python"
        assert (REPO_ROOT / argv[1].removeprefix("@CALM_ROOT@/")).resolve() == Path(daily.__file__).resolve()
        assert daily.parse_args(argv[2:]).record is True

    def test_launchd_plist(self):
        plist = plistlib.loads((OPS_DIR / "com.calm.workflow-audit.plist").read_bytes())

        self._assert_runs_the_script(plist["ProgramArguments"])

    def test_systemd_service(self):
        unit = (OPS_DIR / "calm-workflow-audit.service").read_text(encoding="utf-8")
        (exec_start,) = [line for line in unit.splitlines() if line.startswith("ExecStart=")]

        self._assert_runs_the_script(exec_start.removeprefix("ExecStart=").split())
