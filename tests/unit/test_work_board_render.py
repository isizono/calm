"""作業ボードの行と詳細欄の組み立てのテスト。"""
from src.work_board import render
from src.work_board.state import Row

LABELS = {"ask": "人の回答待ち", "children": "子待ち", "done": "完了", "stalled": "止まってる"}


def _item(**overrides):
    item = {
        "id": 7,
        "title": "TUIを書く",
        "status": "in_progress",
        "tags": ["domain:calm"],
        "created_at": "2026-12-01 00:00:00",
        "last_touch_at": "2026-12-07 00:00:00",
        "hours_since_touch": 5,
        "stop": {"kind": "ask", "holder": "human", "label": "人の回答待ち", "reason": "配色は？"},
        "stuck": True,
        "log_days": [0] * 12 + [1, 3],
        "parents": [],
        "children": [],
        "depends_on": [],
        "blocks": [],
        "asks": [],
        "goal": None,
        "last_log": None,
    }
    item.update(overrides)
    return item


def test_age_and_spark_are_short():
    assert [render.age_text(h) for h in (None, 0, 5, 47, 72)] == ["?", "<1h", "5h", "47h", "3d"]
    assert render.spark([0, 0, 0, 0, 0, 1, 3]) == "·····▃█"
    assert render.spark(None) == "·······"


def test_row_fits_the_width_and_shows_glyph_label_reason_and_age():
    line = render.row_line(_item(), Row(id=7), 100, tree=False, labels=LABELS, selected=True)
    text = render.plain(line)
    assert render.text_width(text) == 100
    assert text.startswith("▌◐ 人の回答待ち")
    assert "#7 TUIを書く  配色は？" in text
    assert text.rstrip().endswith("▃█   5h")


def test_row_without_reason_shows_the_last_log_and_children_show_their_breakdown():
    working = _item(stop={"kind": "working", "holder": "claude", "label": "進行中", "reason": ""},
                    last_log={"title": "描画を書いた"})
    assert "最後: 描画を書いた" in render.plain(render.row_line(working, Row(id=7), 100, tree=False, labels=LABELS))
    parent = _item(stop={"kind": "children", "holder": "human", "label": "子待ち", "reason": "#8 x"},
                   children_summary={"total": 3, "open": 2, "by_kind": {"ask": 1, "stalled": 1, "done": 1}})
    text = render.plain(render.row_line(parent, Row(id=7), 120, tree=False, labels=LABELS))
    assert "子3（開2）: 人の回答待ち1・止まってる1" in text


def test_tree_rows_draw_branches():
    row = Row(id=7, depth=2, last=True, guides=(True,))
    text = render.plain(render.row_line(_item(), row, 100, tree=True, labels=LABELS))
    assert text.startswith(" │ └── ◐ 人の回答待ち")


def test_completed_child_counts_as_done_in_progress():
    goal = {"closed": False, "statement": "使える", "conditions": [
        {"id": 1, "statement": "子", "actor": "claude", "state": "open", "bound_type": "activity", "bound_id": 9,
         "bound_status": "completed"},
        {"id": 2, "statement": "見てもらう", "actor": "human", "state": "open", "bound_type": None},
    ]}
    lines = [render.plain(line) for line in render.detail_lines(_item(goal=goal), {}, 80, LABELS, [2], progress=None)]
    assert any(line.startswith("進み具合 ■■■■■□□□□□ 1/2  y 済み / n 不要") for line in lines)
    assert "      ■ Claude: 子  → #9（完了）" in lines
    assert "  [1] □ 人: 見てもらう" in lines


def test_detail_shows_last_work_branch_pr_and_logs_from_progress():
    progress = {
        "logs": [{"title": "直した", "created_at": "2026-12-07 10:00:00", "excerpt": "幅を直した"},
                 {"title": "描いた", "created_at": "2026-12-06 10:00:00", "excerpt": ""}],
        "log_count": 5,
        "prs": [{"url": "https://github.com/o/r/pull/3", "owner": "o", "repo": "r", "number": 3}],
        "branches": ["feature/x"],
        "sessions": [{"host": "mini", "cwd": "/w", "last_heartbeat_at": None, "last_checkin_at": None, "ended": True}],
        "decisions": [],
        "materials": [],
    }
    lines = [render.plain(line) for line in render.detail_lines(
        _item(), {}, 80, LABELS, [], progress=progress, pr_states={"https://github.com/o/r/pull/3": "マージ済み"})]
    text = "\n".join(lines)
    assert "直した" in lines[lines.index(next(x for x in lines if x.startswith("最後にやったこと"))) + 1]
    assert "    幅を直した" in lines
    assert "  PR  o/r#3  マージ済み" in lines
    assert "  ⎇   feature/x" in lines
    assert "mini:/w" in text and "終わった" in text
    assert any(line.startswith("記録 新しい順 2/5") for line in lines)


def test_detail_says_it_is_still_reading_until_progress_arrives():
    lines = [render.plain(line) for line in render.detail_lines(_item(), {}, 60, LABELS, [], progress=None)]
    assert "  記録を読んでいる…" in lines
    assert "  ログが無い" in lines


def _text(item, width=100):
    return "\n".join(render.plain(line) for line in render.detail_lines(item, {}, width, LABELS, []))


def test_row_and_detail_show_why_it_is_near_the_top():
    item = _item(stop={**_item()["stop"], "order_reason": "3件を止めている"})
    line = render.row_line(item, Row(id=7), 100, tree=False, labels=LABELS)
    assert "［3件を止めている］配色は？" in render.plain(line)
    assert render.text_width(render.plain(line)) == 100
    assert "3件を止めている" in _text(item)


def test_waits_on_the_human_are_a_side_note_while_claude_holds_the_turn():
    item = _item(stop={"kind": "working", "holder": "claude", "label": "進行中", "reason": "Claudeの残り: 書く",
                       "human_waits": {"count": 2, "first": "配色は？"}})
    assert "［人の待ち2件］Claudeの残り: 書く" in render.plain(
        render.row_line(item, Row(id=7), 100, tree=False, labels=LABELS))
    assert "人の待ち: 配色は？  ほか1件" in _text(item)


def test_halted_window_shows_the_old_reason_as_old_and_a_parent_shows_the_split():
    halted = _item(stop={"kind": "halted", "holder": "external", "label": "窓が止まった", "reason": "",
                         "stale_reason": "返事を待つ"})
    assert "✕ 窓が止まった" in _text(halted) and "止まる前に書いた理由: 返事を待つ" in _text(halted)
    parent = _item(stop={"kind": "children", "holder": "claude", "label": "子待ち", "reason": "",
                         "root_holders": {"claude": 2, "human": 1}})
    assert "持っている: Claude（根っこ: Claude2・人1）" in _text(parent)
