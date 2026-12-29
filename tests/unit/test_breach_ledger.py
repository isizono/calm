"""人とのやりとりの破れを数えて返すテスト

人の発話の言い回しで窓に台帳へ積むよう頼むこと、積んだ破れに作業のidを補うこと、
同じ作業にcheck_inした次の窓へ返すこと、まだ返していない破れの作業の題を
check_inしていない窓の最初の一言に添えることを見る。
"""
import contextlib

import pytest

import src.services.embedding_service as emb
from hooks.breach_cue import (
    breach_cue_text,
    match_breach,
    unreturned_breach_line,
)
from src.db import get_connection
from src.services import breach_service
from src.services import signal_service as ss
from src.services.activity_service import add_activity
from src.services.checkin_tier_service import collect_and_assemble


@pytest.fixture(autouse=True)
def disable_embedding(monkeypatch):
    monkeypatch.setattr(emb, "_server_initialized", False)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)


def _sql(query: str, *params) -> None:
    with contextlib.closing(get_connection()) as conn:
        conn.execute(query, params)
        conn.commit()


_CWD = "/work/todo"


def _session(session_id: str, cwd: str = _CWD, activity_id: int | None = None) -> None:
    _sql(
        "INSERT INTO sessions (session_id, id_kind, cwd, last_checkin_activity_id) VALUES (?, 'bridge', ?, ?)",
        session_id, cwd, activity_id,
    )


def _activity(title: str = "CSVの書き出しを足す") -> int:
    return add_activity(title, "d", ["domain:todo", "intent:discuss"], check_in=False)["activity_id"]


@pytest.mark.parametrize(
    "prompt, kind",
    [
        ("それ前にも言ったよ。区切りはセミコロン", "precedent_miss"),
        ("さっき言ったじゃん", "precedent_miss"),
        ("区切りはさっき答えたよ", "precedent_miss"),
        ("宛先は昨日伝えたじゃん", "precedent_miss"),
        ("保存先はもう決めたはず", "precedent_miss"),
        ("何度も答えさせないで", "precedent_miss"),
        ("また同じ質問？", "precedent_miss"),
        ("宛先は記録に書いてあるから聞かないで", "precedent_miss"),
        ("区切りは前にも言ったけどセミコロン", "precedent_miss"),
        ("さっき言ったのにまた違う形になってる", "precedent_miss"),
        ("それさっき言ったんだけど", "precedent_miss"),
        ("保存先はもう決めたはずなのに", "precedent_miss"),
        ("昨日決めたよね？", "precedent_miss"),
        ("二度言わせないで", "precedent_miss"),
        ("何回言わせるの", "precedent_miss"),
        ("何回も同じことを聞かないで", "precedent_miss"),
        ("また同じこと聞いてる", "precedent_miss"),
        ("また聞くの？", "precedent_miss"),
        ("それ勝手に決めないで", "custom:silent_decision"),
        ("列の名前を勝手に変えてる", "custom:silent_decision"),
        ("それ前と逆だよね", "custom:human_found_conflict"),
        ("さっき言ってたことと違う", "custom:human_found_conflict"),
        ("昨日の説明と食い違ってるよ", "custom:human_found_conflict"),
        ("前の決定と矛盾してる", "custom:human_found_conflict"),
    ],
)
def test_match_breach_finds_kind_from_human_phrase(prompt, kind):
    assert match_breach(prompt) == kind


def test_match_breach_ignores_ordinary_request():
    assert match_breach("CSVの書き出し、ヘッダー行も付けて") is None
    assert match_breach(None) is None


