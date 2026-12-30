"""MCPツール引数名の取り違えを、呼び出しがバリデーションに届く前に吸収する middleware。

machine_error で繰り返し観測された取り違えだけを正しい名前へ書き換える。
一意に直せないものは、正しい呼び方の例つきで ToolError を返す。
ツールのシグネチャ・docstring には別名を足さない。
"""
from __future__ import annotations

import json
import re
from typing import Any

import mcp.types as mt
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.services.citations_pure import TYPE_CODE_TO_NAME

# ツール名 -> {取り違えた名前: 正しい名前}。正しい名前が未指定のときだけ書き換える。
_RENAMES: dict[str, dict[str, str]] = {
    "search": {
        "query": "keyword",
        "type": "entity_type",
        "types": "entity_type",
        "entity_types": "entity_type",
        "type_filter": "entity_type",
    },
    "search_tags": {"keyword": "query"},
    "get_material": {"id": "material_id"},
    "get_by_ids": {"ids": "items"},
    "add_logs": {"entries": "items", "logs": "items"},
    "add_decisions": {"entries": "items", "decisions": "items"},
    "get_map": {"depth": "max_depth"},
    "get_asks": {"ask_id": "ids"},
    "judge_goal": {"judge_note": "note"},
}

# 配列・オブジェクトを JSON 文字列のまま渡されたときに元へ戻す引数名。接続した後に増えた引数は、
# 呼ぶ側が持つツールの説明に型が無いので文字列で届く。どのツールでも文字列を受けない名前だけを置く
# （report_signal の context は add_ask では str なので入れない）。entity_type は search 専用の
# 分岐で扱う（他ツールの str 型 entity_type には触れない）。search の keyword は
# str | list[str] で、"[abc]" のような文字列が正当な検索語でもありうるため復元しない。
_LIST_ARGS = {
    "aliases", "archive_tags", "blocks", "changes", "choices", "condition_ids", "detectors", "effects",
    "entity_types", "facts", "ids", "include_types", "items", "link", "move_ask_ids", "pins", "refs",
    "related", "remove_aliases", "risks", "roots", "sections", "tag_roots", "tags", "targets",
    "topic_ids", "unlink",
}
_DICT_ARGS = {"goal", "resolutions", "selection", "stop_check", "validity", "versions"}
_JSON_TYPES: dict[str, type] = dict.fromkeys(_LIST_ARGS, list) | dict.fromkeys(_DICT_ARGS, dict)

# get_by_ids の items に文字列で書かれた要素を dict に直す。"decision:123" / "decision#123"
# と、表示に出る略号の "D#123"（# を落とした "D123" も）を受ける。略号は大文字だけにする
# （小文字1字+数字は記録の参照とは限らないため）。
_TYPED_ID = re.compile(
    r"(?:(?i:(topic|decision|activity|log|material))[:#]|([" + re.escape("".join(TYPE_CODE_TO_NAME)) + r"])#?)(\d+)"
)

# get_logs / get_decisions は topic_id・activity_id を entity_type + entity_id に直す。
_ENTITY_TOOLS = {"get_logs", "get_decisions"}

# 1件の dict を items=[...] で包み忘れる書き方を吸収するツールと、(必須キー, 任意キー)。
# これ以外のキーが混ざる呼び出しは包まず、そのまま例つきエラーに回す。
_ITEMS_WRAP: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "add_logs": (("topic_id", "content"), ("title", "tags")),
    "add_decisions": (("topic_id", "decision", "reason"), ("title", "tags")),
}

