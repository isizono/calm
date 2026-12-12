from pathlib import Path

import pytest
from zone_protocol import (
    Answer,
    Document,
    EditRequest,
    Message,
    ProtocolError,
    Question,
    UnsupportedVersion,
    compute_version,
    dumps,
    is_within,
    loads,
    parse,
    parse_publish_list,
    validate_path,
)
from zone_protocol.api import Conflict, ZoneClient, ZoneError, doc_route

VECTORS = Path(__file__).parent / "vectors"


# --- message ---


def test_reads_header_lines_and_body_after_first_blank_line():
    msg = loads("ZONE/1\nKind: document\nTitle: a\n\nline1\n\nline2\n")
    assert msg.get("kind") == "document"
    assert msg.get("TITLE") == "a"
    assert msg.body == "line1\n\nline2\n"


def test_crlf_is_read_and_written_as_lf():
    msg = loads("ZONE/1\r\nKind: document\r\n\r\nbody\r\nnext\r\n")
    assert msg.get("Kind") == "document"
    assert msg.body == "body\nnext\n"
    assert "\r" not in dumps(msg)


def test_minor_version_is_accepted_and_other_major_is_rejected():
    assert loads("ZONE/1.7\nKind: x\n\n").minor == 7
    with pytest.raises(UnsupportedVersion):
        loads("ZONE/2\nKind: x\n\n")


@pytest.mark.parametrize("text", ["", "HTTP/1.1 200\n\n", "Kind: document\n\n"])
def test_missing_or_wrong_status_line_is_an_error(text):
    with pytest.raises(ProtocolError):
        loads(text)


def test_header_line_without_colon_is_an_error():
    with pytest.raises(ProtocolError):
        loads("ZONE/1\nnot a header\n\nbody")


def test_repeated_headers_keep_order_and_unknown_headers_survive_round_trip():
    text = "ZONE/1\nKind: document\nX-New: 1\nTags: a\nTags: b, c\n\nbody"
    msg = loads(text)
    assert msg.get_all("tags") == ["a", "b, c"]
    assert loads(dumps(msg)).get("x-new") == "1"


def test_no_blank_line_means_empty_body():
    assert loads("ZONE/1\nKind: question\n").body == ""


def test_bom_is_ignored():
    assert loads("﻿ZONE/1\nKind: a\n\nb").get("Kind") == "a"


def test_values_with_newlines_cannot_be_written():
    msg = Message()
    with pytest.raises(ProtocolError):
        msg.set("Title", "a\nb")
    msg.headers.append(("Title", "x\ny"))
    with pytest.raises(ProtocolError):
        dumps(msg)


def test_set_replaces_all_lines_with_that_name_in_first_position():
    msg = loads("ZONE/1\nA: 1\nB: 2\na: 3\n\n")
    msg.set("a", "9")
    assert msg.headers == [("A", "9"), ("B", "2")]


# --- kinds ---


def test_document_vector_reads_and_keeps_unknown_header():
    doc = parse((VECTORS / "document.zone").read_text(encoding="utf-8"))
    assert isinstance(doc, Document)
    assert (doc.space, doc.path, doc.title) == ("team", "designs/zone.md", "zoneの設計")
    assert doc.tags == ["zone", "design"]
    assert doc.source == "calm:material:1615"
    assert ("X-Future-Header", "古い読み手はこの行を読み飛ばす") in doc.extra
    again = parse(doc.dumps())
    assert again == doc


def test_version_depends_only_on_title_and_body():
    a = Document(space="s", path="p.md", title="t", body="x\r\ny", source="one", tags=["a"])
    b = Document(space="s", path="p.md", title="t", body="x\ny", source="two", editor="e")
    assert a.version == b.version == compute_version("t", "x\ny")
    assert a.version != Document(space="s", path="p.md", title="t2", body="x\ny").version
    assert a.version.startswith("sha256:")


def test_document_with_wrong_version_is_rejected():
    text = Document(space="s", path="p.md", body="x").dumps().replace("\n\nx", "\n\ny")
    with pytest.raises(ProtocolError):
        parse(text)


@pytest.mark.parametrize("bad", ["", "/a", "a/", "a//b", "a/../b", ".", "a\\b", "a\nb"])
def test_bad_paths_are_rejected(bad):
    with pytest.raises(ProtocolError):
        validate_path(bad)


