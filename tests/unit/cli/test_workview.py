"""一覧タブの行と詳細欄の組み立てのテスト。"""
from src.cli.core import workview as render

LABELS = {"ask": "人の回答待ち", "children": "子待ち", "done": "完了", "stalled": "止まってる"}


def _item(**overrides):
    item = {
        "id": 7,
        "title": "検索画面を書く",
        "status": "in_progress",
        "tags": ["domain:app"],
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


def test_row_fits_the_width_and_shows_glyph_title_and_age():
    line = render.row_line(_item(), 100, labels=LABELS, selected=True)
    text = render.plain(line)
    assert render.text_width(text) == 100
    assert text.startswith("◐ #7 検索画面を書く")
    assert text.rstrip().endswith("▃█   5h")


def test_row_shows_only_the_title_and_gives_it_the_whole_room():
    """行に出すのは記号と題だけ。止まり方の名前・止まった理由・最後のログ・子の内訳は行に出さない。"""
    item = _item(title="長い題" * 20, last_log={"title": "描画を書いた"},
                 children_summary={"total": 3, "open": 2, "by_kind": {"ask": 1}})
    text = render.plain(render.row_line(item, 100, labels=LABELS))
    assert render.text_width(text) == 100
    assert "配色は？" not in text and "描画を書いた" not in text and "children" not in text
    assert "人の回答待ち" not in text
    assert text.count("長い題") == 13


def test_conditions_are_listed_one_per_line_with_met_and_not_met_marks():
    """条件は1つ1行で ■ 満たした・□ まだ・⊟ 要らなくなった。数や棒は出さない（不要にした条件も済みに数えてしまうため）。"""
    goal = {"closed": False, "statement": "使える", "conditions": [
        {"id": 1, "statement": "子", "actor": "claude", "state": "open", "bound_type": "activity", "bound_id": 9,
         "bound_status": "completed"},
        {"id": 2, "statement": "見てもらう", "actor": "human", "state": "open", "bound_type": None},
        {"id": 3, "statement": "手順書", "actor": "human", "state": "waived", "bound_type": None},
        {"id": 4, "statement": "測る", "actor": "claude", "state": "satisfied", "bound_type": None},
    ]}
    lines = [render.plain(line) for line in render.detail_lines(_item(goal=goal), {}, 80, LABELS, [2], progress=None)]
    assert any(line.startswith("Conditions  y done / n not needed ─") for line in lines)
    assert not any(line.startswith("Progress") for line in lines)
    assert not any("1/2" in line or "2/4" in line or "3/4" in line for line in lines)
    assert not any("held by" in line for line in lines)
    assert "      ■ Claude: 子  → #9 (Done)" in lines
    assert "  [1] □ You: 見てもらう" in lines
    assert "      ⊟ You: 手順書  (not needed)" in lines
    assert "      ■ Claude: 測る" in lines
    assert not hasattr(render, "progress_bar")


def test_a_closed_goal_keeps_its_verdict_on_the_conditions_heading():
    goal = {"closed": True, "verdict": "achieved", "conditions": [
        {"id": 1, "statement": "測る", "actor": "claude", "state": "satisfied", "bound_type": None},
    ]}
    lines = [render.plain(line) for line in render.detail_lines(_item(goal=goal), {}, 80, LABELS, [], progress=None)]
    assert any(line.startswith("Conditions  verdict: achieved ─") for line in lines)


def test_no_conditions_section_without_conditions_and_no_held_by_line():
    """条件の書かれていないgoal・goalの無い作業には、条件の欄を出さない。いまの行に「held by」は出さない。"""
    for goal in (None, {"closed": False, "statement": "使える", "conditions": []}):
        lines = [render.plain(line) for line in render.detail_lines(_item(goal=goal), {}, 80, LABELS, [], progress=None)]
        assert not any(line.startswith(("Conditions", "Progress")) for line in lines)
        assert not any("held by" in line for line in lines)
        now = lines.index(next(x for x in lines if x.startswith("Now ")))
        assert lines[now + 1] == "◐ 人の回答待ち"


def test_checklist_marks_switch_to_brackets_in_ascii(monkeypatch):
    from src.cli.core import glyphs

    goal = {"conditions": [
        {"id": 1, "statement": "子", "actor": "claude", "state": "satisfied"},
        {"id": 2, "statement": "見てもらう", "actor": "human", "state": "open"},
        {"id": 3, "statement": "手順書", "actor": "human", "state": "waived"},
    ]}
    assert [render.plain(x) for x in render.checklist_lines(goal, 40)] == ["■ 子", "□ 見てもらう", "⊟ 手順書"]
    monkeypatch.setattr(glyphs, "ASCII", True)
    assert [render.plain(x) for x in render.checklist_lines(goal, 40)] == ["[x] 子", "[ ] 見てもらう", "[-] 手順書"]
    assert render.checklist_lines({"conditions": []}, 40) == [] and render.checklist_lines(None, 40) == []
    assert [render.plain(x) for x in render.checklist_lines(goal, 40, limit=1)] == ["[x] 子", "+2 more conditions"]


def test_detail_shows_last_work_branch_pr_and_logs_from_progress():
    progress = {
        "logs": [{"title": "直した", "created_at": "2026-12-07 10:00:00", "excerpt": "幅を直した"},
                 {"title": "描いた", "created_at": "2026-12-06 10:00:00", "excerpt": ""}],
        "log_count": 5,
        "prs": [{"url": "https://github.com/o/r/pull/3", "owner": "o", "repo": "r", "number": 3}],
        "branches": ["feature/x"],
        "sessions": [{"host": "laptop", "cwd": "/w", "last_heartbeat_at": None, "last_checkin_at": None, "ended": True}],
        "decisions": [],
        "materials": [],
    }
    lines = [render.plain(line) for line in render.detail_lines(
        _item(), {}, 80, LABELS, [], progress=progress, pr_states={"https://github.com/o/r/pull/3": "merged"})]
    text = "\n".join(lines)
    assert "直した" in lines[lines.index(next(x for x in lines if x.startswith("Last done"))) + 1]
    assert "    幅を直した" in lines
    assert "  PR  o/r#3  merged" in lines
    assert "  ⎇   feature/x" in lines
    assert "laptop:/w" in text and "ended" in text
    assert any(line.startswith("Logs, newest first 2/5") for line in lines)


def test_detail_says_it_is_still_reading_until_progress_arrives():
    lines = [render.plain(line) for line in render.detail_lines(_item(), {}, 60, LABELS, [], progress=None)]
    assert "  Reading the records…" in lines
    assert "  No logs" in lines
