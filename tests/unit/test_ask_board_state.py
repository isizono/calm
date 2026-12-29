"""askボードの操作（誤送信防止・下書き・取り下げ/見送りの可否）のテスト。"""
from src.ask_board import state as st
from src.ask_board.app import normalize_key

OPEN = {"id_raw": 1, "status": "open", "choices": ["A: はい", "B: いいえ"], "triage": None}
ANSWERED = {"id_raw": 2, "status": "answered", "choices": None, "triage": None}
DISMISSED = {"id_raw": 3, "status": "dismissed", "choices": None, "triage": "dismiss"}


def _board(*asks):
    board = st.BoardState()
    board.set_asks(list(asks))
    return board


def _type(board, text, now=0.0):
    for ch in text:
        board.handle_key(ch, now)


def test_answer_is_sent_only_after_two_enters_and_the_delay():
    board = _board(OPEN)
    board.handle_key("a", 0)
    _type(board, "はい")
    assert board.handle_key("ENTER", 0) == []
    assert board.mode == st.INPUT
    assert board.handle_key("ENTER", 0) == []
    assert board.mode == st.COUNTDOWN
    assert board.tick(st.SEND_DELAY_SECONDS - 0.1) == []
    assert board.tick(st.SEND_DELAY_SECONDS) == [st.Effect("submit", st.ANSWER, 1, "はい")]
    assert board.mode == st.SENDING


def test_any_key_during_countdown_cancels_and_keeps_draft():
    board = _board(OPEN)
    board.handle_key("a", 0)
    _type(board, "はい")
    board.handle_key("ENTER", 0)
    board.handle_key("ENTER", 0)
    assert board.handle_key("x", 1.0) == []
    assert board.mode == st.INPUT
    assert board.draft == "はい"
    assert board.tick(10.0) == []


def test_an_unnamed_key_during_countdown_also_cancels():
    board = _board(OPEN)
    board.handle_key("a", 0)
    _type(board, "はい")
    board.handle_key("ENTER", 0)
    board.handle_key("ENTER", 0)
    board.handle_key("OTHER", 0.5)
    assert board.mode == st.INPUT
    assert board.tick(10.0) == []


def test_pasted_enters_become_newlines_and_never_start_a_send():
    board = _board(OPEN)
    board.handle_key("a", 0)
    for key in ["一", "ENTER", "ENTER", "二", "ENTER", "ENTER"]:
        board.handle_key(key, 0, pasted=True)
    assert board.draft == "一\n\n二\n\n"
    assert board.mode == st.INPUT
    assert board.tick(100.0) == []


def test_typing_after_one_enter_inserts_a_newline_instead_of_sending():
    board = _board(OPEN)
    board.handle_key("a", 0)
    _type(board, "一行目")
    board.handle_key("ENTER", 0)
    _type(board, "二行目")
    assert board.draft == "一行目\n二行目"
    assert board.mode == st.INPUT


def test_empty_draft_is_never_sent():
    board = _board(OPEN)
    board.handle_key("a", 0)
    board.handle_key(" ", 0)
    board.handle_key("ENTER", 0)
    board.handle_key("ENTER", 0)
    assert board.mode == st.INPUT
    assert board.tick(100.0) == []


def test_choice_key_fills_the_draft_but_does_not_send():
    board = _board(OPEN)
    board.handle_key("2", 0)
    assert (board.mode, board.draft) == (st.INPUT, "B: いいえ")
    assert board.tick(100.0) == []


def test_withdraw_is_refused_for_answered_and_dismiss_for_open_asks():
    board = _board(ANSWERED, OPEN, DISMISSED)
    board.handle_key("w", 0)
    assert board.mode == st.BROWSE
    board.handle_key("d", 0)
    assert (board.mode, board.input_kind, board.input_ask_id) == (st.INPUT, st.DISMISS, 2)
    board.handle_key("ESC", 0)
    board.handle_key("j", 0)
    board.handle_key("d", 0)
    assert board.mode == st.BROWSE
    board.handle_key("w", 0)
    assert (board.mode, board.input_kind, board.input_ask_id) == (st.INPUT, st.WITHDRAW, 1)
    board.handle_key("ESC", 0)
    board.handle_key("j", 0)
    board.handle_key("d", 0)
    assert board.mode == st.BROWSE


def test_failed_send_returns_to_input_with_draft_kept():
    board = _board(OPEN)
    board.handle_key("a", 0)
    _type(board, "はい")
    board.handle_key("ENTER", 0)
    board.handle_key("ENTER", 0)
    board.tick(st.SEND_DELAY_SECONDS)
    board.on_submit_error("届かない")
    assert (board.mode, board.draft) == (st.INPUT, "はい")
    assert board.message[1] == st.ERROR


def test_successful_send_clears_draft_and_reloads():
    board = _board(OPEN)
    board.handle_key("a", 0)
    _type(board, "はい")
    effects = board.on_submit_ok({"blocked_activities": [{"id": 9}]})
    assert effects == [st.Effect("reload")]
    assert board.drafts == {}
    assert board.mode == st.BROWSE


def test_quit_with_unsent_draft_needs_a_second_q():
    board = _board(OPEN)
    board.handle_key("a", 0)
    _type(board, "途中")
    board.handle_key("ESC", 0)
    assert board.handle_key("q", 0) == []
    assert board.handle_key("q", 0) == [st.Effect("quit")]


def test_reload_keeps_the_selected_ask_by_id():
    board = _board(OPEN, ANSWERED)
    board.handle_key("j", 0)
    board.set_asks([DISMISSED, ANSWERED])
    assert board.current["id_raw"] == 2


def test_normalize_key_maps_enter_escape_and_japanese_text():
    assert normalize_key("\n") == "ENTER"
    assert normalize_key("\x1b") == "ESC"
    assert normalize_key("あ") == "あ"


def test_header_shows_the_human_count_and_splits_off_waits_without_a_question():
    board = _board(OPEN)
    assert board.human_label() == ""
    board.human_waiting = {"total": 3, "asks": 3, "conditions": 0}
    assert board.human_label() == "本人が答える 3件"
    board.human_waiting = {"total": 5, "asks": 3, "conditions": 2}
    assert board.human_label() == "本人が答える 5件（うち作業の条件2）"
