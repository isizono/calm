"""作業ボードの操作（表示・絞り込み・ツリー・状態の変更・条件の解決・取り消し）のテスト。"""
from src.work_board import state as st
from src.work_board.app import normalize_key

LABELS = {"ask": "人の回答待ち", "human": "人の作業待ち", "dep": "依存先待ち", "children": "子待ち",
          "stalled": "止まってる", "working": "進行中", "idle": "未着手", "done": "完了"}


def _item(id_, kind, holder="claude", *, status="in_progress", hours=1, parents=(), children=(), roots=(),
          title=None, goal=None, domains=("calm",), tags=()):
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
    board = st.BoardState(**kwargs)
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


def test_all_view_hides_completed_and_tree_nests_children_under_parents():
    items = (
        _item(1, "children", children=[2, 3]),
        _item(2, "ask", "human", parents=[1]),
        _item(3, "done", status="completed", parents=[1]),
        _item(4, "idle", status="pending"),
    )
    board = _board(*items, view=st.VIEW_ALL)
    assert sorted(_ids(board)) == [1, 2, 4]

    board.handle_key("2")
    assert board.view == st.VIEW_TREE
    assert [(r.id, r.depth) for r in board.rows] == [(1, 0), (2, 1), (4, 0)]
    board.handle_key("x")  # 完了した子も出す
    assert [(r.id, r.depth) for r in board.rows] == [(1, 0), (2, 1), (3, 1), (4, 0)]


def test_tree_collapse_and_expand_keep_the_selection():
    board = _board(_item(1, "children", children=[2]), _item(2, "ask", "human", parents=[1]), view=st.VIEW_TREE)
    board.handle_key("ENTER")
    assert _ids(board) == [1]
    board.handle_key("RIGHT")
    assert _ids(board) == [1, 2]
    board.handle_key("DOWN")
    board.handle_key("LEFT")  # 子の上では親へ戻る
    assert board.current["id"] == 1


def test_filters_by_holder_kind_domain_and_text_and_esc_clears_them():
    board = _board(
        _item(1, "ask", "human", domains=["calm"], title="配色を決める"),
        _item(2, "stalled", domains=["infra"]),
        _item(3, "dep", "human", domains=["infra"]),
    )
    board.handle_key("@")
    assert _ids(board) == [1, 3]
    board.handle_key("d")
    assert board.domain_filter == "calm"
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
    assert board.view == st.VIEW_TREE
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
    assert board.message == ("戻せる変更は無い", st.WARN)


def test_enter_that_arrived_with_pasted_text_does_not_submit():
    board = _board(_item(1, "stalled"))
    board.handle_key("c")
    board.handle_key("x", pasted=True)
    assert board.handle_key("ENTER", pasted=True) == []
    assert board.mode == st.INPUT


def test_snooze_shelve_pending_and_already_in_that_status():
    board = _board(_item(1, "idle", status="pending"), view=st.VIEW_ALL)
    assert board.handle_key("p") == []
    assert "もう未着手" in board.message[0]
    assert board.handle_key("s") == [st.Effect("set_status", activity_id=1, status="snoozed", prev_status="pending")]
    assert board.handle_key("S") == [st.Effect("set_status", activity_id=1, status="shelved", prev_status="pending")]


def test_resolving_picks_among_human_and_external_conditions_and_needs_a_note():
    board = _board(_item(1, "human", "human", goal=HUMAN_GOAL))
    assert [c["id"] for c in board.resolvable_conditions(board.current)] == [51, 52]
    board.handle_key("y")
    assert board.mode == st.PICK
    board.handle_key("2")
    assert board.mode == st.INPUT and board.input_target_label() == "「ベンダー」"
    assert board.handle_key("ENTER") == []
    assert board.message == ("理由が空なので送らなかった", st.WARN)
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


def test_tab_moves_focus_to_the_detail_where_arrows_scroll():
    board = _board(_item(1, "stalled"), _item(2, "stalled"))
    board.handle_key("TAB")
    assert board.focus == st.FOCUS_DETAIL
    board.handle_key("DOWN")
    board.handle_key("DOWN")
    assert (board.current["id"], board.scroll) == (1, 2)
    board.handle_key("TAB")
    board.handle_key("DOWN")
    assert (board.current["id"], board.scroll) == (2, 0)


