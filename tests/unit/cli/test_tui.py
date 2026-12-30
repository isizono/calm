"""TUIを実際に動かして、キーとマウスの操作を確かめるテスト（Textual Pilot）。"""
import pytest
from textual.widgets import Button, Input, Markdown, TextArea

from src.cli.core.answer import COUNTDOWN, DraftStore
from src.cli.core.text import plain
from src.cli.tui.app import CalmApp
from src.cli.tui.widgets.answer import AnswerBox
from src.cli.tui.widgets.dialogs import MessageDialog, RenameDialog
from src.cli.tui.widgets.graphview import ACTIVITIES, GOALS, GraphView
from src.cli.tui.widgets.help import HelpScreen
from src.cli.tui.widgets.rows import RowList
from tests.unit.cli.fake import FakeClient

SIZE = (120, 34)


@pytest.fixture(autouse=True)
def _no_paste_guess(monkeypatch):
    # テストのキー入力は間を空けずに届くので、貼り付けと見なす判定を切る
    monkeypatch.setattr(AnswerBox, "paste_gap", 0)


def make_app(tmp_path, client=None, **kwargs):
    client = client or FakeClient()
    drafts = DraftStore(tmp_path / "drafts.json")
    return client, CalmApp(client, drafts=drafts, refresh_seconds=0, **kwargs)


async def settle(app, pilot, seconds=0.1):
    await app.workers.wait_for_complete()
    await pilot.pause(seconds)


async def write_answer(app, pilot, text):
    await pilot.press("a")
    await pilot.pause()
    assert isinstance(app.focused, AnswerBox)
    await pilot.press(*text)


def row_texts(rows: RowList) -> list[str]:
    return [plain(r.segments) for r in rows.rows]


async def click_row(pilot, rows: RowList, key, times=1):
    """行を押す（枠の内側の、その行の位置）。"""
    n = next(i for i, r in enumerate(rows.rows) if r.key == key)
    top = rows.gutter.top
    left = rows.gutter.left
    await pilot.click(rows, offset=(left + 4, top + n - int(rows.scroll_offset.y)), times=times)
    await pilot.pause()


# ---- タブ ----


@pytest.mark.asyncio
async def test_number_keys_and_clicks_switch_tabs(tmp_path):
    _, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        assert app.active_tab == "dashboard"
        for key, name in (("2", "graph"), ("3", "asks"), ("4", "list"), ("1", "dashboard")):
            await pilot.press(key)
            await pilot.pause()
            assert app.active_tab == name
        await pilot.click("#tabs Tab#--content-tab-asks")
        await pilot.pause()
        assert app.active_tab == "asks"


@pytest.mark.asyncio
async def test_old_tab_names_still_open(tmp_path):
    _, app = make_app(tmp_path, tab="ask")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        assert app.active_tab == "asks"


# ---- ヘルプ ----


@pytest.mark.asyncio
async def test_h_and_question_mark_open_the_help_from_every_tab_and_each_close_key_closes_it(tmp_path):
    _, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        closers = iter(["escape", "q", "h", "question_mark"] * 2)
        for tab_key, tab in (("1", "dashboard"), ("2", "graph"), ("3", "asks"), ("4", "list")):
            await pilot.press(tab_key)
            await pilot.pause()
            assert app.active_tab == tab
            for opener in ("h", "question_mark"):
                await pilot.press(opener)
                await pilot.pause()
                assert isinstance(app.screen, HelpScreen), (tab, opener)
                await pilot.press(next(closers))
                await pilot.pause()
                assert not isinstance(app.screen, HelpScreen), (tab, opener)
                assert app.is_running and app.active_tab == tab  # q はヘルプを閉じるだけで、終わらない
        assert " ?  help" in str(app.query_one("#hints").render())


