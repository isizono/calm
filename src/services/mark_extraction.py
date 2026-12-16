"""ログの本文とタグから、エラーの指紋と外部リソースの名前を抜く（純粋関数）。

元の文字列は外へ出さない。エラーは数字・16進・UUID・パス・URL・メール・ホスト名・
引用符の中身・長いトークン・パスワードやアカウント名等の値を置き換えてから、照合キー（ハッシュ）と短い表示名にする。
外部リソースは、AWSのARN（アカウント番号を伏せ、種類と名前だけ）、GitHubのissue・PR
（owner/repo#123）、`res:`で始まるタグ。
"""
from __future__ import annotations

import hashlib
import re
from typing import NamedTuple

MAX_ERRORS_PER_TEXT = 5
MAX_RESOURCES_PER_TEXT = 10
MAX_LABEL_CHARS = 120
_MAX_MESSAGE_CHARS = 200
_MAX_RES_TAG_CHARS = 100


class ExtractedMark(NamedTuple):
    kind: str  # 'error' | 'resource'
    fingerprint: str
    label: str


# --- 置き換え（順番に意味がある: 広く飲み込むものから先に） ---
_SECRET_VALUE_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|token|secret|api[_-]?key|access[_-]?key|authorization|bearer|cookie)"
    r"(\s*[:=]\s*|\s+(?:(?:is|was|of)\s+)?)(?:(?:bearer|basic|token)\s+)?(\S+)"
)
# user=alice のような、アカウント名の値（区切りが : か = のときだけ）
_ACCOUNT_VALUE_RE = re.compile(r"(?i)\b(user(?:name)?|login|uid|owner|host(?:name)?)(\s*[:=]\s*)(\S+)")
_URL_RE = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_QUOTED_RES = (
    re.compile(r'"[^"\n]*"'),
    re.compile(r"(?<!\w)'[^'\n]*'(?!\w)"),
    re.compile(r"`[^`\n]*`"),
    re.compile(r"“[^”\n]*”"),
    re.compile(r"‘[^’\n]*’"),
    re.compile(r"「[^」\n]*」"),
)
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\\S*")
# バックスラッシュを含む語（空白で切れたWindowsのパスの残り・UNCパス・ドライブの無いパス）
_BACKSLASH_PATH_RE = re.compile(r"\S*\\\S*")
# ホスト名・ドメイン（db.example.corp のような、点で区切った語。最後は英字2文字以上）
_HOSTNAME_RE = re.compile(r"\b(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z][A-Za-z0-9-]{1,62}\b")
_ABS_PATH_RE = re.compile(r"(?<![\w<>])(?:~|\.{1,2})?/[^\s,;:)\]]+")
_REL_PATH_RE = re.compile(r"\b[\w.-]+(?:/[\w.-]+)+")
_HEX_PREFIXED_RE = re.compile(r"\b0[xX][0-9a-fA-F]+\b")
_HEX_RE = re.compile(r"\b(?=[0-9a-fA-F]*\d)(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{7,}\b")
_TOKEN_RE = re.compile(r"\b(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{16,}\b")
_NUMBER_RE = re.compile(r"\d+(?:[.,:]\d+)*")
_SPACE_RE = re.compile(r"\s+")


def normalize_message(text: str) -> str:
    """エラーの文から秘密・個人情報になりうる値を置き換え、空白を詰めて短く切る。"""
    s = _SECRET_VALUE_RE.sub(lambda m: f"{m.group(1)}=<redacted>", text)
    s = _ACCOUNT_VALUE_RE.sub(lambda m: f"{m.group(1)}=<redacted>", s)
    s = _URL_RE.sub("<url>", s)
    s = _EMAIL_RE.sub("<email>", s)
    for quoted in _QUOTED_RES:
        s = quoted.sub("<str>", s)
    s = _UUID_RE.sub("<uuid>", s)
    s = _WIN_PATH_RE.sub("<path>", s)
    s = _BACKSLASH_PATH_RE.sub("<path>", s)
    s = _ABS_PATH_RE.sub("<path>", s)
    s = _REL_PATH_RE.sub("<path>", s)
    s = _HOSTNAME_RE.sub("<host>", s)
    s = _HEX_PREFIXED_RE.sub("<hex>", s)
    s = _HEX_RE.sub("<hex>", s)
    s = _TOKEN_RE.sub("<tok>", s)
    s = _NUMBER_RE.sub("<n>", s)
    s = _SPACE_RE.sub(" ", s).strip()
    return s[:_MAX_MESSAGE_CHARS].rstrip()


# --- エラー ---
# 例外の型（ドット区切りの修飾は最後だけ使う）と、続く「: 文」
_EXCEPTION_RE = re.compile(
    r"(?<![\w.])(?:[A-Za-z_]\w*\.)*(?P<type>[A-Z]\w*(?:Error|Exception|Fault|Failure))\b"
    r"(?:[ \t]*:[ \t]*(?P<msg>[^\n]*))?"
)
# 行頭の error: / fatal: / panic:（rustcの error[E0308]: も）
_PREFIXED_RE = re.compile(
    r"(?im)^[ \t]*(?P<kw>error|fatal|panic)(?P<code>\[[A-Za-z]*\d+\])?[ \t]*:[ \t]*(?P<msg>\S[^\n]*)$"
)


