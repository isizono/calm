"""答える欄の送り方（Enter 2回・2秒の取り消し待ち・他で閉じた・書き換わった・下書きの保存）のテスト。"""
import json

from src.cli.core import answer as an


def _ask(id_raw=7, *, status="open", version="v1", question="どちらにする？", choices=None, triage=None):
    return {
        "id_raw": id_raw,
        "status": status,
        "question": question,
        "version": version,
        "choices": choices,
        "triage": triage,
        "blocks": [{"id_raw": 3, "status": "in_progress"}],
    }


def _flow(ask=None):
    flow = an.AnswerFlow()
    flow.open(an.ask_target(ask or _ask()))
    return flow


def test_answer_is_sent_only_after_two_enters_and_the_delay():
    flow = _flow()
    assert flow.press_enter("はい", now=0.0) == an.ARMED
    assert flow.tick(10.0) is None  # 1回目のEnterだけでは送らない
    assert flow.press_enter("はい", now=0.1) == an.START
    assert flow.tick(1.9) is None
    submit = flow.tick(2.2)
    assert submit == an.Submit(an.Target("answer", 7, "どちらにする？", "v1", 3), "はい")
    assert flow.mode == an.SENDING


def test_any_cancel_during_the_countdown_keeps_the_draft_and_goes_back_to_editing():
    flow = _flow()
    flow.press_enter("はい", now=0.0)
    flow.press_enter("はい", now=0.1)
    assert flow.cancel() is True
    assert flow.mode == an.EDIT
    assert flow.tick(5.0) is None
    assert flow.message == ("Send cancelled. The draft is kept", an.WARN)
    # Enterも取り消しに使われる（送り直しには、もう一度Enter 2回）
    flow.press_enter("はい", now=6.0)
    flow.press_enter("はい", now=6.1)
    assert flow.press_enter("はい", now=6.5) == an.IGNORED
    assert flow.mode == an.EDIT


def test_pasted_enters_become_newlines_and_never_start_a_send():
    flow = _flow()
    assert flow.press_enter("一行目", now=0.0, pasted=True) == an.NEWLINE
    assert flow.press_enter("一行目\n", now=0.0, pasted=True) == an.NEWLINE
    assert flow.mode == an.EDIT
    assert flow.enter_pending is False


def test_typing_after_one_enter_asks_for_a_newline_instead_of_sending():
    flow = _flow()
    flow.press_enter("はい", now=0.0)
    assert flow.typed() is True  # 入力欄は改行を入れてから文字を入れる
    assert flow.typed() is False
    assert flow.press_enter("はい\nそして", now=1.0) == an.ARMED


def test_empty_draft_is_never_sent():
    flow = _flow()
    assert flow.press_enter("  \n ", now=0.0) == an.EMPTY
    assert flow.press_enter("", now=0.1) == an.EMPTY
    assert flow.mode == an.EDIT
    assert flow.message == ("Empty, so nothing is sent", an.WARN)


def test_withdraw_is_refused_for_answered_and_dismiss_for_open_asks():
    assert an.can_start(an.WITHDRAW, _ask(status="answered")) is not None
    assert an.can_start(an.ANSWER, _ask(status="withdrawn")) is not None
    assert an.can_start(an.DISMISS, _ask()) is not None
    assert an.can_start(an.DISMISS, _ask(status="answered")) is None
    assert an.can_start(an.DISMISS, _ask(status="answered", triage="promote")) is not None


def test_failed_send_returns_to_editing_and_a_409_says_the_ask_was_rewritten():
    flow = _flow()
    flow.press_enter("はい", now=0.0)
    flow.press_enter("はい", now=0.1)
    flow.tick(3.0)
    flow.on_error("届かない")
    assert flow.mode == an.EDIT
    assert flow.message[1] == an.ERROR and "the draft is kept" in flow.message[0]
    flow.press_enter("はい", now=4.0)
    flow.press_enter("はい", now=4.1)
    flow.tick(7.0)
    flow.on_error("ask was rewritten", status=409)
    assert flow.message[1] == an.WARN and "rewritten" in flow.message[0]


