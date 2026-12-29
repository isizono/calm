"""ログの本文とタグからエラーの指紋・外部リソースを抜く（src/services/mark_extraction.py）のテスト。

秘密・個人情報（数字・UUID・パス・URL・メール・引用符の中身・AWSアカウント番号・
トークン）が、照合キーにも表示名にも残らないことを中心に見る。
"""
import pytest

from src.services.mark_extraction import (
    extract_errors,
    extract_marks,
    extract_resources,
    normalize_message,
    resource_from_tag,
)

_SECRETS = [
    "8080",
    "123e4567-e89b-12d3-a456-426614174000",
    "/home/alice",
    "alice",
    "C:\\Users\\bob",
    "https://internal.example.com",
    "bob@example.com",
    "hunter2",
    "ghp_abcdEFGH1234ijklMNOP5678",
    "0xdeadbeef",
    "9f86d081884c7d65",
    "123456789012",
    "s3cr3t-value",
]

_LOG = """\
Traceback (most recent call last):
  File "/home/alice/proj/app.py", line 12, in <module>
ValueError: port could not be cast to integer: '8080x' (got 8080 from 123e4567-e89b-12d3-a456-426614174000)
error[E0308]: mismatched types at C:\\Users\\bob\\proj\\main.rs:10:5
fatal: unable to access 'https://internal.example.com/repo.git/': token=ghp_abcdEFGH1234ijklMNOP5678
botocore.exceptions.ClientError: AccessDenied for bob@example.com password hunter2 at 0xdeadbeef commit 9f86d081884c7d65
see arn:aws:iam::123456789012:role/deploy-role and “s3cr3t-value”
"""


def test_no_secret_survives_in_any_mark():
    marks = extract_marks([_LOG], [])
    assert marks, "the log has errors and resources to extract"
    for mark in marks:
        for secret in _SECRETS:
            assert secret not in mark.label, (secret, mark)
            assert secret.lower() not in mark.fingerprint, (secret, mark)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("port could not be cast to integer: '8080'", "port could not be cast to integer: <str>"),
        ('no such key "user-42"', "no such key <str>"),
        ("timeout after 30.5s on 10.0.0.12:5432", "timeout after <n>s on <n>"),
        ("open /var/lib/app/data.db failed", "open <path> failed"),
        ("cannot read src/app/config.yml", "cannot read <path>"),
        ("GET https://api.example.com/v1/users?id=7 returned 500", "GET <url> returned <n>"),
        ("mail to carol@example.org bounced", "mail to <email> bounced"),
        ("request 123e4567-e89b-12d3-a456-426614174000 lost", "request <uuid> lost"),
        ("segfault at 0x7ffd1234 in libc", "segfault at <hex> in libc"),
        ("Authorization: Bearer abc.def.ghi denied", "Authorization=<redacted> denied"),
        ("can't decode", "can't decode"),
        # 空白を含む Windows パス・UNC パスはまるごと伏せる
        ("open C:\\Users\\John Smith\\proj\\a.db failed", "open <path> <path> failed"),
        ("cannot reach \\\\fileserver\\share\\data", "cannot reach <path>"),
        # 社内のホスト名・「password is X」・ユーザー名の値も残さない
        ("connect to db.acme-internal.corp refused", "connect to <host> refused"),
        ("password is hunter2x", "password=<redacted>"),
        ("login failed for user=alice", "login failed for user=<redacted>"),
    ],
)
def test_normalize_message(raw, expected):
    assert normalize_message(raw) == expected


def test_same_error_with_different_values_shares_a_fingerprint():
    a = extract_errors("ValueError: port could not be cast to integer: '8080'")
    b = extract_errors("  ValueError: port could not be cast to integer: 'abc'\n")
    assert len(a) == 1 and len(b) == 1
    assert a[0].fingerprint == b[0].fingerprint
    assert a[0].label == "ValueError: port could not be cast to integer: <str>"


def test_different_errors_get_different_fingerprints():
    a = extract_errors("KeyError: missing column")
    b = extract_errors("KeyError: missing table")
    assert a[0].fingerprint != b[0].fingerprint


def test_qualified_exception_uses_the_class_name_and_prefixed_lines_keep_their_code():
    marks = extract_errors(
        "java.lang.NullPointerException: name was null\nerror[E0308]: mismatched types\npanic: runtime error"
    )
    assert sorted(m.label for m in marks) == [
        "NullPointerException: name was null",
        "error[E0308]: mismatched types",
        "panic: runtime error",
    ]


def test_bare_exception_name_in_prose_is_a_mark_without_message():
    assert [m.label for m in extract_errors("ConnectionError の再試行を足した")] == ["ConnectionError"]


def test_text_without_errors_has_no_error_marks():
    assert extract_errors("設計を見直した。エラーは出ていない") == []


class TestResources:
    def test_arn_masks_account_and_drops_ids(self):
        marks = extract_resources(
            "arn:aws:cloudformation:us-east-1:123456789012:stack/app-prod/1a2b3c4d-1234-5678-9abc-def012345678"
        )
        assert [(m.fingerprint, m.label) for m in marks] == [
            ("aws:cloudformation:stack/app-prod", "AWS cloudformation stack/app-prod")
        ]

    def test_same_resource_in_other_account_or_region_matches(self):
        a = extract_resources("arn:aws:lambda:us-east-1:111111111111:function:deploy-hook:7")
        b = extract_resources("arn:aws:lambda:ap-northeast-1:222222222222:function:deploy-hook")
        assert a[0].fingerprint == b[0].fingerprint == "aws:lambda:function/deploy-hook"

    def test_github_refs_and_urls(self):
        marks = extract_resources(
            "see isizono/calm#123, https://github.com/Foo/Bar/pull/9 and https://github.com/isizono/calm/issues/123"
        )
        assert sorted((m.fingerprint, m.label) for m in marks) == [
            ("gh:foo/bar#9", "Foo/Bar#9"),
            ("gh:isizono/calm#123", "isizono/calm#123"),
        ]

    def test_path_fragment_is_not_a_github_ref(self):
        assert extract_resources("/home/alice/notes/todo#3") == []

    @pytest.mark.parametrize(
        "tag, expected",
        [
            ("res:prod-db", ("res:prod-db", "prod-db")),
            ("res:Billing Queue", ("res:billing queue", "Billing Queue")),
            ("domain:calm", None),
            ("res:", None),
            ("res:https://admin.example.com", None),
            ("res:ops@example.com", None),
            ("res:/home/alice/db", None),
            ("res:" + "x" * 101, None),
        ],
    )
    def test_res_tags(self, tag, expected):
        mark = resource_from_tag(tag)
        assert (None if mark is None else (mark.fingerprint, mark.label)) == expected


def test_extract_marks_dedupes_across_texts_and_tags():
    marks = extract_marks(
        ["KeyError: 'a'", "KeyError: 'b'", "see isizono/calm#5", ""],
        ["res:prod-db", "res:prod-db", "domain:calm"],
    )
    assert sorted((m.kind, m.label) for m in marks) == [
        ("error", "KeyError: <str>"),
        ("resource", "isizono/calm#5"),
        ("resource", "prod-db"),
    ]
