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
    assert layer[2] == 1  # 拾い上げ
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
    assert "◐ 検証基準を決める" in text
    assert "あなたの答え待ち" in text
    assert "Mac mini 12分" in text
    assert "━" in text and "▶" in text and "◎" in text
    # どの点もクリックでその作業に当たる
    x, y = picture.where(3)
    assert picture.hits[(x, y)] == 3


def test_simple_chain_is_one_straight_row():
    w = World()
    w.act(1, "まとめ役", "children", orch=True)
    w.act(2, "一", "done", parent=1)
    w.act(3, "二", "live", parent=1, after=(2,))
    first = graph.render(_snap(w), 1).text().splitlines()[0]
    assert first.startswith("✶ ────▶✓ 一 ━")
    assert first.rstrip().endswith("▶◎")


def test_an_orch_without_children_still_draws_root_to_goal():
    w = World()
    w.act(1, "空の統合", "idle", orch=True)
    assert graph.render(_snap(w), 1).text().splitlines()[0].startswith("✶")
    assert graph.render(_snap(w), 99).rows == []
