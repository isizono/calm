"""launcherの目印の集め役（src/infra/workspace_marks.py）のユニットテスト。

git（外部境界）は呼び出しの引数に応じて決まった出力を返す偽物に差し替え、
集めた値と「いつヘッダーを添えるか」の判断を確かめる。実際のgitで集める
ところは tests/e2e/test_workspace_marks_git.py。
"""
import json

from src.infra.cli_session import CLAUDE_SESSIONS_DIR_ENV
from src.infra.marks_protocol import decode_header
from src.infra.workspace_marks import (
    MIN_SEND_INTERVAL_SEC,
    RESEND_INTERVAL_SEC,
    ConversationFolders,
    WorkspaceMarks,
    collect_git_marks,
)
from src.middleware.session_marks_middleware import MIN_APPLY_INTERVAL_SEC


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _fake_git(outputs: dict[tuple[str, ...], str | None]):
    calls = []

    def run(cwd, args):
        calls.append((cwd, tuple(args)))
        return outputs.get(tuple(args))

    run.calls = calls
    return run


_REPO_OUTPUTS = {
    ("rev-parse", "--show-toplevel"): "/home/alice/work/calm\n",
    ("config", "--get", "remote.origin.url"): "git@github.com:isizono/calm.git\n",
    ("rev-parse", "--abbrev-ref", "HEAD"): "shared-awareness\n",
    ("status", "--porcelain=v1", "-z", "--untracked-files=all"):
        " M src/main.py\0?? notes/new.md\0R  src/renamed.py\0src/old.py\0 M .env\0 M uv.lock\0",
    ("rev-parse", "--abbrev-ref", "origin/HEAD"): "origin/main\n",
    ("diff", "--name-only", "-z", "origin/main...HEAD"): "src/main.py\0docs/spec/db-schema.md\0",
}


class TestCollectGitMarks:
    def test_collects_repo_branch_and_changed_files_relative_to_the_root(self):
        git = _fake_git(_REPO_OUTPUTS)
        assert collect_git_marks("/home/alice/work/calm/src", git) == {
            "repo": "isizono/calm",
            "branch": "shared-awareness",
            "files": ["src/main.py", "notes/new.md", "src/renamed.py", "docs/spec/db-schema.md"],
        }
        # 2つ目以降はリポジトリのルートで呼ぶ（パスはルートからの相対になる）
        assert {cwd for cwd, _ in git.calls[1:]} == {"/home/alice/work/calm"}

    def test_falls_back_to_origin_main_and_skips_committed_part_without_base(self):
        outputs = dict(_REPO_OUTPUTS)
        outputs[("rev-parse", "--abbrev-ref", "origin/HEAD")] = None
        outputs[("rev-parse", "--verify", "--quiet", "origin/main")] = "abc\n"
        assert collect_git_marks("/w", _fake_git(outputs))["files"][-1] == "docs/spec/db-schema.md"

        outputs[("rev-parse", "--verify", "--quiet", "origin/main")] = None
        assert "docs/spec/db-schema.md" not in collect_git_marks("/w", _fake_git(outputs))["files"]

    def test_not_a_repo_and_repo_without_origin(self):
        assert collect_git_marks("/tmp", _fake_git({})) is None
        outputs = {("rev-parse", "--show-toplevel"): "/home/alice/scratch\n"}
        assert collect_git_marks("/home/alice/scratch", _fake_git(outputs)) == {
            "repo": None, "branch": None, "files": []
        }

    def test_detached_head_has_no_branch(self):
        outputs = dict(_REPO_OUTPUTS)
        outputs[("rev-parse", "--abbrev-ref", "HEAD")] = "HEAD\n"
        assert collect_git_marks("/w", _fake_git(outputs))["branch"] is None


def _marks(clock, *, cwd="/home/alice/work/calm", pid=4242, outputs=None, excluded=frozenset()):
    return WorkspaceMarks(
        harness=lambda: "claude_code",
        host=lambda: "devbox",
        agent_pid=lambda: pid,
        agent_cwd=lambda p: cwd if p == 4242 else None,
        git=_fake_git(_REPO_OUTPUTS if outputs is None else outputs),
        excluded_repos=lambda: excluded,
        clock=clock,
        background=False,
    )


