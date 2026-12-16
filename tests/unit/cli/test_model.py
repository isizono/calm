"""スナップショットからの並び（あなたの番・止まってる・動いている・統合の鎖・askのまとまり）のテスト。"""
from src.cli.core.model import NO_ORCH, Snapshot, elapsed_text, group_asks, layers
from tests.unit.cli.fake import World, sample_world


def _snap(world=None):
    return Snapshot((world or sample_world()).snapshot())


def test_your_turn_lists_asks_and_human_tasks_by_how_much_they_unblock():
    queue = _snap().home_queue()
    assert [(q.kind, q.title, q.unblocks) for q in queue] == [
        ("ask", "E2Eの約束を確かめるテスト、どちらの基準で進める？", 5),
        ("human", "ルーターで固定IPを振る", 2),
        ("ask", "zoneとのやりとり、どちらの形で進める？", 2),
        ("ask", "10万円の使い道", 0),
    ]
    assert queue[0].path[0]["title"] == "CALMの設計思想を根から見直す"


def test_ties_in_unblocks_go_oldest_first():
    w = World()
    w.act(1, "新しい方", "ask")
    w.act(2, "古い方", "ask")
    w.ask(10, "新しい問い", 1, minutes=5)
    w.ask(11, "古い問い", 2, minutes=500)
    assert [q.title for q in _snap(w).home_queue()] == ["古い問い", "新しい問い"]


def test_stuck_elsewhere_leaves_out_your_turn_orchs_and_work_waiting_on_you():
    titles = [a["title"] for a in _snap().stuck_elsewhere()]
    assert titles == ["自動レビューの鍵", "古い画面を消す", "LLMラッパー"]


def test_running_puts_live_work_first_newest_start_first_and_counts_match():
    snap = _snap()
    assert [a["title"] for a in snap.running()] == ["円卓 設計限界の見直し", "TUIを組む", "履歴の監査"]
    assert snap.counts() == {"yours": 4, "running": 3, "stuck": 3}


def test_chain_orders_children_by_dependency_depth_and_marks_here():
    snap = _snap()
    chain = "".join(c.text for c in snap.chain(1, here=3))
    assert chain == "✓◐◀ここ●●↳✷↳↳↳─◎"
    assert "".join(c.text for c in snap.chain(7)) == "◐↳○─◎"


def test_orchs_put_the_one_with_your_turn_first_and_skip_nested_ones():
    snap = _snap()
    assert [o["title"] for o in snap.orchs()] == [
        "CALMの設計思想を根から見直す", "Duetの作業管理をCALMで保証する", "作業・グラフ・askを一つのTUIに",
    ]
    assert "zoneとのやりとり" in [o["title"] for o in snap.orchs(top_only=False)]


def test_asks_are_grouped_under_their_top_orch_and_loose_ones_come_last():
    snap = _snap()
    groups = group_asks(snap, snap.asks)
    assert [(title, [a["id_raw"] for a in members]) for _, title, members in groups] == [
        ("CALMの設計思想を根から見直す", [101, 102]),
        (NO_ORCH, [103]),
    ]


def test_path_and_child_toward_climb_through_nested_orchs():
    snap = _snap()
    assert [n["title"] for n in snap.path_of(8)] == ["CALMの設計思想を根から見直す", "zoneとのやりとり", "zoneの型を書く"]
    assert snap.child_toward(1, 8) == 7
    assert snap.nearest_orch(8) == 7
    assert snap.top_orch(8) == 1


def test_layers_follow_the_longest_path_and_survive_a_cycle():
    assert layers([1, 2, 3, 4], {2: [1], 3: [1, 2], 4: [3]}) == {1: 0, 2: 1, 3: 2, 4: 3}
    assert set(layers([1, 2], {1: [2], 2: [1]})) == {1, 2}


def test_elapsed_text_is_short():
    from datetime import UTC, datetime

    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    assert elapsed_text("2026-12-16 11:48:00", now) == "12分"
    assert elapsed_text("2026-12-16 10:30:00", now) == "1時間"
    assert elapsed_text("2026-12-13 12:00:00", now) == "3日"
    assert elapsed_text(None, now) == ""
