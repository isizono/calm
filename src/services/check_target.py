"""待ちの「済んだと分かる確かめ方」の形と、見る対象の読み取り（DBに触らない）。

確かめ方は {"target": 見る対象, "done": 済んだ印}。見た結果は seen に書く。
"""
from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

TARGET_MAX_LEN = 300
DONE_MAX_LEN = 200
SEEN_MAX_LEN = 300

_PULL_URL = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
_URL = re.compile(r"https?://[^\s<>「」『』（）()、。\"'`]+")


def _line(value: object, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    line = " ".join(value.split())
    if len(line) > limit:
        raise ValueError(f"{name} must be at most {limit} characters")
    return line


def parse_check(value: object, name: str = "check", *, extra: tuple[str, ...] = ()) -> dict[str, str]:
    """{"target", "done"} を確かめて返す。extra は一緒に渡してよい別のキー。不正なら ValueError。"""
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object with target and done")
    unknown = sorted(str(k) for k in value if k not in ("target", "done", *extra))
    if unknown:
        raise ValueError(f"{name} has unknown keys: {', '.join(unknown)}")
    return {
        "target": _line(value.get("target"), f"{name}.target", TARGET_MAX_LEN),
        "done": _line(value.get("done"), f"{name}.done", DONE_MAX_LEN),
    }


def parse_seen(value: object, name: str = "seen") -> str:
    return _line(value, name, SEEN_MAX_LEN)


def pull_urls(text: str | None) -> list[str]:
    """文に出てくるGitHubのPRのアドレス。出てきた順で重複なし。"""
    return list(dict.fromkeys(m.group(0) for m in _PULL_URL.finditer(text or "")))


def _is_public_host(host: str) -> bool:
    if not host or host == "localhost" or host.endswith((".local", ".localhost", ".internal")):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host


def visible_from_outside(target: str) -> bool:
    """手元の機械に入らなくても見られる対象か（外に開いたアドレスが書いてあるか）。"""
    for url in _URL.findall(target):
        try:
            if _is_public_host(urlsplit(url).hostname or ""):
                return True
        except ValueError:
            continue
    return False


def exact_marks(target: str) -> list[str]:
    """対象を名指しする字面（PRなら「リポジトリ/pull/番号」と「#番号」、ほかのアドレスはそのもの）。"""
    marks: dict[str, None] = {}
    for m in _PULL_URL.finditer(target):
        marks.setdefault(f"{m.group(2)}/pull/{m.group(3)}", None)
        marks.setdefault(f"#{m.group(3)}", None)
    for url in _URL.findall(target):
        if not _PULL_URL.match(url):
            marks.setdefault(url.rstrip("/.,"), None)
    return list(marks)


def names_mark(text: str, mark: str) -> bool:
    """文が字面を含むか。番号で終わる字面は、続きの数字がある別の番号に当てない。"""
    tail = r"(?!\d)" if mark[-1].isdigit() else ""
    return re.search(re.escape(mark) + tail, text, re.IGNORECASE) is not None
