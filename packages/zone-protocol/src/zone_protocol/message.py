"""ZONE/1 のメッセージ: 1行目の版、「名前: 値」の行ヘッダー、空行、md本文。

    ZONE/1
    Kind: document
    Space: team
    Path: designs/zone.md
    Title: zoneの設計

    # zoneの設計
    ...

読み方の規則:
- 改行は LF と CRLF のどちらでも読める。書くときは LF。
- 1行目は ``ZONE/<major>`` か ``ZONE/<major>.<minor>``。major が違えば読まない
  （UnsupportedVersion）。minor は読み飛ばす（後方互換の追加だけを minor で表す）。
- ヘッダー名は英数字とハイフン。大文字小文字は区別しない。
- 同じ名前の行は何度出てもよく、出た順に値の並びになる（HTTP と同じ）。
- 知らない名前の行は読み飛ばす。ただし Message には残し、書き直しても落とさない。
- ヘッダーは最初の空行で終わる。空行が無ければ本文は空。
- 値は1行。改行を含む値は書けない（書く側が拒否する）。値の前後の空白は読むときに落とす。
- 本文の改行は CRLF・単独の CR とも LF にそろえる。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

PROTOCOL_NAME = "ZONE"
PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 0
STATUS_LINE = f"{PROTOCOL_NAME}/{PROTOCOL_MAJOR}"

# ヘッダー部の上限。本文には上限を置かない（置くのは運ぶ側の都合）。
MAX_HEADER_BYTES = 64 * 1024

_STATUS_RE = re.compile(r"^ZONE/(\d+)(?:\.(\d+))?$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")


class ProtocolError(ValueError):
    """ZONE/1 として読めない、または書けないメッセージ。"""


class UnsupportedVersion(ProtocolError):
    """1行目の major が対応していない版。"""


def _canonical(name: str) -> str:
    return "-".join(part[:1].upper() + part[1:].lower() for part in name.split("-"))


@dataclass
class Message:
    """読み取り済みの ZONE/1 メッセージ。

    headers は (名前, 値) の並びで、出た順・出た綴りのまま持つ。引くときは
    大文字小文字を区別しない。
    """

    headers: list[tuple[str, str]] = field(default_factory=list)
    body: str = ""
    minor: int = PROTOCOL_MINOR

    # --- 引く ---

    def get(self, name: str, default: str | None = None) -> str | None:
        key = name.lower()
        for n, v in self.headers:
            if n.lower() == key:
                return v
        return default

    def get_all(self, name: str) -> list[str]:
        key = name.lower()
        return [v for n, v in self.headers if n.lower() == key]

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and self.get(name) is not None

    # --- 書き換える ---

    def set(self, name: str, value: str | None) -> None:
        """同じ名前の行を全部消し、value が None でなければ1行置く（最初の位置を保つ）。"""
        _check_name(name)
        key = name.lower()
        pos = None
        kept: list[tuple[str, str]] = []
        for n, v in self.headers:
            if n.lower() == key:
                if pos is None:
                    pos = len(kept)
                continue
            kept.append((n, v))
        if value is not None:
            _check_value(name, value)
            item = (_canonical(name), value)
            if pos is None:
                kept.append(item)
            else:
                kept.insert(pos, item)
        self.headers = kept

    def add(self, name: str, value: str) -> None:
        _check_name(name)
        _check_value(name, value)
        self.headers.append((_canonical(name), value))

    def remove(self, name: str) -> None:
        self.set(name, None)

    # --- 入出力 ---

    def dumps(self) -> str:
        return dumps(self)


def _check_name(name: str) -> None:
    if not _NAME_RE.match(name):
        raise ProtocolError(f"ヘッダー名に使えない文字がある: {name!r}")


def _check_value(name: str, value: str) -> None:
    if not isinstance(value, str):
        raise ProtocolError(f"{name} の値が文字列でない: {value!r}")
    if "\n" in value or "\r" in value:
        raise ProtocolError(f"{name} の値に改行は入れられない")


def _split_lines(text: str) -> Iterator[str]:
    # str.splitlines は \x1c などでも割るので、LF だけで割って末尾の CR を落とす
    for line in text.split("\n"):
        yield line[:-1] if line.endswith("\r") else line


def loads(data: str | bytes) -> Message:
    """ZONE/1 のテキストを読む。"""
    if isinstance(data, bytes):
        try:
            data = data.decode("utf-8")
        except UnicodeDecodeError as e:
            raise ProtocolError("UTF-8 として読めない") from e
    if data.startswith("﻿"):
        data = data[1:]
    head, sep, rest = _partition_header(data)
    lines = list(_split_lines(head))
    if not lines or not lines[0].strip():
        raise ProtocolError("1行目に約束の版（ZONE/1）が無い")
    m = _STATUS_RE.match(lines[0].strip())
    if not m:
        raise ProtocolError(f"1行目が約束の版の形でない: {lines[0][:40]!r}")
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    if major != PROTOCOL_MAJOR:
        raise UnsupportedVersion(f"ZONE/{major} には対応していない（対応は ZONE/{PROTOCOL_MAJOR}）")
    if len(head.encode("utf-8")) > MAX_HEADER_BYTES:
        raise ProtocolError("ヘッダー部が大きすぎる")
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        name, colon, value = line.partition(":")
        if not colon:
            raise ProtocolError(f"「名前: 値」の形でない行: {line[:40]!r}")
        name = name.strip()
        if not _NAME_RE.match(name):
            raise ProtocolError(f"ヘッダー名に使えない文字がある: {name!r}")
        headers.append((name, value.strip()))
    body = normalize_newlines(rest) if sep else ""
    return Message(headers=headers, body=body, minor=minor)


def normalize_newlines(text: str) -> str:
    """CRLF と単独の CR を LF にそろえる。本文の読み書きと版の計算で同じものを使う。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def check_value(name: str, value: str) -> None:
    """ヘッダーに書ける値か確かめる（改行を含む値は書けない）。"""
    _check_value(name, value)


def _partition_header(data: str) -> tuple[str, bool, str]:
    """ヘッダー部と本文を最初の空行で分ける。(ヘッダー部, 空行があったか, 本文)。"""
    m = re.search(r"\r?\n\r?\n", data)
    if m is None:
        head = data[:-1] if data.endswith("\n") else data
        return head.rstrip("\r"), False, ""
    return data[: m.start()], True, data[m.end() :]


def dumps(msg: Message) -> str:
    """ZONE/1 のテキストに書く（改行は LF）。"""
    out = [STATUS_LINE]
    for name, value in msg.headers:
        _check_name(name)
        _check_value(name, value)
        out.append(f"{name}: {value}")
    body = normalize_newlines(msg.body)
    return "\n".join(out) + "\n\n" + body


def build(headers: Iterable[tuple[str, str | None]], body: str = "") -> Message:
    """値が None の行を飛ばしてメッセージを組む。"""
    msg = Message()
    for name, value in headers:
        if value is not None:
            msg.add(name, value)
    msg.body = body
    return msg
