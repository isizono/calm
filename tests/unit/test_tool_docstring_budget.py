"""MCPツールdocstring(description)の字数回帰テスト。

MCPサーバーのtool description/instructionsが一定の文字数を超えると切り詰められる
ことが実機検証で確認されている。src.main の @mcp.tool() docstring が安全マージンと
して1,900字以内に収まることと、全ツールの description と入力スキーマの合計が
上限内に収まることを検証する。

既知の超過項目(KNOWN_OVER_BUDGET)は本テスト新設時点で既に超過しており、削減は
本PRの対応範囲外のため xfail として明示する。超過が解消されたら一覧から名前を
外すこと(xfail(strict=True)のため、解消後も一覧に残すとテストが失敗して気づける)。
"""
import json

import pytest

from tests.helpers import all_tool_descriptions, all_tool_schemas

DOCSTRING_CHAR_BUDGET = 1900

# 全ツールの description + 入力スキーマ(JSON)の UTF-8 合計バイト数の上限。
# ツール定義はリクエストのたびにモデルの入力に載るため、1本ずつ上限内でも合計の増加は
# 応答時間とコストに効く(#803)。旧来の上限133,000(実測に少し余裕を足していくラチェット)から
# 約10%下げた値を常設の余裕として保つ(D#4782。ask系ツールの統合とdocstring圧縮で実測を
# 約108,000まで下げた)。ツール定義のバイトを増やすPRは、同じPRの中で削って払うこと。
# この値を引き上げて吸収しない。
TOTAL_TOOL_DEFINITION_BYTES_BUDGET = 120_000

# 実測で1,900字を超えている既知のツール。新設時点はsearchが超過していたが、
# docstring圧縮で解消したため空になっている。
KNOWN_OVER_BUDGET: set[str] = set()


def test_all_tool_docstrings_within_budget():
    """KNOWN_OVER_BUDGET以外のツールで新規の超過が発生していないことを検証する。"""
    descriptions = all_tool_descriptions()
    over_budget = {
        name: len(desc)
        for name, desc in descriptions.items()
        if desc and len(desc) > DOCSTRING_CHAR_BUDGET and name not in KNOWN_OVER_BUDGET
    }
    assert not over_budget, (
        f"{DOCSTRING_CHAR_BUDGET}字を超過したdocstringが新規に検出された: {over_budget}"
    )


@pytest.mark.xfail(strict=True, reason="既知の超過。削減は別対応")
@pytest.mark.parametrize("name", sorted(KNOWN_OVER_BUDGET))
def test_known_over_budget_docstrings_still_exceed(name):
    """KNOWN_OVER_BUDGETの各ツールが実際にまだ超過しているかを追跡する。

    解消されればこのテストがxfail→passに転じ、strict=Trueにより失敗として
    検出される(その時点でKNOWN_OVER_BUDGETから当該名を外すこと)。
    """
    descriptions = all_tool_descriptions()
    assert len(descriptions[name]) <= DOCSTRING_CHAR_BUDGET


def test_total_tool_definitions_within_budget():
    """全ツールの description と入力スキーマの合計が上限を超えていないことを検証する。"""
    descriptions = all_tool_descriptions()
    schemas = all_tool_schemas()
    total = sum(len((desc or "").encode()) for desc in descriptions.values()) + sum(
        len(json.dumps(schema, ensure_ascii=False).encode()) for schema in schemas.values()
    )
    assert total <= TOTAL_TOOL_DEFINITION_BYTES_BUDGET, (
        f"ツール定義の合計が{TOTAL_TOOL_DEFINITION_BYTES_BUDGET}バイトを超えた: {total}バイト"
    )


def test_first_sentence_parentheses_are_balanced():
    """冒頭一文の括弧が閉じていることを検証する。

    openapiのsummaryはdocstringの先頭1行のうち最初の「。」までで切られるため、括弧の中に「。」が
    あると閉じ括弧のない文がsummaryになる。
    """
    unbalanced = {}
    for name, desc in all_tool_descriptions().items():
        first = (desc or "").strip().splitlines()[0].split("。")[0]
        if first.count("（") != first.count("）") or first.count("(") != first.count(")"):
            unbalanced[name] = first
    assert not unbalanced, f"冒頭一文の括弧が閉じていない: {unbalanced}"