def _fingerprint(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def _error_mark(head: str, message: str) -> ExtractedMark:
    normalized = normalize_message(message)
    label = f"{head}: {normalized}" if normalized else head
    return ExtractedMark("error", _fingerprint("error", head.lower(), normalized.lower()), label[:MAX_LABEL_CHARS])


def extract_errors(text: str) -> list[ExtractedMark]:
    """本文からエラーの指紋を抜く（重複なく MAX_ERRORS_PER_TEXT 件まで）。"""
    found: dict[str, ExtractedMark] = {}
    for m in _PREFIXED_RE.finditer(text):
        head = f"{m.group('kw').lower()}{m.group('code') or ''}"
        mark = _error_mark(head, m.group("msg"))
        found.setdefault(mark.fingerprint, mark)
    for m in _EXCEPTION_RE.finditer(text):
        mark = _error_mark(m.group("type"), m.group("msg") or "")
        found.setdefault(mark.fingerprint, mark)
    return list(found.values())[:MAX_ERRORS_PER_TEXT]


# --- 外部リソース ---
_ARN_RE = re.compile(
    r"\barn:aws[a-z-]*:(?P<svc>[a-z0-9-]+):[a-z0-9-]*:(?:\d{12}|aws)?:(?P<res>[A-Za-z0-9_+=,.@:/*-]+)"
)
_GITHUB_URL_RE = re.compile(
    r"https?://(?:www\.)?github\.com/(?P<o>[A-Za-z0-9][\w.-]*)/(?P<r>[\w.-]+)/(?:pull|issues)/(?P<n>\d+)"
)
_GITHUB_REF_RE = re.compile(r"(?<![\w/.@-])(?P<o>[A-Za-z0-9][\w.-]*)/(?P<r>[A-Za-z0-9_.][\w.-]*)#(?P<n>\d+)\b")
_ARN_DROP_SEGMENT_RE = re.compile(
    r"^(?:\d+|[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}|(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{8,})$"
)
_MAX_ARN_SEGMENTS = 3


def _arn_resource_name(resource: str) -> str | None:
    """ARNの資源部分から、番号・UUID・ハッシュ・メールらしい区切りを落として先頭の数段だけ残す。"""
    segments = [s for s in re.split(r"[/:]", resource) if s]
    kept = [s for s in segments if not _ARN_DROP_SEGMENT_RE.match(s) and "@" not in s]
    if not kept:
        return None
    return "/".join(kept[:_MAX_ARN_SEGMENTS])


def _github_mark(owner: str, repo: str, number: str) -> ExtractedMark:
    if repo.endswith(".git"):
        repo = repo[:-4]
    ref = f"{owner}/{repo}#{number}"
    return ExtractedMark("resource", f"gh:{ref.lower()}", ref[:MAX_LABEL_CHARS])


def extract_resources(text: str) -> list[ExtractedMark]:
    """本文から外部リソースの名前を抜く（重複なく MAX_RESOURCES_PER_TEXT 件まで）。"""
    found: dict[str, ExtractedMark] = {}
    for m in _ARN_RE.finditer(text):
        name = _arn_resource_name(m.group("res"))
        if name is None:
            continue
        svc = m.group("svc")
        mark = ExtractedMark("resource", f"aws:{svc}:{name}".lower(), f"AWS {svc} {name}"[:MAX_LABEL_CHARS])
        found.setdefault(mark.fingerprint, mark)
    for m in _GITHUB_URL_RE.finditer(text):
        mark = _github_mark(m.group("o"), m.group("r"), m.group("n"))
        found.setdefault(mark.fingerprint, mark)
    for m in _GITHUB_REF_RE.finditer(text):
        mark = _github_mark(m.group("o"), m.group("r"), m.group("n"))
        found.setdefault(mark.fingerprint, mark)
    return list(found.values())[:MAX_RESOURCES_PER_TEXT]


def resource_from_tag(tag: object) -> ExtractedMark | None:
    """`res:` で始まるタグを、そのまま外部リソースの目印にする。

    URL・メール・絶対パス・制御文字を含むもの、長すぎるものは目印にしない。
    """
    if not isinstance(tag, str) or not tag.startswith("res:"):
        return None
    name = tag[len("res:"):].strip()
    if not name or len(name) > _MAX_RES_TAG_CHARS:
        return None
    if "://" in name or _EMAIL_RE.search(name) or name.startswith(("/", "~")) or "\\" in name:
        return None
    if any(ord(ch) < 32 for ch in name):
        return None
    return ExtractedMark("resource", f"res:{name.lower()}", name)


def extract_marks(texts: list[str], tags: list[str]) -> list[ExtractedMark]:
    """ログの本文の並びとタグから、エラーと外部リソースの目印を重複なく返す。"""
    found: dict[tuple[str, str], ExtractedMark] = {}
    for text in texts:
        if not isinstance(text, str) or not text:
            continue
        for mark in (*extract_errors(text), *extract_resources(text)):
            found.setdefault((mark.kind, mark.fingerprint), mark)
    for tag in tags:
        tag_mark = resource_from_tag(tag)
        if tag_mark is not None:
            found.setdefault((tag_mark.kind, tag_mark.fingerprint), tag_mark)
    return list(found.values())
