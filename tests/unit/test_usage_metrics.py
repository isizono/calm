"""scripts/usage_metrics.py の単体テスト

実際のtranscriptと同じ行の形(1メッセージが複数行、resume・forkでの行の写し、
サブエージェントの別ファイル、bg・claude -p の印)を作り、集計値と出力ファイルを検証する。
"""
import json
import os
import threading
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hooks.hook_transcript import _CHECKIN_TOOLS
from scripts import usage_metrics as um

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 5, 10, 12, 0, tzinfo=JST)
SID = "aaaaaaaa-1111-2222-3333-444444444444"
SECRET = "秘密の本文"


def _line(kind, uuid, content, *, ts="2026-05-10T01:00:00.000Z", sid=SID, **extra):
    message = {"role": kind, "content": content}
    return {
        "type": kind,
        "uuid": uuid,
        "sessionId": sid,
        "timestamp": ts,
        "isSidechain": False,
        "entrypoint": "cli",
        "cwd": "/somewhere/secret-project",
        "message": message,
        **extra,
    }


def _human(uuid, text=SECRET, **extra):
    return _line("user", uuid, text, turnOrigin="human", origin={"kind": "human"}, **extra)


def _tool(uuid, call_id, name, **extra):
    return _line("assistant", uuid, [{"type": "tool_use", "id": call_id, "name": name, "input": {}}], **extra)


def _write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(
            (r if isinstance(r, str) else json.dumps(r, ensure_ascii=False, separators=(",", ":"))) + "\n"
            for r in rows
        ),
        encoding="utf-8",
    )


@pytest.fixture
def dirs(tmp_path):
    return tmp_path / "projects", tmp_path / "out"


def _run(dirs, *args, now=NOW):
    projects, out = dirs
    return um.main(["--projects-dir", str(projects), "--out-dir", str(out), *args], now=now, tz=JST)


def _rows(dirs, label="local"):
    return um.load_rows(dirs[1] / f"daily-{label}.jsonl")


def test_routes_by_exact_prefix_and_counts_check_in(dirs):
    names = [
        "mcp__plugin_calm_calm__check_in",
        "mcp__plugin_calm_calm__search",
        "mcp__claude_ai_calm__check_in",
        "mcp__calm__add_logs",
        # 似た名前は数えない
        "mcp__claude_ai_calm_xxx__check_in",
        "mcp__plugin_calm_calmer__search",
        "mcp__calm_other__search",
        "Bash",
    ]
    _write(
        dirs[0] / "p" / f"{SID}.jsonl",
        [_human("u0"), *(_tool(f"a{i}", f"t{i}", n) for i, n in enumerate(names))],
    )
    _run(dirs)
    routes = _rows(dirs)["2026-05-10"]["all"]
    assert {k: (v["calls"], v["check_in"], v["sessions"]) for k, v in routes.items()} == {
        "plugin": (2, 1, 1),
        "connector": (1, 1, 1),
        "direct": (1, 0, 1),
    }


def test_split_message_lines_and_forked_files_are_counted_once(dirs):
    history = [
        _human("u1"),
        _tool("a1", "t1", "mcp__calm__search"),
        # 同じtool_useが別の行にもう一度現れる
        _tool("a2", "t1", "mcp__calm__search"),
    ]
    _write(dirs[0] / "p" / f"{SID}.jsonl", history)
    # 写し先は行のsessionIdとpromptIdが書き換わる
    forked = [{**row, "sessionId": "bbbbbbbb-fork", "promptId": "other"} for row in history]
    forked_path = dirs[0] / "p" / "bbbbbbbb-fork.jsonl"
    _write(forked_path, forked)
    os.utime(forked_path, (2_000_000_000, 2_000_000_000))

    _run(dirs)
    row = _rows(dirs)["2026-05-10"]
    assert row["all"]["direct"]["calls"] == 1
    assert row["human_turns"] == 1
    assert row["sessions"] == {"interactive": 1, "noninteractive": 0, "recorder": 0}


