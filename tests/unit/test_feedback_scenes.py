"""教訓に付ける例と、書いた時に条件を例・過去の会話へ当てる検査のテスト。"""
import json
from pathlib import Path

import pytest

from src.services import feedback_scenes as scenes
from src.services import feedback_service as fs

KILL = {"tool": "Bash", "all": [{"field": "command", "op": "regex", "value": r"\bkill\s+\d+"}]}


def _said(value: str) -> dict:
    return {"tool": None, "all": [{"field": "prompt", "op": "regex", "value": value}]}


MERGE = _said("マージ(して|しといて)")
MERGE_EXAMPLES = {
    "hit": ["このPRマージして", "終わったらマージしといて"],
    "miss": ["マージされた後の話だけど", "マージソートを説明して"],
}


def _write(**overrides) -> dict:
    fields = {
        "name": "merge-check", "action": "create", "body": "マージの前にCIを見る", "strength": "notify",
        "timing": "utterance", "condition": MERGE, "examples": MERGE_EXAMPLES,
    }
    return fs.write_feedback_entry(**{**fields, **overrides})


def _stored() -> list[dict]:
    return fs.get_feedback_entries()["entries"]


class TestWriting:
    def test_examples_are_stored_with_the_lesson(self, temp_db):
        assert _write()["ok"]
        assert _stored()[0]["examples"] == MERGE_EXAMPLES

    @pytest.mark.parametrize("examples", [
        None,
        {"hit": MERGE_EXAMPLES["hit"]},
        {"hit": ["マージして"], "miss": MERGE_EXAMPLES["miss"]},
        {"hit": ["マージして", "マージして"], "miss": MERGE_EXAMPLES["miss"]},
        {"hit": ["マージして", ""], "miss": MERGE_EXAMPLES["miss"]},
        {"hit": ["マージして", "マージして" + "あ" * 500], "miss": MERGE_EXAMPLES["miss"]},
        {"hit": [{"tool": "Bash"}, {"tool": "Read"}], "miss": MERGE_EXAMPLES["miss"]},
        "{",
    ])
    def test_missing_or_malformed_examples_are_rejected(self, temp_db, examples):
        assert _write(examples=examples)["error"]["code"] == "VALIDATION_ERROR"
        assert _stored() == []

    def test_mismatches_are_returned_and_nothing_is_written(self, temp_db):
        result = _write(examples={
            "hit": ["マージして", "取り込んでおいて"],
            "miss": ["マージソートを説明して", "マージしてあったよ"],
        })
        assert result["error"]["code"] == "EXAMPLE_MISMATCH"
        assert [(m["side"], m["example"]) for m in result["error"]["mismatches"]] == [
            ("hit", "取り込んでおいて"), ("miss", "マージしてあったよ"),
        ]
        assert _stored() == []

    def test_a_relayed_turn_is_not_a_hit_because_it_is_never_delivered(self, temp_db):
        result = _write(
            condition=_said("観測"),
            examples={"hit": ["<cross-session-message>観測した", "観測した?"], "miss": ["見た", "聞いた"]},
        )
        assert [m["example"] for m in result["error"]["mismatches"]] == ["<cross-session-message>観測した"]

    def test_a_field_the_hook_never_receives_is_caught(self, temp_db):
        """失敗の本文は error に来るのに output を見ている条件は、一度も届かない。"""
        failures = [{"tool": "Bash", "error": f"Bootstrap failed: 5: {x}"} for x in "ab"]
        others = [{"tool": "Bash", "error": "not found"}, {"tool": "Read", "error": "Bootstrap failed: 5"}]
        condition = {"tool": "Bash", "all": [{"field": "output", "op": "regex", "value": "Bootstrap failed"}]}
        fields = {"timing": "tool_fail", "examples": {"hit": failures, "miss": others}}
        result = _write(condition=condition, **fields)
        assert "'output' が例の場面に無い" in result["error"]["mismatches"][0]["reason"]
        condition["all"][0]["field"] = "error"
        assert _write(condition=condition, **fields)["ok"]

    def test_repo_condition_uses_the_repo_written_in_the_example(self, temp_db):
        condition = {"tool": "Bash", "all": [{"field": "$repo", "op": "regex", "value": "^(?!o/skip$)"}]}
        examples = {
            "hit": [{"tool": "Bash", "repo": "o/a"}, {"tool": "Bash", "repo": "o/b"}],
            "miss": [{"tool": "Bash", "repo": "o/skip"}, {"tool": "Bash", "cwd": str(Path(__file__).parent)}],
        }
        result = _write(strength="block", timing="pre_tool", condition=condition, examples=examples)
        assert result["ok"], result

    def test_unconditional_lesson_needs_no_miss(self, temp_db):
        assert _write(condition={}, examples={"hit": ["a", "b"]})["ok"]
        rejected = _write(name="other", condition={}, examples={"hit": ["a", "b"], "miss": ["c", "d"]})
        assert rejected["error"]["code"] == "EXAMPLE_MISMATCH"

    def test_example_may_be_as_long_as_a_length_condition_needs(self, temp_db):
        condition = {"tool": None, "all": [{"field": "prompt", "op": "len_gt", "value": 2000}]}
        assert _write(condition=condition, examples={"hit": ["あ" * 2001, "い" * 2001], "miss": ["あ", "い"]})["ok"]

    def test_a_regex_that_never_finishes_is_rejected(self, temp_db, monkeypatch):
        monkeypatch.setattr(scenes, "EXAMPLES_TIMEOUT_SEC", 2)
        result = _write(condition=_said("(a+)+$"), examples={"hit": ["a", "aa"], "miss": ["a" * 60 + "b", "c"]})
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert _stored() == []


