"""検索・一覧・答え探しのツール応答の先頭に置く1行を組み立てる。

どう引いたか・何件見えて何件見えていないか・次にどう引くかを、どのツールでも同じ形
「引き方: … ／ 件数: … ／ 次: …」で書く。応答の奥にある件数や旗は読み飛ばされ、見えた分だけを
全部と取り違えたり、意味の検索が落ちているのに「記録に無い」と言ったりするため。

置き場は応答dictの最初のキー。構造化された値だけをモデルに見せて、contentに足した文を捨てる
クライアントがあるので、値の中に入れる。付けるのはツールの層（src/main.py）だけで、hookや
ボードが直接呼ぶサービスの戻り値には入れない。内部のidは書かない。
"""
from __future__ import annotations

from collections.abc import Sequence

from src.services.search_service import FETCH_LIMIT_MULTIPLIER, SEARCH_LIMIT_MAX

KEY = "coverage_line"

# サービスが件数の行のためだけに返すキー。ツールの応答には残さない
_REMAINING_KEY = "remaining_count"
_TOPICS_CAPPED_KEY = "topics_capped"

_NOT_ABSENT = "「記録に無い」とは言わず、"
_RETRY = _NOT_ABSENT + "少し待って引き直すか別の語で引く"
_METHOD_LABELS = {"fts5": "語の一致", "vector": "意味", "tag_like": "タグ名"}


def _with_line(result: dict, how: str, count: str, next_steps: Sequence[str] = ()) -> dict:
    line = f"引き方: {how} ／ 件数: {count}"
    if next_steps:
        line += " ／ 次: " + "。".join(next_steps)
    return {KEY: line, **{k: v for k, v in result.items() if k != KEY}}


def _count(shown: int, total: int, remaining: int, *, ranked: bool = False, at_least: bool = False) -> str:
    """1件以上見えているときの件数。ranked: 関連度順の候補から上を取ったもの。at_least: totalは下限。"""
    if shown >= total and not at_least:
        return f"{'候補' if ranked else ''}{total}件すべて"
    more = "以上" if at_least else ""
    head = f"候補{total}件{more}のうち関連度の上から{shown}件" if ranked else f"全{total}件{more}のうち{shown}件"
    return head + (f"（この後に残り{remaining}件{more}）" if remaining > 0 else "（この後に続きなし）")


def raise_limit_step(limit: int, maximum: int, otherwise: str) -> str:
    """offsetを持たないツールの、続きの取り方。"""
    return f"続きはlimitを増やす（最大{maximum}）か、{otherwise}" if limit < maximum else f"続きは{otherwise}"


# ---- 検索 ----


def for_search(result: dict, *, limit: int, offset: int, filters: Sequence[str]) -> dict:
    if "error" in result:
        if not result.get("degraded"):
            return result
        # 語が短くて語の一致を使えず、意味の検索も落ちていて、何も探せていない
        return _with_line(
            result,
            "探せていない（意味の検索は停止中で、2文字の語は語の一致では引けない）",
            "0件（記録が無いとは限らない）",
            [_NOT_ABSENT + "少し待って引き直すか3文字以上の語で引く"],
        )
    if "degraded" not in result:
        return _with_line(
            result,
            "探していない（指定したタグに未登録のものがある）",
            "0件（記録が無いとは限らない）",
            ["search_tagsでタグ名を確かめるか、タグを外して引き直す"],
        )

    limit = max(1, min(limit, SEARCH_LIMIT_MAX))
    offset = max(0, offset)
    degraded = result["degraded"]
    methods = result["search_methods_used"]
    how = "・".join(_METHOD_LABELS.get(m, m) for m in methods)
    if degraded:
        how += "のみ（意味の検索は停止中）"
    elif "fts5" not in methods:
        how += "のみ（2文字の語は語の一致では引けない）"

    shown, total = len(result["results"]), result["total_count"]
    remaining = max(total - offset - shown, 0)
    steps = [_RETRY] if degraded else []
    if total == 0:
        count = "0件（" + (f"{'・'.join(filters)}で絞った範囲に" if filters else "") + "該当なし）"
        if not degraded:
            steps.append("別の語で引き直すか、絞り込みを外す" if filters else "別の語で引き直す")
    elif shown == 0:
        count = f"候補{total}件のうち0件（offsetが末尾を超えている）"
        steps.append("offsetを戻す")
    else:
        # 候補は引く段で (offset+limit)*倍率 までしか集めないので、そこに届いていれば下限
        count = _count(
            shown, total, remaining, ranked=True, at_least=total >= (offset + limit) * FETCH_LIMIT_MULTIPLIER
        )
        if remaining:
            steps.append(f"続きはoffset={offset + shown}")
    return _with_line(result, how, count, steps)


