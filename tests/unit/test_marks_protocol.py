"""目印ヘッダーの形と、送ってよい値の判定（src/infra/marks_protocol.py）のテスト。"""
import base64
import json

import pytest

from src.infra import marks_protocol
from src.infra.marks_protocol import (
    MAX_FILES,
    MAX_HEADER_CHARS,
    decode_header,
    encode_header,
    filter_paths,
    is_shareable_path,
    is_valid_branch,
    parse_excluded_repos,
    repo_from_remote_url,
    sanitize_payload,
)


def _payload(**over):
    base = {
        "v": 1,
        "harness": "claude_code",
        "host": "devbox-1",
        "repo": "isizono/calm",
        "branch": "patrol-quick-probe",
        "files": ["src/work_board/patrol.py"],
        "others": [],
        "cwd_miss": 0,
    }
    base.update(over)
    return base


def _raw_header(obj) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")


class TestShareablePaths:
    @pytest.mark.parametrize(
        "path",
        [
            ".env",
            "config/.env.production",
            "deploy/secrets/app.yaml",
            "src/SecretStore.ts",
            "aws_credentials.json",
            "certs/server.pem",
            "keys/id_rsa.key",
            "package-lock.json",
            "web/yarn.lock",
            "pnpm-lock.yaml",
            "uv.lock",
            "poetry.lock",
            "Cargo.lock",
            "Gemfile.lock",
            "go.sum",
            "composer.lock",
        ],
    )
    def test_secret_looking_names_and_lockfiles_are_not_sent(self, path):
        assert is_shareable_path(path) is False

    @pytest.mark.parametrize(
        "path",
        ["/home/alice/proj/a.py", "~/proj/a.py", "../outside.py", "a/../b.py", "C:/x/a.py",
         "a\\\\b.py", "a//b.py", "https://x.example/a.py", "a\\nb.py", "x" * 301],
    )
    def test_non_relative_or_odd_paths_are_not_sent(self, path):
        assert is_shareable_path(path) is False

    @pytest.mark.parametrize("path", ["alice@example.com/notes.md", "src\\a.py"])
    def test_email_or_backslash_paths_are_not_sent(self, path):
        assert is_shareable_path(path) is False

    def test_ordinary_relative_paths_are_sent(self):
        assert is_shareable_path("src/work_board/patrol.py") is True
        assert is_shareable_path("docs/spec/db-schema.md") is True

    def test_filter_keeps_order_drops_duplicates_and_caps(self):
        paths = ["b.py", ".env", "a.py", "b.py"] + [f"f{i}.py" for i in range(100)]
        out = filter_paths(paths)
        assert out[:3] == ["b.py", "a.py", "f0.py"]
        assert len(out) == MAX_FILES
        assert len(set(out)) == MAX_FILES


class TestBranchNames:
    @pytest.mark.parametrize(
        "branch",
        ["/home/alice/proj", "~/work", "C:/Users/bob", "feature\\x", "https://x.example/b",
         "alice@example.com", "fix/alice@example.com", "a//b", "a/../b", "./x", "HEAD", "", "a b"],
    )
    def test_paths_urls_and_emails_are_not_sent(self, branch):
        # ヘッダーは信用しない: 手元の絶対パスやメールアドレスがブランチ名として載らない
        assert is_valid_branch(branch) is False

    @pytest.mark.parametrize("branch", ["main", "feature/shared-awareness", "release-1.2"])
    def test_ordinary_branches_are_sent(self, branch):
        assert is_valid_branch(branch) is True

    def test_decode_drops_a_personal_branch(self):
        raw = _raw_header(_payload(branch="/home/alice/proj"))
        decoded = decode_header(raw)
        assert decoded is not None and decoded["branch"] is None


class TestRepoNames:
    @pytest.mark.parametrize(
        "url, expected",
        [
            ("git@github.com:isizono/calm.git", "isizono/calm"),
            ("https://github.com/isizono/calm", "isizono/calm"),
            ("https://alice:ghp_tok@github.com/isizono/calm.git", "isizono/calm"),
            ("ssh://git@github.example:2222/team/sub/app.git", "sub/app"),
            ("/srv/git/calm.git", None),
            ("file:///srv/git/calm.git", None),
            ("", None),
            (None, None),
        ],
    )
    def test_repo_from_remote_url(self, url, expected):
        assert repo_from_remote_url(url) == expected

    def test_excluded_repos_are_case_insensitive_and_skip_garbage(self):
        excluded = parse_excluded_repos(" MyOrg/Private-Repo , not-a-repo, other/x.git ,")
        assert excluded == frozenset({"myorg/private-repo", "other/x"})
        assert marks_protocol.is_repo_excluded("myorg/PRIVATE-repo", excluded) is True
        assert marks_protocol.is_repo_excluded("isizono/calm", excluded) is False
        assert parse_excluded_repos(None) == frozenset()


class TestHeaderCodec:
    def test_round_trip(self):
        assert decode_header(encode_header(_payload())) == _payload()

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "not base64 at all !!!",
            _raw_header(["a", "list"]),
            _raw_header({"v": 99, "repo": "isizono/calm"}),
            base64.urlsafe_b64encode(b"\xff\xfe garbage").decode(),
            "A" * (MAX_HEADER_CHARS + 1),
        ],
    )
    def test_broken_or_oversized_headers_are_dropped(self, value):
        assert decode_header(value) is None

    def test_decode_rechecks_untrusted_values(self):
        raw = _raw_header(
            _payload(
                harness="Claude Code; rm -rf",
                host="host with spaces",
                files=[".env", "/etc/passwd", "src/ok.py", 42, "yarn.lock"],
                cwd_miss="many",
            )
        )
        assert decode_header(raw) == _payload(harness=None, host=None, files=["src/ok.py"], cwd_miss=0)

    def test_files_and_branch_are_dropped_without_a_repo(self):
        clean = sanitize_payload(_payload(repo="/home/alice/proj"))
        assert (clean["repo"], clean["branch"], clean["files"]) == (None, None, [])

    def test_other_worktrees_are_rechecked_like_the_first(self):
        others = [
            {"repo": "me/oops", "branch": "~/x", "files": [".env", "b.py"]},
            {"repo": "/home/alice/proj", "branch": "main", "files": ["c.py"]}, "text",
        ]
        clean = decode_header(encode_header(_payload(others=[o for o in others if isinstance(o, dict)])))
        assert clean["others"] == [{"repo": "me/oops", "branch": None, "files": ["b.py"]}]
        assert sanitize_payload(_payload(others=others)) == clean
        assert sanitize_payload(_payload(others="text"))["others"] == []

    def test_encode_trims_the_worktree_with_the_most_files(self):
        many = [f"src/{'d' * 250}/{i}.py" for i in range(MAX_FILES)]
        value = encode_header(_payload(files=["src/a.py"], others=[{"repo": "me/oops", "branch": "b", "files": many}]))
        decoded = decode_header(value)
        assert decoded["files"] == ["src/a.py"]
        assert 0 < len(decoded["others"][0]["files"]) < MAX_FILES

    def test_encode_trims_files_to_fit_the_limit(self):
        files = [f"src/{'d' * 250}/{i}.py" for i in range(MAX_FILES)]
        value = encode_header(_payload(files=files))
        assert value is not None and len(value) <= MAX_HEADER_CHARS
        decoded = decode_header(value)
        assert 0 < len(decoded["files"]) < MAX_FILES
        assert decoded["files"] == files[: len(decoded["files"])]