@pytest.mark.parametrize(
    "prompt",
    [
        "前に伝えたとおり直して",
        "さっき言ったやつをコミットして",
        "前に言った件の続きをやって",
        "番号は勝手に決めていいよ",
        "古い出力は勝手に消して",
        "そこは勝手に進めちゃって",
        "前と違って読みやすくなった",
        "前と違うやり方で書いて",
        "期限を決めたら教えて",
        "名前に言った人の列を足して",
        "さっき言ったの直して",
        "さっき言った、あの関数を直して",
        "さっき言ったのにして",
        "昨日決めたはずのファイルを開いて",
        "もう決めたはずなので進めて",
        "前に言ったけどAPIはRESTで",
        "もう言ったけど、Aで進めて",
        "前にも言ったとおり直して",
        "もう言ったっけ？確認して",
        "前に言った？",
        "先方にはさっき伝えたよ",
        "もう決まったよね、進めて",
        "やっと名前が決まったね",
        "部長が決めたって",
        "また同じ質問のテストを足して",
        "また同じ話題で一本書いて",
        "また聞くので控えておいて",
        "何度も答えを確かめて",
        "何度も言い換えて試して",
        "お客さんに何度も聞かれるので手引きを作って",
        "チャットボットに敬語を言わせないで",
        "一度言ったことを覚える機能を足して",
        "記録に残すか聞かないと進めない",
        "先方に聞いてから進めて",
        "前と違う場所に置いて",
        "前と逆の順で並べて",
        "前の説明と矛盾しないように書いて",
        "話が食い違ってないか見て",
    ],
)
def test_match_breach_ignores_go_ahead_permission_and_praise(prompt):
    assert match_breach(prompt) is None


def test_breach_cue_text_asks_window_to_record_with_route():
    text = breach_cue_text("それ前にも言ったよ")
    assert 'report_signal(kind="precedent_miss"' in text
    assert '"route"' in text


def test_fill_activity_id_uses_last_checkin_of_session(temp_db):
    act = _activity()
    _sql("INSERT INTO sessions (session_id, id_kind, last_checkin_activity_id) VALUES ('s-c', 'bridge', ?)", act)
    with contextlib.closing(get_connection()) as conn:
        ctx = breach_service.fill_activity_id(conn, "precedent_miss", {"route": "A"}, "s-c")
        assert ctx == {"route": "A", "activity_id": act}
        # 渡されたactivity_idは上書きしない
        assert breach_service.fill_activity_id(conn, "precedent_miss", {"activity_id": 999}, "s-c") == {
            "activity_id": 999
        }
        # 破れでない種類は触らない
        assert breach_service.fill_activity_id(conn, "friction", None, "s-c") is None


def test_checkin_of_next_window_gets_breach_and_marks_returned(temp_db):
    act = _activity()
    _session("s-c")
    ss.record_signal(
        "precedent_miss", "二度聞き: CSVの区切り", context={"route": "C", "activity_id": act}, session_id="s-c"
    )
    with contextlib.closing(get_connection()) as conn:
        assert [r["title"] for r in breach_service.recent_unreturned(conn, _CWD)] == ["CSVの書き出しを足す"]

    anchor = collect_and_assemble(act, session_id="s-d")["anchor"]
    items = anchor["breaches"]["items"]
    assert items[0]["summary"] == "二度聞き: CSVの区切り"
    assert items[0]["kind"] == "二度聞き"
    assert items[0]["route"] == "C"
    assert "聞き返し" in anchor["breaches"]["note"]

    # 別の窓へ返したので、まだ返していない一覧からは外れる
    with contextlib.closing(get_connection()) as conn:
        assert breach_service.recent_unreturned(conn, _CWD) == []


def test_checkin_by_reporting_window_does_not_mark_returned(temp_db):
    act = _activity()
    _session("s-c")
    ss.record_signal(
        "precedent_miss", "二度聞き: CSVの区切り", context={"route": "A", "activity_id": act}, session_id="s-c"
    )
    assert collect_and_assemble(act, session_id="s-c")["anchor"]["breaches"]["items"]
    with contextlib.closing(get_connection()) as conn:
        assert len(breach_service.recent_unreturned(conn, _CWD)) == 1


def test_checkin_without_breach_has_no_breaches_key(temp_db):
    act = _activity()
    ss.record_signal("friction", "使いにくい", context={"activity_id": act})
    assert "breaches" not in collect_and_assemble(act, session_id="s-d")["anchor"]