# そのツールが受けない引数で、別のツールを使うべき取り違え。名前だけでは直せないので、
# 素の検証エラーより先に、正しいツールへの案内つきエラーにする（machine_error で観測済みのもの）。
_GET_ONE = 'get_by_ids(items=[{{"type": "{kind}", "id": 123}}])'
_START_ID_HINT = (
    "続きは start_id で取ります。前の応答の最後の id_raw に、entity_type が topic なら1を足し（古い順）、"
    "activity なら1を引く（新しい順）"
)
_WRONG_TOOL_HINTS: dict[str, dict[str, str]] = {
    "get_activities": dict.fromkeys(
        ("activity_id", "activity_ids", "ids"),
        "get_activities は一覧用で、id を指定して取れません。1件の本文は "
        + _GET_ONE.format(kind="activity")
        + "、着手・再開なら check_in(activity_id=123)",
    ),
    "get_topics": dict.fromkeys(
        ("topic_id", "topic_ids", "ids"),
        "get_topics は一覧用で、id を指定して取れません。本文は " + _GET_ONE.format(kind="topic")
        + '、その下のログは get_logs(entity_type="topic", entity_id=123)',
    )
    | dict.fromkeys(
        ("keyword", "query"),
        'get_topics は言葉で探せません。search(keyword="...", entity_type="topic") を使う',
    ),
    "get_logs": {
        "offset": _START_ID_HINT,
        "since": "get_logs は日付で絞れません。日付で探すなら "
        'search(keyword="...", entity_type="log", date_after="2026-01-31")',
    },
    "get_decisions": {"offset": _START_ID_HINT},
    "get_timeline": {
        "entity_type": "起点は topic_id=123 か activity_id=123 で渡し、種別で絞るなら "
        'entity_types=["decision"]',
    },
    "search": dict.fromkeys(
        ("topic_id", "activity_id"),
        "search はトピック・アクティビティで絞れません。その下の記録は "
        'get_logs(entity_type="topic", entity_id=123) や get_decisions(...)、'
        "つながりは get_map(...)、時系列は get_timeline(topic_id=123)",
    ),
    "add_logs": {
        "related": "書いた後に "
        'add_relation(source_type="log", source_id=<作ったログのid>, '
        'targets=[{"type": "decision", "ids": [123]}]) で結ぶ',
    },
    "add_material": {
        "topic_id": 'トピックとは related=[{"type": "topic", "ids": [123]}] で結ぶ',
    },
}

# 書き換えでは直せない取り違えに添える、(必須引数の列, 正しい呼び方)。列のうち欠けている
# ものを全部挙げる。ここに載せない必須引数の欠落は通常のバリデーションに任せる。
_USAGE: dict[str, tuple[tuple[str, ...], str]] = {
    "get_by_ids": (("items",), 'get_by_ids(items=[{"type": "decision", "id": 123}])'),
    "add_logs": (("items",), 'add_logs(items=[{"topic_id": 1, "content": "..."}])'),
    "add_decisions": (
        ("items",),
        'add_decisions(items=[{"topic_id": 1, "decision": "...", "reason": "..."}])',
    ),
    "check_in": (("activity_id",), "check_in(activity_id=123)"),
    "update_goal": (
        ("goal_id",),
        'update_goal(goal_id=1, changes=[{"op": "set", "id": 10, "state": "satisfied"}])'
        "（goal_id は get_goal(handle=...) で引く）",
    ),
    "add_activity": (
        ("title", "description", "tags"),
        'add_activity(title="[調査] ...", description="...", tags=["domain:x", "intent:investigate"])',
    ),
    "add_ask": (
        ("question", "tags"),
        'add_ask(question="...", tags=["domain:x"], ask_type="merge", blocks=[123], to="human", decide="...", '
        'choices=["...", "..."], effects=["...", "..."], recommended="...", reason="...")（blocks は止める activity の id）',
    ),
    "add_material": (
        ("title", "content", "tags", "source"),
        'add_material(title="...", content="...", tags=["domain:x"], source="出典の説明")',
    ),
}


# 呼び出し側の書式ミスで文字列引数の末尾に混入する閉じタグの並び。最後が invoke
# の閉じタグ（名前空間付き可）のときだけ、間の空白ごと除く。本文の途中は触らない。
_CLOSE_TAG = re.compile(r"</[\w:.\-]+>")
_INVOKE_TAG = re.compile(r"</(?:[\w.\-]+:)?invoke>")


def _strip_trailing_close_tags(text: str) -> str:
    """末尾から閉じタグを1つずつ剥がす。文字列をコピーせず添字だけで進めるので線形で済む。"""

    def rstrip_end(end: int) -> int:
        while end > 0 and text[end - 1].isspace():
            end -= 1
        return end

    end = rstrip_end(len(text))
    if end == 0 or text[end - 1] != ">":
        return text
    start = text.rfind("</", 0, end)
    if start < 0 or not _INVOKE_TAG.fullmatch(text, start, end):
        return text
    cut = start
    while True:
        end = rstrip_end(cut)
        start = text.rfind("</", 0, end)
        if start < 0 or not _CLOSE_TAG.fullmatch(text, start, end):
            return text[:cut]
        cut = start


def _strip_close_tags(value: Any) -> Any:
    if isinstance(value, str):
        return _strip_trailing_close_tags(value)
    if isinstance(value, list):
        return [_strip_close_tags(v) for v in value]
    if isinstance(value, dict):
        return {k: _strip_close_tags(v) for k, v in value.items()}
    return value


def _comparable(value: Any) -> Any:
    """別名同士の値が一致するかを、JSON 文字列の復元と1要素配列の取り出しを済ませた形で比べる。"""
    if isinstance(value, str) and value.lstrip().startswith("["):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    if isinstance(value, list) and len(value) == 1:
        return value[0]
    return value


