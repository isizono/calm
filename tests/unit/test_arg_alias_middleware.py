"""ArgAliasMiddleware: 引数名の取り違えが書き換えられ、直せないものは例つきエラーになる。"""
import re
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.exceptions import ToolError

from src.middleware.arg_alias_middleware import (
    _DICT_ARGS,
    _LIST_ARGS,
    _RENAMES,
    _WRONG_TOOL_HINTS,
    ArgAliasMiddleware,
    is_known_alias,
)
from tests.helpers import all_tool_schemas


async def _run(tool, arguments):
    ctx = MagicMock()
    ctx.message.name = tool
    ctx.message.arguments = arguments
    call_next = AsyncMock(return_value="ok")
    await ArgAliasMiddleware().on_call_tool(ctx, call_next)
    call_next.assert_awaited_once_with(ctx)
    return ctx.message.arguments


@pytest.mark.asyncio
async def test_search_query_and_type_are_renamed():
    assert await _run("search", {"query": "x", "type": "decision"}) == {
        "keyword": "x",
        "entity_type": "decision",
    }


@pytest.mark.asyncio
async def test_search_correct_name_wins_over_alias():
    assert await _run("search", {"keyword": "a", "query": "b"}) == {"keyword": "a"}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["get_logs", "get_decisions"])
@pytest.mark.parametrize("kind", ["topic", "activity"])
async def test_get_logs_decisions_id_alias(tool, kind):
    out = await _run(tool, {f"{kind}_id": "5", "limit": 3})
    assert out == {"entity_type": kind, "entity_id": "5", "limit": 3}


@pytest.mark.asyncio
async def test_single_item_is_wrapped_into_items():
    out = await _run("add_logs", {"topic_id": 1, "content": "c", "title": "t"})
    assert out == {"items": [{"topic_id": 1, "content": "c", "title": "t"}]}


@pytest.mark.asyncio
async def test_add_decisions_single_item_is_wrapped():
    args = {"topic_id": 1, "decision": "d", "reason": "r", "tags": ["a"]}
    assert await _run("add_decisions", dict(args)) == {"items": [args]}


@pytest.mark.asyncio
async def test_entity_args_already_given_are_kept():
    args = {"entity_type": "topic", "entity_id": 1, "activity_id": 2}
    assert await _run("get_logs", dict(args)) == args


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,args,example",
    [
        ("get_by_ids", {"entity_type": "topic"}, "get_by_ids(items="),
        ("add_logs", {"topic_id": 1}, "add_logs(items="),
        ("add_logs", {"topic_id": 1, "content": "c", "flavor": "raw"}, "add_logs(items="),
        ("add_decisions", {"entity_type": "activity"}, "add_decisions(items="),
        ("check_in", {}, "check_in(activity_id="),
        ("update_goal", {"handle": "x"}, "update_goal(goal_id=1, changes="),
        ("add_material", {"title": "t"}, 'add_material(title="...", content="...", tags='),
        ("add_material", {"source": "s"}, 'add_material(title="...", content="...", tags='),
        ("add_activity", {"title": "t", "description": "d"}, "add_activity(title="),
        ("add_ask", {"question": "q", "blocks": [1]}, 'add_ask(question="...", tags='),
        ("get_by_ids", {"items": [12, 34]}, 'の 12, 34 は種別が分かりません。正しい呼び方: get_by_ids(items='),
        ("get_by_ids", {"items": "[12]"}, "の 12 は種別が分かりません"),
        ("get_by_ids", {"ids": ["12", {"type": "log", "id": 1}]}, "の 12 は種別が分かりません"),
        ("get_by_ids", {"items": [" decision:1 ", 5]}, "の 5 は種別が分かりません"),
        ("get_logs", {"entity_type": "topic", "entity_id": 1, "offset": 30}, "start_id"),
        ("get_decisions", {"topic_id": 1, "offset": 30}, "start_id"),
        ("get_logs", {"topic_id": 1, "since": "2026-12-01"}, "date_after="),
        ("get_topics", {"keyword": "x"}, 'search(keyword="...", entity_type="topic")'),
        ("get_topics", {"query": "x"}, 'search(keyword="...", entity_type="topic")'),
        ("get_timeline", {"entity_type": "topic", "entity_id": 1}, "topic_id=123"),
    ],
)
async def test_unfixable_call_raises_error_with_example(tool, args, example):
    ctx = MagicMock()
    ctx.message.name = tool
    ctx.message.arguments = args
    call_next = AsyncMock()
    with pytest.raises(ToolError, match=re.escape(example)):
        await ArgAliasMiddleware().on_call_tool(ctx, call_next)
    call_next.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args,expected",
    [
        # 1件を名指ししているので、回答済みのaskも返るよう状態で絞らない
        ({"ask_id": 5}, {"ids": [5], "status": None}),
        ({"ask_id": "5"}, {"ids": ["5"], "status": None}),
        ({"ask_id": [5, 6]}, {"ids": [5, 6], "status": None}),
        ({"ask_id": 5, "status": "open"}, {"ids": [5], "status": "open"}),
        # 正しい名前で渡した呼び出しは、状態の既定に触れない
        ({"ids": [5]}, {"ids": [5]}),
    ],
)
async def test_get_asks_ask_id_becomes_ids(args, expected):
    assert await _run("get_asks", args) == expected


