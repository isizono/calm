"""人の指示に効く範囲が必ず付き、範囲の外の窓では答えとして扱われず、リポジトリの決まりはその中の窓に届く。"""
import contextlib
import subprocess

import pytest
from fastmcp import Client

import src.main as main
from src.db import get_connection
from src.infra import session_identity
from src.middleware import delta_middleware, warning_middleware
from src.services import checkin_notices_service, human_voice, warning_service
from src.services import instruction_scope_service as scopes
from src.services.activity_service import add_activity
from src.services.ask_service import add_ask, answer_ask
from src.services.past_answer_check_service import find_past_answers
from src.services.repeat_question_service import attach_from_answer
from src.services.session_handover_service import build
from src.services.topic_service import add_topic

QUESTION = "請求書の区切り文字は何にする？"


@pytest.fixture(autouse=True)
def _env(temp_db, disable_embedding, monkeypatch):
    monkeypatch.setattr(main, "_remote_servers", [])
    checkin_notices_service._shown_callers.clear()
    delta_middleware._watermarks.clear()
    human_voice._shown.clear()


@pytest.fixture
def repos(tmp_path) -> dict[str, str]:
    """shop と blog の2つのリポジトリと、どのリポジトリでもない場所。"""
    found = {"none": str(tmp_path / "none")}
    (tmp_path / "none").mkdir()
    for name in ("shop", "blog"):
        path = tmp_path / name
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", f"https://github.com/acme/{name}.git"], check=True)
        found[name] = str(path)
    return found


@pytest.fixture
def window(monkeypatch, repos):
    """呼び出し元の窓を切り替える。window("A", "shop", activity) で、shop にいて activity を開いた窓Aになる。"""
    state = {"id": None}
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
    monkeypatch.setattr(
        "fastmcp.server.dependencies.get_http_headers",
        lambda **_kw: {session_identity.BRIDGE_SESSION_HEADER: state["id"]},
    )

    def be(name: str, place: str | None = None, activity_id: int | None = None) -> str:
        state["id"] = f"window-{name}"
        sql(
            "INSERT INTO sessions (session_id, id_kind, cwd, last_checkin_activity_id, last_checkin_at) "
            "VALUES (?, 'bridge', ?, ?, datetime('now')) ON CONFLICT (session_id) DO UPDATE SET "
            "cwd = excluded.cwd, last_checkin_activity_id = excluded.last_checkin_activity_id",
            state["id"], repos[place] if place else None, activity_id,
        )
        return state["id"]

    return be