@pytest.mark.asyncio
async def test_help_lists_the_status_marks_condition_marks_and_keys(tmp_path):
    _, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await pilot.press("question_mark")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, HelpScreen)
        await pilot.pause()
        marks = str(screen.query_one("#help-marks-left").render()) + "\n" + str(screen.query_one("#help-marks-right").render())
        keys = str(screen.query_one("#help-keys").render())
        for glyph, meaning in (
            ("◐", "Your turn"), ("●", "Running"), ("✕", "Stalled"), ("↗", "Waiting on someone outside"),
            ("◷", "Blocked"), ("◆", "Ready to close"), ("○", "Not picked up"), ("◌", "Resting"), ("✓", "Done"),
            ("✶", "hands work"), ("✷", "inside another"), ("◎", "Goal the work"), ("▸", "Folded"), ("◀", "in its flow"),
            ("■", "Met"), ("□", "Not met yet"), ("⊟", "No longer needed"), ("Claude", "Claude Code"), ("Codex", "Codex"),
        ):
            line = next((x for x in marks.splitlines() if meaning in x), "")
            assert glyph in line, (glyph, meaning)
        for tab in ("Everywhere", "Dashboard", "Graph", "Asks", "List"):
            assert tab in keys
        for key in (" 1-4  tabs", " h ?  this help", " Tab  next panel", " v  activities / goals", " w  withdraw", " y n  condition", " f  filter"):
            assert key in keys


@pytest.mark.asyncio
async def test_typing_h_or_question_mark_in_a_text_box_types_it(tmp_path):
    _, app = make_app(tmp_path, tab="list")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await pilot.press("slash")
        await pilot.pause()
        box = app.list_tab.query_one("#list-input", Input)
        assert box.has_focus
        await pilot.press("h", "question_mark")
        await pilot.pause()
        assert box.value == "h?" and not isinstance(app.screen, HelpScreen)
        await pilot.press("escape")
        await pilot.press("3")
        await pilot.pause()
        await write_answer(app, pilot, "h?")
        assert app.focused.text == "h?" and not isinstance(app.screen, HelpScreen)


@pytest.mark.asyncio
async def test_h_in_the_graph_opens_the_help_instead_of_moving(tmp_path):
    _, app = make_app(tmp_path, tab="graph")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        view = app.graph_tab.view
        view.focus()
        view.select(4)
        await pilot.pause()
        await pilot.press("h")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen) and view.selected == 4


# ---- Dashboard ----


@pytest.mark.asyncio
async def test_dashboard_groups_asks_your_tasks_and_recent_standalone_work(tmp_path):
    _, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        dash = app.dashboard_tab
        assert dash.rows("dash-asks").border_title == "Asks · 3"
        assert dash.rows("dash-tasks").border_title == "Your tasks · 1"
        asks = row_texts(dash.rows("dash-asks"))
        assert asks[0].startswith("◐ E2Eテストの範囲")
        assert not any("⇢" in t for t in asks)  # 答えると動く数は出さない
        assert row_texts(dash.rows("dash-tasks"))[0].startswith("◐ DNSにレコードを足す")
        standalone = row_texts(dash.rows("dash-standalone"))
        assert [t.split()[1] for t in standalone] == ["人気順の並べ替えを試す", "README", "古い画像の掃除"]
        assert "Codex" in standalone[0] and "dev-linux" in standalone[0]
        assert "Claude" in standalone[1] and "laptop" in standalone[1]
        # Claude・外部の番で止まっているものの欄は無い（Listで見る）
        assert not app.query("#stuck")
        # 最初は先頭のaskの概要を右に出す
        assert dash.overview.kind == "ask" and dash.overview.ref == 101
        header = str(app.query_one("#header").render())
        assert "Asks 3" in header and "Your tasks 1" in header


@pytest.mark.asyncio
async def test_selecting_a_task_shows_its_overview_and_double_click_opens_list_detail(tmp_path):
    _, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        dash = app.dashboard_tab
        tasks = dash.rows("dash-tasks")
        key = tasks.rows[0].key
        await click_row(pilot, tasks, key)
        assert dash.overview.kind == "task" and dash.overview.activity_id == 31
        assert app.active_tab == "dashboard"
        await click_row(pilot, tasks, key, times=2)
        await settle(app, pilot)
        assert app.active_tab == "list"
        assert app.list_tab.selected_activity == 31


def _world_with_old_tasks():
    from tests.unit.cli.fake import sample_world

    w = sample_world()
    for n, days in enumerate((20, 40, 70)):
        w.human_task(31, f"{days}日前の作業{n}", minutes=days * 24 * 60)
    return w


