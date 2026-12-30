"""一覧タブの操作（表示・絞り込み・状態の変更・条件の解決・取り消し）のテスト。"""
from src.cli.core import work as st

LABELS = {"ask": "人の回答待ち", "human": "人の作業待ち", "dep": "依存先待ち", "children": "子待ち",
          "stalled": "止まってる", "working": "進行中", "idle": "未着手", "done": "完了"}


def _item(id_, kind, holder="claude", *, status="in_progress", hours=1, parents=(), children=(), roots=(),
          title=None, goal=None, domains=("app",), tags=()):
    return {
        "id": id_,
        "title": title or f"作業{id_}",
        "status": status,
        "domains": list(domains),
        "tags": list(tags),
        "hours_since_touch": hours,
        "stop": {"kind": kind, "holder": holder, "label": LABELS.get(kind, kind), "reason": "",
                 "root_causes": list(roots)},
        "stuck": kind in st.STUCK_KINDS,
        "parents": list(parents),
        "children": list(children),
        "goal": goal,
    }


def _board(*items, **kwargs):
    board = st.ListState(**kwargs)
    counts = {}
    for item in items:
        if item["status"] != "completed":
            counts[item["stop"]["kind"]] = counts.get(item["stop"]["kind"], 0) + 1
    board.set_board({"activities": list(items), "counts": counts, "kind_labels": LABELS})
    return board


def _ids(board):
    return [row.id for row in board.rows]


HUMAN_GOAL = {"closed": False, "conditions": [
    {"id": 51, "statement": "見てもらう", "actor": "human", "state": "open", "bound_type": None},
    {"id": 52, "statement": "ベンダー", "actor": "external", "state": "open", "bound_type": None},
    {"id": 53, "statement": "Claudeの仕事", "actor": "claude", "state": "open", "bound_type": None},
]}


def test_stuck_view_puts_human_held_work_first_then_longest_waiting():
    board = _board(
        _item(1, "stalled", hours=50),
        _item(2, "dep", "human", hours=3),
        _item(3, "ask", "human", hours=10),
        _item(4, "working"),
        _item(5, "stalled", hours=80),
    )
    assert _ids(board) == [3, 2, 5, 1]


def test_all_view_hides_completed_until_x_shows_them():
    items = (
        _item(1, "children", children=[2, 3]),
        _item(2, "ask", "human", parents=[1]),
        _item(3, "done", status="completed", parents=[1]),
        _item(4, "idle", status="pending"),
    )
    board = _board(*items, view=st.VIEW_ALL)
    assert sorted(_ids(board)) == [1, 2, 4]

    board.handle_key("x")  # 完了した作業も出す
    assert sorted(_ids(board)) == [1, 2, 3, 4]


def test_filters_by_holder_kind_domain_and_text_and_esc_clears_them():
    board = _board(
        _item(1, "ask", "human", domains=["app"], title="配色を決める"),
        _item(2, "stalled", domains=["infra"]),
        _item(3, "dep", "human", domains=["infra"]),
    )
    board.handle_key("@")
    assert _ids(board) == [1, 3]
    board.handle_key("d")
    assert board.domain_filter == "app"
    assert _ids(board) == [1]
    board.handle_key("ESC")
    assert _ids(board) == [1, 3, 2]
    board.handle_key("/")
    for ch in "配色":
        board.handle_key(ch)
    assert _ids(board) == [1]
    board.handle_key("ENTER")
    assert board.mode == st.BROWSE and board.query == "配色"
    board.handle_key("ESC")
    board.handle_key("f")
    assert board.kind_filter == "ask"
    assert _ids(board) == [1]


def test_filtering_by_a_non_stuck_kind_moves_to_the_all_view():
    board = _board(_item(1, "ask", "human"), _item(2, "working"))
    for _ in range(4):
        board.handle_key("f")
        if board.kind_filter == "working":
            break
    assert board.view == st.VIEW_ALL
    assert _ids(board) == [2]