def test_only_human_input_counts_as_turn(dirs):
    _write(
        dirs[0] / "p" / f"{SID}.jsonl",
        [
            _human("u1", promptId="same"),
            _human("u2", promptId="same"),  # 同じpromptIdでも別の入力
            _line("user", "u3", "<command-name>/x</command-name>", turnOrigin="human"),
            _line("user", "u4", [{"type": "text", "text": "hi"}], origin={"kind": "human"}),
            _human("u5", "<local-command-stdout>out</local-command-stdout>"),
            _line("user", "u6", [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]),
            _line("user", "u7", "done", turnOrigin="task_notification", origin={"kind": "task-notification"}),
            _line("user", "u8", "peer", turnOrigin="peer", origin={"kind": "peer"}, isMeta=True),
            _line("user", "u9", "skill body", isMeta=True),
        ],
    )
    _run(dirs)
    assert _rows(dirs)["2026-05-10"]["human_turns"] == 4


def test_unattended_sessions_and_subagents_are_separated(dirs):
    project = dirs[0] / "p"
    _write(
        project / f"{SID}.jsonl",
        [
            _human("u1"),
            _tool("a1", "t1", "mcp__calm__check_in"),
            _tool("a2", "t2", "mcp__calm__search"),
        ],
    )
    _write(
        project / SID / "subagents" / "agent-1.jsonl",
        [
            _line("user", "s1", "task", isSidechain=True),
            _tool("s2", "t3", "mcp__plugin_calm_calm__search", isSidechain=True),
        ],
    )
    # bgとclaude -pは起動時の指示に人間の印が付く
    for sid, extra in (("bg-session", {"sessionKind": "bg"}), ("sdk-session", {"entrypoint": "sdk-cli"})):
        _write(
            project / f"{sid}.jsonl",
            [
                _human(f"{sid}-u", sid=sid, **extra),
                _tool(f"{sid}-a", f"{sid}-t", "mcp__plugin_calm_calm__add_logs", sid=sid, **extra),
            ],
        )
    # 人間の入力が無く、呼び出しも無い対話でないセッション
    _write(project / "quiet.jsonl", [_line("user", "q1", "x", sid="quiet", isMeta=True)])
    # 呼び出しの無い対話セッション
    _write(project / "idle.jsonl", [_human("i1", sid="idle")])

    _run(dirs)
    row = _rows(dirs)["2026-05-10"]
    assert row["sessions"] == {"interactive": 2, "noninteractive": 3, "recorder": 0}
    assert row["human_turns"] == 2
    assert row["interactive"]["direct"]["calls"] == 2
    assert row["interactive"]["plugin"]["calls"] == 0
    assert row["all"]["plugin"]["calls"] == 3
    assert row["subagent"]["plugin"]["calls"] == 1
    assert row["interactive_checkin_ratio"] == 0.5
    assert row["interactive_calls_median"] == 1.0


def test_recorder_sessions_are_their_own_kind(dirs):
    project = dirs[0] / "p"
    cwd = "/home/x/.claude/.claude-code-memory/state/recorder_runs/_cwd"
    _write(
        project / "rec.jsonl",
        [
            _human("r1", sid="rec", cwd=cwd),
            # cwdの無い行も同じセッションなら記録役
            {k: v for k, v in _tool("r2", "rt1", "mcp__calm__add_activity", sid="rec").items() if k != "cwd"},
        ],
    )
    _write(
        project / "rec" / "subagents" / "agent-1.jsonl",
        [_tool("r3", "rt2", "mcp__calm__search", sid="rec", isSidechain=True)],
    )
    _write(project / f"{SID}.jsonl", [_human("u1"), _tool("a1", "t1", "mcp__plugin_calm_calm__search")])

    _run(dirs)
    row = _rows(dirs)["2026-05-10"]
    assert row["sessions"] == {"interactive": 1, "noninteractive": 0, "recorder": 1}
    assert row["human_turns"] == 1
    assert row["interactive"]["direct"]["calls"] == 0
    assert row["interactive_checkin_ratio"] == 0.0
    assert row["recorder"]["direct"]["calls"] == 2
    assert row["noninteractive"]["direct"]["calls"] == 0


def test_add_activity_counts_as_check_in_like_the_stop_hook(dirs):
    assert set(um.CHECKIN_TOOLS) == _CHECKIN_TOOLS
    _write(
        dirs[0] / "p" / f"{SID}.jsonl",
        [_human("u1"), _tool("a1", "t1", "mcp__plugin_calm_calm__add_activity")],
    )
    _run(dirs)
    row = _rows(dirs)["2026-05-10"]
    assert row["interactive"]["plugin"]["add_activity"] == 1
    assert row["interactive"]["plugin"]["check_in"] == 0
    assert row["interactive_checkin_ratio"] == 1.0