@pytest.mark.asyncio
async def test_old_tasks_fold_into_one_row_that_opens_on_click(tmp_path):
    _, app = make_app(tmp_path, FakeClient(_world_with_old_tasks()))
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        dash = app.dashboard_tab
        tasks = dash.rows("dash-tasks")
        assert tasks.border_title == "Your tasks · 4"
        texts = row_texts(tasks)
        assert texts[0].startswith("◐ DNSにレコードを足す")
        assert texts[1].startswith("▸ 3 older than 14 days")
        assert len(texts) == 2
        top, left = tasks.gutter.top, tasks.gutter.left
        await pilot.click(tasks, offset=(left + 4, top + 1))
        await settle(app, pilot)
        texts = row_texts(tasks)
        assert texts[1].startswith("▾ 3 older than 14 days")
        assert [t.split()[1] for t in texts[2:]] == ["20日前の作業0", "40日前の作業1", "70日前の作業2"]
        await pilot.click(tasks, offset=(left + 4, top + 1))
        await settle(app, pilot)
        assert len(row_texts(tasks)) == 2


@pytest.mark.asyncio
async def test_o_folds_old_tasks_when_your_tasks_has_focus(tmp_path):
    _, app = make_app(tmp_path, FakeClient(_world_with_old_tasks()))
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        tasks = app.dashboard_tab.rows("dash-tasks")
        await click_row(pilot, tasks, tasks.rows[0].key)
        await pilot.press("O")
        await settle(app, pilot)
        assert app.active_tab == "dashboard"
        assert len(row_texts(tasks)) == 5
        await pilot.press("O")
        await settle(app, pilot)
        assert len(row_texts(tasks)) == 2
        # ほかの欄では、前と同じく古い作業をListで開く
        await click_row(pilot, app.dashboard_tab.rows("dash-asks"), "ask:102")
        await pilot.press("O")
        await settle(app, pilot)
        assert app.active_tab == "list"


@pytest.mark.asyncio
async def test_double_click_on_an_ask_jumps_to_the_asks_tab_with_it_open(tmp_path):
    _, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        asks = app.dashboard_tab.rows("dash-asks")
        await click_row(pilot, asks, "ask:102", times=2)
        await settle(app, pilot)
        assert app.active_tab == "asks"
        target = app.ask_tab.pane.flow.target
        assert target is not None and target.ref == 102
        assert isinstance(app.focused, AnswerBox)


@pytest.mark.asyncio
async def test_enter_on_standalone_work_opens_its_list_detail(tmp_path):
    _, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        dash = app.dashboard_tab
        standalone = dash.rows("dash-standalone")
        await click_row(pilot, standalone, 50)
        assert dash.overview.kind == "activity" and dash.overview.activity_id == 50
        body = str(dash.query_one("#ov-body").render())
        assert "Codex" in body and "sort-tune" in body and "dev-linux" in body
        await pilot.press("enter")
        await settle(app, pilot)
        assert app.active_tab == "list" and app.list_tab.selected_activity == 50


# ---- 題を付け直す ----


@pytest.mark.asyncio
async def test_rename_from_the_dashboard_saves_only_on_save(tmp_path):
    client, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await click_row(pilot, app.dashboard_tab.rows("dash-standalone"), 51)
        await pilot.press("R")
        await pilot.pause()
        dialog = app.screen
        assert isinstance(dialog, RenameDialog)
        box = dialog.query_one("#title", Input)
        assert box.value == "README の誤字を直す"
        assert dialog.query_one("#save", Button).disabled  # 変えていなければ押せない
        box.value = "READMEの誤字と言い回しを直す"
        await pilot.pause()
        await pilot.press("enter")
        await settle(app, pilot)
        assert client.sent == [("rename", 51, "READMEの誤字と言い回しを直す")]
        assert app.snapshot.activities[51]["title"] == "READMEの誤字と言い回しを直す"
        assert "Renamed #51" in app.message[0]


@pytest.mark.asyncio
async def test_rename_cancel_sends_nothing_and_works_from_the_list(tmp_path):
    client, app = make_app(tmp_path, tab="list")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await pilot.press("R")
        await pilot.pause()
        assert isinstance(app.screen, RenameDialog)
        assert app.screen.activity_id == app.list_tab.selected_activity
        await pilot.press("escape")
        await settle(app, pilot)
        assert client.sent == []


# ---- セッションへ一言送る ----


