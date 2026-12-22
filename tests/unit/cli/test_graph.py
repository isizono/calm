"""統合の点と線のグラフの並べ方と描き方のテスト。"""
from src.cli.core import graph
from src.cli.core.model import Snapshot
from tests.unit.cli.fake import World, sample_world


def _snap(world=None):
    return Snapshot((world or sample_world()).snapshot())


def test_root_is_left_goal_is_right_and_layers_follow_dependencies():
    nodes, edges = graph.build(_snap(), 1)
    graph.layout(nodes, edges)
    layer = {k: n.layer for k, n in nodes.items()}
    assert layer[graph.ROOT] == 0
    assert layer[2] == 1  # 要望集め
    assert layer[3] == layer[4] == layer[5] == 2  # 並行して進むものは同じ段
    assert layer[6] == 3 and layer[11] == 4 and layer[13] == 5
    assert layer[graph.GOAL_KEY] == 6
    same_layer = [n.slot for n in nodes.values() if n.layer == 2]
    assert len(set(same_layer)) == 3  # 縦に積む


def test_edge_kinds_parent_dependency_and_goal():
    nodes, edges = graph.build(_snap(), 1)
    kinds = {(e.src, e.dst): e.kind for e in edges}
    assert kinds[(graph.ROOT, 2)] == graph.PARENT
    assert kinds[(2, 3)] == graph.DEP
    assert kinds[(13, graph.GOAL_KEY)] == graph.TO_GOAL


def test_a_nested_orch_expands_in_place_and_its_children_lead_to_what_waited_on_it():
    closed_nodes, _ = graph.build(_snap(), 1)
    assert 8 not in closed_nodes
    nodes, edges = graph.build(_snap(), 1, expanded={7})
    assert {8, 9, 10} <= set(nodes)
    kinds = {(e.src, e.dst): e.kind for e in edges}
    assert kinds[(7, 8)] == graph.PARENT
    assert kinds[(10, 11)] == graph.DEP  # 入れ子の最後から、入れ子を待っていた作業へ
    assert (7, 11) not in kinds


def test_render_draws_box_lines_arrows_and_short_stop_labels():
    picture = graph.render(_snap(), 1)
    text = picture.text()
    assert "◐ 試験範囲を決める" in text
    assert " your answer " in text  # あなたの番は塗った札
    assert "build-box 12m" in text
    assert "─" in text and graph.ARROW in text and "◎" in text
    assert "━" not in text  # 線は細い罫線
    assert any(ch in text for ch in "╭╮╰╯")  # 曲がり角は丸い
    # どの点もクリックでその作業に当たる
    x, y = picture.where(3)
    assert picture.hits[(x, y)] == 3


def test_simple_chain_is_one_straight_row():
    w = World()
    w.act(1, "まとめ役", "children", orch=True)
    w.act(2, "一", "done", parent=1)
    w.act(3, "二", "live", parent=1, after=(2,))
    first = graph.render(_snap(w), 1).text().splitlines()[0]
    assert first.startswith("✶ ────▸✓ 一 ────▸● 二")
    assert first.rstrip().endswith("▸◎")


def test_an_orch_without_children_still_draws_root_to_goal():
    w = World()
    w.act(1, "空の統合", "idle", orch=True)
    assert graph.render(_snap(w), 1).text().splitlines()[0].startswith("✶")
    assert graph.render(_snap(w), 99).rows == []


def test_wide_characters_use_two_cells_with_an_empty_right_half():
    picture = graph.render(_snap(), 1)
    x, y = picture.where(3)
    row = picture.rows[y]
    label_start = x + 2  # 記号と空白の後ろ
    assert row[label_start] == ("試", graph.LABEL)
    assert row[label_start + 1] == ("", graph.LABEL)  # 幅2の字の右半分は空文字（空白を足さない）
    assert row[label_start + 2] == ("験", graph.LABEL)


def test_edges_take_the_colour_of_their_source_state():
    picture = graph.render(_snap(), 1)
    styles = {(e.src, e.dst): graph.edge_style(picture.nodes[e.src], picture.nodes[e.dst]) for e in picture.edges}
    assert styles[(2, 3)] == "done"  # 済んだ作業から出る線は沈める
    assert styles[(3, 6)] == "you"  # あなたの番から出る線は金色
    assert styles[(2, 4)] == "run"  # 動いている作業へ入る線は空色


def test_nested_orch_nodes_carry_a_done_over_total_badge():
    picture = graph.render(_snap(), 1)
    assert picture.nodes[7].badge == "0/3"
    assert "CDNとのやりとり 0/3" in picture.text()


