"""ツールの応答の先頭に知らせを置く。知らせを足すmiddlewareはここを通す。

先に登録したmiddlewareほど後から置くので、その知らせが上に来る。
"""
from __future__ import annotations

from typing import Any

from mcp.types import TextContent

from src.config import CHECKIN_HARD_MAX_CHARS
from src.services.response_budget import measure_chars


def fits(result: Any, text: str) -> bool:
    """足しても応答が実用上限（超えるとクライアントが結果ごとファイルへ逃がす）に収まるか。"""
    structured = result.structured_content
    size = (
        measure_chars(structured) if structured is not None
        else sum(len(getattr(c, "text", "")) for c in result.content)
    )
    return size + len(text) <= CHECKIN_HARD_MAX_CHARS


def prepend(result: Any, key: str, text: str) -> None:
    """content の先頭に置く。構造化された値のある応答では、Claude Code は値だけを窓に見せて content の文を
    捨てるので、値の最初のキーにも入れる。"""
    result.content.insert(0, TextContent(type="text", text=text))
    structured = result.structured_content
    if structured is not None:
        rest = {k: v for k, v in structured.items() if k != key}
        structured.clear()
        structured.update({key: text, **rest})