@pytest.mark.asyncio
async def test_message_is_reviewed_with_session_machine_and_harness_before_send(tmp_path):
    client, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await click_row(pilot, app.dashboard_tab.rows("dash-standalone"), 50)
        await pilot.press("m")
        await pilot.pause()
        dialog = app.screen
        assert isinstance(dialog, MessageDialog)
        dialog.query_one("#text", TextArea).load_text("人気の重みを半分にして試して")
        await pilot.click("#review-btn")
        await pilot.pause()
        review = str(dialog.query_one("#review-body").render())
        assert "sort-tune" in review and "dev-linux" in review and "Codex" in review
        assert "人気の重みを半分にして試して" in review
        assert str(dialog.query_one("#note").render()) == "Codex reads it at its next check-in."
        assert client.sent == []  # 確かめる画面ではまだ送らない
        await pilot.click("#back")
        await pilot.pause()
        assert client.sent == [] and not dialog.confirming
        await pilot.click("#review-btn")
        await pilot.pause()
        await pilot.click("#send")
        await settle(app, pilot)
        assert client.sent == [("message", 50, "人気の重みを半分にして試して", "s-50")]
        assert "Sent to Codex sort-tune on dev-linux" in app.message[0]


@pytest.mark.asyncio
async def test_an_empty_message_cannot_be_reviewed_or_sent(tmp_path):
    client, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        app.message_activity(51)
        await pilot.pause()
        await pilot.click("#review-btn")
        await pilot.pause()
        assert not app.screen.confirming
        await pilot.press("escape")
        await settle(app, pilot)
        assert client.sent == []


# ---- Asks ----


@pytest.mark.asyncio
async def test_asks_stay_grouped_and_render_question_and_context_as_markdown(tmp_path):
    _, app = make_app(tmp_path, tab="asks")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot, 0.3)
        texts = row_texts(app.ask_tab.rows)
        assert texts[0].startswith("✶ レシピ投稿の仕組みを作り直す")
        assert any(t.startswith("Not in any orchestration") for t in texts)
        assert not any("⇢" in t for t in texts)
        pane = app.ask_tab.pane
        context = pane.query_one("#context", Markdown)
        assert context.display
        assert "**全経路**" in context.source
        assert pane.query_one("#question", Markdown).source.startswith("E2Eテスト")
        assert "答えると動く" not in str(pane.query_one("#read").render())


# ---- 答える（送り方の決まり） ----


@pytest.mark.asyncio
async def test_first_enter_arms_and_the_second_sends_after_the_wait(tmp_path):
    client, app = make_app(tmp_path, tab="asks")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await write_answer(app, pilot, "Aで")
        await pilot.press("enter")
        await pilot.pause()
        pane = app.ask_tab.pane
        assert pane.box.text == "Aで"  # 1回目のEnterでは何も起きない
        await pilot.press("enter")
        await pilot.pause()
        assert pane.flow.mode == COUNTDOWN
        assert client.sent == []  # 2秒の取り消し待ちの間は送らない
        await pilot.pause(2.3)
        await settle(app, pilot, 0.3)
        assert [s[:3] for s in client.sent] == [("answer", 101, "Aで")]
        assert "Answered #101" in pane.flow.history, (pane.flow.message, pane.flow.history, app.message)
        assert not app.drafts.has_any()


@pytest.mark.asyncio
async def test_esc_in_the_wait_cancels_and_keeps_the_draft(tmp_path):
    client, app = make_app(tmp_path, tab="asks")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await write_answer(app, pilot, "まだ")
        await pilot.press("enter", "enter")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause(2.3)
        await settle(app, pilot)
        assert client.sent == []
        assert app.ask_tab.pane.box.text == "まだ"
        assert app.drafts.get("answer:101") == "まだ"


@pytest.mark.asyncio
async def test_a_draft_comes_back_in_the_next_start(tmp_path):
    _, app = make_app(tmp_path, tab="asks")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await write_answer(app, pilot, "書きかけ")
        await pilot.pause()
    _, again = make_app(tmp_path, tab="asks")
    async with again.run_test(size=SIZE) as pilot:
        await settle(again, pilot)
        assert again.ask_tab.pane.box.text == "書きかけ"


@pytest.mark.asyncio
async def test_a_rewritten_ask_is_not_answered_and_the_draft_stays(tmp_path):
    client, app = make_app(tmp_path, tab="asks")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await write_answer(app, pilot, "Bで")
        client.world.asks[101]["context"] = "前提が変わった"  # 読んだ後で書き換わる
        await pilot.press("enter", "enter")
        await pilot.pause(2.3)
        await settle(app, pilot, 0.3)
        pane = app.ask_tab.pane
        assert len(client.sent) == 1
        assert client.world.asks[101]["status"] == "open"
        assert pane.box.text == "Bで"
        assert "rewritten" in pane.flow.message[0]
        # 新しい版を出し直したので、確かめてから送れば通る
        await pilot.press("enter", "enter")
        await pilot.pause(2.3)
        await settle(app, pilot, 0.3)
        assert client.world.asks[101]["status"] == "answered"


