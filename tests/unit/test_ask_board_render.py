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


def test_summarize_prefers_the_decision_line_of_the_template():
    question = (
        "## 概要\n- 問題：夜間バッチがレート制限に当たった\n"
        "- 決めてほしいこと：60分待って続けるか、今日は止めるか\n\n## 選択肢\n- A: 待つ\n- B: 止める\n"
    )
    assert render.summarize(question) == "60分待って続けるか、今日は止めるか"


def test_summarize_finds_the_decision_line_after_an_auto_ask_head():
    question = "（請求書の送付｜calm・main）決めてほしいこと：今月分を送ってよいか\nA: 送る\nB: 待つ"
    assert render.summarize(question) == "今月分を送ってよいか"


@pytest.mark.parametrize(
    "seen, expected",
    [
        ("2026-12-07 11:59:30", "たった今"),
        ("2026-12-07 11:15:00", "45分前"),
        ("2026-12-07 02:00:00", "10時間前"),
        ("2026-12-04 12:00:00", "3日前"),
        (None, ""),
        ("broken", ""),
    ],
)
def test_age_text(seen, expected):
    from datetime import UTC, datetime

    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    assert render.age_text(seen, now=now) == expected


def test_list_row_shows_age_work_and_what_to_decide():
    from datetime import UTC, datetime

    ask = {
        "id_raw": 12,
        "first_seen_at": "2026-12-04 12:00:00",
        "question": "## 概要\n- 問題：長い説明\n- 決めてほしいこと：今月分を送ってよいか\n",
        "blocks": [{"title": "[作業] 請求書の送付", "status": "in_progress"}],
    }
    row = render.list_row(ask, 80, now=datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC))
    assert "3日前" in row
    assert "【請求書の送付】" in row
    assert row.endswith("今月分を送ってよいか")
    assert render.text_width(render.list_row(ask, 30)) <= 30


def test_list_row_drops_the_auto_ask_head_when_the_work_is_shown():
    ask = {
        "id_raw": 3,
        "first_seen_at": "2026-12-07 00:00:00",
        "question": "（請求書の送付｜calm・main）返事をください",
        "blocks": [{"title": "請求書の送付", "status": "in_progress"}],
    }
    row = render.list_row(ask, 80)
    assert row.endswith("【請求書の送付】返事をください")


def test_open_ask_shows_background_before_later_records():
    ask = {
        "id_raw": 1,
        "status": "open",
        "question": "q",
        "context": "背景の本文",
        "later_records": [{"type": "decision", "title": "後の決定", "created_at": "2026-12-05 00:00:00"}],
        "first_seen_at": "2026-12-04 03:00:00",
    }
    text = "\n".join(render.plain(x) for x in render.ask_body_lines(ask, 60))
    assert text.index("背景の本文") < text.index("後の決定")
    answered = "\n".join(
        render.plain(x) for x in render.ask_body_lines({**ask, "status": "answered", "answer_body": "A"}, 60)
    )
    assert answered.index("後の決定") < answered.index("背景の本文")