def test_o_jumps_to_the_root_cause_even_when_it_is_not_in_the_current_view():
    board = _board(_item(1, "dep", "human", roots=[2]), _item(2, "working"))
    assert _ids(board) == [1]
    board.handle_key("o")
    assert board.view == st.VIEW_ALL
    assert board.current["id"] == 2


def test_complete_asks_for_a_reason_and_can_be_undone_once():
    board = _board(_item(1, "stalled"))
    board.handle_key("c")
    assert board.mode == st.INPUT and board.input_target_label() == "#1"
    for ch in "済んだ":
        board.handle_key(ch)
    effects = board.handle_key("ENTER")
    assert effects == [st.Effect("set_status", activity_id=1, status="completed", reason="済んだ", prev_status="in_progress")]
    board.on_done(effects[0])
    assert board.handle_key("U") == [st.Effect("set_status", activity_id=1, status="in_progress")]
    board.on_done(st.Effect("set_status", activity_id=1, status="in_progress"))
    assert board.handle_key("U") == []
    assert board.message == ("Nothing to undo", st.WARN)


def test_enter_that_arrived_with_pasted_text_does_not_submit():
    board = _board(_item(1, "stalled"))
    board.handle_key("c")
    board.handle_key("x", pasted=True)
    assert board.handle_key("ENTER", pasted=True) == []
    assert board.mode == st.INPUT


def test_snooze_shelve_pending_and_already_in_that_status():
    board = _board(_item(1, "idle", status="pending"), view=st.VIEW_ALL)
    assert board.handle_key("p") == []
    assert "already Pending" in board.message[0]
    assert board.handle_key("s") == [st.Effect("set_status", activity_id=1, status="snoozed", prev_status="pending")]
    assert board.handle_key("S") == [st.Effect("set_status", activity_id=1, status="shelved", prev_status="pending")]


def test_resolving_picks_among_human_and_external_conditions_and_needs_a_note():
    board = _board(_item(1, "human", "human", goal=HUMAN_GOAL))
    assert [c["id"] for c in board.resolvable_conditions(board.current)] == [51, 52]
    board.handle_key("y")
    assert board.mode == st.PICK
    board.handle_key("2")
    assert board.mode == st.INPUT and board.input_target_label() == '"ベンダー"'
    assert board.handle_key("ENTER") == []
    assert board.message == ("Not sent: the reason is empty", st.WARN)
    board.handle_key("n")
    board.handle_key("1")
    for ch in "不要":
        board.handle_key(ch)
    assert board.handle_key("ENTER") == [st.Effect("resolve", condition_id=51, state="waived", reason="不要")]


def test_resolving_without_open_human_conditions_says_so():
    board = _board(_item(1, "stalled"))
    board.handle_key("y")
    assert board.mode == st.BROWSE
    assert board.message[1] == st.WARN


def test_progress_is_requested_once_per_selection_and_dropped_on_reload():
    items = (_item(1, "stalled"),)
    board = _board(*items)
    assert board.needs_progress() == 1
    board.set_progress(1, {"logs": [], "prs": []})
    assert board.needs_progress() is None
    assert board.handle_key("P") == []  # PRが無ければ調べない
    board.set_progress(1, {"logs": [], "prs": [{"url": "https://github.com/o/r/pull/1"}]})
    assert board.handle_key("P") == [st.Effect("pr_status", activity_id=1)]
    board.set_board({"activities": list(items), "counts": {}, "kind_labels": LABELS})
    assert board.needs_progress() == 1


def test_status_keys_that_arrive_in_a_pasted_batch_change_nothing():
    board = _board(_item(1, "stalled"))
    for key in ("s", "S", "p", "U"):
        assert board.handle_key(key, pasted=True) == []
    assert board.message[1] == st.WARN
    assert board.handle_key("s") == [st.Effect("set_status", activity_id=1, status="snoozed", prev_status="in_progress")]


def test_o_pressed_again_moves_to_the_next_root_cause():
    board = _board(_item(1, "dep", "human", roots=[2, 3]), _item(2, "working"), _item(3, "ask", "human"))
    board.jump_to(1)
    board.handle_key("o")
    assert board.current["id"] == 2
    board.handle_key("o")
    assert board.current["id"] == 3
    board.handle_key("o")
    assert board.current["id"] == 2