@pytest.mark.asyncio
async def test_a_choice_button_fills_the_draft_without_sending(tmp_path):
    client, app = make_app(tmp_path, tab="asks")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        button = next(b for b in app.ask_tab.pane.query(Button) if b.name == "choice-0")
        # 押せると分かる見た目（塗った背景）で並ぶ
        assert button.has_class("choice")
        assert button.styles.background.a > 0
        await pilot.click(button)
        await pilot.pause()
        assert app.ask_tab.pane.box.text == "A 全経路を通す"
        assert client.sent == []


@pytest.mark.asyncio
async def test_q_with_a_draft_asks_once_more_before_quitting(tmp_path):
    _, app = make_app(tmp_path, tab="asks")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await write_answer(app, pilot, "残す")
        await pilot.press("escape")  # 書く欄から出る
        await pilot.pause()
        await pilot.press("q")
        await pilot.pause()
        assert app.is_running
        await pilot.press("q")
        await pilot.pause()
        assert not app.is_running
    assert DraftStore(tmp_path / "drafts.json").get("answer:101") == "残す"


@pytest.mark.asyncio
async def test_q_without_drafts_quits_at_once(tmp_path):
    _, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await pilot.press("q")
        await pilot.pause()
        assert not app.is_running


# ---- Graph ----


def _cell_of(view: GraphView, activity_id: int) -> tuple[int, int]:
    x, y = view.picture.where(activity_id)
    return x + 3 - int(view.scroll_offset.x), y - int(view.scroll_offset.y)


@pytest.mark.asyncio
async def test_node_tooltips_show_the_question_or_the_state_sessions_and_last_log(tmp_path):
    _, app = make_app(tmp_path, tab="graph")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        graph = app.graph_tab
        ask_tip = graph.describe(3).plain
        assert "E2Eテストの範囲" in ask_tip
        assert "全経路" in ask_tip  # 背景の頭も出す
        live_tip = graph.describe(4).plain
        assert "画像縮小の見直し" in live_tip
        assert "Status  In progress" in live_tip
        assert "Claude · build-box" in live_tip
        assert "Last  画像縮小の見直しを進めた" in live_tip
        # マウスを載せると、その点の説明が出る
        view = graph.view
        await pilot.hover(view, offset=_cell_of(view, 3))
        await pilot.pause()
        assert view.hovered == 3
        assert view.tooltip is not None and "E2Eテスト" in view.tooltip.plain


@pytest.mark.asyncio
async def test_clicking_a_node_opens_actions_and_an_ask_node_can_be_answered(tmp_path):
    client, app = make_app(tmp_path, tab="graph")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        graph = app.graph_tab
        view = graph.view
        await pilot.click(view, offset=_cell_of(view, 4))
        await pilot.pause()
        assert graph.drawer_open and graph.picked == 4 and not graph.answering
        answer = next(b for b in graph.query("#node-actions Button").results(Button) if b.name == "answer")
        assert not answer.display  # 動いている点には答えるものが無い
        rename = next(b for b in graph.query("#node-actions Button").results(Button) if b.name == "rename")
        await pilot.click(rename)
        await pilot.pause()
        assert isinstance(app.screen, RenameDialog) and app.screen.activity_id == 4
        await pilot.press("escape")
        await pilot.pause()
        # askで止まっている点: Answerで答える欄が開く
        await pilot.click(view, offset=_cell_of(view, 3))
        await pilot.pause()
        assert graph.picked == 3
        answer = next(b for b in graph.query("#node-actions Button").results(Button) if b.name == "answer")
        assert answer.display
        await pilot.click(answer)
        await pilot.pause()
        assert graph.answering and graph.pane.flow.target.ref == 101
        assert isinstance(app.focused, AnswerBox)
        assert client.sent == []


@pytest.mark.asyncio
async def test_the_whole_graph_fits_the_canvas_at_120_columns(tmp_path):
    _, app = make_app(tmp_path, tab="graph")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        view = app.graph_tab.view
        picture = view.picture
        assert picture.fits and picture.width <= view.scrollable_content_region.width
        assert not view.show_horizontal_scrollbar  # 横のスクロールバー（空の灰色の帯）は出ない
        # いちばん右の作業も、題を…で切らずに見える
        last = picture.nodes[13]
        assert last.x + last.footprint <= view.scrollable_content_region.width
        assert "".join(last.lines) == "リリース判定"
        assert picture.line_cells.isdisjoint(picture.text_cells)
        await pilot.press("v")
        await pilot.pause()
        goals_picture = view.picture
        assert goals_picture.fits and goals_picture.width <= view.scrollable_content_region.width
        assert not view.show_horizontal_scrollbar