def _is_bare_id(value: Any) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)) or (
        isinstance(value, str) and value.strip().isdecimal()
    )


def _rewrite(tool: str, args: dict[str, Any]) -> None:
    # 1件を名指しした呼び出しなので、回答済みでも返す（statusの既定は回答待ちだけ）。
    if tool == "get_asks" and "ask_id" in args and "ids" not in args:
        args.setdefault("status", None)

    renamed: dict[str, str] = {}  # 正しい名前 -> 値を渡してきた別名
    for wrong, right in _RENAMES.get(tool, {}).items():
        if wrong in args:
            value = args.pop(wrong)
            # 正しい名前が直接渡されていれば、別名の値が違ってもそれを優先して別名を捨てる
            # （正しい名前が書けている呼び出しは意図が明確なため）。別名同士で値が
            # 食い違うときは、どちらが意図か決められないのでエラーにする。
            if right in renamed and _comparable(args[right]) != _comparable(value):
                raise ToolError(
                    f"{tool}: {renamed[right]} と {wrong} は同じ引数 {right} の別名で、"
                    f"値が食い違っています。{right} だけを指定してください"
                )
            if right not in args:
                renamed[right] = wrong
            args.setdefault(right, value)

    json_types = _JSON_TYPES | ({"entity_type": list} if tool == "search" else {})
    for key in json_types.keys() & args.keys():
        value = args[key]
        if isinstance(value, str) and value.lstrip().startswith(("[", "{")):
            try:
                decoded = json.loads(value)
            except ValueError:
                continue
            if isinstance(decoded, json_types[key]):
                args[key] = decoded

    # entity_type は単一値。1要素の配列だけ中身を取り出す（複数はそのままエラーにする）。
    entity_type = args.get("entity_type")
    if tool == "search" and isinstance(entity_type, list) and len(entity_type) == 1:
        args["entity_type"] = entity_type[0]

    if tool == "get_asks" and _is_bare_id(args.get("ids")):
        args["ids"] = [args["ids"]]

    if tool == "get_by_ids" and isinstance(args.get("items"), list):
        bare = [str(v) for v in args["items"] if _is_bare_id(v)]
        if bare:
            raise ToolError(
                f"get_by_ids: 引数 items の {', '.join(bare)} は種別が分かりません。"
                f"正しい呼び方: {_USAGE['get_by_ids'][1]}"
                "（type は topic・decision・activity・log・material のどれか）"
            )
        args["items"] = [
            {"type": (m[1] or "").lower() or TYPE_CODE_TO_NAME[m[2]], "id": int(m[3])}
            if isinstance(v, str) and (m := _TYPED_ID.fullmatch(v.strip()))
            else v
            for v in args["items"]
        ]

    if tool in _ENTITY_TOOLS and "entity_type" not in args and "entity_id" not in args:
        for kind in ("topic", "activity"):
            if f"{kind}_id" in args:
                args["entity_type"] = kind
                args["entity_id"] = args.pop(f"{kind}_id")
                break

    wrap = _ITEMS_WRAP.get(tool)
    if wrap and "items" not in args:
        required, optional = wrap
        if all(k in args for k in required) and set(args) <= {*required, *optional}:
            args["items"] = [dict(args)]
            for k in args["items"][0]:
                del args[k]


def is_known_alias(tool: str, arg: str) -> bool:
    """このミドルウェアが既に書き換えているか、案内つきエラーにしている引数名か。"""
    if arg in _RENAMES.get(tool, {}) or arg in _WRONG_TOOL_HINTS.get(tool, {}):
        return True
    return tool in _ENTITY_TOOLS and arg in {"topic_id", "activity_id"}


class ArgAliasMiddleware(Middleware):
    """観測済みの引数名の取り違えを書き換え、直せないものは例つきエラーで返す。"""

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        tool = context.message.name
        args = context.message.arguments
        if isinstance(args, dict):
            args.update(_strip_close_tags(args))
            _rewrite(tool, args)
            hints = _WRONG_TOOL_HINTS.get(tool, {})
            wrong = [k for k in args if k in hints]
            if wrong:
                raise ToolError(
                    f"{tool}: 引数 {', '.join(wrong)} は受けません。"
                    + "／".join(dict.fromkeys(hints[k] for k in wrong))
                )
            usage = _USAGE.get(tool)
            if usage:
                missing = [k for k in usage[0] if k not in args]
                if missing:
                    raise ToolError(
                        f"{tool}: 必須引数 {', '.join(missing)} がありません。"
                        f"正しい呼び方: {usage[1]}"
                    )
        return await call_next(context)
