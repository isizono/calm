"""ZONE/1: CALMとzone（チームの公式文書置き場）がやり取りする約束。

- message: 1行目の版・行ヘッダー・md本文の読み書き
- kinds: 文書・質問・答え・編集依頼と、版の計算・パスの規則
- publish_list: 「載せていいもの」の一覧ファイル
- api: zoneサーバーのHTTPの経路とクライアント

権限（誰が読めて誰が書けるか）はこの約束に入れない。判断はzoneサーバーが持つ。
書式と経路の決まりは各モジュールの先頭に書いてある。
"""

from zone_protocol.api import (
    MEDIA_TYPE,
    QUEUE_ALWAYS,
    QUEUE_AUTO,
    QUEUE_NEVER,
    Conflict,
    Hit,
    ZoneClient,
    ZoneError,
)
from zone_protocol.kinds import (
    KIND_ANSWER,
    KIND_DOCUMENT,
    KIND_EDIT_REQUEST,
    KIND_QUESTION,
    STATUS_ANSWERED,
    STATUS_MERGED,
    STATUS_OPEN,
    STATUS_REJECTED,
    Answer,
    Document,
    EditRequest,
    Question,
    compute_version,
    is_within,
    parse,
    validate_path,
    validate_space,
)
from zone_protocol.message import (
    PROTOCOL_MAJOR,
    STATUS_LINE,
    Message,
    ProtocolError,
    UnsupportedVersion,
    check_value,
    dumps,
    loads,
    normalize_newlines,
)
from zone_protocol.publish_list import (
    DEFAULT_FILENAME,
    Entry,
    PublishList,
    parse_publish_list,
)

__all__ = [
    "KIND_ANSWER", "KIND_DOCUMENT", "KIND_EDIT_REQUEST", "KIND_QUESTION",
    "STATUS_ANSWERED", "STATUS_MERGED", "STATUS_OPEN", "STATUS_REJECTED",
    "PROTOCOL_MAJOR", "STATUS_LINE",
    "Answer", "Document", "EditRequest", "Entry", "Message", "ProtocolError", "PublishList",
    "Question", "UnsupportedVersion",
    "check_value", "compute_version", "dumps", "normalize_newlines", "is_within", "loads", "parse", "parse_publish_list",
    "validate_path", "validate_space",
    "DEFAULT_FILENAME", "MEDIA_TYPE", "QUEUE_ALWAYS", "QUEUE_AUTO", "QUEUE_NEVER",
    "Conflict", "Hit", "ZoneClient", "ZoneError",
]