def for_search_tags(result: dict, *, limit: int, namespace: str | None) -> dict:
    if "error" in result:
        return result
    result = dict(result)
    total, at_least = result.pop("candidate_count"), result.pop("candidates_capped")
    degraded = result.pop("degraded")
    how = "タグ名の一致のみ（意味の検索は使えていない）" if degraded else "タグ名の一致・意味"
    shown = len(result["tags"])
    steps = ["「タグが無い」とは言わず、少し待って引き直すか別の語で引く"] if degraded else []
    if shown == 0:
        count = "0件（" + ("namespaceで絞った範囲に" if namespace is not None else "") + "該当なし）"
        if not degraded:
            steps.append("別の語で引き直す")
    else:
        remaining = total - shown
        count = _count(shown, total, remaining, ranked=True, at_least=at_least and remaining > 0)
        if remaining:
            steps.append(raise_limit_step(limit, 100, "語かnamespaceで絞る"))
    return _with_line(result, how, count, steps)


# ---- 答え探し ----


def for_find_answers(result: dict) -> dict:
    result = dict(result)
    total = result.pop("total_count")
    shown = len(result["records"])
    steps = []
    if shown == 0:
        reason = "照合できていない。引ける珍しい語が無い" if "not_checked" in result else "語の重なる記録なし"
        count = f"0件（{reason}）"
        steps.append(_NOT_ABSENT + "searchで言い換えて引き直す")
    else:
        remaining = total - shown
        count = _count(shown, total, remaining)
        if remaining:
            steps.append("残りはsearchで語を絞って引く")
    judgments = len(result.get("past_judgments", []))
    if judgments:
        matched = result["past_judgments_summary"]["count"]
        count += f"、過去の判断{matched}件" + (f"のうち{judgments}件" if judgments < matched else "")
    return _with_line(result, "語の一致のみ（意味の検索は使わない）", count, steps)


# ---- 一覧 ----


def for_list(
    result: dict,
    items_key: str,
    *,
    filters: Sequence[str],
    next_page: str,
    zero_step: str | None = "絞り込みを変えて引き直す",
    zero_reason: str = "該当なし",
    offset: int = 0,
    total_key: str = "total_count",
) -> dict:
    """1つの並びをlimitで切って返す一覧の行。

    filters: 効いている絞り込み（既定で効いているものも書く。それ以外は載っていないと分かるように）。
    next_page: 続きがあるときの取り方。
    zero_step: 1件も無いときの次の手。絞り込みが無ければ出さない。
    残りの数はサービスのremaining_count、無ければ総数からoffsetと見えた数を引いて出す。
    """
    if "error" in result:
        return result
    result = dict(result)
    shown, total = len(result[items_key]), result[total_key]
    remaining = result.pop(_REMAINING_KEY, None)
    if remaining is None:
        remaining = max(total - max(offset, 0) - shown, 0)
    topics_capped = result.pop(_TOPICS_CAPPED_KEY, False)

    how = "一覧" + (f"（{'・'.join(filters)}）" if filters else "")
    steps = []
    if total == 0:
        count = f"0件（{zero_reason}）"
        if filters and zero_step:
            steps.append(zero_step)
    elif shown == 0:
        count = f"全{total}件のうち0件（指定した開始位置から先に無い）"
        steps.append("開始位置の指定を外す")
    else:
        count = _count(shown, total, remaining)
        if remaining:
            steps.append(next_page)
    if topics_capped:
        count += "。つながる話題が10を超え、古い話題の分は数えていない"
        steps.append("古い話題の分はその話題を指定して引く")
    return _with_line(result, how, count, steps)


_OVERVIEW_SECTIONS = (
    ("進行中", ("working",), "items", "total_count"),
    ("止まっている", ("stalled",), "items", "total_count"),
    ("最近の完了", ("recently_done",), "items", "total_count"),
    ("人待ちの問い", ("awaiting_human",), "items", "total_count"),
    ("振り分け待ち", ("awaiting_human",), "triage_pending_items", "triage_pending_count"),
    ("人待ちの条件", ("awaiting_human", "goal_human_waiting"), "items", "total_count"),
    ("判定忘れの条件", ("awaiting_human", "goal_human_stale"), "items", "total_count"),
)


def for_overview(result: dict) -> dict:
    """節ごとにlimitで切るので、切れた節だけを名指しして数を書く。"""
    if "error" in result:
        return result
    cut, total_all = [], 0
    for label, path, items_key, total_key in _OVERVIEW_SECTIONS:
        section = result
        for key in path:
            section = section[key]
        shown, total = len(section[items_key]), section[total_key]
        total_all += total
        if shown < total:
            cut.append(f"{label}は全{total}件のうち{shown}件（残り{total - shown}件）")
    params = result["params"]
    how = f"現状の集計（完了は直近{params['days']}日、backlogは件数だけ）"
    steps = []
    if cut:
        count = "、".join(cut) + "。ほかの節は全件"
        steps.append(raise_limit_step(params["limit"], 100, "get_activitiesかget_asksで絞って引く"))
    elif total_all == 0:
        count = "0件（backlog以外の節に載るものなし）"
    else:
        count = f"どの節も全件（計{total_all}件）"
    return _with_line(result, how, count, steps)
