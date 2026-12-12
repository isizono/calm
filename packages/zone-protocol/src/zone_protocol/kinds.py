"""ZONE/1 で運ぶものの種類: 文書・質問・答え・編集依頼。

どの種類も Kind: 行で見分ける。各種類で意味を決めているヘッダーは下の表のとおりで、
それ以外の行は読み飛ばす（Message には残る）。

| ヘッダー      | document | question | answer | edit-request | 意味 |
|---------------|----------|----------|--------|--------------|------|
| Space         | 必須     | 必須     | -      | 必須         | 持ち主のスペース（人ではない） |
| Path          | 必須     | 任意     | -      | 必須         | スペースの中の場所。閲覧権限はこの階層に沿う |
| Title         | 任意     | -        | -      | 任意         | 見出し |
| Version       | 書く側が計算 | -    | -      | -            | 中身の版（sha256:...） |
| Base-Version  | 任意     | -        | -      | 必須         | どの版に対する変更か。違えば衝突 |
| Source        | 任意     | -        | -      | -            | 出どころ（手元の何から作ったか） |
| Editor        | サーバーが付ける | - | -      | -            | その文書の担当編集者（書く場所の持ち主） |
| Tags          | 任意     | 任意     | -      | -            | カンマ区切り。何行あってもよい |
| Updated       | サーバーが付ける | - | -      | -            | 最後に載った時刻（UTC, ISO 8601） |
| Id            | -        | サーバー | サーバー | サーバー   | サーバーが振る番号 |
| In-Reply-To   | -        | -        | 必須   | -            | どの質問への答えか |
| Asker         | -        | サーバー | -      | -            | 聞いた人 |
| Answered-By   | -        | -        | サーバー | -          | 答えた人 |
| Proposer      | -        | -        | -      | サーバー     | 依頼を出した人 |
| Status        | -        | サーバー | -      | サーバー     | open / answered / merged / rejected |

「サーバー」の欄は、送る側が書いても受け取る側（zoneサーバー）が上書きする。
権限（誰が読めるか・書けるか）はこの約束に入れない。判断はzoneサーバーの仕事。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from zone_protocol.message import (
    Message,
    ProtocolError,
    build,
    loads,
    normalize_newlines,
)

KIND_DOCUMENT = "document"
KIND_QUESTION = "question"
KIND_ANSWER = "answer"
KIND_EDIT_REQUEST = "edit-request"
KINDS = (KIND_DOCUMENT, KIND_QUESTION, KIND_ANSWER, KIND_EDIT_REQUEST)

STATUS_OPEN = "open"
STATUS_ANSWERED = "answered"
STATUS_MERGED = "merged"
STATUS_REJECTED = "rejected"

_SPACE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_BAD_PATH_CHARS = re.compile(r"[\x00-\x1f\x7f\\]")


def validate_space(space: str) -> str:
    """スペース名: 英小文字・数字・ハイフン、先頭は英数字、63字まで。"""
    if not isinstance(space, str) or not _SPACE_RE.match(space):
        raise ProtocolError(f"スペース名の形でない: {space!r}")
    return space


def validate_path(path: str, *, allow_empty: bool = False) -> str:
    """スペースの中の場所。``/`` 区切りの相対パスで、空の段・``.``・``..`` を含まない。

    末尾の ``/`` は付けない（フォルダを指すときも付けない）。allow_empty はスペース全体を
    指すとき（質問の範囲など）に使う。
    """
    if not isinstance(path, str):
        raise ProtocolError(f"パスが文字列でない: {path!r}")
    if path == "":
        if allow_empty:
            return path
        raise ProtocolError("パスが空")
    if len(path.encode("utf-8")) > 1024:
        raise ProtocolError("パスが長すぎる")
    if path.startswith("/") or path.endswith("/"):
        raise ProtocolError(f"パスの先頭・末尾に / は付けない: {path!r}")
    if _BAD_PATH_CHARS.search(path):
        raise ProtocolError(f"パスに使えない文字がある: {path!r}")
    for seg in path.split("/"):
        if seg in ("", ".", ".."):
            raise ProtocolError(f"パスに空の段や . .. は入れられない: {path!r}")
    return path


def is_within(path: str, prefix: str) -> bool:
    """path が prefix（フォルダまたは文書そのもの）の下にあるか。prefix が空ならスペース全体。"""
    if prefix == "":
        return True
    return path == prefix or path.startswith(prefix + "/")


def compute_version(title: str, body: str) -> str:
    """文書の版。見出し（前後の空白を落としたもの）と本文（改行をLFにそろえたもの）だけから決まる。

    出どころ・担当・タグ・時刻は版に入れない。中身が同じなら誰がいつ載せても同じ版になり、
    手元で「変わったら上げ直す」の判定にそのまま使える。
    """
    blob = f"{title.strip()}\n\n{normalize_newlines(body)}".encode()
    return "sha256:" + hashlib.sha256(blob).hexdigest()


def _tags(msg: Message) -> list[str]:
    out: list[str] = []
    for line in msg.get_all("Tags"):
        for t in line.split(","):
            t = t.strip()
            if t and t not in out:
                out.append(t)
    return out


def _require(msg: Message, name: str) -> str:
    value = msg.get(name)
    if value is None or value == "":
        raise ProtocolError(f"{msg.get('Kind')} に {name} が無い")
    return value


def _expect_kind(msg: Message, kind: str) -> None:
    got = msg.get("Kind")
    if got != kind:
        raise ProtocolError(f"Kind が {kind} でない: {got!r}")


@dataclass
class Document:
    space: str
    path: str
    body: str
    title: str = ""
    source: str | None = None
    editor: str | None = None
    tags: list[str] = field(default_factory=list)
    updated: str | None = None
    base_version: str | None = None
    extra: list[tuple[str, str]] = field(default_factory=list)

    @property
    def version(self) -> str:
        return compute_version(self.title, self.body)

    def to_message(self) -> Message:
        msg = build(
            [
                ("Kind", KIND_DOCUMENT),
                ("Space", validate_space(self.space)),
                ("Path", validate_path(self.path)),
                ("Title", self.title or None),
                ("Version", self.version),
                ("Base-Version", self.base_version),
                ("Source", self.source),
                ("Editor", self.editor),
                ("Tags", ", ".join(self.tags) if self.tags else None),
                ("Updated", self.updated),
            ],
            self.body,
        )
        for n, v in self.extra:
            msg.add(n, v)
        return msg

    def dumps(self) -> str:
        return self.to_message().dumps()

    @classmethod
    def from_message(cls, msg: Message, *, verify: bool = True) -> Document:
        """verify=True のとき、Version 行があれば中身と合うかを確かめる（運ぶ途中の欠けを拾う）。"""
        _expect_kind(msg, KIND_DOCUMENT)
        doc = cls(
            space=validate_space(_require(msg, "Space")),
            path=validate_path(_require(msg, "Path")),
            body=msg.body,
            title=msg.get("Title") or "",
            source=msg.get("Source"),
            editor=msg.get("Editor"),
            tags=_tags(msg),
            updated=msg.get("Updated"),
            base_version=msg.get("Base-Version"),
            extra=_extra(msg, _DOCUMENT_HEADERS),
        )
        claimed = msg.get("Version")
        if verify and claimed is not None and claimed != doc.version:
            raise ProtocolError("Version が中身と合わない")
        return doc


@dataclass
class Question:
    space: str
    body: str
    path: str = ""
    tags: list[str] = field(default_factory=list)
    id: str | None = None
    asker: str | None = None
    status: str | None = None
    extra: list[tuple[str, str]] = field(default_factory=list)

    def to_message(self) -> Message:
        msg = build(
            [
                ("Kind", KIND_QUESTION),
                ("Id", self.id),
                ("Space", validate_space(self.space)),
                ("Path", validate_path(self.path, allow_empty=True) or None),
                ("Tags", ", ".join(self.tags) if self.tags else None),
                ("Asker", self.asker),
                ("Status", self.status),
            ],
            self.body,
        )
        for n, v in self.extra:
            msg.add(n, v)
        return msg

    def dumps(self) -> str:
        return self.to_message().dumps()

    @classmethod
    def from_message(cls, msg: Message) -> Question:
        _expect_kind(msg, KIND_QUESTION)
        if not msg.body.strip():
            raise ProtocolError("質問の本文が空")
        return cls(
            space=validate_space(_require(msg, "Space")),
            path=validate_path(msg.get("Path") or "", allow_empty=True),
            body=msg.body,
            tags=_tags(msg),
            id=msg.get("Id"),
            asker=msg.get("Asker"),
            status=msg.get("Status"),
            extra=_extra(msg, _QUESTION_HEADERS),
        )


@dataclass
class Answer:
    in_reply_to: str
    body: str
    id: str | None = None
    answered_by: str | None = None
    extra: list[tuple[str, str]] = field(default_factory=list)

    def to_message(self) -> Message:
        msg = build(
            [
                ("Kind", KIND_ANSWER),
                ("Id", self.id),
                ("In-Reply-To", self.in_reply_to),
                ("Answered-By", self.answered_by),
            ],
            self.body,
        )
        for n, v in self.extra:
            msg.add(n, v)
        return msg

    def dumps(self) -> str:
        return self.to_message().dumps()

    @classmethod
    def from_message(cls, msg: Message) -> Answer:
        _expect_kind(msg, KIND_ANSWER)
        if not msg.body.strip():
            raise ProtocolError("答えの本文が空")
        return cls(
            in_reply_to=_require(msg, "In-Reply-To"),
            body=msg.body,
            id=msg.get("Id"),
            answered_by=msg.get("Answered-By"),
            extra=_extra(msg, _ANSWER_HEADERS),
        )


@dataclass
class EditRequest:
    """文書への変更の依頼。本文は変更後の文書の全文（差分ではない）。

    Base-Version が今の版と違えば、同じ文書が先に変わっているので受け取る側は衝突として
    止める。取り込む（マージする）のは担当編集者の手元で、取り込んだ中身は次の
    上げ直しで載る。
    """

    space: str
    path: str
    base_version: str
    body: str
    title: str = ""
    id: str | None = None
    proposer: str | None = None
    status: str | None = None
    extra: list[tuple[str, str]] = field(default_factory=list)

    @property
    def proposed_version(self) -> str:
        return compute_version(self.title, self.body)

    def to_message(self) -> Message:
        msg = build(
            [
                ("Kind", KIND_EDIT_REQUEST),
                ("Id", self.id),
                ("Space", validate_space(self.space)),
                ("Path", validate_path(self.path)),
                ("Title", self.title or None),
                ("Base-Version", self.base_version),
                ("Proposer", self.proposer),
                ("Status", self.status),
            ],
            self.body,
        )
        for n, v in self.extra:
            msg.add(n, v)
        return msg

    def dumps(self) -> str:
        return self.to_message().dumps()

    @classmethod
    def from_message(cls, msg: Message) -> EditRequest:
        _expect_kind(msg, KIND_EDIT_REQUEST)
        return cls(
            space=validate_space(_require(msg, "Space")),
            path=validate_path(_require(msg, "Path")),
            base_version=_require(msg, "Base-Version"),
            body=msg.body,
            title=msg.get("Title") or "",
            id=msg.get("Id"),
            proposer=msg.get("Proposer"),
            status=msg.get("Status"),
            extra=_extra(msg, _EDIT_REQUEST_HEADERS),
        )


_DOCUMENT_HEADERS = {
    "kind", "space", "path", "title", "version", "base-version", "source", "editor", "tags", "updated",
}
_QUESTION_HEADERS = {"kind", "id", "space", "path", "tags", "asker", "status"}
_ANSWER_HEADERS = {"kind", "id", "in-reply-to", "answered-by"}
_EDIT_REQUEST_HEADERS = {"kind", "id", "space", "path", "title", "base-version", "proposer", "status"}


def _extra(msg: Message, known: set[str]) -> list[tuple[str, str]]:
    return [(n, v) for n, v in msg.headers if n.lower() not in known]


Record = Document | Question | Answer | EditRequest


def parse(data: str | bytes) -> Record:
    """Kind: 行を見て、対応する種類に読み分ける。"""
    msg = loads(data)
    kind = msg.get("Kind")
    if kind == KIND_DOCUMENT:
        return Document.from_message(msg)
    if kind == KIND_QUESTION:
        return Question.from_message(msg)
    if kind == KIND_ANSWER:
        return Answer.from_message(msg)
    if kind == KIND_EDIT_REQUEST:
        return EditRequest.from_message(msg)
    raise ProtocolError(f"知らない Kind: {kind!r}")