def test_successful_send_closes_the_target_and_says_it_was_answered():
    flow = _flow()
    flow.press_enter("はい", now=0.0)
    flow.press_enter("はい", now=0.1)
    flow.tick(3.0)
    flow.on_ok({"blocked_activities": [3, 4]})
    assert flow.target is None
    assert flow.message == ("Answered #7", an.INFO)


def test_an_ask_closed_elsewhere_blocks_sending_but_keeps_the_draft():
    flow = _flow()
    flow.press_enter("はい", now=0.0)
    flow.press_enter("はい", now=0.1)
    flow.refresh(_ask(status="answered"), has_draft=True)
    assert flow.closed is not None and "answered" in flow.closed
    assert flow.mode == an.EDIT  # 送信待ちだったものも止める
    assert flow.tick(5.0) is None
    assert flow.press_enter("はい", now=6.0) == an.BLOCKED
    flow.refresh(None, has_draft=True)
    assert flow.press_enter("はい", now=7.0) == an.BLOCKED


def test_a_rewritten_ask_stops_the_countdown_and_pins_the_new_version():
    flow = _flow()
    flow.press_enter("はい", now=0.0)
    flow.press_enter("はい", now=0.1)
    fresh = flow.refresh(_ask(version="v2"), has_draft=True)
    assert fresh is not None and fresh.version == "v2"
    assert flow.target.version == "v2"
    assert flow.mode == an.EDIT
    assert "rewritten" in flow.message[0]
    assert flow.refresh(_ask(version="v2"), has_draft=True) is None  # 同じ版なら何もしない


def test_the_pin_stays_on_the_same_ask_when_another_is_opened_and_back():
    flow = _flow(_ask(7))
    flow.press_enter("はい", now=0.0)
    flow.open(an.ask_target(_ask(8)))
    assert flow.target.ref == 8
    assert flow.enter_pending is False  # 別のaskへ移ったらEnterの途中は捨てる
    same = an.ask_target(_ask(8))
    flow.press_enter("x", now=1.0)
    flow.open(same)
    assert flow.enter_pending is True  # 同じaskを開き直しても段階はそのまま


def test_condition_targets_name_the_statement_on_success():
    flow = an.AnswerFlow()
    flow.open(an.condition_target({"id": 901, "statement": "ルーターで固定IPを振る"}, an.SATISFY, 31))
    flow.press_enter("振った", now=0.0)
    flow.press_enter("振った", now=0.1)
    submit = flow.tick(3.0)
    assert submit.target.kind == an.SATISFY and submit.target.ref == 901 and not submit.target.is_ask
    flow.on_ok({})
    assert flow.message == ('Marked "ルーターで固定IPを振る" done', an.INFO)


def test_drafts_are_kept_in_a_file_and_restored(tmp_path):
    path = tmp_path / "drafts.json"
    store = an.DraftStore(path)
    store.put("answer:7", "書きかけ")
    store.put("answer:8", "   ")  # 空白だけは残さない
    assert json.loads(path.read_text(encoding="utf-8")) == {"answer:7": "書きかけ"}
    again = an.DraftStore(path)
    assert again.get("answer:7") == "書きかけ"
    assert again.has_any()
    again.put("answer:7", "")
    assert an.DraftStore(path).get("answer:7") == ""


def test_a_broken_draft_file_is_read_as_empty(tmp_path):
    path = tmp_path / "drafts.json"
    path.write_text("{壊れている", encoding="utf-8")
    assert an.DraftStore(path).keys() == []


def test_prune_drops_drafts_of_closed_asks_but_keeps_the_pinned_one(tmp_path):
    store = an.DraftStore(tmp_path / "d.json")
    store.put("answer:1", "a")
    store.put("answer:2", "b")
    store.put("answer:3", "c")
    store.prune(alive={"answer:1"}, keep={"answer:3"})
    assert sorted(store.keys()) == ["answer:1", "answer:3"]