def test_progress_is_requested_once_per_selection_and_dropped_on_reload():
    items = (_item(1, "stalled"),)
    board = _board(*items)
    assert board.needs_progress() == 1
    board.set_progress(1, {"logs": [], "prs": []})
    assert board.needs_progress() is None
    assert board.handle_key("g") == []  # PRが無ければ調べない
    board.set_progress(1, {"logs": [], "prs": [{"url": "https://github.com/o/r/pull/1"}]})
    assert board.handle_key("g") == [st.Effect("pr_status", activity_id=1)]
    board.set_board({"activities": list(items), "counts": {}, "kind_labels": LABELS})
    assert board.needs_progress() == 1


def test_normalize_key_names_tab_and_back_tab():
    import curses

    assert normalize_key("\t") == "TAB"
    assert normalize_key(curses.KEY_BTAB) == "BTAB"
    assert normalize_key("@") == "@"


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
    board = _board(_item(1, "done", status="completed"), view=st.VIEW_TREE)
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


def test_enter_in_the_stuck_and_all_views_opens_the_tree_at_that_work():
    """Enter は止まってる所・全部の表示ではツリーに切り替え、選んでいた作業をツリーで選ぶ
    （同じ表示の同じ行を選び直すだけで終わらない）。絞り込みもツリー側で外す。"""
    items = (
        _item(1, "children", children=[2]),
        _item(2, "stalled", hours=50, parents=[1]),
        _item(3, "stalled", hours=10),
    )
    board = _board(*items)
    board.handle_key("@")  # 人の番だけ（該当なし）→ 外してから選ぶ
    board.handle_key("@")
    board.handle_key("/")
    for ch in "作業2":
        board.handle_key(ch)
    board.handle_key("ENTER")
    assert (board.view, board.current["id"]) == (st.VIEW_STUCK, 2)
    board.handle_key("ENTER")
    assert board.view == st.VIEW_TREE
    assert board.current["id"] == 2
    assert board.query == ""
    assert _ids(board) == [1, 2, 3]

    board = _board(*items, view=st.VIEW_ALL)
    board.jump_to(3)
    board.handle_key("ENTER")
    assert (board.view, board.current["id"]) == (st.VIEW_TREE, 3)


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


def test_end_and_home_in_the_detail_pane_scroll_the_detail_and_keep_the_selection():
    board = _board(_item(1, "stalled", hours=50), _item(2, "stalled", hours=40), _item(3, "stalled", hours=30))
    board.handle_key("TAB")
    board.handle_key("DOWN")
    board.handle_key("END")
    assert board.current["id"] == 1
    assert board.scroll > 1
    board.handle_key("HOME")
    assert (board.current["id"], board.scroll) == (1, 0)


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


def test_g_before_the_records_arrive_says_they_are_still_loading():
    board = _board(_item(1, "stalled"))
    assert board.needs_progress() == 1
    assert board.handle_key("g") == []
    assert board.message == ("記録をまだ読んでいる。読めてからもう一度 g を押して", st.INFO)
    board.set_progress(1, {"logs": [], "error": "届かない"})
    assert board.handle_key("g") == []
    assert board.message == ("記録を読めなかったのでPRが分からない（r で読み直す）", st.WARN)
    board.set_progress(1, {"logs": [], "prs": []})
    board.handle_key("g")
    assert board.message == ("この作業の記録にPRのURLが無い", st.WARN)


def test_tree_filter_shows_the_path_to_a_deep_match_and_checks_each_work_once(monkeypatch):
    """ツリーの絞り込みは、合う作業へ下りていく祖先を残す。打つたびに作り直すので、
    作業ごとに部分木を辿り直さず、1回の作り直しで各作業を1度だけ照らす。"""
    n = 40
    items = [
        _item(i, "children", children=[i + 1] if i < n else [], parents=[i - 1] if i > 1 else [], title=f"段{i}")
        for i in range(1, n + 1)
    ]
    items.append(_item(n + 1, "stalled", title="ほか"))
    board = _board(*items, view=st.VIEW_TREE)
    calls: list[int] = []
    original = st.BoardState._matches

    def spy(self, item):
        calls.append(item["id"])
        return original(self, item)

    monkeypatch.setattr(st.BoardState, "_matches", spy)
    board.query = f"段{n}"
    board.rebuild()
    assert _ids(board) == list(range(1, n + 1))
    assert sorted(calls) == list(range(1, n + 2))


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
