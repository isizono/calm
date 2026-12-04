"""askボードの文字整形（表示幅・折り返し・Markdown）のテスト。"""
import pytest

from src.ask_board import render


@pytest.mark.parametrize(
    "text, expected",
    [("abc", 3), ("日本語", 6), ("aあ", 3), ("", 0)],
)
def test_text_width_counts_wide_characters_as_two(text, expected):
    assert render.text_width(text) == expected


def test_truncate_keeps_display_width_within_limit():
    assert render.truncate("あいうえお", 7) == "あいう…"
    assert render.truncate("short", 10) == "short"


@pytest.mark.parametrize("width", [20, 33, 40, 80])
def test_render_markdown_never_exceeds_width(width):
    text = (
        "# 見出し\n\n"
        "- 問題：作業中のClaudeに割り込んで打った発話に、過去の教訓（hookの照合）が届いていないらしい。\n"
        "1. とても長い番号付きの項目で、折り返しても行幅を超えないことを確かめる\n"
        "> 引用された一文がここに入る。引用でも幅は守る。\n"
        "```\nverylongcommandwithoutspaces_that_must_be_split_somewhere --flag\n```\n"
    )
    for line in render.render_markdown(text, width):
        assert render.text_width(render.plain(line)) <= width, render.plain(line)


def test_bullet_continuation_lines_hang_under_the_text():
    lines = [render.plain(x) for x in render.render_markdown("- " + "あ" * 30, 20)]
    assert lines[0].startswith("• あ")
    assert all(line.startswith("  あ") for line in lines[1:])
    assert "".join(line.strip("• ") for line in lines) == "あ" * 30


def test_ascii_words_are_not_split_across_lines():
    lines = [render.plain(x) for x in render.render_markdown("aaaa bbbb cccc dddd", 10)]
    assert lines == ["aaaa bbbb", "cccc dddd"]


def test_closing_punctuation_does_not_start_a_line():
    lines = [render.plain(x) for x in render.render_markdown("あいうえ。かきく", 8)]
    assert not any(line.startswith("。") for line in lines)


def test_inline_bold_and_code_are_styled_and_markers_removed():
    segments = render.parse_inline("前 **強調** と `code` 後")
    assert ("強調", render.BOLD) in segments
    assert ("code", render.CODE) in segments
    assert "".join(text for text, _ in segments) == "前 強調 と code 後"


def test_summarize_skips_headings_and_list_markers():
    assert render.summarize("## 概要\n- **問題**：電気の電話がまだ\n") == "問題：電気の電話がまだ"


def test_ask_body_offers_number_keys_only_for_open_asks():
    base = {"id_raw": 1, "question": "q", "choices": ["A", "B"], "first_seen_at": "2026-12-04 03:00:00"}
    open_text = "\n".join(render.plain(x) for x in render.ask_body_lines({**base, "status": "open"}, 60))
    answered_text = "\n".join(
        render.plain(x) for x in render.ask_body_lines({**base, "status": "answered", "answer_body": "A"}, 60)
    )
    def heading_above_choices(text: str) -> str:
        lines = text.splitlines()
        return lines[lines.index(next(x for x in lines if "[1] A" in x)) - 1]

    # 答えた後は選択肢を下書きに入れられないので、選択肢の見出しが案内を含まない形に変わる
    assert heading_above_choices(answered_text) != heading_above_choices(open_text)