def test_middleware_is_registered_after_signal_capture():
    from src.main import mcp
    from src.services.signal_middleware import SignalCaptureMiddleware

    kinds = [type(m) for m in mcp.middleware]
    # SignalCapture が外側: 書き換え前の取り違えと例つきエラーが machine_error として観測される
    assert kinds.index(SignalCaptureMiddleware) < kinds.index(ArgAliasMiddleware)


@pytest.mark.asyncio
async def test_trailing_close_tags_are_stripped():
    out = await _run("resolve_ask", {"answer_body": "本文。</answer_body>\n</invoke>"})
    assert out == {"answer_body": "本文。"}


@pytest.mark.asyncio
async def test_multiple_tags_and_trailing_newline_are_stripped():
    body = "本文</parameter>\n</invoke>\n"
    assert await _run("resolve_ask", {"answer_body": body}) == {"answer_body": "本文"}


@pytest.mark.asyncio
async def test_close_tags_in_the_middle_are_kept():
    body = "説明: </invoke> が混入する。続き"
    assert await _run("resolve_ask", {"answer_body": body}) == {"answer_body": body}


@pytest.mark.asyncio
async def test_trailing_tags_without_invoke_are_kept():
    body = "本文</parameter>"
    assert await _run("resolve_ask", {"answer_body": body}) == {"answer_body": body}


@pytest.mark.asyncio
async def test_close_tags_in_nested_values_are_stripped():
    out = await _run(
        "add_logs",
        {"items": [{"topic_id": 1, "content": "c</content>\n</invoke>", "tags": ["a</invoke>"]}]},
    )
    assert out == {"items": [{"topic_id": 1, "content": "c", "tags": ["a"]}]}


@pytest.mark.asyncio
async def test_text_continuing_after_invoke_tag_is_kept():
    body = "本文</invoke>x"
    assert await _run("resolve_ask", {"answer_body": body}) == {"answer_body": body}


@pytest.mark.asyncio
async def test_text_made_only_of_close_tags_becomes_empty():
    assert await _run("resolve_ask", {"answer_body": "</invoke>"}) == {"answer_body": ""}


@pytest.mark.asyncio
async def test_non_string_values_pass_through():
    assert await _run("resolve_ask", {"n": 3, "x": None}) == {"n": 3, "x": None}


@pytest.mark.asyncio
async def test_close_tags_are_stripped_before_aliases_are_applied():
    assert await _run("search", {"query": "x</invoke>"}) == {"keyword": "x"}