@pytest.mark.asyncio
async def test_node_actions_open_below_the_graph_and_keep_its_width(tmp_path):
    _, app = make_app(tmp_path, tab="graph")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        graph = app.graph_tab
        view = graph.view
        width_before = view.size.width
        layout_before = {k: (n.x, n.lines) for k, n in view.picture.nodes.items()}
        await pilot.click(view, offset=_cell_of(view, 12))
        await settle(app, pilot)
        assert graph.drawer_open and graph.picked == 12
        drawer = graph.query_one("#graph-drawer")
        assert drawer.region.y >= graph.query_one("#graph-main").region.bottom  # グラフの下に開く
        assert view.size.width == width_before
        # 点の並びも題の折り方も変わらない（縦のスクロールバーの分だけ並べ直すことはある）
        after = {k: (n.x, n.lines) for k, n in view.picture.nodes.items()}
        assert [lines for _x, lines in after.values()] == [lines for _x, lines in layout_before.values()] or view.show_vertical_scrollbar
        # 押した点は選ばれたまま、見えるところにある
        assert view.selected == 12
        x, y = view.picture.where(12)
        node = view.picture.nodes[12]
        top, left = int(view.scroll_offset.y), int(view.scroll_offset.x)
        region = view.scrollable_content_region
        assert top <= y and node.stop_y < top + region.height
        assert left <= x < left + region.width
        await pilot.press("escape")
        await pilot.pause()
        assert not graph.drawer_open and view.size.width == width_before


@pytest.mark.asyncio
async def test_the_line_under_the_graph_shows_only_the_focused_node(tmp_path):
    _, app = make_app(tmp_path, tab="graph")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        graph = app.graph_tab
        info = graph.query_one("#graph-info")
        assert not info.display  # 何も選んでいなければ空の行も出さない
        graph.view.focus()
        await pilot.press("right")
        await pilot.pause()
        assert graph.drawer_open and not info.display  # 下の欄が開いている間は欄が同じことを出す
        await pilot.press("escape")
        await pilot.pause()
        selected = graph.view.selected
        assert selected is not None and info.display
        shown = str(info.render())
        assert "\n" not in shown and "Hover" not in shown
        assert str(app.snapshot.activities[selected]["title"]) in shown


@pytest.mark.asyncio
async def test_node_actions_message_status_and_detail(tmp_path):
    client, app = make_app(tmp_path, tab="graph")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        graph = app.graph_tab
        graph.open_node(4)
        await pilot.pause()

        def button(name):
            return next(b for b in graph.query("#node-actions Button").results(Button) if b.name == name)

        await pilot.click(button("message"))
        await pilot.pause()
        assert isinstance(app.screen, MessageDialog)
        await pilot.press("escape")
        await pilot.pause()
        await pilot.click(button("status"))
        await pilot.pause()
        await pilot.click("#st-snoozed")
        await settle(app, pilot)
        assert client.sent == [("status", 4, "snoozed", None)]
        graph.open_node(5)
        await pilot.pause()
        await pilot.click(button("open"))
        await settle(app, pilot)
        assert app.active_tab == "list" and app.list_tab.selected_activity == 5


@pytest.mark.asyncio
async def test_v_switches_to_goal_dependencies_and_back(tmp_path):
    _, app = make_app(tmp_path, tab="graph")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        graph = app.graph_tab
        await pilot.press("v")
        await pilot.pause()
        assert graph.mode == GOALS and graph.view.mode == GOALS
        picture = graph.view.picture
        cdn = next(n for n in picture.nodes.values() if n.label == "CDNとのやりとり")
        assert "".join(cdn.lines) == "CDNとのやりとり" and cdn.badge == ""
        assert "1 yours" in picture.text()
        assert "badges" not in (graph.query_one("#graph-main").border_subtitle or "")
        assert row_texts(graph.orch_list)[0].startswith("◎ レシピ投稿の仕組み")
        assert graph.query_one("#graph-side").border_title == "Goal groups"
        assert "全経路" not in graph.describe(1).plain and "Goal  open" in graph.describe(1).plain
        await pilot.press("v")
        await pilot.pause()
        assert graph.mode == ACTIVITIES and graph.view.mode == ACTIVITIES


