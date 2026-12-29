"""目印（セッションが今触っているもの）をlauncherからサーバーへ送るヘッダーの形と、送ってよい値の判定。

launcher（送る側）とサーバー（受ける側）の両方が使う。サーバーは届いた値を
信用せず、同じ判定でもう一度ふるいにかける。標準ライブラリだけで書く
（launcherの起動を重くしないため）。

ヘッダーの値は、JSONをUTF-8にしてbase64url（末尾の=を落とす）にしたもの:

    {"v": 1, "harness": "claude_code", "host": "...", "repo": "owner/name",
     "branch": "...", "files": ["src/a.py", ...], "others": [{"repo", "branch", "files"}, ...],
     "cwd_miss": 0}

- repo は origin の owner/name だけ（ローカルのパスは送らない）。取れなければ null
- files はリポジトリからの相対パス（中身は送らない）。秘密らしい名前とロックファイルは除く
- others は、ほかにも書き換えている作業ツリーがあるときの、その分（MAX_OTHERS 件まで）
- cwd_miss は、前にヘッダーを送ってから作業フォルダを読めなかった回数（サーバーが数える）
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Iterable

MARKS_HEADER = "X-Calm-Marks"
MARKS_HEADER_LOWER = MARKS_HEADER.lower()
PROTOCOL_VERSION = 1

# ヘッダーの値の長さの上限（base64url後の文字数）。超えたらサーバーは読まずに捨てる
MAX_HEADER_CHARS = 8192
MAX_FILES = 50
# 1つ目のほかに送る作業ツリーの数
MAX_OTHERS = 4
MAX_PATH_CHARS = 300
MAX_BRANCH_CHARS = 200
MAX_HOST_CHARS = 253
MAX_CWD_MISS = 10_000

# 目印を出さないリポジトリ（owner/nameのカンマ区切り）。既定は空で、全部出す
EXCLUDE_REPOS_ENV = "CALM_SHARED_AWARENESS_EXCLUDE_REPOS"

# パスのどこかにこれを含むファイルは送らない（大文字小文字は区別しない）
_SECRET_FRAGMENTS = (".env", "secret", "credential", ".pem", ".key")

# ロックファイル（ファイル名で一致、大文字小文字は区別しない）。中身の変化が作業の印にならず、
# どの作業でも触るので突き合わせの雑音になる
LOCKFILE_NAMES = frozenset(
    name.lower()
    for name in (
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "bun.lock",
        "bun.lockb",
        "deno.lock",
        "uv.lock",
        "poetry.lock",
        "Pipfile.lock",
        "pdm.lock",
        "conda-lock.yml",
        "Cargo.lock",
        "Gemfile.lock",
        "go.sum",
        "go.work.sum",
        "composer.lock",
        "mix.lock",
        "pubspec.lock",
        "Podfile.lock",
        "Package.resolved",
        "packages.lock.json",
        "gradle.lockfile",
        "flake.lock",
        ".terraform.lock.hcl",
    )
)

_REPO_PART = r"[A-Za-z0-9_.][A-Za-z0-9_.-]{0,99}"
_REPO_RE = re.compile(rf"^{_REPO_PART}/{_REPO_PART}$")
_HARNESS_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
# scp形式（user@host:owner/name）とURL形式（scheme://[cred@]host[:port]/owner/name）
_SCP_REMOTE_RE = re.compile(r"^[\w.-]+@[\w.-]+:(?P<path>[^/].*)$")
_URL_REMOTE_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://(?:[^@/]*@)?[^/]+/(?P<path>.+)$")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


# メールアドレスらしい部分（ブランチ名・パスに混ざっていたら送らない）
_EMAIL_LIKE_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _looks_local_or_personal(value: str) -> bool:
    """ローカルの絶対パス・ホーム起点・Windowsのパス・URL・メールアドレスらしいか。"""
    if value.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", value):
        return True
    return "\\" in value or "://" in value or _EMAIL_LIKE_RE.search(value) is not None


def is_shareable_path(path: object) -> bool:
    """リポジトリからの相対パスとして送ってよいか。

    秘密らしい名前（.env・secret・credential・.pem・.key をパスのどこかに含む）、
    ロックファイル、絶対パス・ホーム起点・親への遡り・URL・メールアドレス・制御文字・
    長すぎるものは送らない。
    """
    if not isinstance(path, str) or not path or len(path) > MAX_PATH_CHARS:
        return False
    if _has_control_chars(path) or _looks_local_or_personal(path):
        return False
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    lowered = path.lower()
    if any(fragment in lowered for fragment in _SECRET_FRAGMENTS):
        return False
    return parts[-1].lower() not in LOCKFILE_NAMES


def filter_paths(paths: Iterable[object]) -> list[str]:
    """送ってよいパスだけを、順番を保って重複なく MAX_FILES 件まで返す。"""
    out: list[str] = []
    seen: set[str] = set()
    for path in paths:
        if len(out) >= MAX_FILES:
            break
        if is_shareable_path(path) and path not in seen:
            seen.add(path)  # type: ignore[arg-type]
            out.append(path)  # type: ignore[arg-type]
    return out


def normalize_repo(value: object) -> str | None:
    """owner/name の形なら（.gitを落として）返す。違えば None。"""
    if not isinstance(value, str):
        return None
    repo = value.strip()
    if repo.endswith(".git"):
        repo = repo[: -len(".git")]
    return repo if _REPO_RE.match(repo) else None


def repo_from_remote_url(url: str | None) -> str | None:
    """git の remote URL から owner/name を取り出す。ローカルのパスの remote は None。

    資格情報（https://user:token@host/...）やホスト名・ポートは捨て、パスの
    最後の2つだけを使う。
    """
    if not url:
        return None
    url = url.strip()
    match = _URL_REMOTE_RE.match(url) or _SCP_REMOTE_RE.match(url)
    if match is None:
        return None
    parts = [p for p in match.group("path").split("/") if p]
    if len(parts) < 2:
        return None
    return normalize_repo(f"{parts[-2]}/{parts[-1]}")


def is_valid_branch(value: object) -> bool:
    """送ってよいブランチ名か（パス・URL・メールアドレスらしいものや空の区切りは送らない）。"""
    if not isinstance(value, str) or not value or len(value) > MAX_BRANCH_CHARS:
        return False
    if _has_control_chars(value) or " " in value or _looks_local_or_personal(value):
        return False
    if any(part in ("", ".", "..") for part in value.split("/")):
        return False
    return value != "HEAD"


def parse_excluded_repos(raw: str | None) -> frozenset[str]:
    """カンマ区切りの owner/name を小文字の集合にする（形の合わないものは捨てる）。"""
    if not raw:
        return frozenset()
    repos = (normalize_repo(part) for part in raw.split(","))
    return frozenset(r.lower() for r in repos if r)


def is_repo_excluded(repo: str | None, excluded: frozenset[str]) -> bool:
    return bool(repo) and repo.lower() in excluded  # type: ignore[union-attr]


def _sanitize_tree(tree: dict) -> dict:
    """作業ツリー1つ分の repo・branch・files を、送ってよい値だけにする。"""
    repo = normalize_repo(tree.get("repo"))
    branch, files = tree.get("branch"), tree.get("files")
    return {
        "repo": repo,
        "branch": branch if repo and is_valid_branch(branch) else None,
        "files": filter_paths(files) if repo and isinstance(files, list) else [],
    }


def trees_of(payload: dict) -> list[dict]:
    """中身にある作業ツリー（{repo, branch, files}）の並び。repoの無いものは除く。"""
    first = {k: payload.get(k) for k in ("repo", "branch", "files")}
    return [t for t in (first, *payload.get("others", [])) if t["repo"]]


def sanitize_payload(payload: object) -> dict | None:
    """届いた（または送る前の）中身を、送ってよい値だけにして返す。形が違えば None。"""
    if not isinstance(payload, dict) or payload.get("v") != PROTOCOL_VERSION:
        return None
    harness = payload.get("harness")
    host = payload.get("host")
    others = payload.get("others")
    trees = [_sanitize_tree(t) for t in others if isinstance(t, dict)] if isinstance(others, list) else []
    cwd_miss = payload.get("cwd_miss", 0)
    if not isinstance(cwd_miss, int) or isinstance(cwd_miss, bool):
        cwd_miss = 0
    return {
        "v": PROTOCOL_VERSION,
        "harness": harness if isinstance(harness, str) and _HARNESS_RE.match(harness) else None,
        "host": host
        if isinstance(host, str) and len(host) <= MAX_HOST_CHARS and _HOST_RE.match(host)
        else None,
        **_sanitize_tree(payload),
        "others": [t for t in trees if t["repo"]][:MAX_OTHERS],
        "cwd_miss": max(0, min(cwd_miss, MAX_CWD_MISS)),
    }


def encode_header(payload: dict) -> str | None:
    """中身をヘッダーの値にする。上限を超えるなら、ファイルの多い作業ツリーから後ろを減らして収める。"""
    body = {**payload, "others": [dict(t) for t in payload.get("others") or []]}
    while True:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        value = base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")
        if len(value) <= MAX_HEADER_CHARS:
            return value
        longest = max((body, *body["others"]), key=lambda t: len(t.get("files") or []))
        files = longest.get("files") or []
        if not files:
            return None
        longest["files"] = files[: len(files) // 2] if len(files) > 8 else files[:-1]


def decode_header(value: str | None) -> dict | None:
    """ヘッダーの値を読み、sanitize_payload を通した中身を返す。壊れた・大きすぎる値は None。"""
    if not value or len(value) > MAX_HEADER_CHARS:
        return None
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        payload = json.loads(raw.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None
    return sanitize_payload(payload)
