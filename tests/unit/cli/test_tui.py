"""TUIを実際に動かして、キーとマウスの操作を確かめるテスト（Textual Pilot）。"""
import pytest
from textual.widgets import Button

from src.cli.core.answer import COUNTDOWN, DraftStore
from src.cli.tui.app import CalmApp
from src.cli.tui.widgets.answer import AnswerBox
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


@pytest.mark.asyncio
async def test_number_keys_and_clicks_switch_tabs(tmp_path):
    _, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        assert app.active_tab == "now"
        for key, name in (("2", "graph"), ("3", "ask"), ("4", "list"), ("1", "now")):
            await pilot.press(key)
            await pilot.pause()
            assert app.active_tab == name
        await pilot.click("#tabs Tab#--content-tab-ask")
        await pilot.pause()
        assert app.active_tab == "ask"


@pytest.mark.asyncio
async def test_first_enter_arms_and_the_second_sends_after_the_wait(tmp_path):
    client, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await write_answer(app, pilot, "Aで")
        await pilot.press("enter")
        await pilot.pause()
        assert app.now_tab.pane.box.text == "Aで"  # 1回目のEnterでは何も起きない
        await pilot.press("enter")
        await pilot.pause()
        assert app.now_tab.pane.flow.mode == COUNTDOWN
        assert client.sent == []  # 2秒の取り消し待ちの間は送らない
        await pilot.pause(2.3)
        await settle(app, pilot, 0.3)
        assert [s[:3] for s in client.sent] == [("answer", 101, "Aで")]
        assert "#101 に答えた" in (app.now_tab.pane.flow.message or ("",))[0]
        assert not app.drafts.has_any()


@pytest.mark.asyncio
async def test_esc_in_the_wait_cancels_and_keeps_the_draft(tmp_path):
    client, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await write_answer(app, pilot, "まだ")
        await pilot.press("enter", "enter")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause(2.3)
        await settle(app, pilot)
        assert client.sent == []
        assert app.now_tab.pane.box.text == "まだ"
        assert app.drafts.get("answer:101") == "まだ"


@pytest.mark.asyncio
async def test_a_draft_comes_back_in_the_next_start(tmp_path):
    _, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await write_answer(app, pilot, "書きかけ")
        await pilot.pause()
    _, again = make_app(tmp_path)
    async with again.run_test(size=SIZE) as pilot:
        await settle(again, pilot)
        assert again.now_tab.pane.box.text == "書きかけ"


@pytest.mark.asyncio
async def test_a_rewritten_ask_is_not_answered_and_the_draft_stays(tmp_path):
    client, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await write_answer(app, pilot, "Bで")
        client.world.asks[101]["context"] = "前提が変わった"  # 読んだ後で書き換わる
        await pilot.press("enter", "enter")
        await pilot.pause(2.3)
        await settle(app, pilot, 0.3)
        pane = app.now_tab.pane
        assert len(client.sent) == 1
        assert client.world.asks[101]["status"] == "open"
        assert pane.box.text == "Bで"
        assert "書き換わ" in pane.flow.message[0]
        # 新しい版を出し直したので、確かめてから送れば通る
        await pilot.press("enter", "enter")
        await pilot.pause(2.3)
        await settle(app, pilot, 0.3)
        assert client.world.asks[101]["status"] == "answered"


@pytest.mark.asyncio
async def test_a_choice_button_fills_the_draft_without_sending(tmp_path):
    client, app = make_app(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        button = next(b for b in app.now_tab.pane.query(Button) if b.name == "choice-0")
        await pilot.click(button)
        await pilot.pause()
        assert app.now_tab.pane.box.text == "A 全経路を通す"
        assert client.sent == []


@pytest.mark.asyncio
async def test_q_with_a_draft_asks_once_more_before_quitting(tmp_path):
    _, app = make_app(tmp_path)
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


@pytest.mark.asyncio
async def test_narrow_terminal_still_shows_the_queue_and_the_answer(tmp_path):
    _, app = make_app(tmp_path)
    async with app.run_test(size=(80, 30)) as pilot:
        await settle(app, pilot)
        assert app.has_class("-narrow")
        assert app.now_tab.pane.ask is not None