# ---- 狭い端末 ----


@pytest.mark.asyncio
async def test_narrow_terminal_still_shows_the_lists_and_the_overview(tmp_path):
    _, app = make_app(tmp_path)
    async with app.run_test(size=(80, 30)) as pilot:
        await settle(app, pilot)
        assert app.has_class("-narrow")
        assert app.dashboard_tab.overview.kind == "ask"
        assert app.dashboard_tab.rows("dash-asks").size.height > 0


# ---- 統合を使っていない使い手 ----


def regular_app(tmp_path, old=0, **kwargs):
    from tests.unit.cli.fake import regular_world

    return make_app(tmp_path, FakeClient(regular_world(old=old)), **kwargs)


@pytest.mark.asyncio
async def test_without_integration_the_dashboard_shows_work_and_hides_orch_only_parts(tmp_path):
    _, app = regular_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        dash = app.dashboard_tab
        assert dash.plain
        assert not dash.rows("dash-tasks").display and not dash.rows("dash-orchs").display
        work = dash.rows("dash-standalone")
        assert work.border_title == "Work · 15 touched in 14d"
        texts = row_texts(work)
        assert len(texts) == 15 and "untouched" not in " ".join(texts)
        assert texts[0].startswith("● ログイン画面") and "Claude" in texts[0]
        # Asksの欄はaskの数に合わせて縮み、作業の欄が広い
        assert dash.rows("dash-asks").outer_size.height == 4
        assert work.size.height > 15
        header = str(app.query_one("#header").render())
        assert "Your tasks" not in header and "Stuck 4" in header
        # 概要に統合の道筋（Other work等）を出さない
        await click_row(pilot, work, 208)
        assert "Other work" not in str(dash.query_one("#ov-body").render())
        assert "orchestration" not in str(dash.query_one("#ov-body").render())


@pytest.mark.asyncio
async def test_dashboard_leaves_out_old_work_and_o_opens_it_in_the_list(tmp_path):
    _, app = regular_app(tmp_path, old=300)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        work = app.dashboard_tab.rows("dash-standalone")
        texts = row_texts(work)
        assert len(texts) == 15
        assert not any("untouched" in t for t in texts)
        assert work.border_title == "Work · 15 touched in 14d"
        await pilot.press("O")
        await settle(app, pilot)
        assert app.active_tab == "list"
        state = app.list_tab.state
        assert state.show_stale and state.on_fold_row


@pytest.mark.asyncio
async def test_without_orchs_the_graph_lays_work_out_by_state_and_hides_goal_mode(tmp_path):
    _, app = regular_app(tmp_path, old=300, tab="graph")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        graph = app.graph_tab
        assert graph.showing_board
        assert graph.query_one("#graph-side").border_title == "Work"
        assert not graph.query_one("#graph-mode").display
        picture = graph.view.picture
        assert len(picture.nodes) == 15 and picture.fits
        assert picture.text().splitlines()[0].split() == ["Your", "turn", "2", "Running", "3", "Stuck", "4", "Not", "started", "6"]
        assert row_texts(graph.orch_list)[1].strip().startswith("▸ 300 older than 14d")
        await pilot.press("v")
        await pilot.pause()
        assert graph.mode == ACTIVITIES and "No goal links" in str(app.query_one("#hints").render())
        # 点を押すと、統合の点と同じく操作の欄が開く
        view = graph.view
        x, y = view.picture.where(205)
        await pilot.click(view, offset=(x + 3, y))
        await pilot.pause()
        assert graph.drawer_open and graph.picked == 205
        # 古い作業はListで開く
        await pilot.press("escape")
        await pilot.press("O")
        await settle(app, pilot)
        assert app.active_tab == "list"
        state = app.list_tab.state
        assert state.show_stale and state.on_fold_row


@pytest.mark.asyncio
async def test_asks_are_not_grouped_under_orchestration_headings_without_orchs(tmp_path):
    _, app = regular_app(tmp_path, tab="asks")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        texts = row_texts(app.ask_tab.rows)
        assert len(texts) == 2 and "orchestration" not in " ".join(texts)