def test_goal_groups_connect_sub_goals_and_show_open_counts_without_a_badge():
    from src.cli.core import goals

    snap = _snap()
    groups = goals.groups(snap)
    first = groups[0]
    assert first.title == "レシピ投稿の仕組みを作り直す"
    assert set(first.goal_ids) == {1, 7, 20, 30, 31}
    edges = {(int(e.src), int(e.dst)) for e in goals.edges_of(snap, goals.goals_of(snap))}
    assert {(7, 1), (30, 1), (20, 30), (31, 30)} <= edges
    picture = goals.render(snap, first.goal_ids)
    text = picture.text()
    # 済んだ数の札は付けない（要らなくなった条件も済みに数えてしまうため）。まだの数とあなたの番の数だけ
    assert "◎ CDNとのやりとり ─" in text and "0/3" not in text and "□" not in text
    assert "3 open · 1 yours" in text
    # 点の鍵とクリックの当たりは、ゴールを持つ作業のid
    x, y = picture.where(30)
    assert picture.hits[(x, y)] == 30


def test_tooltip_drops_markdown_marks_from_the_context():
    from src.cli.core.tooltip import plain_markdown

    assert plain_markdown("## 見出し\n- **全経路**: 漏れが無い\n1. `a`") == "見出し\n• 全経路: 漏れが無い\n• a"


def _assert_no_line_on_text(picture):
    clash = picture.line_cells & picture.text_cells
    assert not clash, f"lines over node text at {sorted(clash)}\n{picture.text()}"


def test_edges_never_overwrite_node_text_in_the_sample_at_any_width():
    from src.cli.core import goals

    snap = _snap()
    for width in (None, 120, 100, 84, 70, 60, 40):
        for expanded in (set(), {7}):
            _assert_no_line_on_text(graph.render(snap, 1, expanded, width))
        _assert_no_line_on_text(goals.render(snap, goals.groups(snap)[0].goal_ids, width))


def test_edges_never_overwrite_node_text_in_crossing_prone_layouts():
    import random

    rng = random.Random(7)
    for _ in range(60):
        count = rng.randint(4, 14)
        nodes = {
            k: graph.Node(k, "●", "作業" * rng.randint(1, 6), "label", "blocked" if k % 2 else "build-box 12m", activity_id=k)
            for k in range(1, count + 1)
        }
        edges = []
        for k in range(2, count + 1):
            for d in rng.sample(range(1, k), min(k - 1, rng.randint(0, 3))):
                edges.append(graph.Edge(d, k, graph.DEP))
        for width in (None, 90, 60):
            fresh = {k: graph.Node(n.key, n.glyph, n.label, n.style, n.stop, activity_id=n.activity_id) for k, n in nodes.items()}
            picture = graph.draw(fresh, edges, graph.layout(fresh, edges, width))
            _assert_no_line_on_text(picture)


def test_a_long_edge_runs_through_its_own_row_past_the_middle_column():
    nodes, edges = graph.build(_snap(), 1)
    plan = graph.layout(nodes, edges)
    # 画像縮小の見直しと検索の計測（段2）から投稿機能のまとめ（段4）への線は、段3に通り道を1つ共にして抜ける
    vias = [v for v in plan.vias.values() if v.layer == 3]
    assert len(vias) == 1
    taken = {nodes[k].slot for k in (6, 7, 12)}
    assert vias[0].slot not in taken
    picture = graph.draw(nodes, edges, plan)
    row = picture.rows[vias[0].y]
    column = plan.columns[3]
    assert {ch for ch, _ in row[vias[0].x:vias[0].x + column]} == {"─"}


def test_layout_fits_the_width_by_tightening_gaps_then_folding_titles():
    snap = _snap()
    roomy = graph.render(snap, 1, width=200)
    assert roomy.fits and roomy.nodes[3].lines == ("試験範囲を決める",)
    tight = graph.render(snap, 1, width=84)
    assert tight.fits and tight.width <= 84
    assert "".join(tight.nodes[3].lines) == "試験範囲を決める" and len(tight.nodes[3].lines) == 2
    too_narrow = graph.render(snap, 1, width=20)
    assert not too_narrow.fits  # 収まらなければいちばん詰めた形で、横にスクロールして見る


def test_wrap_label_folds_at_a_space_or_the_middle_and_keeps_long_vowel_marks_attached():
    assert graph.wrap_label("試験範囲を決める", 10, 2) == ("試験範囲", "を決める")
    assert graph.wrap_label("Fix the README typo now", 12, 2) == ("Fix the", "README typo…")
    assert graph.wrap_label("サーバーの設定", 12, 2) == ("サーバー", "の設定")
    assert graph.wrap_label("短い", 12, 2) == ("短い",)
    assert graph.wrap_label("一行だけの長い題を切る", 8, 1) == ("一行だ…",)


# ---- 状態ごとの面 ----


def test_board_lays_out_work_in_state_columns_without_lines():
    from tests.unit.cli.fake import regular_world

    snap = _snap(regular_world())
    ids = [a["id"] for a in snap.open_work()[0]]
    columns = graph.board_columns(snap, ids)
    assert [c[0] for c in columns] == ["Your turn", "Running", "Stuck", "Not started"]
    assert [len(c[2]) for c in columns] == [2, 3, 4, 6]
    picture = graph.board(snap, ids, width=84)
    assert picture.fits and picture.width <= 84
    assert not picture.line_cells
    assert set(picture.hits.values()) == set(ids)
    assert picture.text().splitlines()[0].startswith("Your turn 2")
    # 同じ列の点は縦に並ぶ
    xs = {picture.nodes[a["id"]].x for a in columns[3][2]}
    assert len(xs) == 1