@pytest.mark.asyncio
async def test_many_close_tags_are_stripped_without_blowup():
    body = "x" + "</a>\n" * 50000 + "</invoke>"
    assert await _run("resolve_ask", {"answer_body": body}) == {"answer_body": "x"}


@pytest.mark.asyncio
async def test_namespaced_invoke_tag_is_stripped():
    out = await _run("resolve_ask", {"answer_body": "本文</ns:parameter>\n</ns:invoke>"})
    assert out == {"answer_body": "本文"}


@pytest.mark.asyncio
async def test_get_by_ids_ids_alias_is_renamed_to_items():
    assert await _run("get_by_ids", {"ids": [{"type": "log", "id": 5}]}) == {
        "items": [{"type": "log", "id": 5}]
    }


@pytest.mark.asyncio
async def test_get_by_ids_json_string_items_are_decoded():
    out = await _run("get_by_ids", {"items": '["decision:3321", {"type": "log", "id": 5}]'})
    assert out == {"items": [{"type": "decision", "id": 3321}, {"type": "log", "id": 5}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["add_logs", "add_decisions"])
async def test_json_string_items_are_decoded(tool):
    assert await _run(tool, {"items": '[{"topic_id": 1}]'}) == {"items": [{"topic_id": 1}]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,args,expected",
    [
        ("add_ask", {"effects": '["a", "b"]', "risks": "[]"}, {"effects": ["a", "b"], "risks": []}),
        ("update_activity", {"stop_check": '{"done": "x"}'}, {"stop_check": {"done": "x"}}),
        ("add_ask", {"effects": '{"a": 1}'}, {"effects": '{"a": 1}'}),
        ("update_activity", {"stop_check": '["x"]'}, {"stop_check": '["x"]'}),
        ("add_ask", {"context": '["a"]'}, {"context": '["a"]'}),
    ],
)
async def test_args_sent_as_json_strings_are_decoded_to_the_type_the_tool_takes(tool, args, expected):
    required = {"question": "q", "tags": ["domain:x"]} if tool == "add_ask" else {}
    assert await _run(tool, required | args) == required | expected


def test_every_list_or_object_arg_can_be_sent_as_a_json_string():
    """接続した後に増えた引数は文字列で届く。戻す対象から漏れると、その接続からは使えない。"""
    kinds: dict[str, set[str]] = {}
    for schema in all_tool_schemas().values():
        for name, prop in schema["properties"].items():
            types = {t.get("type") for t in prop.get("anyOf", [prop])} - {"null"}
            kinds.setdefault(name, set()).update(types)
    assert _LIST_ARGS == {k for k, v in kinds.items() if v == {"array"}}
    assert _DICT_ARGS == {k for k, v in kinds.items() if v == {"object"}}


@pytest.mark.asyncio
async def test_flat_add_logs_with_json_string_tags_is_wrapped():
    out = await _run("add_logs", {"topic_id": 1, "content": "c", "tags": '["a"]'})
    assert out == {"items": [{"topic_id": 1, "content": "c", "tags": ["a"]}]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "types,expected",
    [('["topic"]', "topic"), ('["topic", "log"]', ["topic", "log"])],
)
async def test_search_types_json_string_is_decoded_and_single_element_unwrapped(types, expected):
    out = await _run("search", {"keyword": "x", "types": types})
    assert out == {"keyword": "x", "entity_type": expected}


@pytest.mark.asyncio
async def test_search_tags_keyword_is_renamed_to_query():
    assert await _run("search_tags", {"keyword": "k"}) == {"query": "k"}


@pytest.mark.asyncio
async def test_get_material_id_is_renamed_to_material_id():
    assert await _run("get_material", {"id": "620"}) == {"material_id": "620"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,alias",
    [("add_logs", "entries"), ("add_logs", "logs"), ("add_decisions", "entries"), ("add_decisions", "decisions")],
)
async def test_items_aliases_are_renamed(tool, alias):
    assert await _run(tool, {alias: [{"topic_id": 1}]}) == {"items": [{"topic_id": 1}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["type", "types", "entity_types", "type_filter"])
async def test_search_entity_type_aliases_are_renamed(alias):
    assert await _run("search", {"keyword": "k", alias: "topic"}) == {
        "keyword": "k",
        "entity_type": "topic",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args,missing",
    [
        ({"title": "t"}, ["content", "tags", "source"]),
        ({"source": "s"}, ["title", "content", "tags"]),
        ({}, ["title", "content", "tags", "source"]),
    ],
)
async def test_add_material_error_lists_every_missing_required_arg(args, missing):
    ctx = MagicMock()
    ctx.message.name = "add_material"
    ctx.message.arguments = args
    with pytest.raises(ToolError) as exc:
        await ArgAliasMiddleware().on_call_tool(ctx, AsyncMock())
    msg = str(exc.value).split("正しい呼び方")[0]
    assert msg == f"add_material: 必須引数 {', '.join(missing)} がありません。"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,args,names",
    [
        ("search", {"keyword": "x", "types": "topic", "entity_types": "log"}, ("types", "entity_types")),
        ("add_logs", {"entries": [{"topic_id": 1}], "logs": [{"topic_id": 2}]}, ("entries", "logs")),
        (
            "add_decisions",
            {"entries": [{"topic_id": 1}], "decisions": [{"topic_id": 2}]},
            ("entries", "decisions"),
        ),
    ],
)
async def test_conflicting_aliases_raise_error_naming_both(tool, args, names):
    ctx = MagicMock()
    ctx.message.name = tool
    ctx.message.arguments = args
    with pytest.raises(ToolError) as exc:
        await ArgAliasMiddleware().on_call_tool(ctx, AsyncMock())
    assert all(n in str(exc.value) for n in names)


@pytest.mark.asyncio
async def test_agreeing_search_aliases_are_accepted():
    out = await _run("search", {"keyword": "x", "types": "topic", "entity_types": "topic"})
    assert out == {"keyword": "x", "entity_type": "topic"}


@pytest.mark.asyncio
async def test_aliases_agreeing_after_json_decoding_are_accepted():
    out = await _run("search", {"keyword": "x", "types": '["topic"]', "entity_types": "topic"})
    assert out == {"keyword": "x", "entity_type": "topic"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,args",
    [
        ("add_logs", {"items": '{"a": 1}'}),
        ("get_decisions", {"entity_type": '["x"]', "entity_id": 1}),
        ("add_logs", {"items": ["decision:1"]}),
        ("search", {"keyword": "[abc]"}),
    ],
)
async def test_inputs_that_must_not_be_rewritten_are_left_alone(tool, args):
    assert await _run(tool, dict(args)) == args


@pytest.mark.asyncio
async def test_alias_with_undecodable_json_string_is_renamed_but_not_decoded():
    assert await _run("add_logs", {"logs": "[abc"}) == {"items": "[abc"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,args,expected",
    [
        ("get_by_ids", {"items": [" decision:1 ", "x"]}, {"items": [{"type": "decision", "id": 1}, "x"]}),
    ],
)
async def test_values_are_normalized(tool, args, expected):
    assert await _run(tool, dict(args)) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,arg",
    [
        ("search", "query"),
        ("add_logs", "entries"),
        ("get_logs", "topic_id"),
        ("get_decisions", "activity_id"),
        ("get_map", "depth"),
        ("judge_goal", "judge_note"),
        ("get_activities", "status"),
    ],
)
async def test_is_known_alias_agrees_with_what_the_middleware_rewrites(tool, arg):
    """別名一覧に載っていても書き換えられない名前を「既知」と答えると、別名の候補から漏れる。"""
    rewritten = await _run(tool, {arg: 1})

    assert is_known_alias(tool, arg) == (arg not in rewritten)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "item,expected",
    [
        ("M#1599", {"type": "material", "id": 1599}),
        ("M1570", {"type": "material", "id": 1570}),
        ("D#4745", {"type": "decision", "id": 4745}),
        ("L#12", {"type": "log", "id": 12}),
        ("A#1995", {"type": "activity", "id": 1995}),
        ("T#654", {"type": "topic", "id": 654}),
        ("decision#7", {"type": "decision", "id": 7}),
        ("Material:8", {"type": "material", "id": 8}),
    ],
)
async def test_get_by_ids_accepts_record_handles(item, expected):
    assert await _run("get_by_ids", {"items": [item]}) == {"items": [expected]}