class TestWhenToSend:
    def test_first_call_sends_then_unchanged_calls_do_not(self):
        clock = _Clock()
        marks = _marks(clock)
        decoded = decode_header(marks.header_for_tool_call())
        assert decoded == {
            "v": 1, "harness": "claude_code", "host": "devbox", "repo": "isizono/calm",
            "branch": "shared-awareness",
            "files": ["src/main.py", "notes/new.md", "src/renamed.py", "docs/spec/db-schema.md"],
            "others": [],
            "cwd_miss": 0,
        }
        clock.now += 30
        assert marks.header_for_tool_call() is None

    def test_changed_workspace_is_sent_on_a_later_call(self):
        clock = _Clock()
        outputs = dict(_REPO_OUTPUTS)
        marks = _marks(clock, outputs=outputs)
        marks.header_for_tool_call()
        outputs[("rev-parse", "--abbrev-ref", "HEAD")] = "feature-x\n"
        clock.now += 5
        # 集め直しは間引くので、間隔の内側ではまだ古い値のまま
        assert marks.header_for_tool_call() is None
        clock.now += 20
        assert decode_header(marks.header_for_tool_call())["branch"] == "feature-x"

    def test_change_right_after_a_send_waits_until_the_server_can_write_it(self):
        clock = _Clock()
        outputs = dict(_REPO_OUTPUTS)
        marks = _marks(clock, outputs=outputs)
        marks.start()
        clock.now += 14
        assert decode_header(marks.header_for_tool_call())["branch"] == "shared-awareness"

        # 集め直しは済んだが、前に送ってから3秒。今送るとサーバーに捨てられる
        outputs[("rev-parse", "--abbrev-ref", "HEAD")] = "feature-x\n"
        clock.now += 3
        assert marks.header_for_tool_call() is None

        clock.now += MIN_SEND_INTERVAL_SEC - 3
        assert decode_header(marks.header_for_tool_call())["branch"] == "feature-x"

    def test_send_interval_is_longer_than_the_servers_write_interval(self):
        assert MIN_SEND_INTERVAL_SEC > MIN_APPLY_INTERVAL_SEC, (
            "サーバーの書く間隔を延ばしたら、launcherの MIN_SEND_INTERVAL_SEC もそれより長くする"
        )

    def test_resends_after_interval_and_after_reconnect(self):
        clock = _Clock()
        marks = _marks(clock)
        marks.header_for_tool_call()
        marks.reset_connection()
        assert marks.header_for_tool_call() is not None
        clock.now += RESEND_INTERVAL_SEC - 1
        assert marks.header_for_tool_call() is None
        clock.now += 1
        assert marks.header_for_tool_call() is not None

    def test_unreadable_cwd_is_counted_and_still_sends_harness_and_host(self):
        clock = _Clock()
        marks = _marks(clock, pid=None)
        first = decode_header(marks.header_for_tool_call())
        assert (first["harness"], first["host"], first["repo"], first["cwd_miss"]) == ("claude_code", "devbox", None, 1)
        clock.now += 30
        second = decode_header(marks.header_for_tool_call())
        assert second["cwd_miss"] == 1  # 送った分は数え直す

    def test_repeated_unreadable_cwd_sends_a_different_header_each_time(self):
        """読めない回が続いてもヘッダーの文字列が毎回変わり、サーバーが同じ中身として捨てない"""
        clock = _Clock()
        marks = _marks(clock, pid=None)
        first = marks.header_for_tool_call()
        clock.now += 30
        second = marks.header_for_tool_call()
        assert first is not None and second is not None
        assert first != second
        # 通算の値はサーバーが中身を整えるときに捨てる
        assert "miss_seq" not in decode_header(second)

    def test_excluded_repo_sends_no_repo_branch_or_files(self):
        clock = _Clock()
        marks = _marks(clock, excluded=frozenset({"isizono/calm"}))
        decoded = decode_header(marks.header_for_tool_call())
        assert (decoded["repo"], decoded["branch"], decoded["files"]) == (None, None, [])


def _git_by_folder(repos: dict[str, tuple[str, str, str]]):
    """フォルダ → (origin の owner/name, ブランチ, 変更中のファイル) を答える偽のgit。ほかはgitの外。"""
    def run(cwd, args):
        if cwd not in repos:
            return None
        name, branch, changed = repos[cwd]
        return {
            ("rev-parse", "--show-toplevel"): f"{cwd}\n",
            ("config", "--get", "remote.origin.url"): f"git@github.com:{name}.git\n",
            ("rev-parse", "--abbrev-ref", "HEAD"): f"{branch}\n",
            ("status", "--porcelain=v1", "-z", "--untracked-files=all"): f" M {changed}\0" if changed else "",
        }.get(tuple(args))

    return run