def test_board_leaves_out_empty_columns_and_counts_the_overflow():
    w = World()
    for n in range(graph.BOARD_COLUMN_CAP + 3):
        w.act(n + 1, f"作業{n}", "idle", hours=n)
    snap = _snap(w)
    picture = graph.board(snap, sorted(snap.activities), width=80)
    assert [c[0] for c in graph.board_columns(snap, sorted(snap.activities))] == ["Not started"]
    assert len(picture.nodes) == graph.BOARD_COLUMN_CAP
    assert "+3 more" in picture.text()
    assert graph.board(snap, []).rows == []


def test_overview_and_goal_tooltip_list_conditions_with_marks_and_no_count():
    """概要とゴールの点の説明は、条件を1つ1行で ■ 満たした・□ まだ・⊟ 要らなくなった で並べる。済んだ数は出さない。"""
    from src.cli.core.text import plain
    from src.cli.core.tooltip import goal_lines
    from src.cli.tui.widgets.overview import activity_body

    world = sample_world()
    world.human_task(20, "スマホで表示を確かめる")
    world.human_task(20, "旧URLの案内を書く")["state"] = "waived"
    snap = _snap(world)
    body = [plain(x) for x in activity_body(snap, snap.activities[20], 60)]
    start = body.index("Conditions")
    assert body[start + 1:start + 6] == [
        "■ 画面のラフを作る",
        "□ 検索UIを組む",
        "□ 旧ページを消す",
        "□ スマホで表示を確かめる",
        "⊟ 旧URLの案内を書く",
    ]
    tip = [plain(x) for x in goal_lines(snap, 20)]
    assert "Goal  open" in tip and "■ 画面のラフを作る" in tip and "⊟ 旧URLの案内を書く" in tip
    assert not any("conditions met" in x or "/5" in x for x in tip)
    # 条件の無い作業には条件の欄を出さない
    plain_body = [plain(x) for x in activity_body(snap, snap.activities[50], 60)]
    assert "Conditions" not in plain_body


def _chain():
    w = World()
    w.act(1, "まとめ役", "children", orch=True)
    w.act(2, "一", "done", parent=1)
    w.act(3, "二", "live", parent=1, after=(2,))
    return _snap(w)


def test_card_look_frames_each_node_and_lines_join_the_frames(monkeypatch):
    monkeypatch.setattr(graph, "LOOK", graph.CARD)
    picture = graph.render(_chain(), 1)
    rows = picture.text().splitlines()
    assert rows[0].startswith("╭")
    assert rows[1].startswith("│✶├")  # 線が出る行は枠の右の辺が ├
    assert "▸│✓ 一├" in rows[1] and "▸│● 二" in rows[1]
    assert rows[2].startswith("╰")
    # 枠の上もクリックでその作業に当たる
    x, y = picture.where(3)
    assert picture.hits[(x, y - 1)] == 3
    node = picture.nodes[3]
    assert picture.hits[(x + node.footprint - 2, y)] == 3  # 枠の中の空いた桁も


def test_card_look_keeps_board_overflow_below_the_frames(monkeypatch):
    monkeypatch.setattr(graph, "LOOK", graph.CARD)
    w = World()
    for i in range(1, 16):
        w.act(i, f"作業{i}", "idle")
    picture = graph.board(_snap(w), list(range(1, 16)))
    text = picture.text()
    assert "+3 more" in text
    more_row = next(n for n, row in enumerate(text.splitlines()) if "+3 more" in row)
    last_frame = max(n.bottom for n in picture.nodes.values())
    assert more_row > last_frame


def test_bold_look_uses_heavy_lines(monkeypatch):
    monkeypatch.setattr(graph, "LOOK", graph.BOLD)
    first = graph.render(_chain(), 1).text().splitlines()[0]
    assert first.startswith("✶ ━━━━▸✓ 一 ━━━━▸● 二")
    assert "┅▸◎" in first


def test_metro_look_puts_titles_under_the_stations(monkeypatch):
    monkeypatch.setattr(graph, "LOOK", graph.METRO)
    rows = graph.render(_chain(), 1).text().splitlines()
    assert rows[0].startswith("✶ ━") and "▸✓ ━" in rows[0] and "▸●" in rows[0]
    assert "一" in rows[1] and "二" in rows[1]
    assert "一" not in rows[0]


def test_with_room_long_titles_wrap_instead_of_being_cut():
    w = World()
    w.act(1, "[統合] まとめ役", "children", orch=True)
    w.act(2, "ログイン画面のバリデーションを直す", "live", parent=1)
    text = graph.render(_snap(w), 1, width=100).text()
    assert "…" not in text
    assert "ログイン画面のバ" in text and "リデーションを直す" in text
    assert "[統合]" not in text
