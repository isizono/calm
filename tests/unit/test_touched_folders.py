"""書き換えた作業ツリーの控え（hooks/touched_folders.py）のテスト。

書き換えの呼び出しだけが、そのファイルのあるgitの作業ツリーを控えること、読む呼び出し・gitの外は
控えないこと、launcherが読む側（read）に新しい順で渡ることを、hookの入力の形で確かめる。
"""
import io
import json

import pytest

from hooks import stop_notice_hook, touched_folders
from hooks.hook_state import HookState


@pytest.fixture
def trees(tmp_path, monkeypatch):
    """home（gitの外）の下に、リポジトリ main と、その作業ツリー main/.trees/x、別のリポジトリ other。"""
    monkeypatch.setenv("HOOK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(HookState, "BASE_DIR", tmp_path / "state")
    home = tmp_path / "home"
    (home / "main" / ".git").mkdir(parents=True)
    (home / "main" / ".trees" / "x" / "src").mkdir(parents=True)
    (home / "main" / ".trees" / "x" / ".git").write_text("gitdir: elsewhere")
    (home / "other" / ".git").mkdir(parents=True)
    return home


def _call(tool: str, tool_input: dict, cwd) -> dict:
    return {"session_id": "conv", "tool_name": tool, "tool_input": tool_input, "cwd": str(cwd)}


class TestFoldersOf:
    def test_edit_names_the_worktree_that_holds_the_file(self, trees):
        x = trees / "main" / ".trees" / "x"
        for path in (x / "src" / "a.py", x / "not" / "yet" / "there.py"):
            assert touched_folders.folders_of(_call("Write", {"file_path": str(path)}, trees)) == [str(x)]
        assert touched_folders.folders_of(_call("Edit", {"file_path": str(trees / "memo.md")}, trees)) == []

    @pytest.mark.parametrize("command, expected", [
        ("cd main/.trees/x && git commit -qm x", ["main/.trees/x"]),
        ("git -C '{home}/other' add -A", ["other"]),
        ("cd {home}/main; sed -i s/a/b/ f.py\ncd ../other && git add f", ["main"]),
        ("cd $DIR && git add .", []),
        ("cd main && git status && cat a.py", []),
        ("git -C main log --oneline", []),
    ])
    def test_shell_commands_that_write(self, trees, command, expected):
        folders = touched_folders.folders_of(_call("Bash", {"command": command.replace("{home}", str(trees))}, trees))
        assert folders == [str(trees / e) for e in expected]

    def test_codex_patch_names_every_file_it_touches(self, trees):
        patch = (
            "*** Begin Patch\n*** Update File: main/.trees/x/src/a.py\n@@\n-a\n+b\n"
            f"*** Add File: {trees}/other/b.py\n+x\n*** End Patch"
        )
        assert touched_folders.folders_of(_call("apply_patch", {"command": patch}, trees)) == [
            str(trees / "main" / ".trees" / "x"), str(trees / "other"),
        ]

    def test_reading_is_not_touching(self, trees):
        read = _call("Read", {"file_path": str(trees / "main" / "a.py")}, trees / "main")
        assert touched_folders.folders_of(read) == []


class TestNoteAndRead:
    def test_latest_first_and_old_ones_are_forgotten(self, trees, monkeypatch):
        clock = [1_000_000.0]
        monkeypatch.setattr(touched_folders.time, "time", lambda: clock[0])
        touched_folders.note(_call("Edit", {"file_path": str(trees / "main" / "a.py")}, trees))
        clock[0] += 3600
        touched_folders.note(_call("Edit", {"file_path": str(trees / "other" / "b.py")}, trees))
        assert touched_folders.read("conv") == [str(trees / "other"), str(trees / "main")]
        clock[0] += touched_folders.KEEP_SEC - 1800
        assert touched_folders.read("conv") == [str(trees / "other")]
        assert touched_folders.read("another") == []

    def test_kept_when_the_conversation_is_compacted_or_resumed(self, trees):
        for source in ("compact", "resume"):
            touched_folders.note(_call("Edit", {"file_path": str(trees / "main" / "a.py")}, trees))
            HookState.clear_for_source("conv", source)
            assert touched_folders.read("conv") == [str(trees / "main")]

    def test_the_pre_tool_hook_notes_subagent_writes_too(self, trees, temp_db, monkeypatch, capsys):
        data = _call("Edit", {"file_path": str(trees / "main" / "a.py")}, trees) | {"agent_type": "general-purpose"}
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(data)))
        stop_notice_hook.main()
        assert touched_folders.read("conv") == [str(trees / "main")]