def test_unreturned_breach_line_names_answer_and_activity(temp_db):
    assert unreturned_breach_line(_CWD) is None
    act = _activity()
    _session("s-c")
    ss.record_signal(
        "precedent_miss", "二度聞き: 経理向けCSVの区切りはセミコロン", context={"activity_id": act}, session_id="s-c"
    )
    line = unreturned_breach_line(_CWD)
    assert "- 二度聞き: 経理向けCSVの区切りはセミコロン（作業「CSVの書き出しを足す」）" in line
    assert "check_in" in line


def _breach_before_activity(summary: str = "二度聞き: CSVの区切りはセミコロン") -> int:
    """窓Cが作業を作る前に積み、その後に check_in した形（台帳の行に作業の番号が無い）。"""
    _session("s-c")
    ss.record_signal("precedent_miss", summary, context={"route": "A"}, session_id="s-c")
    act = _activity()
    _sql("UPDATE sessions SET last_checkin_activity_id = ? WHERE session_id = 's-c'", act)
    return act


def test_breach_without_activity_id_is_read_through_session_checkin(temp_db):
    act = _breach_before_activity()
    with contextlib.closing(get_connection()) as conn:
        rows = breach_service.recent_unreturned(conn, _CWD)
    assert rows == [{"summary": "二度聞き: CSVの区切りはセミコロン", "activity_id": act, "title": "CSVの書き出しを足す"}]


def test_breach_is_not_shown_to_window_in_other_cwd(temp_db):
    _breach_before_activity()
    assert unreturned_breach_line("/somewhere/else") is None
    assert unreturned_breach_line(None) is None
    assert unreturned_breach_line(_CWD) is not None


def test_breach_without_activity_id_is_not_shown_after_returned(temp_db):
    act = _breach_before_activity()
    items = collect_and_assemble(act, session_id="s-d")["anchor"]["breaches"]["items"]
    assert items[0]["summary"] == "二度聞き: CSVの区切りはセミコロン"
    assert unreturned_breach_line(_CWD) is None


def test_breach_of_window_that_never_made_activity_shows_summary_only(temp_db):
    _session("s-c")
    ss.record_signal("precedent_miss", "CSVの区切りはセミコロン", context={"route": "A"}, session_id="s-c")
    line = unreturned_breach_line(_CWD)
    # 要約に種類の語が無くても、頭に付けて出す
    assert "- 二度聞き: CSVの区切りはセミコロン\n" in line
    assert "作業「" not in line


def test_unreturned_breach_line_lists_at_most_three(temp_db):
    _session("s-c")
    for i in range(5):
        ss.record_signal("precedent_miss", f"二度聞き: 事柄{i}", context={"route": "A"}, session_id="s-c")
    line = unreturned_breach_line(_CWD)
    assert [x for x in line.splitlines() if x.startswith("- ")] == ["- 二度聞き: 事柄4", "- 二度聞き: 事柄3", "- 二度聞き: 事柄2"]


def test_breach_of_window_without_activity_is_shown_to_next_window_once(temp_db):
    _session("s-c")
    _sql("UPDATE sessions SET cli_session_id = 'cli-c' WHERE session_id = 's-c'")
    ss.record_signal("precedent_miss", "二度聞き: CSVの区切りはセミコロン", context={"route": "A"}, session_id="s-c")

    # 積んだ窓自身の会話には出さず、返した印も付けない
    assert unreturned_breach_line(_CWD, "cli-c") is None
    # 別の窓には1回だけ出し、作業が無く check_in で返せないので、その場で返した印を付ける
    assert "- 二度聞き: CSVの区切りはセミコロン\n" in unreturned_breach_line(_CWD, "cli-d")
    assert unreturned_breach_line(_CWD, "cli-e") is None


def test_breach_of_window_without_known_conversation_is_not_marked_returned(temp_db):
    _session("s-c")
    ss.record_signal("precedent_miss", "二度聞き: CSVの区切りはセミコロン", context={"route": "A"}, session_id="s-c")

    # 積んだ窓の会話が分からなければ、見る窓が積んだ窓かもしれないので印は付けない
    assert unreturned_breach_line(_CWD, "cli-d") is not None
    assert unreturned_breach_line(_CWD, "cli-e") is not None
