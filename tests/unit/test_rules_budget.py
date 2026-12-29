"""src.main.RULES（MCP instructions）の字数予算テスト。

MCPクライアント側で2,048字を超えると切り詰められる実態があるため、
全文がハードリミット2,048字以内に収まることを回帰検知する。

tests/unit/test_tool_docstring_budget.pyと同じ設計思想で、安全マージン
1,900字も別テストで追跡する。

上限がかかるのはクライアントに届く指示文の全体（build_instructions()の戻り値）。
RULESの後ろに節を足す場合も、足した後の全体を測る。リモートサーバー向けの版
（build_instructions(remote=True)）も、hookの無い接続へ渡す版（hookless=True）も同じ上限で測る。

always層のhabitを足した全体は、組み立てる側が上限に収める。収めるために利用ガイドの末尾や
habitへの案内が黙って落ちていないかを測る。
"""
import pytest

from src.main import (
    INSTRUCTIONS_MAX_CHARS,
    RULES,
    build_instructions,
    build_instructions_with_habits,
)

RULES_HARD_LIMIT = 2048
RULES_SAFE_BUDGET = 1900


def test_rules_within_budget():
    """RULES全文がハードリミット2,048字以内である"""
    assert len(RULES) <= RULES_HARD_LIMIT, (
        f"RULESが{RULES_HARD_LIMIT}字を超えている（実測{len(RULES)}字）"
    )


def test_delivered_instructions_within_budget():
    """配る指示文の全体（RULESに足した節も含む）がハードリミット2,048字以内である"""
    instructions = build_instructions()
    assert len(instructions) <= RULES_HARD_LIMIT, (
        f"MCP指示文が{RULES_HARD_LIMIT}字を超えている（実測{len(instructions)}字）"
    )


def test_remote_instructions_within_budget():
    """リモートサーバーに配る指示文（ローカルの全体に足した注記を含む）もハードリミット2,048字以内である"""
    instructions = build_instructions(remote=True)
    assert len(instructions) <= RULES_HARD_LIMIT, (
        f"リモート向けのMCP指示文が{RULES_HARD_LIMIT}字を超えている（実測{len(instructions)}字）"
    )


@pytest.mark.parametrize("remote", [False, True], ids=["local", "remote"])
def test_hookless_instructions_within_budget(remote):
    """hookの無い接続に渡す指示文（1行足した版）もハードリミット2,048字以内である"""
    instructions = build_instructions(remote=remote, hookless=True)
    assert len(instructions) <= RULES_HARD_LIMIT, (
        f"hookの無い接続向けのMCP指示文が{RULES_HARD_LIMIT}字を超えている（実測{len(instructions)}字）"
    )


@pytest.mark.parametrize("hookless", [False, True], ids=["hooked", "hookless"])
@pytest.mark.parametrize("remote", [False, True], ids=["local", "remote"])
def test_instructions_with_habits_keep_the_whole_guide_and_the_pointer_to_habits(remote, hookless):
    """habitが入り切らないほどあっても、利用ガイドは全文残り、残りのhabitの引き方が最後に付く。

    利用ガイドが上限に近づくと、組み立てる側はまずhabitへの案内を、次に利用ガイドの末尾を
    黙って落とす。どの接続の版でもそこまで伸びていないことを検証する。
    """
    habits = [f"{i:02d}" + "あ" * 98 for i in range(99)]
    guide = build_instructions(remote=remote, hookless=hookless)

    text = build_instructions_with_habits(habits, remote=remote, hookless=hookless)

    assert len(text) <= RULES_HARD_LIMIT
    assert text.startswith(guide), f"利用ガイドの末尾が切れている（利用ガイドだけで{len(guide)}字）"
    added = text[len(guide):]
    kept = sum(line.startswith("- ") for line in added.splitlines()) - 1
    assert added.endswith(f"- 他{len(habits) - kept}件 → get_habits\n"), (
        f"habitへの案内が入らない（利用ガイドだけで{len(guide)}字、上限{INSTRUCTIONS_MAX_CHARS}字）"
    )


def test_rules_within_safe_budget():
    """RULES全文が安全マージン1,900字以内である"""
    assert len(RULES) <= RULES_SAFE_BUDGET


def test_rules_contains_context_retrieval_principle():
    """最初の応答前に関連記録を取得する原則が含まれる"""
    assert "最初の応答を組み立てる前に" in RULES


def test_rules_contains_activity_check_in_guidance():
    """作業時はactivity作成+check_inする旨が含まれる"""
    assert "check_in" in RULES
    assert "アクティビティを作成" in RULES


def test_rules_contains_decision_log_material_distinction():
    """decision/log/materialの使い分け要点が含まれる"""
    assert "add_decisions" in RULES
    assert "add_logs" in RULES
    assert "add_material" in RULES


def test_rules_contains_required_tags():
    """domain:/intent:タグが必須である旨が含まれる"""
    assert "domain:" in RULES
    assert "intent:" in RULES


def test_rules_ends_with_guide_skill_pointer():
    """末尾にman skillへの導線1行がある"""
    assert "calm:man" in RULES


def test_rules_head_512_is_self_contained():
    """先頭512字だけが利用されるハーネスでも最重要原則が伝わる（#619）。

    CodexはMCP instructionsについて「先頭512文字を自己完結させる」ことを
    推奨しており、そこで切られても①応答前の検索②アクティビティ+check_in
    ③記録3種のツール名、が全て先頭512字に収まっていることを検証する。
    """
    head = RULES[:512]
    assert "最初の応答を組み立てる前に" in head
    assert "アクティビティを作成" in head
    assert "check_in" in head
    for tool in ("add_decisions", "add_logs", "add_material"):
        assert tool in head
