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


def test_summarize_finds_the_decision_line_in_an_auto_ask():
    question = (
        "（請求書の送付｜calm・main）calmのmainで請求書の送付を止めています。\n"
        "決めてほしいこと: 今月分を送ってよいか\nA: 送る\nB: 待つ\nおすすめ: A"
    )
    assert render.summarize(question) == "今月分を送ってよいか"


def test_summarize_takes_the_next_line_when_the_decision_label_is_alone():
    question = "## 概要\n- 問題：説明\n- 決めてほしいこと：\n  - 今月分を送ってよいか\n"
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
    assert row == "  #12   3日前   【請求書の送付】今月分を送ってよいか"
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


def test_open_ask_shows_background_right_after_choices_and_later_records():
    ask = {
        "id_raw": 1,
        "status": "open",
        "question": "q",
        "context": "背景の本文",
        "later_records": [{"type": "decision", "title": "後の決定", "created_at": "2026-12-05 00:00:00"}],
        "first_seen_at": "2026-12-04 03:00:00",
    }
    text = "\n".join(render.plain(x) for x in render.ask_body_lines(ask, 60))
    # 回答待ちでは、背景は選択肢・後の記録のすぐ下
    assert text.index("後の決定") < text.index("背景の本文")
    answered = "\n".join(
        render.plain(x) for x in render.ask_body_lines({**ask, "status": "answered", "answer_body": "回答の本文"}, 60)
    )
    # 答えた後は、回答を背景より先に見せる
    assert answered.index("回答の本文") < answered.index("背景の本文")
    assert "背景の本文" in text


def test_list_row_keeps_a_work_title_with_parentheses_intact():
    ask = {
        "id_raw": 4,
        "first_seen_at": "2026-12-07 00:00:00",
        "question": "（請求書（12月分）の送付｜calm・main）- 返事をください",
        "blocks": [{"title": "請求書（12月分）の送付", "status": "in_progress"}],
    }
    assert render.list_row(ask, 100).endswith("【請求書（12月分）の送付】返事をください")


def test_work_label_keeps_the_count_of_other_live_work():
    ask = {
        "blocks": [
            {"title": "[作業] とても長い作業の名前がここに入ってなかなか終わらない", "status": "in_progress"},
            {"title": "二つ目", "status": "pending"},
            {"title": "終わった作業", "status": "completed"},
            {"title": None, "status": "pending"},
        ]
    }
    label = render.work_label(ask, 24)
    assert label.endswith(" ほか1件")
    assert render.text_width(label) <= 24


def test_work_label_skips_blocks_without_a_title():
    ask = {"blocks": [{"title": "", "status": "pending"}, {"title": "名前のある作業", "status": "pending"}]}
    assert render.work_label(ask) == "名前のある作業"


def test_work_label_falls_back_to_finished_work_when_nothing_is_live():
    ask = {"blocks": [{"title": "[作業] 終わった作業", "status": "completed"}]}
    assert render.work_label(ask) == "終わった作業"


def test_summarize_ignores_the_decision_label_in_the_middle_of_a_line():
    question = "決めてほしいことを書く欄の説明：中身は次の行\n今月分を送ってよいか"
    assert render.summarize(question) == "決めてほしいことを書く欄の説明：中身は次の行"


def test_auto_head_length_matches_the_hook():
    from hooks import absent_ask_hook

    assert render._AUTO_HEAD_TITLE_MAX_LEN == absent_ask_hook.HEAD_PART_MAX_LEN


def test_print_list_prints_one_row_per_ask(capsys):
    from src.ask_board.__main__ import print_list
    from src.ask_board.client import VIEW_OPEN

    class _Client:
        def list_asks(self, view):
            return {
                "total_count": 1,
                "asks": [
                    {
                        "id_raw": 7,
                        "status": "open",
                        "first_seen_at": None,
                        "question": "- 決めてほしいこと：送ってよいか",
                        "blocks": [{"title": "請求書の送付", "status": "in_progress"}],
                    }
                ],
            }

    assert print_list(_Client(), VIEW_OPEN, width=60) == 0
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 2
    assert out[1].startswith("#7")
    assert out[1].endswith("【請求書の送付】送ってよいか")
    assert render.text_width(out[1]) <= 60


def test_punctuation_carry_never_pushes_a_line_past_the_width():
    """行頭禁則で直前の語を次の行へ送ると幅を超えるときは、送らずに句読点を行頭に置く。"""
    lines = [render.plain(x) for x in render.wrap_segments([("(abcdefghi。", render.NORMAL)], 10)]
    assert lines == ["(abcdefghi", "。"]
    lines = [render.plain(x) for x in render.wrap_segments([("あいうえお。", render.NORMAL)], 10)]
    assert lines == ["あいうえ", "お。"]


def test_tabs_and_control_characters_do_not_reach_the_screen():
    """タブは空白に開き、色の指定は中身ごと、そのほかの制御文字は落とす（cursesが動かす桁と数えた幅がずれないように）。"""
    lines = [render.plain(x) for x in render.render_markdown("```\n\tif x:\n\t\treturn 1\n```", 40)]
    assert lines == ["      if x:", "          return 1"]
    lines = [render.plain(x) for x in render.wrap_segments([("a\tb\x1b[31mc\x07d\re", render.NORMAL)], 40)]
    assert lines == ["a bcd e"]
    # 1行に切って描く側（一覧の行・見出し）も同じ
    assert render.truncate("題名\tの\x1bつづき", 40) == "題名 のつづき"


def test_order_reason_due_date_and_minor_status_are_shown():
    ask = {
        "id_raw": 5, "status": "open", "question": "送ってよいか", "blocks": [], "due_on": "2026-12-31",
        "order_reason": "期限12/31・取り消せない", "stakes": ["irreversible"],
    }
    assert "［期限12/31・取り消せない］送ってよいか" in render.list_row(ask, 80)
    assert render.text_width(render.list_row(ask, 30)) <= 30
    body = "\n".join(render.plain(line) for line in render.ask_body_lines(ask, 80))
    assert "期限 2026-12-31" in body
    assert render.status_text(ask) != "AIが決める"
    assert render.status_text({**ask, "stakes": []}) == "AIが決める"