def sql(statement: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(statement, params).fetchall()
        conn.commit()
        return rows


def work(title: str, topic_id: int | None = None) -> int:
    related = [{"type": "topic", "ids": [topic_id]}] if topic_id else None
    return add_activity(
        title=title, description="説明", tags=["domain:shop", "intent:discuss"], check_in=False, related=related
    )["activity_id"]


def topic(title: str = "請求書") -> int:
    return add_topic(title, "d", tags=["domain:shop"])["topic_id"]


def item(topic_id: int, scope: str | None = None, title: str = "請求書はタブで区切る", question: str = QUESTION, **extra) -> dict:
    ask = {"decided_by": "human", "question": question, "chosen": "タブ"}
    return {"topic_id": topic_id, "title": title, "decision": title, "reason": "人が答えた",
            "ask": {**ask, "scope": scope} if scope else ask, **extra}


async def call(tool: str, **args) -> dict:
    async with Client(main.mcp) as client:
        return (await client.call_tool(tool, args)).structured_content


async def decide(*args, **kwargs) -> dict:
    return await call("add_decisions", items=[item(*args, **kwargs)])


async def decided(*args, **kwargs) -> int:
    result = await decide(*args, **kwargs)
    assert result["errors"] == []
    return result["created"][0]["decision_id"]


async def human_answer(decision_id: int) -> str:
    found = await call("find_answers", question=QUESTION)
    return next(r["human_answer"] for r in found["records"] if r["type"] == "decision" and r["id_raw"] == decision_id)


# ---- 選ばせる ----


@pytest.mark.asyncio
async def test_a_human_instruction_without_a_scope_is_refused_and_told_how_to_choose(window):
    window("A", "shop")
    t = topic()
    result = await decide(t)
    assert result["created"] == []
    message = result["errors"][0]["error"]["message"]
    assert "ask.scope is required" in message and "迷ったら狭い方" in message
    assert sql("SELECT COUNT(*) FROM decisions")[0][0] == 0


@pytest.mark.asyncio
async def test_what_claude_decided_needs_no_scope(window):
    window("A", "shop")
    made = item(topic())
    made["ask"]["decided_by"] = "claude"
    result = await call("add_decisions", items=[made])
    assert result["errors"] == [] and "scope" not in result["created"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["topic", "repo:", "activity:x", "all:1", "", 3, "activity:999"])
async def test_a_scope_that_cannot_be_read_is_refused(window, bad):
    window("A", "shop")
    made = item(topic())
    made["ask"]["scope"] = bad
    result = await call("add_decisions", items=[made])
    assert "ask.scope" in result["errors"][0]["error"]["message"]


@pytest.mark.asyncio
async def test_the_window_decides_which_work_and_which_repository(window):
    t = topic()
    a = work("請求書を直す", t)
    window("A", "shop", a)
    result = await call("add_decisions", items=[
        item(t, "activity"), item(t, "repo"), item(t, "all"), item(t, "repo:Shop"), item(t, "repo:acme/blog"),
    ])
    assert [c["scope"] for c in result["created"]] == [
        "範囲: この作業だけ", "範囲: リポジトリ acme/shop だけ", "範囲: どの作業でも", "範囲: リポジトリ acme/shop だけ",
        "範囲: リポジトリ acme/blog だけ（この窓は別のリポジトリ。参考まで）",
    ]
    assert [tuple(r) for r in sql("SELECT scope, activity_id, repo FROM decision_scopes ORDER BY decision_id")] == [
        ("activity", a, None), ("repo", None, "acme/shop"), ("all", None, None), ("repo", None, "acme/shop"),
        ("repo", None, "acme/blog"),
    ]


@pytest.mark.asyncio
async def test_a_window_outside_any_repository_must_name_it(window):
    window("A", "none")
    t = topic()
    assert "repo:<owner/name>" in (await decide(t, "repo"))["errors"][0]["error"]["message"]
    assert (await decide(t, "repo:acme/shop"))["created"][0]["scope"] == "範囲: リポジトリ acme/shop だけ"


@pytest.mark.asyncio
async def test_this_work_without_an_open_work_reaches_nobody_and_says_so(window):
    window("A", "shop")
    t = topic()
    result = await decide(t, "activity")
    assert "どの作業にも効かない" in result["created"][0]["scope"]
    window("B", "shop", work("別の作業", t))
    assert "参考まで" in await human_answer(result["created"][0]["decision_id"])


@pytest.mark.asyncio
async def test_promoting_a_humans_answer_needs_a_scope_too(window):
    window("A", "shop")
    t = topic()
    ask_id = add_ask(question=QUESTION, tags=["domain:shop"], blocks=[work("請求書を直す", t)])["id"]
    answer_ask(ask_id, "タブ", decided_by="human")
    args = {"ask_id": ask_id, "action": "triage", "verdict": "promote", "decision": "タブ", "reason": "答え", "topic_id": t}
    assert "scope is required" in (await call("resolve_ask", **args))["error"]["message"]
    assert "error" in await call("resolve_ask", **args, scope="activity:999")
    assert sql("SELECT COUNT(*) FROM decisions")[0][0] == 0
    done = await call("resolve_ask", **args, scope="repo")
    assert done["status"] == "promoted" and done["scope"] == "範囲: リポジトリ acme/shop だけ"


# ---- 範囲の外では参考にする ----


@pytest.mark.asyncio
async def test_an_answer_for_one_work_is_only_background_for_another(window):
    t = topic()
    a, b = work("請求書を直す", t), work("見積書を直す", t)
    window("A", "shop", a)
    d = await decided(t, "activity")
    assert (await human_answer(d)).endswith("範囲: この作業だけ")
    window("B", "shop", b)
    outside = "範囲: 作業「請求書を直す」だけ（この窓の作業ではない。参考まで）"
    assert (await human_answer(d)).endswith(outside)
    found = await call("find_answers", question=QUESTION)
    assert found["past_judgments"][0]["scope"] == outside
    assert "流用しない" in found["past_judgments_hint"]
    [listed] = (await call("get_decisions", entity_type="topic", entity_id=t))["decisions"]
    [read] = (await call("get_by_ids", items=[{"type": "decision", "id": d}]))["results"]
    assert listed["scope"] == read["data"]["scope"] == outside
    checked = await call("check_in", activity_id=b)
    assert checked["context"]["decisions"][0]["human_answer"].endswith(outside)


@pytest.mark.asyncio
async def test_work_under_the_named_work_is_inside(window):
    t = topic()
    parent, child = work("請求書の作り直し", t), work("見出しを直す", t)
    window("A", "shop", parent)
    d = await decided(t, "activity")
    await call("set_goal", activity_id=parent, goal={"new": {"handle": "rebuild", "statement": "作り直す", "conditions": [
        {"statement": "見出しが直る", "actor": "claude", "bound": {"type": "activity", "id": child}},
    ]}})
    window("B", "shop", child)
    assert "参考まで" not in await human_answer(d)


@pytest.mark.asyncio
async def test_an_answer_that_does_not_reach_is_not_listed_before_newer_records(window):
    t = topic()
    a, b = work("別件を直す", t), work("見積書を直す", t)
    window("A", "shop", a)
    old = await decided(t, "activity", title="請求書の区切り文字はタブ")
    made = item(t, title="請求書の区切り文字を見直す")
    made["ask"]["decided_by"] = "claude"
    made["ask"]["question"] = "見直すか"
    new = (await call("add_decisions", items=[made]))["created"][0]["decision_id"]
    sql("UPDATE decisions SET created_at = datetime('now', '-3 days') WHERE id = ?", old)

    async def order():
        found = await call("find_answers", question=QUESTION)
        return [r["id_raw"] for r in found["records"] if r["type"] == "decision"]

    assert await order() == [old, new]
    window("B", "shop", b)
    assert await order() == [new, old]


@pytest.mark.asyncio
async def test_a_decision_without_a_scope_looks_as_before(window):
    from src.services.decision_service import add_decisions

    window("A", "shop")
    d = add_decisions([item(topic())])["created"][0]["decision_id"]
    assert "範囲" not in await human_answer(d)
    [read] = (await call("get_by_ids", items=[{"type": "decision", "id": d}]))["results"]
    assert "scope" not in read["data"]


@pytest.mark.asyncio
async def test_the_recheck_before_asking_does_not_stop_on_an_answer_that_does_not_reach(window, repos):
    t = topic()
    a, b = work("請求書を直す", t), work("見積書を直す", t)
    window("A", "shop", a)

    def stops(activity_id, place):
        with contextlib.closing(get_connection()) as conn:
            return [f.answer for f in find_past_answers(conn, questions=[QUESTION], activity_id=activity_id, cwd=repos[place])]

    await decided(t, "activity")
    assert (stops(a, "shop"), stops(b, "shop")) == (["タブ"], [])
    await decided(t, "repo")
    assert (stops(b, "shop"), stops(b, "blog"), stops(b, "none")) == (["タブ"], [], [])


@pytest.mark.asyncio
async def test_asking_again_outside_the_scope_is_not_a_repeat(window):
    t = topic()
    window("A", "shop")
    await decided(t, "repo")
    sql("UPDATE asks SET answered_at = datetime('now', '-3 days')")

    def repeats(session_id, decision_id):
        result: dict = {}
        with contextlib.closing(get_connection()) as conn:
            attach_from_answer(conn, result, decision_id, session_id)
        return "repeat_question" in result

    blog = window("B", "blog")
    assert not repeats(blog, await decided(t, "repo"))
    shop = window("C", "shop")
    assert repeats(shop, await decided(t, "repo"))


# ---- リポジトリの決まりを届ける ----


@pytest.mark.asyncio
async def test_a_repository_rule_reaches_only_windows_in_that_repository(window):
    window("A", "shop")
    d = await decided(topic(), "repo", title="コミットは日本語で書く")
    other = work("別の話題の作業", topic("在庫"))

    window("B", "shop")
    rules = (await call("check_in", activity_id=other))["context"]["repo_rules"]
    assert rules["repo"] == "acme/shop"
    assert [(r["id_raw"], r["title"]) for r in rules["items"]] == [(d, "コミットは日本語で書く")]
    for name, place in (("C", "blog"), ("D", "none"), ("E", None)):
        window(name, place)
        assert "repo_rules" not in (await call("check_in", activity_id=other))["context"]


@pytest.mark.asyncio
async def test_repository_rules_leave_out_replaced_ones_and_count_the_rest(window):
    t = topic()
    window("A", "shop")
    ids = [await decided(t, "repo", title=f"決まり{i}") for i in range(scopes.REPO_RULES_MAX + 2)]
    await decided(t, "repo", title="決まりの直し", supersedes=[ids[0]])
    await call("retract", entity_type="decision", ids=[ids[1]])
    rules = (await call("check_in", activity_id=work("別の作業", topic("在庫"))))["context"]["repo_rules"]
    assert [r["title"] for r in rules["items"]] == ["決まりの直し", "決まり6", "決まり5", "決まり4", "決まり3"]
    assert rules["more"] == 1


@pytest.mark.asyncio
async def test_remote_windows_are_not_narrowed_by_this_machines_folders(window, monkeypatch):
    window("A", "shop")
    d = await decided(topic(), "repo")
    monkeypatch.setattr(warning_middleware, "HOOKS_CARRY_STOPS", False)
    window("B", "blog")
    assert (await human_answer(d)).endswith("範囲: リポジトリ acme/shop だけ")


@pytest.mark.asyncio
async def test_new_record_notices_skip_rules_of_another_repository_once(window):
    t = topic()
    a, b = work("請求書を直す", t), work("見積書を直す", t)

    async def notice(name, place):
        window(name, place, b)
        return (await call("get_topics")).get("delta")

    for name, place in (("B", "blog"), ("C", "shop")):
        window(name, place)
        await call("check_in", activity_id=b)
    window("A", "shop", a)
    await decided(t, "repo")
    assert await notice("B", "blog") is None
    shown = await notice("C", "shop")
    assert shown["new_decisions"][0]["scope"] == "範囲: リポジトリ acme/shop だけ"
    # 落とした決定も読んだことになるので、場所を移っても後から出てこない
    assert await notice("B", "shop") is None


@pytest.mark.asyncio
async def test_the_handover_leaves_out_what_does_not_reach_this_place(window, repos):
    t = topic()
    a = work("請求書を直す", t)
    window("A", "shop", a)
    await decided(t, "repo:acme/blog", title="ブログの決まり")
    await decided(t, "repo", title="店の決まり")
    await decided(t, "all", title="みんなの決まり")
    with contextlib.closing(get_connection()) as conn:
        text = build(conn, "window-new", repos["shop"])
    assert "みんなの決まり (#" in text and "店の決まり［範囲: リポジトリ acme/shop だけ］" in text
    assert "ブログの決まり" not in text


@pytest.mark.asyncio
async def test_conflict_warnings_go_to_works_inside_the_scope(window, monkeypatch):
    t = topic()
    here, same, other = work("請求書を直す", t), work("見積書を直す", t), work("ブログを直す", t)
    window("B", "shop", same)
    window("C", "blog", other)
    window("A", "shop", here)
    monkeypatch.setattr(
        "src.services.search_service.find_related_records",
        lambda *_a, **_k: [{"type": "activity", "id": i, "distance": 0.0} for i in (same, other)],
    )

    def partners(decision_id, supersedes=None):
        with contextlib.closing(get_connection()) as conn:
            return set(warning_service.find_partners(conn, decision_id, here, [0.0], supersedes))

    assert partners(await decided(t, "all")) == {same, other}
    assert partners(await decided(t, "repo")) == {same}
    assert partners(await decided(t, "activity")) == set()


# ---- 広い決まりを狭い指示で消さない ----


@pytest.mark.asyncio
async def test_a_narrower_instruction_cannot_replace_a_wider_rule(window):
    t = topic()
    window("A", "shop", work("請求書を直す", t))
    wide = await decided(t, "all")
    refused = await decide(t, "activity", supersedes=[wide])
    assert refused["created"] == [] and "範囲の外にも効く" in refused["errors"][0]["error"]["message"]
    beside = await decided(t, "activity")
    targets = [{"type": "decision", "ids": [wide]}]
    linked = await call("add_relation", source_type="decision", source_id=beside, targets=targets, relation_type="supersedes")
    assert "範囲の外にも効く" in linked["error"]["message"]
    assert sql("SELECT COUNT(*) FROM relations WHERE relation_type = 'supersedes'")[0][0] == 0
    shop, blog = await decided(t, "repo"), await decided(t, "repo:acme/blog")
    assert (await decide(t, "repo", supersedes=[blog]))["created"] == []
    assert await decided(t, "repo", supersedes=[shop])
    assert await decided(t, "all", supersedes=[wide, beside, blog])


@pytest.mark.asyncio
@pytest.mark.parametrize("scope, target, copied", [
    ("activity", "habit", False), ("repo", "habit", False), ("all", "habit", True),
    ("activity", "tag_note", False), ("repo", "tag_note", True),
])
async def test_a_limited_instruction_is_not_copied_where_everyone_reads_it(window, scope, target, copied):
    window("A", "shop")
    to = {"type": target, "content": "区切りはタブ", **({"tag": "domain:shop"} if target == "tag_note" else {})}
    result = await decide(topic(), scope, propagate_to=to)
    assert len(result["created"]) == 1
    assert ("propagation_failed" not in result) == copied


def test_a_worktree_belongs_to_the_same_repository(repos, tmp_path):
    subprocess.run(
        ["git", "-C", repos["shop"], "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "x"],
        check=True,
    )
    tree = tmp_path / "tree"
    subprocess.run(["git", "-C", repos["shop"], "worktree", "add", "-q", str(tree)], check=True)
    assert scopes.repo_of(str(tree)) == scopes.repo_of(repos["shop"]) == "acme/shop"
    assert scopes.repo_of(str(tmp_path / "gone")) is None
    assert scopes.same_repo("acme/shop", "Shop") and not scopes.same_repo("acme/shop", "other/shop")


@pytest.mark.asyncio
@pytest.mark.parametrize("decided_by, refused", [("human", True), ("claude", False)])
async def test_closing_an_answered_ask_with_a_decision_needs_a_scope_only_for_a_humans_answer(window, decided_by, refused):
    window("A", "shop")
    t = topic()
    ask_id = add_ask(question=QUESTION, tags=["domain:shop"], blocks=[work("請求書を直す", t)])["id"]
    answer_ask(ask_id, "タブ", decided_by=decided_by)
    made = {"topic_id": t, "title": "区切りはタブ", "decision": "タブ", "reason": "答え", "answers_asks": [ask_id]}
    result = await call("add_decisions", items=[made])
    if not refused:
        assert result["errors"] == []
        return
    assert "ask.scope is required" in result["errors"][0]["error"]["message"]
    assert sql("SELECT status FROM asks WHERE id = ?", ask_id)[0][0] == "answered"
    result = await call("add_decisions", items=[{**made, "ask": {"decided_by": "human", "scope": "repo"}}])
    assert result["errors"] == [] and result["created"][0]["answered_asks"] == [ask_id]


@pytest.mark.asyncio
async def test_replacing_a_humans_decision_without_a_scope_tells_what_else_it_removes(window):
    from src.services.decision_service import add_decisions

    t = topic()
    window("A", "shop", work("請求書を直す", t))
    old = [add_decisions([item(t, title=f"前からの決まり{i}")])["created"][0]["decision_id"] for i in (1, 2)]
    narrow = (await decide(t, "activity", supersedes=[old[0]]))["created"][0]
    assert "前からの決まり1" in narrow["supersedes_note"] and "remove_relation" in narrow["supersedes_note"]
    wide = (await decide(t, "all", supersedes=[old[1]]))["created"][0]
    assert "supersedes_note" not in wide


@pytest.mark.asyncio
async def test_an_instruction_for_one_work_cannot_replace_one_for_another_open_work(window):
    t = topic()
    a, b = work("請求書を直す", t), work("見積書を直す", t)
    window("A", "shop", a)
    first, second = await decided(t, "activity"), await decided(t, "activity")
    window("B", "shop", b)
    assert (await decide(t, "activity", supersedes=[first]))["created"] == []
    window("A", "shop", a)
    assert await decided(t, "activity", supersedes=[first])
    sql("UPDATE activities SET status = 'completed' WHERE id = ?", a)
    window("B", "shop", b)
    assert await decided(t, "activity", supersedes=[second])


@pytest.mark.asyncio
async def test_this_work_says_so_when_the_last_opened_work_is_already_closed(window):
    t = topic()
    a = work("請求書を直す", t)
    window("A", "shop", a)
    assert "閉じている" not in (await decide(t, "activity"))["created"][0]["scope"]
    sql("UPDATE activities SET status = 'completed' WHERE id = ?", a)
    assert "「請求書を直す」はもう閉じている" in (await decide(t, "activity"))["created"][0]["scope"]


@pytest.mark.asyncio
async def test_an_instruction_naming_another_work_warns_that_work(window):
    t = topic()
    here, named, other = work("請求書を直す", t), work("見積書を直す", t), work("在庫を直す", t)
    window("A", "shop", here)
    d = await decided(t, f"activity:{named}")
    with contextlib.closing(get_connection()) as conn:
        assert set(warning_service.find_partners(conn, d, here, [0.0])) == {named}
    assert other != named


@pytest.mark.asyncio
async def test_a_repository_is_named_by_its_origin_even_when_given_as_a_url(window):
    window("A", "blog")
    t = topic()
    for given in ("repo:https://github.com/acme/shop.git", "repo:git@github.com:acme/shop.git", "repo:acme/shop.git"):
        await decided(t, given)
    assert {r[0] for r in sql("SELECT repo FROM decision_scopes")} == {"acme/shop"}


@pytest.mark.asyncio
async def test_a_rule_kept_before_the_origin_was_added_is_not_called_another_repository(window, repos):
    subprocess.run(["git", "-C", repos["shop"], "remote", "remove", "origin"], check=True)
    window("A", "shop")
    d = await decided(topic(), "repo")
    subprocess.run(["git", "-C", repos["shop"], "remote", "add", "origin", "https://github.com/acme/shop.git"], check=True)
    assert "参考まで" not in await human_answer(d)


def test_a_submodule_is_its_own_repository(repos):
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "protocol.file.allow=always"]
    subprocess.run([*git, "-C", repos["blog"], "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run([*git, "-C", repos["shop"], "submodule", "--quiet", "add", repos["blog"], "lib"], check=True)
    lib = f"{repos['shop']}/lib"
    subprocess.run(["git", "-C", lib, "remote", "set-url", "origin", "https://github.com/acme/blog.git"], check=True)
    assert scopes.repo_of(lib) == "acme/blog"


# ---- 食い違いの組・止める知らせ・説明の後の決定 ----


async def _warned(monkeypatch, near: int, *args, **kwargs) -> tuple[int, int]:
    """記録の近い作業が見つかった決定を書き、(決定, この窓が返す警告) を返す。"""
    monkeypatch.setattr(
        "src.services.search_service.find_related_records",
        lambda *_a, **_k: [{"type": "activity", "id": near, "distance": 0.0}],
    )
    made = await decided(*args, **kwargs)
    return made, sql("SELECT id FROM warnings WHERE decision_id = ? AND role = 'writer' AND near_decision_id IS NULL", made)[0][0]


@pytest.mark.asyncio
async def test_a_conflict_reply_cannot_replace_a_wider_rule_either(window, monkeypatch):
    t = topic()
    here = work("請求書を直す", t)
    window("A", "shop", here)
    wide = await decided(t, "all")
    # つながりのある作業は、1つの作業に限った決定でも相手になる
    below = work("見積書を直す", t)
    monkeypatch.setattr(warning_service, "get_line_activity_ids", lambda *_a: [here, below])
    narrow, warning_id = await _warned(monkeypatch, below, t, "activity")
    reply = {"warning_id": warning_id, "verdict": "supersede", "reason": "この作業では違う", "against": wide}
    refused = await call("reply_warning", **reply)
    assert "範囲の外にも効く" in refused["error"]["message"]
    assert sql("SELECT COUNT(*) FROM decision_supersedes")[0][0] == 0
    assert sql("SELECT replied_at FROM warnings WHERE id = ?", warning_id)[0][0] is None
    from src.services.decision_service import add_decisions

    unscoped = add_decisions([item(t, title="前からの決まり")])["created"][0]["decision_id"]
    replaced = await call("reply_warning", **{**reply, "against": unscoped})
    assert "前からの決まり" in replaced["conflict"]["supersedes_note"]
    assert sql("SELECT source_id, target_id FROM decision_supersedes")[0][:] == (narrow, unscoped)


@pytest.mark.asyncio
async def test_an_answer_to_a_conflict_is_not_told_to_replace_what_it_cannot(window, monkeypatch):
    t = topic()
    here = work("請求書を直す", t)
    window("A", "shop", here)
    wide = await decided(t, "all")
    below = work("見積書を直す", t)
    monkeypatch.setattr(warning_service, "get_line_activity_ids", lambda *_a: [here, below])
    narrow, warning_id = await _warned(monkeypatch, below, t, "activity")
    filed = await call("reply_warning", warning_id=warning_id, verdict="conflict", reason="区切りが違う", against=wide)
    ask_id = filed["conflict"]["ask"]["ask_id"]
    answer_ask(ask_id, "後で決めた方に合わせる", decided_by="human")
    made = {"topic_id": t, "title": "この作業はタブ", "decision": "タブ", "reason": "答え", "answers_asks": [ask_id]}
    result = await call("add_decisions", items=[made])
    assert "ask.scope is required" in result["errors"][0]["error"]["message"]
    result = await call("add_decisions", items=[{**made, "ask": {"decided_by": "human", "scope": "activity"}}])
    leftover = result["created"][0]["conflict_leftover"]
    assert f"決定 {narrow}「" in leftover and f"決定 {wide}「" not in leftover


@pytest.mark.asyncio
async def test_an_instruction_for_one_work_needs_no_search_by_meaning(window):
    """埋め込みが作れない間も、近さで探す必要の無い決定を「照らせなかった」とは返さず、照らし直しにも積まない。"""
    t = topic()
    window("A", "shop", work("請求書を直す", t))
    assert (await decide(t, "activity"))["created"][0]["conflict_check"]["result"] == "いなかった"
    assert sql("SELECT COUNT(*) FROM conflict_rechecks")[0][0] == 0
    assert (await decide(t, "all"))["created"][0]["conflict_check"]["result"] == "照らせなかった"


@pytest.mark.asyncio
async def test_decisions_after_the_description_leave_out_what_does_not_reach(window):
    t = topic()
    here, other = work("請求書を直す", t), work("見積書を直す", t)
    sql("UPDATE activities SET created_at = datetime('now', '-1 day'), description_updated_at = NULL")
    window("B", "blog", other)
    for scope in ("activity", "repo"):
        await decided(t, scope)
    window("A", "shop", here)
    first = await call("check_in", activity_id=here)
    assert "decisions_after_description" not in first["control"]
    inside = [await decided(t, scope) for scope in ("activity", "repo", "all")]
    after = (await call("check_in", activity_id=here))["control"]["decisions_after_description"]
    assert after["count"] == 3 and {d["id_raw"] for d in after["latest"]} == set(inside)
