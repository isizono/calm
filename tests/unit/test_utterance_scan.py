import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.utterance_scan import (  # noqa: E402
    iter_delivered,
    iter_history_utterances,
    iter_transcript_utterances,
    main,
    match_utterances,
)


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")


def _user(uuid: str, content, parent: str | None = None, **extra) -> dict:
    return {"type": "user", "uuid": uuid, "parentUuid": parent, "message": {"content": content}, **extra}


def _projects(tmp_path: Path) -> Path:
    root = tmp_path / "projects"
    _write_jsonl(root / "proj" / "s1.jsonl", [
        _user("u1", "これがそろそろ出るから"),
        _user("u2", [{"type": "tool_result", "content": "これがそろそろ出る"}], "u1"),
        _user("u3", "Stop hook feedback: これがそろそろ出る", "u2", isMeta=True),
        _user("u4", "Another Claude session sent a message: これがそろそろ出る", "u3"),
        {"type": "attachment", "uuid": "a1", "parentUuid": "u4",
         "attachment": {"type": "queued_command", "prompt": "割り込み: これが寝るね"}},
        _user("u5", [{"type": "text", "text": "画像つきで結論的に"}, {"type": "image"}], "a1"),
        {"type": "attachment", "uuid": "h1", "parentUuid": "u5",
         "attachment": {"type": "hook_additional_context", "hookEvent": "UserPromptSubmit",
                        "content": ["<system-reminder>過去の躓きから学んだ注意点:\n- 結論的の対応(1回目)</system-reminder>"]}},
    ])
    _write_jsonl(root / "proj" / "s2.jsonl", [_user("v1", "これがそろそろ出るから")])
    _write_jsonl(root / "proj" / "s1" / "subagents" / "x.jsonl", [_user("w1", "これが戻る")])
    return root


def test_transcript_utterances_keep_only_human_turns_deduped(tmp_path):
    texts = [t for _, _, t in iter_transcript_utterances(_projects(tmp_path))]
    assert texts == ["これがそろそろ出るから", "割り込み: これが寝るね", "画像つきで結論的に"]


def test_transcript_utterances_skip_non_object_lines_and_null_fields(tmp_path):
    """オブジェクトでない行や message / attachment が null の行で走査全体を止めず、読み飛ばす。"""
    root = tmp_path / "projects"
    path = root / "proj" / "s.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        "\n".join([
            "123",
            "[]",
            json.dumps({"type": "user", "message": None}),
            json.dumps({"type": "attachment", "attachment": None}),
            json.dumps(_user("u1", "こんにちは"), ensure_ascii=False),
        ]),
        encoding="utf-8",
    )
    assert [t for _, _, t in iter_transcript_utterances(root)] == ["こんにちは"]
    assert list(iter_delivered(root, "何か")) == []


def test_match_uses_hook_regex_semantics(tmp_path):
    hits = match_utterances("これが(そろそろ)?(出る|寝る)", iter_transcript_utterances(_projects(tmp_path)))
    assert [t for _, _, t in hits] == ["これがそろそろ出るから", "割り込み: これが寝るね"]


def test_delivered_walks_parents_to_human_utterance(tmp_path):
    rows = list(iter_delivered(_projects(tmp_path), "結論的の対応"))
    assert [t for _, _, t in rows] == ["画像つきで結論的に"]
    assert list(iter_delivered(_projects(tmp_path), "別の本文")) == []


def test_history_skips_nonhuman_and_duplicates(tmp_path):
    path = tmp_path / "history.jsonl"
    _write_jsonl(path, [
        {"display": "花火みたいな花", "timestamp": 1, "project": "p"},
        {"display": "花火みたいな花", "timestamp": 2, "project": "p"},
        {"display": "<task-notification>花火みたいな花", "timestamp": 3, "project": "p"},
    ])
    assert [t for _, _, t in iter_history_utterances(path)] == ["花火みたいな花"]


def _delivery(uuid: str, parent: str, body: str) -> dict:
    return {"type": "attachment", "uuid": uuid, "parentUuid": parent,
            "attachment": {"type": "hook_additional_context", "hookEvent": "UserPromptSubmit",
                           "content": [f"<system-reminder>- {body}(1回目)</system-reminder>"]}}


def test_delivered_counts_copied_delivery_once_but_keeps_distinct_ones(tmp_path):
    root = tmp_path / "projects"
    original = [_user("u1", "結論的に"), _delivery("h1", "u1", "結論的の対応")]
    _write_jsonl(root / "proj" / "s1.jsonl", original)
    _write_jsonl(root / "proj" / "s2.jsonl", [
        *original, _user("u2", "結論的に", "h1"), _delivery("h2", "u2", "結論的の対応"),
    ])
    rows = list(iter_delivered(root, "結論的の対応"))
    assert [(src, t) for _, src, t in rows] == [("proj/s1", "結論的に"), ("proj/s2", "結論的に")]


def test_match_rejects_invalid_regex_before_scanning(tmp_path, capsys):
    with pytest.raises(SystemExit) as e:
        main(["--projects", str(_projects(tmp_path)), "match", "これが("])
    assert "これが(" in str(e.value.code)
    out, err = capsys.readouterr()
    assert (out, err) == ("", "")


def _delivered_exit(tmp_path: Path, monkeypatch, db: Path) -> str:
    monkeypatch.setenv("CALM_DB_PATH", str(db))
    with pytest.raises(SystemExit) as e:
        main(["--projects", str(_projects(tmp_path)), "delivered", "vocab-x"])
    return str(e.value.code)


def test_delivered_without_db_file_exits_and_creates_nothing(tmp_path, monkeypatch):
    db = tmp_path / "db" / "missing.db"
    db.parent.mkdir()
    assert str(db) in _delivered_exit(tmp_path, monkeypatch, db)
    assert list(db.parent.iterdir()) == []


def test_delivered_without_entries_table_exits(tmp_path, monkeypatch):
    db = tmp_path / "other.db"
    sqlite3.connect(db).close()
    assert str(db) in _delivered_exit(tmp_path, monkeypatch, db)


def _entries_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE feedback_entries (name TEXT, body TEXT, deleted_at TEXT)")
    conn.execute("INSERT INTO feedback_entries VALUES ('vocab-k', '結論的の対応', NULL)")
    conn.commit()
    conn.close()
    return path


def test_delivered_unknown_entry_exits(tmp_path, monkeypatch):
    assert "vocab-x" in _delivered_exit(tmp_path, monkeypatch, _entries_db(tmp_path / "e.db"))


def test_delivered_resolves_entry_body_from_db(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CALM_DB_PATH", str(_entries_db(tmp_path / "e.db")))
    main(["--projects", str(_projects(tmp_path)), "delivered", "vocab-k"])
    assert "画像つきで結論的に" in capsys.readouterr().out