def test_dates_follow_local_timezone_and_earlier_check_in_carries_over(dirs):
    _write(
        dirs[0] / "p" / f"{SID}.jsonl",
        [
            _human("u1", ts="2026-05-08T14:59:00.000Z"),
            _tool("a1", "t1", "mcp__calm__check_in", ts="2026-05-08T14:59:59.000Z"),
            _tool("a2", "t2", "mcp__calm__search", ts="2026-05-08T15:00:00.000Z"),
        ],
    )
    _run(dirs)
    rows = _rows(dirs)
    assert sorted(rows) == ["2026-05-08", "2026-05-09"]
    assert rows["2026-05-08"]["all"]["direct"]["calls"] == 1
    assert rows["2026-05-09"]["all"]["direct"]["calls"] == 1
    assert rows["2026-05-09"]["sessions"]["interactive"] == 1
    assert rows["2026-05-09"]["interactive_checkin_ratio"] == 1.0


def test_rerun_is_idempotent_and_deleted_transcripts_do_not_shrink_rows(dirs):
    old = dirs[0] / "p" / "old.jsonl"
    _write(old, [_human("o1", ts="2026-05-09T01:00:00.000Z", sid="old"),
                 _tool("o2", "ot", "mcp__calm__search", ts="2026-05-09T01:00:00.000Z", sid="old")])
    kept = dirs[0] / "p" / "kept.jsonl"
    _write(kept, [_human("k1", ts="2026-05-09T02:00:00.000Z", sid="kept")])
    _run(dirs, now=NOW - timedelta(days=1))
    assert _rows(dirs)["2026-05-09"]["partial"] is True

    _run(dirs)
    finalized = (dirs[1] / "daily-local.jsonl").read_text(encoding="utf-8")
    _run(dirs)
    assert (dirs[1] / "daily-local.jsonl").read_text(encoding="utf-8") == finalized

    old.unlink()
    _run(dirs)
    row = _rows(dirs)["2026-05-09"]
    assert row["all"]["direct"]["calls"] == 1
    assert row["sessions"]["interactive"] == 2
    assert row["partial"] is False


def test_default_window_is_30_days_first_then_3_and_fills_missed_days(dirs):
    transcript = dirs[0] / "p" / f"{SID}.jsonl"

    def day(uuid, d):
        return _human(uuid, ts=f"{d}T01:00:00.000Z")

    _write(transcript, [day("u0", "2026-04-10"), day("u1", "2026-04-11")])
    _run(dirs)
    assert sorted(_rows(dirs)) == ["2026-04-11"]  # 今日を含めて30日

    # 10日間実行されなかった後でも、最後の記録日からは埋まる
    _write(transcript, [day("u1", "2026-04-11"), day("u2", "2026-04-15")])
    _run(dirs, now=NOW + timedelta(days=10))
    assert sorted(_rows(dirs)) == ["2026-04-11", "2026-04-15"]


def test_outputs_carry_no_content_or_ids(dirs, capsys):
    _write(
        dirs[0] / "-Users-someone-secret" / f"{SID}.jsonl",
        [_human("u1"), _tool("a1", "toolu_secret", "mcp__calm__search")],
    )
    _run(dirs, "--label", "box")
    output = "".join(p.read_text(encoding="utf-8") for p in dirs[1].iterdir())
    for leaked in (SECRET, SID[:8], "toolu_secret", "secret-project", "someone"):
        assert leaked not in output
    assert sorted(p.name for p in dirs[1].iterdir()) == ["daily-box.jsonl", "summary-box.md"]
    assert SID[:8] not in capsys.readouterr().out

    _run(dirs, "--label", "box", "--per-session")
    printed = capsys.readouterr().out
    assert SID[:8] in printed
    assert SID not in printed


def test_broken_lines_are_counted_and_skipped(dirs):
    _write(
        dirs[0] / "p" / f"{SID}.jsonl",
        [_human("u1"), "{broken", '{"type":"assistant"}', '{"type":"mode"}'],
    )
    _run(dirs)
    row = _rows(dirs)["2026-05-10"]
    assert row["bad_lines"] == 2
    assert row["human_turns"] == 1


