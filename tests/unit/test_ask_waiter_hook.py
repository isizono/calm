"""掲示板の問いの宛先を突き止める台帳の、問いを出した窓が分からない場合。"""

from hooks import ask_waiter_hook


def test_question_without_known_asker_is_not_alive():
    # asker が None（問いを出した窓が分からない）なら、台帳も生存表も見ずに「生きていない」とする。
    # 作業の番号だけは呼び出し元の値をそのまま返す。
    windows = ask_waiter_hook._BoardWindows(None)  # 接続を使わないことも確かめる
    assert windows.asker_window(None, 7) == (False, 7)