def _marks_with_conversation(git, conversation, *, cwd="/home/alice", excluded=frozenset()):
    return WorkspaceMarks(
        harness=lambda: "claude_code", host=lambda: "devbox", agent_pid=lambda: 4242,
        agent_cwd=lambda pid: cwd, conversation=conversation, git=git,
        excluded_repos=lambda: excluded, clock=_Clock(), background=False,
    )


class TestConversationFolders:
    def test_window_opened_outside_git_sends_the_worktrees_it_wrote_to(self, tmp_path, monkeypatch):
        monkeypatch.setenv(CLAUDE_SESSIONS_DIR_ENV, str(tmp_path))
        (tmp_path / "4242.json").write_text(json.dumps({"pid": 4242, "sessionId": "conv-1"}))
        asked = []

        def touched(conversation_id):
            asked.append(conversation_id)
            return ["/w/calm-x", "/w/oops"]

        git = _git_by_folder({"/w/calm-x": ("isizono/calm", "x", "src/a.py"), "/w/oops": ("me/oops", "main", "b.py")})
        decoded = decode_header(_marks_with_conversation(git, ConversationFolders(touched)).header_for_tool_call())
        assert asked == ["conv-1"]
        assert (decoded["repo"], decoded["branch"], decoded["files"]) == ("isizono/calm", "x", ["src/a.py"])
        assert decoded["others"] == [{"repo": "me/oops", "branch": "main", "files": ["b.py"]}]
        assert decoded["cwd_miss"] == 0
        assert "/w/" not in json.dumps(decoded)

    def test_own_folder_comes_first_and_excluded_repos_are_dropped(self):
        git = _git_by_folder({
            "/w/calm": ("isizono/calm", "main", ""), "/w/calm-x": ("isizono/calm", "x", "src/a.py"),
            "/w/private": ("me/private", "main", "c.py"),
        })
        conversation = ConversationFolders(lambda _: ["/w/private", "/w/calm", "/w/calm-x"])
        conversation.note_call_meta({"sessionId": "conv-1"})
        marks = _marks_with_conversation(git, conversation, cwd="/w/calm", excluded=frozenset({"me/private"}))
        decoded = decode_header(marks.header_for_tool_call())
        assert decoded["branch"] == "main"
        assert decoded["others"] == [{"repo": "isizono/calm", "branch": "x", "files": ["src/a.py"]}]

    def test_codex_call_metadata_names_the_window_folder_instead_of_the_process_one(self):
        git = _git_by_folder({"/w/app": ("me/app", "main", ""), "/w/calm": ("isizono/calm", "y", "src/z.py")})
        asked = []
        conversation = ConversationFolders(lambda c: asked.append(c) or [])
        marks = _marks_with_conversation(git, conversation, cwd="/w/app")
        marks.note_call_meta({
            "sessionId": "codex-conv", "x-codex-turn-metadata": {"workspaces": {"/w/calm": {"has_changes": True}}},
        })
        decoded = decode_header(marks.header_for_tool_call())
        assert asked == ["codex-conv"]
        assert (decoded["repo"], decoded["branch"], decoded["others"]) == ("isizono/calm", "y", [])

    def test_unreadable_note_still_sends_the_process_folder(self):
        def broken(_):
            raise OSError("denied")

        conversation = ConversationFolders(broken)
        conversation.note_call_meta({"sessionId": "c"})
        git = _git_by_folder({"/w/calm": ("isizono/calm", "main", "")})
        decoded = decode_header(_marks_with_conversation(git, conversation, cwd="/w/calm").header_for_tool_call())
        assert (decoded["repo"], decoded["cwd_miss"]) == ("isizono/calm", 0)

    def test_malformed_metadata_is_ignored(self):
        conversation = ConversationFolders(lambda _: ["/w"])
        for meta in (None, [], {"sessionId": 5}, {"sessionId": "../../x"}, {"x-codex-turn-metadata": "text"},
                     {"x-codex-turn-metadata": {"workspaces": {"relative": {}}}}):
            conversation.note_call_meta(meta)
        assert conversation.folders(None) == []