def test_is_within_follows_folder_boundaries():
    assert is_within("a/b/c.md", "a/b")
    assert is_within("a/b", "a/b")
    assert not is_within("a/bc/d.md", "a/b")
    assert is_within("x", "")


def test_question_answer_and_edit_request_round_trip():
    q = Question(space="team", path="designs", body="ヘッダーの区切りは？", tags=["zone"])
    assert parse(q.dumps()) == q
    a = Answer(in_reply_to="q1", body="空行です")
    assert parse(a.dumps()) == a
    e = parse((VECTORS / "edit-request.zone").read_text(encoding="utf-8"))
    assert isinstance(e, EditRequest)
    assert e.base_version.startswith("sha256:0000")
    assert parse(e.dumps()) == e


def test_question_without_body_and_answer_without_reply_target_are_rejected():
    with pytest.raises(ProtocolError):
        parse("ZONE/1\nKind: question\nSpace: s\n\n  \n")
    with pytest.raises(ProtocolError):
        parse("ZONE/1\nKind: answer\n\nbody")


def test_unknown_kind_is_an_error_for_parse():
    with pytest.raises(ProtocolError):
        parse("ZONE/1\nKind: poll\n\nx")


# --- publish list ---


def test_publish_list_reads_sources_targets_and_default_space():
    pl = parse_publish_list(
        """
        # 載せていいもの
        space: team
        calm:material:1615   designs/zone-call.md   # 通話メモ
        file:handbook/onboarding.md
        calm:decision:4855   other:designs/header.md
        ftp:whatever  x.md
        """
    )
    assert [(e.source, e.target) for e in pl.entries] == [
        ("calm:material:1615", "team:designs/zone-call.md"),
        ("file:handbook/onboarding.md", "team:handbook/onboarding.md"),
        ("calm:decision:4855", "other:designs/header.md"),
    ]
    assert pl.entries[0].calm_ref() == ("material", 1615)
    assert len(pl.warnings) == 1


@pytest.mark.parametrize(
    "text",
    [
        "calm:material:1 a.md",  # スペースが決まっていない
        "space: t\ncalm:material:1\n",  # calm には載せ先が要る
        "space: t\ncalm:habit:1 a.md",  # 決めていない種類
        "space: t\ncalm:material:1 a.md\nfile:a.md",  # 載せ先が重なる
        "space: t\ncalm:material:1 a.md extra",  # 列が多い
        "space: T\n",  # スペース名の形
    ],
)
def test_publish_list_errors(text):
    with pytest.raises(ProtocolError):
        parse_publish_list(text)


# --- api client ---


def test_client_sends_zone_text_with_token_and_maps_409_to_conflict():
    calls = []

    def transport(method, url, headers, body):
        calls.append((method, url, headers, body))
        if method == "POST":
            return 409, {}, b'{"error": {"code": "VERSION_CONFLICT", "message": "stale"}}'
        doc = Document.from_message(loads(body))
        doc.editor = "me@example.com"
        return 200, {"Content-Type": "text/zone"}, doc.dumps().encode()

    client = ZoneClient("https://zone.example/", "tok", transport=transport)
    out = client.put_document(Document(space="team", path="a b/c.md", body="x"))
    assert out.editor == "me@example.com"
    method, url, headers, _ = calls[0]
    assert (method, url) == ("PUT", "https://zone.example/v1/spaces/team/docs/a%20b/c.md")
    assert headers["Authorization"] == "Bearer tok"
    assert headers["Content-Type"].startswith("text/zone")
    with pytest.raises(Conflict) as ei:
        client.request_edit(EditRequest(space="team", path="c.md", base_version="sha256:1", body="y"))
    assert ei.value.code == "VERSION_CONFLICT"


def test_client_raises_zone_error_with_raw_text_when_body_is_not_json():
    client = ZoneClient("http://z", None, transport=lambda *a: (500, {}, b"boom"))
    with pytest.raises(ZoneError) as ei:
        client.me()
    assert ei.value.status == 500 and "boom" in ei.value.message


def test_doc_route_validates():
    with pytest.raises(ProtocolError):
        doc_route("Team", "a.md")


def test_version_survives_a_round_trip_with_odd_whitespace():
    from zone_protocol import Document, loads

    for title, body in [("Title ", "a\n"), (" 題", "a\r\r\nb\rc\r\n")]:
        doc = Document(space="team", path="a.md", title=title, body=body)
        back = Document.from_message(loads(doc.dumps()))  # verify=True: 版が合わなければ例外
        assert back.version == doc.version
