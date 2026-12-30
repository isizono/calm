"""スナップショットからの並び（あなたの番・止まってる・動いている・統合の鎖・askのまとまり）のテスト。"""
from src.cli.core.model import NO_ORCH, Snapshot, elapsed_text, group_asks, layers
from tests.unit.cli.fake import World, sample_world


def _snap(world=None):
    return Snapshot((world or sample_world()).snapshot())


def test_your_turn_lists_asks_and_human_tasks_by_how_much_they_unblock():
    queue = _snap().home_queue()
    assert [(q.kind, q.title, q.unblocks) for q in queue] == [
        ("ask", "E2Eテストの範囲、どちらで進める？", 5),
        ("human", "DNSにレコードを足す", 2),
        ("ask", "CDNとのやりとり、どちらの形で進める？", 2),
        ("ask", "利用規約の改定日", 0),
    ]
    assert queue[0].path[0]["title"] == "レシピ投稿の仕組みを作り直す"


def test_ties_in_unblocks_go_oldest_first():
    w = World()
    w.act(1, "新しい方", "ask")
    w.act(2, "古い方", "ask")
    w.ask(10, "新しい問い", 1, minutes=5)
    w.ask(11, "古い問い", 2, minutes=500)
    assert [q.title for q in _snap(w).home_queue()] == ["古い問い", "新しい問い"]


def test_stuck_elsewhere_leaves_out_your_turn_orchs_and_work_waiting_on_you():
    titles = [a["title"] for a in _snap().stuck_elsewhere()]
    assert titles == ["SSL証明書の更新", "旧ページを消す", "古い画像の掃除", "OGP画像の生成"]


def test_running_puts_live_work_first_newest_start_first_and_counts_match():
    snap = _snap()
    assert [a["title"] for a in snap.running()] == [
        "画像縮小の見直し", "人気順の並べ替えを試す", "検索UIを組む", "検索の計測", "README の誤字を直す",
    ]
    assert snap.counts() == {"yours": 4, "asks": 3, "tasks": 1, "running": 5, "stuck": 4}


def test_chain_orders_children_by_dependency_depth_and_marks_here():
    snap = _snap()
    chain = "".join(c.text for c in snap.chain(1, here=3))
    assert chain == "✓◐◀ here●●◷✷◷◷◷─◎"
    assert "".join(c.text for c in snap.chain(7)) == "◐◷○─◎"


def test_orchs_put_the_one_with_your_turn_first_and_skip_nested_ones():
    snap = _snap()
    assert [o["title"] for o in snap.orchs()] == [
        "レシピ投稿の仕組みを作り直す", "公開前の準備を整える", "検索画面を作り直す",
    ]
    assert "CDNとのやりとり" in [o["title"] for o in snap.orchs(top_only=False)]


def test_asks_are_grouped_under_their_top_orch_and_loose_ones_come_last():
    snap = _snap()
    groups = group_asks(snap, snap.asks)
    assert [(title, [a["id_raw"] for a in members]) for _, title, members in groups] == [
        ("レシピ投稿の仕組みを作り直す", [101, 102]),
        (NO_ORCH, [103]),
    ]


def test_path_and_child_toward_climb_through_nested_orchs():
    snap = _snap()
    assert [n["title"] for n in snap.path_of(8)] == ["レシピ投稿の仕組みを作り直す", "CDNとのやりとり", "連携の型を書く"]
    assert snap.child_toward(1, 8) == 7
    assert snap.nearest_orch(8) == 7
    assert snap.top_orch(8) == 1


def test_layers_follow_the_longest_path_and_survive_a_cycle():
    assert layers([1, 2, 3, 4], {2: [1], 3: [1, 2], 4: [3]}) == {1: 0, 2: 1, 3: 2, 4: 3}
    assert set(layers([1, 2], {1: [2], 2: [1]})) == {1, 2}


def test_elapsed_text_is_short():
    from datetime import UTC, datetime

    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    assert elapsed_text("2026-12-16 11:48:00", now) == "12m"
    assert elapsed_text("2026-12-16 10:30:00", now) == "1h"
    assert elapsed_text("2026-12-13 12:00:00", now) == "3d"
    assert elapsed_text(None, now) == ""


def test_your_asks_and_tasks_split_the_queue():
    snap = _snap()
    assert [q.title for q in snap.your_asks()] == [
        "E2Eテストの範囲、どちらで進める？", "CDNとのやりとり、どちらの形で進める？", "利用規約の改定日",
    ]
    assert [q.title for q in snap.your_tasks()] == ["DNSにレコードを足す"]


def test_your_tasks_come_newest_first_and_split_at_two_weeks():
    w = sample_world()
    day = 24 * 60
    w.human_task(31, "去年の宿題", minutes=60 * day)
    w.human_task(31, "けさの作業", minutes=30)
    w.human_task(31, "先月の作業", minutes=20 * day)
    snap = _snap(w)
    assert [q.title for q in snap.your_tasks()] == ["けさの作業", "DNSにレコードを足す", "先月の作業", "去年の宿題"]
    recent, old = snap.split_tasks()
    assert [q.title for q in recent] == ["けさの作業", "DNSにレコードを足す"]
    assert [q.title for q in old] == ["先月の作業", "去年の宿題"]


def test_standalone_recent_keeps_open_work_outside_orchs_touched_within_a_day_newest_first():
    w = sample_world()
    for n in range(12):
        w.act(200 + n, f"単発{n}", "working", hours=3 + n % 5)
    w.act(260, "閉じた単発", "done", hours=0)
    w.act(261, "古い単発", "working", hours=40)
    snap = _snap(w)
    shown, more = snap.standalone_recent()
    titles = [a["title"] for a in shown]
    assert titles[:2] == ["人気順の並べ替えを試す", "README の誤字を直す"]
    assert len(shown) == 10 and more == 5
    assert "閉じた単発" not in titles and "古い単発" not in titles
    assert all(snap.is_standalone(a["id"]) for a in shown)
    assert not snap.is_standalone(4) and not snap.is_standalone(1)


# ---- 統合を使っていないとき ----


def test_sample_with_orchs_is_integrated_and_regular_users_work_is_not():
    from tests.unit.cli.fake import regular_world

    assert _snap().integrated
    assert not _snap(regular_world()).integrated
    w = World()
    w.act(1, "ひとつ", "human")
    w.human_task(1, "確かめる")
    assert _snap(w).integrated  # 条件の付いたgoalがあれば、人の作業待ちが出るので統合として扱う


def test_open_work_puts_live_first_then_newest_and_folds_untouched_work():
    from tests.unit.cli.fake import regular_world

    snap = _snap(regular_world(old=30))
    recent, old = snap.open_work()
    assert [a["id"] for a in recent[:2]] == [201, 202]
    assert len(recent) == 15 and len(old) == 30
    hours = [a["hours_since_touch"] for a in old]
    assert hours == sorted(hours)  # 畳んだ中も新しい順
    assert all(snap.stale(a) for a in old)


def test_stuck_count_leaves_out_work_untouched_for_two_weeks():
    from tests.unit.cli.fake import regular_world

    assert _snap(regular_world()).counts()["stuck"] == _snap(regular_world(old=300)).counts()["stuck"] == 4