class TestUpdating:
    def test_new_condition_is_tried_on_the_stored_examples(self, temp_db):
        _write()
        update = {"name": "merge-check", "action": "update", "read_mark": 0}
        rejected = fs.write_feedback_entry(**update, condition=_said("マージ"))
        assert {m["side"] for m in rejected["error"]["mismatches"]} == {"miss"}
        assert _stored()[0]["condition"] == MERGE
        assert fs.write_feedback_entry(**update, condition=_said("マージし"))["ok"]
        assert _stored()[0]["examples"] == MERGE_EXAMPLES

    def test_lesson_without_examples_needs_them_only_when_the_condition_changes(self, temp_db, monkeypatch):
        with monkeypatch.context() as m:
            m.setattr(fs, "_examples_json", lambda *a: None)
            _write()
        update = {"name": "merge-check", "action": "update", "read_mark": 0}
        assert fs.write_feedback_entry(**update, body="直した", condition=MERGE)["ok"]
        rejected = fs.write_feedback_entry(**update, condition=_said("マージし"))
        assert "examples が必要" in rejected["error"]["message"]
        assert fs.write_feedback_entry(**update, condition=_said("マージし"), examples=MERGE_EXAMPLES)["ok"]


def _user(text, at="2026-12-01T00:00:00Z", **extra) -> dict:
    return {"type": "user", "timestamp": at, "message": {"content": text}, **extra}


def _call(call_id: str, command: str, **extra) -> dict:
    block = {"type": "tool_use", "id": call_id, "name": "Bash", "input": {"command": command}}
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": "止めるね"}, block]}, **extra}


def _result(call_id: str, text: str, is_error: bool) -> dict:
    block = {"type": "tool_result", "tool_use_id": call_id, "content": text, "is_error": is_error}
    return _user([block], toolUseResult=text)


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """過去の会話が1つある機械。"""
    rows = [
        _user("マージしといて", "2026-12-02T00:00:00Z"),
        _user("マージソートって何"),
        _user("<task-notification>マージして"),
        _user("マージして", isSidechain=True),
        _call("t1", "kill 123"),
        _result("t1", "No such process", True),
        _call("t2", "ls"),
        _result("t2", "kill 9", False),
    ]
    project = tmp_path / ".claude" / "projects" / "p"
    project.mkdir(parents=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
    (project / "s1.jsonl").write_text(text + "\n{broken\n", encoding="utf-8")
    (project / "s1-resumed.jsonl").write_text(text, encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path


class TestPast:
    @pytest.mark.parametrize(("timing", "condition", "scanned", "samples"), [
        ("utterance", MERGE, 2, ["マージしといて"]),
        ("output", {"tool": None, "all": [{"field": "text", "op": "regex", "value": "止める"}]}, 1, ["止めるね"]),
        ("pre_tool", KILL, 2, ["Bash: kill 123"]),
        ("tool_fail", {"tool": "Bash", "all": [{"field": "error", "op": "regex", "value": "No such"}]}, 1,
         ["No such process"]),
    ])
    def test_counts_each_real_scene_once(self, home, timing, condition, scanned, samples):
        past = scenes.run_scan(condition, timing=timing)
        assert (past["scanned"], past["hits"], past["samples"]) == (scanned, len(samples), samples)

    def test_reads_only_until_the_budget_runs_out(self, home):
        root = home / ".claude" / "projects"
        assert scenes.scan_past(MERGE, timing="utterance", root=root, budget_sec=-1)["scanned"] == 0

    def test_only_a_window_on_this_machine_gets_the_past(self, home, temp_db, monkeypatch):
        assert "past" not in _write()
        monkeypatch.setattr(fs, "get_bridge_session_id", lambda: "from-another-machine")
        assert "past" not in _write(name="remote")
        monkeypatch.setattr(fs, "find_launcher_registration", lambda session_id: {"pid": 1})
        assert _write(name="local")["past"]["hits"] == 1
        body_only = fs.write_feedback_entry(name="local", action="update", body="直した", read_mark=0)
        assert "past" not in body_only

    def test_no_past_conversations_on_this_machine(self, tmp_path, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        assert scenes.run_scan(MERGE, timing="utterance") is None

    @pytest.mark.parametrize(("scanned", "hits", "word"), [
        (19, 0, None), (100, 0, "一度も当たらない"), (100, 10, None), (100, 11, "1割を超えて"),
    ])
    def test_hint_when_too_narrow_or_too_broad(self, scanned, hits, word):
        hint = scenes.past_hint({"scanned": scanned, "hits": hits})
        assert hint is None if word is None else word in hint
