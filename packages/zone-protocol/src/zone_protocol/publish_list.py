"""「載せていいもの」の一覧ファイル。

zoneに何を載せるかは、手元のフォルダに置くこの一覧で決める。一覧に入っているものは、
中身が変わるたびに手元の道具（CALM、または md のフォルダを見張る道具）が上げ直す。
一覧から外したものは、次の上げ直しでzoneから下ろす。誰が読めるかはこの一覧ではなく
zoneサーバーのフォルダ権限で決まる。

書式（1行1件）::

    # コメント
    space: team                                 # 以降の行の既定のスペース
    calm:material:1615     designs/zone-call.md
    file:handbook/onboarding.md                  # 載せ先を省くと出どころのパスを使う
    calm:decision:4855     other-space:designs/header.md

- 1列目が出どころ、2列目が載せ先。空白（1つ以上）で区切る。
- 出どころは ``<方式>:<中身>``。方式は ``calm``（``calm:<種類>:<番号>``）と
  ``file``（一覧ファイルのあるフォルダからの相対パス）を決めている。
  知らない方式の行は読み飛ばし、warnings に積む（ほかの道具向けの行を壊さないため）。
- 載せ先は ``<パス>`` か ``<スペース>:<パス>``。スペースを省くと直前の ``space:`` 行。
- ``#`` から行末まではコメント。空行は読み飛ばす。
- 同じ載せ先が2回出たら誤り（どちらが正か決められないため）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from zone_protocol.kinds import validate_path, validate_space
from zone_protocol.message import ProtocolError

DEFAULT_FILENAME = "zone-publish.txt"

CALM_TYPES = ("material", "decision", "topic", "log")

_SOURCE_RE = re.compile(r"^([a-z][a-z0-9+.-]*):(.+)$")
_CALM_RE = re.compile(r"^(material|decision|topic|log):([1-9][0-9]*)$")


@dataclass(frozen=True)
class Entry:
    scheme: str
    ref: str
    space: str
    path: str
    line: int

    @property
    def source(self) -> str:
        return f"{self.scheme}:{self.ref}"

    @property
    def target(self) -> str:
        return f"{self.space}:{self.path}"

    def calm_ref(self) -> tuple[str, int]:
        """``calm:<種類>:<番号>`` を (種類, 番号) にする。"""
        m = _CALM_RE.match(self.ref)
        if self.scheme != "calm" or not m:
            raise ProtocolError(f"CALMの出どころでない: {self.source}")
        return m.group(1), int(m.group(2))


@dataclass
class PublishList:
    entries: list[Entry] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def by_scheme(self, scheme: str) -> list[Entry]:
        return [e for e in self.entries if e.scheme == scheme]


def _strip_comment(line: str) -> str:
    i = line.find("#")
    return (line if i < 0 else line[:i]).strip()


def parse_publish_list(text: str) -> PublishList:
    result = PublishList()
    space: str | None = None
    seen: dict[str, int] = {}
    for lineno, raw in enumerate(text.replace("\r\n", "\n").split("\n"), start=1):
        line = _strip_comment(raw)
        if not line:
            continue
        if line.lower().startswith("space:"):
            space = validate_space(line.split(":", 1)[1].strip())
            continue
        parts = line.split()
        if len(parts) > 2:
            raise ProtocolError(f"{lineno}行目: 列が多すぎる（出どころと載せ先の2列）")
        m = _SOURCE_RE.match(parts[0])
        if not m:
            raise ProtocolError(f"{lineno}行目: 出どころが <方式>:<中身> の形でない: {parts[0]!r}")
        scheme, ref = m.group(1), m.group(2)
        if scheme == "calm":
            if not _CALM_RE.match(ref):
                raise ProtocolError(f"{lineno}行目: calm の出どころは calm:<{'|'.join(CALM_TYPES)}>:<番号>")
            default_path = None
        elif scheme == "file":
            default_path = validate_path(ref)
        else:
            result.warnings.append(f"{lineno}行目: 知らない方式 {scheme} の行を読み飛ばした")
            continue
        target = parts[1] if len(parts) == 2 else default_path
        if target is None:
            raise ProtocolError(f"{lineno}行目: 載せ先が無い")
        if ":" in target:
            tspace, tpath = target.split(":", 1)
            tspace = validate_space(tspace)
        else:
            if space is None:
                raise ProtocolError(f"{lineno}行目: スペースが決まっていない（space: 行か <スペース>:<パス>）")
            tspace, tpath = space, target
        tpath = validate_path(tpath)
        key = f"{tspace}:{tpath}"
        if key in seen:
            raise ProtocolError(f"{lineno}行目: 載せ先 {key} が{seen[key]}行目と重なっている")
        seen[key] = lineno
        result.entries.append(Entry(scheme=scheme, ref=ref, space=tspace, path=tpath, line=lineno))
    return result