def test_a_completed_activity_reopened_from_the_board_cannot_be_undone_back_to_completed():
    board = _board(_item(1, "done", status="completed"), view=st.VIEW_ALL)
    effect = st.Effect("set_status", activity_id=1, status="pending", prev_status="completed")
    board.on_done(effect)
    assert board.last_change is None
    assert board.handle_key("U") == []


def test_all_view_hides_resting_relatives_unless_resting_is_shown():
    items = (_item(1, "children", roots=[2], children=[2]), _item(2, "resting", status="snoozed", parents=[1]))
    assert _ids(_board(*items, view=st.VIEW_ALL)) == [1]
    assert sorted(_ids(_board(*items, view=st.VIEW_ALL, include_resting=True))) == [1, 2]


def test_conditions_tied_to_records_or_open_asks_are_not_offered_for_resolving():
    goal = {"closed": False, "conditions": [
        {"id": 61, "statement": "記録", "actor": "human", "state": "open", "bound_type": "decision"},
        {"id": 62, "statement": "ask", "actor": "human", "state": "open", "bound_type": "ask", "bound_status": "open"},
        {"id": 63, "statement": "回答済みask", "actor": "human", "state": "open", "bound_type": "ask", "bound_status": "answered"},
        {"id": 64, "statement": "素の条件", "actor": "external", "state": "open", "bound_type": None},
    ]}
    board = _board(_item(1, "human", "human", goal=goal))
    assert [c["id"] for c in board.resolvable_conditions(board.current)] == [63, 64]


def test_enter_answers_the_blocking_ask_or_shows_the_work_in_the_graph():
    """Enter は、その作業を止めているaskがあれば答えに行き、無ければグラフでその作業を出す。"""
    asked = _item(1, "ask", "human")
    asked["asks"] = [{"id": 70, "question": "どちらにする？"}]
    board = _board(asked, _item(2, "stalled", hours=50))
    board.jump_to(1)
    assert board.handle_key("ENTER") == [st.Effect("answer", activity_id=1, ask_id=70)]
    board.jump_to(2)
    assert board.handle_key("ENTER") == [st.Effect("graph", activity_id=2)]


def test_selection_stays_near_its_row_when_the_selected_work_leaves_the_view():
    """選んでいた作業が読み直しで消えたら、先頭へ飛ばず同じ位置（はみ出すなら最後）の行を選ぶ。"""
    items = [_item(i, "stalled", hours=100 - i) for i in range(1, 7)]
    board = _board(*items)
    for _ in range(4):
        board.handle_key("DOWN")
    assert board.current["id"] == 5
    board.set_board({"activities": [i for i in items if i["id"] != 5], "counts": {"stalled": 5}, "kind_labels": LABELS})
    assert board.current["id"] == 6
    board.set_board({"activities": items[:2], "counts": {"stalled": 2}, "kind_labels": LABELS})
    assert board.current["id"] == 2


def test_all_view_count_matches_its_rows_whether_resting_is_hidden_or_shown():
    items = (
        _item(1, "children", children=[2]),
        _item(2, "resting", status="snoozed", parents=[1]),
        _item(3, "resting", status="shelved"),
        _item(4, "done", status="completed"),
    )
    hidden = _board(*items, view=st.VIEW_ALL)
    assert (hidden.view_count(st.VIEW_ALL), len(hidden.rows)) == (1, 1)
    shown = _board(*items, view=st.VIEW_ALL, include_resting=True)
    assert (shown.view_count(st.VIEW_ALL), len(shown.rows)) == (3, 3)


def test_p_before_the_records_arrive_says_they_are_still_loading():
    board = _board(_item(1, "stalled"))
    assert board.needs_progress() == 1
    assert board.handle_key("P") == []
    assert board.message == ("Still reading the records. Press P again once they load", st.INFO)
    board.set_progress(1, {"logs": [], "error": "届かない"})
    assert board.handle_key("P") == []
    assert board.message == ("Could not read the records, so the PRs are unknown (r to reload)", st.WARN)
    board.set_progress(1, {"logs": [], "prs": []})
    board.handle_key("P")
    assert board.message == ("No PR URL in this work's records", st.WARN)


