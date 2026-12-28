"""scripts/check_call_path.py のうちgitを介さない純粋関数と、検出対象・雛形との整合を検証する。

実gitリポジトリでの判定と、ワークフローのステップの振る舞いは
tests/e2e/test_check_call_path_e2e.py で検証する。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from scripts.check_call_path import (
    FIELDS,
    HOOKS_JSON_PATHS,
    extract_hooks,
    extract_tools,
    missing_fields,
    parse_fields,
)
from tests.helpers import all_tool_descriptions

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_TEMPLATE = (_PROJECT_ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")

FILLED = """## 概要

道: これは節の外の行

## 呼ばれ方

- 呼ばれる時: 質問を出す直前
- 道: サーバーの案内文の「質問する前は」の行
- hookが無い時: 同じ案内文が届くので呼ばれる
- 見る日: マージから2週間後
- 動いた印: 呼び出しの記録が増える

## テスト計画
"""


def test_extract_tools_matches_the_tools_the_server_actually_serves():
    """ツールの登録の書き方や置き場が変わって、検出が黙って空になるのを防ぐ。"""
    source = (_PROJECT_ROOT / "src" / "main.py").read_text(encoding="utf-8")
    assert extract_tools(source) == set(all_tool_descriptions())


@pytest.mark.parametrize("path", HOOKS_JSON_PATHS)
def test_extract_hooks_names_a_script_for_every_registration(path):
    """実際のhooks.jsonの登録が、どのイベントでも実在するスクリプト名で読める。"""
    source = (_PROJECT_ROOT / path).read_text(encoding="utf-8")
    registered_events = {event for event, blocks in json.loads(source)["hooks"].items() if blocks}

    hooks = extract_hooks(source)

    assert {h.split(": ", 1)[0] for h in hooks} == registered_events
    assert [h for h in hooks if not (_PROJECT_ROOT / "hooks" / h.split(": ", 1)[1]).is_file()] == []


def test_extract_hooks_uses_the_command_when_it_is_not_a_hooks_script():
    source = json.dumps({"hooks": {"Stop": [{"hooks": [{"command": "sh", "args": ["bin/x.sh"]}]}]}})
    assert extract_hooks(source) == {"Stop: sh bin/x.sh"}


@pytest.mark.parametrize("source", ["{", "[]", '{"hooks": []}', '{"hooks": {"Stop": [1]}}'])
def test_extract_hooks_raises_value_error_on_unreadable_json(source):
    with pytest.raises(ValueError):
        extract_hooks(source)


def test_extract_tools_raises_value_error_on_syntax_error():
    with pytest.raises(ValueError):
        extract_tools("def broken(:\n")


def test_untouched_template_has_every_field_empty():
    """雛形のまま出すと全欄が空になる。説明コメントの中の記入例を記入済みと読まない。"""
    assert list(parse_fields(_TEMPLATE)) == list(FIELDS)
    assert missing_fields(_TEMPLATE) == list(FIELDS)


def test_template_with_every_field_filled_passes():
    """雛形の欄の名前と検査の欄の名前が食い違うと、書いても通らなくなる。"""
    filled = re.sub(r"^(- [^:\n]+:)$", r"\1 書いた", _TEMPLATE, flags=re.MULTILINE)
    assert missing_fields(filled) == []


def test_filled_body_passes_and_ignores_lines_outside_the_section():
    assert missing_fields(FILLED) == []
    assert parse_fields(FILLED)["道"] == "サーバーの案内文の「質問する前は」の行"


@pytest.mark.parametrize("empty", ["", "   ", "-", "<!-- あとで書く -->"])
def test_one_empty_field_is_reported_by_name(empty):
    body = FILLED.replace("マージから2週間後", empty)
    assert missing_fields(body) == ["見る日"]


@pytest.mark.parametrize("body", ["", "## 概要\n\n説明だけ\n", FILLED.replace("## 呼ばれ方", "## 別の節")])
def test_body_without_the_section_misses_every_field(body):
    assert missing_fields(body) == list(FIELDS)


def test_value_on_following_lines_belongs_to_the_field():
    body = FILLED.replace("- 道: サーバー", "- 道:\n  - サーバー")
    assert missing_fields(body) == []


def test_next_section_does_not_fill_the_last_field():
    body = FILLED.replace("呼び出しの記録が増える", "") + "\n計画の本文\n"
    assert missing_fields(body) == ["動いた印"]


@pytest.mark.parametrize(
    "variant",
    [
        FILLED.replace("\n", "\r\n"),  # GitHubの編集欄はCRLFで届く
        FILLED.replace(": ", "："),
        re.sub(r"^- ([^:\n]+):", r"- **\1**:", FILLED, flags=re.MULTILINE),
        re.sub(r"^- ([^:\n]+):", r"**\1:**", FILLED, flags=re.MULTILINE),
        re.sub(r"^- ", "", FILLED, flags=re.MULTILINE),
        FILLED.replace("## 呼ばれ方", "### 呼ばれ方"),
    ],
    ids=["crlf", "fullwidth-colon", "bold-label", "bold-label-and-colon", "no-bullet", "h3"],
)
def test_common_markdown_variants_are_read(variant):
    assert missing_fields(variant) == []