def test_remote_log_counts_only_lines_added_after_the_first_run(dirs, tmp_path):
    dirs[0].mkdir()
    log = tmp_path / "remote.log"
    hit = "INFO:mcp.server.lowlevel.server:Processing request of type CallToolRequest\n"
    log.write_text(hit * 5, encoding="utf-8")

    def append(text):
        with log.open("a", encoding="utf-8") as handle:
            handle.write(text)

    def today_count():
        _run(dirs, "--remote-log", str(log))
        row = _rows(dirs).get("2026-05-10")
        return row and row["remote_log_calls"]

    assert today_count() is None
    append(hit + "other\n" + hit + hit.rstrip("\n"))  # 末尾は書きかけ
    assert today_count() == 2
    assert today_count() == 2
    append("\n")
    assert today_count() == 3
    log.write_text(hit, encoding="utf-8")  # 縮んだ
    assert today_count() == 4
    replacement = tmp_path / "new.log"
    replacement.write_text(hit * 20, encoding="utf-8")  # 入れ替わった(前より大きい)
    replacement.replace(log)
    assert today_count() == 24


@pytest.mark.parametrize(
    "broken",
    [b"", b"{", b"\xff", b"[]", b'{"inode": 1}', b'{"inode": 1, "offset": "0"}', b'{"inode": 1, "offset": -1}'],
)
def test_unreadable_remote_state_resets_the_baseline_and_still_writes(dirs, tmp_path, capsys, broken):
    _write(dirs[0] / "p" / f"{SID}.jsonl", [_human("u1")])
    log = tmp_path / "remote.log"
    log.write_text("CallToolRequest\n", encoding="utf-8")
    dirs[1].mkdir()
    state = dirs[1] / "remote-log-state-local.json"
    state.write_bytes(broken)

    assert _run(dirs, "--remote-log", str(log)) == 1
    assert len(capsys.readouterr().err.splitlines()) == 1
    row = _rows(dirs)["2026-05-10"]
    assert (row["human_turns"], row["remote_log_calls"]) == (1, None)
    assert (dirs[1] / "summary-local.md").exists()
    assert json.loads(state.read_text(encoding="utf-8"))["offset"] == log.stat().st_size

    assert _run(dirs, "--remote-log", str(log)) == 0
    assert _rows(dirs)["2026-05-10"]["remote_log_calls"] == 0


@pytest.mark.parametrize("broken", [b'{"date": "2026-05', b"\xff", b"[]", b"{}", b'{"date": "x"}'])
def test_broken_daily_line_stops_without_rewriting_anything(dirs, capsys, broken):
    _write(dirs[0] / "p" / f"{SID}.jsonl", [_human("u1")])
    _run(dirs)
    daily = dirs[1] / "daily-local.jsonl"
    daily.write_bytes(daily.read_bytes() + broken + b"\n")
    before = {p.name: p.read_bytes() for p in dirs[1].iterdir()}
    capsys.readouterr()

    assert _run(dirs) == 1
    assert f"{daily} の2行目" in capsys.readouterr().err
    assert {p.name: p.read_bytes() for p in dirs[1].iterdir()} == before


@pytest.fixture
def calm_server():
    """MCPエンドポイントの代役。応答はSSEで返す。"""
    state = {"title": um.DEFAULT_POST_TITLE, "updates": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "id" not in message:
                self.send_response(202)
                self.end_headers()
                return
            result = {}
            if message["method"] == "tools/call":
                params = message["params"]
                if params["name"] == "get_by_ids":
                    data = {"results": [{"type": "material", "data": {"title": state["title"]}}]}
                else:
                    state["updates"].append(params["arguments"])
                    data = {"material_id": params["arguments"]["material_id"]}
                result = {"content": [{"type": "text", "text": json.dumps(data)}]}
            body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(f"event: message\ndata: {body}\n\n".encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_address[1]}/mcp"
    yield state
    server.shutdown()
    server.server_close()


def test_post_material_overwrites_only_the_expected_title(dirs, calm_server, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    _write(dirs[0] / "p" / f"{SID}.jsonl", [_human("u1")])
    args = ["--post-material", "7", "--calm-url", calm_server["url"]]

    assert _run(dirs, *args) == 0
    summary = (dirs[1] / "summary-local.md").read_text(encoding="utf-8")
    assert calm_server["updates"] == [{"material_id": 7, "content": summary, "mode": "overwrite"}]

    calm_server["title"] = "別の資材"
    assert _run(dirs, *args) == 2
    assert len(calm_server["updates"]) == 1
    assert date.fromisoformat(max(_rows(dirs))) == NOW.date()