# ---- しばらく触られていない作業を畳む ----

OLD = st.STALE_HOURS + 24


def test_stuck_and_all_fold_work_untouched_for_two_weeks_into_one_row_at_the_end():
    board = _board(
        _item(1, "stalled", hours=OLD + 500),
        _item(2, "stalled", hours=30),
        _item(3, "idle", "human", status="pending", hours=OLD),
        _item(4, "idle", "human", status="pending", hours=5),
    )
    assert _ids(board) == [2, st.FOLD_ROW]
    assert board.folded == 1
    assert board.view_count(st.VIEW_STUCK) == 1  # 札の数は畳んだ分を数えない
    board.switch_view(st.VIEW_ALL)
    assert _ids(board) == [2, 4, st.FOLD_ROW]
    assert board.folded == 2


def test_o_and_enter_on_the_fold_row_show_the_old_work_newest_first_and_fold_it_again():
    board = _board(_item(1, "stalled", hours=OLD + 500), _item(2, "stalled", hours=OLD), _item(3, "stalled", hours=30))
    board.handle_key("O")
    assert _ids(board) == [3, st.FOLD_ROW, 2, 1]
    board.handle_key("END")
    assert board.current["id"] == 1
    board.handle_key("O")
    # 開いた中を選んだまま畳むと、畳んだ行を選ぶ
    assert _ids(board) == [3, st.FOLD_ROW]
    assert board.on_fold_row and board.selected_activity is None
    assert board.handle_key("ENTER") == []
    assert _ids(board) == [3, st.FOLD_ROW, 2, 1]


def test_work_waiting_on_you_running_work_and_orchs_with_fresh_children_never_fold():
    board = _board(
        _item(1, "ask", "human", hours=OLD),
        _item(2, "live", hours=OLD),
        _item(3, "children", hours=OLD, children=[4]),
        _item(4, "working", hours=2, parents=[3]),
        _item(5, "children", hours=OLD, children=[6]),
        _item(6, "stalled", hours=OLD, parents=[5]),
    )
    board.switch_view(st.VIEW_ALL)
    assert set(_ids(board)) == {1, 2, 3, 4, st.FOLD_ROW}
    assert board.folded == 2


def test_running_and_resting_views_do_not_fold():
    board = _board(_item(1, "resting", status="snoozed", hours=OLD), include_resting=True)
    board.switch_view(st.VIEW_RESTING)
    assert _ids(board) == [1]
    assert board.handle_key("O") == []
    assert "Nothing here" in board.message[0]


def test_a_word_filter_searches_the_old_work_too():
    board = _board(_item(1, "stalled", hours=OLD, title="古いバッチ"), _item(2, "stalled", hours=3, title="新しい"))
    board.set_query("バッチ")
    assert _ids(board) == [1]


def test_jumping_to_folded_work_opens_the_fold():
    board = _board(_item(1, "stalled", hours=OLD), _item(2, "stalled", hours=3))
    assert board.jump_to(1)
    assert board.show_stale and board.current["id"] == 1


def test_human_turns_follow_the_server_order_even_when_others_waited_longer():
    first, second, third = _item(1, "human", "human", hours=1), _item(2, "ask", "human", hours=90), _item(
        3, "ask", "human", hours=5)
    for rank, item in enumerate((first, third, second), start=1):
        item["stop"]["rank"] = rank
    board = _board(second, third, first, _item(4, "stalled", hours=200))

    assert _ids(board) == [1, 3, 2, 4]


def test_human_total_comes_from_the_server_and_is_absent_on_an_old_one():
    board = _board(_item(1, "ask", "human"))
    assert board.human_total is None
    board.set_board({"activities": [], "human_waiting": {"total": 6}})
    assert board.human_total == 6