@pytest.mark.asyncio
async def test_g_on_work_outside_any_orch_shows_it_on_the_state_board(tmp_path):
    _, app = make_app(tmp_path, tab="list")
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        app.list_tab.select(51)
        await pilot.press("g")
        await settle(app, pilot)
        graph = app.graph_tab
        assert app.active_tab == "graph" and graph.showing_board
        assert graph.view.selected == 51
        # 統合のある画面でも、左の並びの最後に面がある
        assert graph.orch_list.rows[-1].key == "board"


@pytest.mark.asyncio
async def test_the_hints_bar_keeps_only_the_first_keys_and_points_to_the_help(tmp_path):
    client, app = make_app(tmp_path, tab="list")
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        hints = str(app.query_one("#hints").render())
        assert "help" in hints and "filter" in hints
        assert "holder" not in hints and "rest" not in hints


@pytest.mark.asyncio
async def test_f_opens_a_filter_picker_and_enter_applies_the_choice(tmp_path):
    from src.cli.tui.widgets.dialogs import FilterDialog

    client, app = make_app(tmp_path, tab="list")
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        state = app.list_tab.state
        await pilot.press("f")
        await pilot.pause()
        assert isinstance(app.screen, FilterDialog)
        choices = app.screen.choices
        assert choices[0][0] == "clear" and choices[1] == ("holder", "human", "Only what you hold")
        await pilot.press("down", "enter")
        await pilot.pause()
        assert not isinstance(app.screen, FilterDialog)
        assert state.holder_filter == "human" and state.kind_filter is None
        await pilot.press("f")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert state.holder_filter == "human"
        await pilot.press("f")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert not state.filters_active()


# ---- 前の版のサーバー ----


class _OldServerClient(FakeClient):
    """/api/board の無い前の版のサーバーから読んだのと同じ形（legacy_server付き、セッション欄なし）。"""

    def snapshot(self, include_resting: bool = False) -> dict:
        data = super().snapshot(include_resting)
        for act in data["activities"]:
            act["session"] = None
            act["sessions"] = []
        data["legacy_server"] = True
        return data


@pytest.mark.asyncio
async def test_on_an_old_server_rename_and_message_are_hidden_and_say_why(tmp_path):
    from src.cli.tui.widgets.overview import Overview

    client, app = make_app(tmp_path, client=_OldServerClient())
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        assert "Needs a newer CALM server" in app.message[0]
        await click_row(pilot, app.dashboard_tab.rows("dash-standalone"), 51)
        labels = [str(b.label) for b in app.dashboard_tab.query_one(Overview).query(Button)]
        assert "Open" in labels and "Rename" not in labels and "Message" not in labels
        await pilot.press("R")
        await pilot.pause()
        assert not isinstance(app.screen, RenameDialog)
        await pilot.press("m")
        await pilot.pause()
        assert not isinstance(app.screen, MessageDialog)
        assert "Needs a newer CALM server" in app.message[0]
        await pilot.press("2")
        await pilot.pause()
        view = app.graph_tab.view
        await pilot.click(view, offset=_cell_of(view, 4))
        await pilot.pause()
        shown = [b.name for b in app.graph_tab.query("#node-actions Button").results(Button) if b.display]
        assert "rename" not in shown and "message" not in shown and "status" in shown
        assert client.sent == []


@pytest.mark.asyncio
async def test_hint_bar_takes_clicks(tmp_path):
    """下の案内の ? help をクリックするとヘルプが開く（キーを知らなくても動かせる）。"""
    _, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        hints = app.query_one("#hints")
        text = plain_text(hints)
        x = text.index("? ") + 1
        await pilot.click(hints, offset=(x, 0))
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)


def plain_text(widget) -> str:
    visual = widget.visual
    return getattr(visual, "plain", str(visual))


@pytest.mark.asyncio
async def test_the_drawer_under_the_graph_wraps_text_to_its_own_width(tmp_path, monkeypatch):
    """隠れていた下の欄を開いても、説明を欄の幅で折り返す（開いた直後の幅0で細く折らない）。"""
    import src.cli.tui.widgets.overview as overview_module

    widths: list[int] = []
    original = overview_module.activity_body

    def spy(snapshot, act, width):
        widths.append(width)
        return original(snapshot, act, width)

    monkeypatch.setattr(overview_module, "activity_body", spy)
    client, app = make_app(tmp_path, tab="graph")
    client.world.acts[12]["description"] = "長い説明の文。" * 40
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        graph = app.graph_tab
        await pilot.click(graph.view, offset=_cell_of(graph.view, 12))
        await settle(app, pilot)
        assert widths and widths[-1] == graph.overview.size.width - 2 > 60