@pytest.mark.asyncio
@pytest.mark.parametrize("item", ["m#3", "X#3", "D#", "decision 3", "M#12a"])
async def test_get_by_ids_leaves_unrecognized_strings_for_validation(item):
    assert await _run("get_by_ids", {"items": [item]}) == {"items": [item]}


@pytest.mark.asyncio
async def test_get_map_depth_and_judge_goal_note_are_renamed():
    assert await _run("get_map", {"entity_type": "topic", "entity_id": 1, "depth": 1}) == {
        "entity_type": "topic",
        "entity_id": 1,
        "max_depth": 1,
    }
    assert await _run("judge_goal", {"goal_id": 1, "verdict": "achieved", "judge_note": "n"}) == {
        "goal_id": 1,
        "verdict": "achieved",
        "note": "n",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,args,points_to",
    [
        ("get_activities", {"activity_id": "1974"}, "check_in"),
        ("get_activities", {"ids": [1], "tags": ["domain:x"]}, "get_by_ids"),
        ("get_topics", {"topic_ids": "[589]"}, "get_by_ids"),
        ("search", {"keyword": "x", "topic_id": 619}, "get_logs"),
        ("add_logs", {"items": [{"topic_id": 1, "content": "c"}], "related": []}, "add_relation"),
        ("add_material", {"title": "t", "content": "c", "tags": ["d"], "source": "s", "topic_id": 1},
         "related="),
    ],
)
async def test_args_meant_for_another_tool_get_a_pointer(tool, args, points_to):
    ctx = MagicMock()
    ctx.message.name = tool
    ctx.message.arguments = args
    call_next = AsyncMock()
    with pytest.raises(ToolError) as exc:
        await ArgAliasMiddleware().on_call_tool(ctx, call_next)
    call_next.assert_not_awaited()
    assert str(exc.value).startswith(f"{tool}: 引数 ")
    assert points_to in str(exc.value)


@pytest.mark.asyncio
async def test_arg_meant_for_another_tool_is_refused_even_beside_valid_args():
    """正しい引数と一緒に渡しても、取り違えた引数があれば呼ばずに案内を返す。"""
    ctx = MagicMock()
    ctx.message.name = "get_activities"
    ctx.message.arguments = {"status": "pending", "activity_id": 1}
    call_next = AsyncMock()
    with pytest.raises(ToolError, match="activity_id"):
        await ArgAliasMiddleware().on_call_tool(ctx, call_next)
    call_next.assert_not_awaited()


def test_rewrites_and_pointers_only_name_args_the_tool_does_not_take():
    """ツールが後から同名の引数を持つと、書き換えや案内つきエラーが正しい呼び出しを潰す。"""
    schemas = all_tool_schemas()
    for tool, renames in _RENAMES.items():
        props = schemas[tool]["properties"]
        for wrong, right in renames.items():
            assert wrong not in props, f"{tool}.{wrong} は実在する引数"
            assert right in props, f"{tool}.{right} は存在しない引数"
    for tool, hints in _WRONG_TOOL_HINTS.items():
        props = schemas[tool]["properties"]
        for arg in hints:
            assert arg not in props, f"{tool}.{arg} は実在する引数"
