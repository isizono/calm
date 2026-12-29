"""check_in応答の全体予算切り詰めモジュール。

入力は応答dictと方針(BudgetPolicy)の2つだけであり、DBにもcheck_inの組み立てにも
触れない。応答の形に対応するpolicyを渡すことで同じ手順を適用できる
（policy自体は形を持つ側=checkin_tier_serviceが定数として持つ）。

字数の数え方はlen(json.dumps(response, ensure_ascii=False))で統一する
（config.PRECEDENT_RESPONSE_CHARS_MAXが使っている「JSON文字列化後の実測文字数」
という約束に揃えたもの）。FastMCPの実際のシリアライズとは区切り文字などで
数%ずれると推測されるため、値は近似として扱う。
"""
from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

CutMode = Literal["tail_list", "stub_dict"]


def measure_chars(obj: object) -> int:
    """objのJSON文字列化後の実測文字数を返す。"""
    return len(json.dumps(obj, ensure_ascii=False))


def get_path(d: object, path: str) -> object:
    """ドット区切りのpathでネストしたdictを辿って値を返す。無ければNone。

    path中にドットが無ければ単純なトップレベルキー参照と同じになる
    （既存のフラットな形の方針はそのまま動く）。
    """
    node = d
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _excluding(d: dict, paths: set[str]) -> dict:
    """dのうち、指定したドット区切りpath群を除いた辞書を返す。

    除く必要のある祖先チェーンだけを新しいdictとしてコピーし、それ以外の
    値は参照共有する（全体をdeepcopyしない軽量なpruned view）。
    """
    if not paths:
        return d
    result = dict(d)
    top_only: set[str] = set()
    grouped: dict[str, set[str]] = {}
    for path in paths:
        head, sep, rest = path.partition(".")
        if sep:
            grouped.setdefault(head, set()).add(rest)
        else:
            top_only.add(head)
    for key in top_only:
        result.pop(key, None)
    for key, rest_paths in grouped.items():
        child = result.get(key)
        if isinstance(child, dict):
            result[key] = _excluding(child, rest_paths)
    return result


@dataclass(frozen=True)
class CutStep:
    """予算超過時に応答の1パスを削る手順。

    path: 削る対象のキー。ドット区切りで入れ子の箇所も指定できる
        （例: "anchor.pinned"、"catalog.map"）。ドットが無ければ
        response直下のキーとして扱う。
    mode: "tail_list"（リストを末尾から1件ずつ削る）| "stub_dict"
        （dictを{id_raw, title, chars, next}のスタブに置き換える）。
    coverage_key: BudgetPolicy.coverage_pathが指すcoverage dictの対応する
        分子名。Noneならcoverageの書き換え対象にしない。
    pointer: 削った後に"next"へ添えるポインタ一覧を組み立てる関数。response全体を
        受け取り [{"tool": ..., "args": ...}, ...] を返す。Noneなら付けない。
    """
    path: str
    mode: CutMode
    coverage_key: str | None = None
    pointer: Callable[[dict], list[dict]] | None = None


@dataclass(frozen=True)
class CappedSection:
    """全体予算には数えないが、独自の天井を持つ枠（例: 制御信号・tag_notes）。

    paths: 合算して字数を測るキーの集合。ドット区切りで入れ子の箇所も指定できる
        （例: "env.tag_notes"）。全体予算(budget_chars)には数えない。
    cap_chars: この枠だけの天井。
    fold: 天井超過時に呼ぶ畳み込み関数。response全体を受け取りin-placeで畳む。
        Noneなら畳まずtruncatedにoverフラグを立てるだけにする。
    """
    name: str
    paths: tuple[str, ...]
    cap_chars: int
    fold: Callable[[dict], None] | None = None


@dataclass(frozen=True)
class PinnedPolicy:
    """pinned枠の方針。pinnedは全体予算(budget_chars)に数えず、件数の上限だけを持つ。

    path: pinnedキー。ドット区切りで入れ子の箇所も指定できる（例: "anchor.pinned"）。
    max_items: 本文ごと出す件数の上限。content_fieldに載っている子キーの要素だけを
        数え、子キーの並び順・リスト内の並び順で先頭から数える。超えた分は
        {id_raw, title, chars, next}のスタブにする。本文を持たない子キー（topics等）は
        数えず、そのまま出す。
    content_field: 子キー（decisions/logs/materials等）ごとの本文フィールド名。
        応答全体がhard_max_charsを超えたときに、枠をまたぐ要素の先頭を残して
        切るのにも使う。
    pointer: (response, child_key, id_raw) -> ポインタ一覧を組み立てる関数。
    """
    path: str
    max_items: int
    content_field: dict[str, str]
    pointer: Callable[[dict, str, int | None], list[dict]] | None = None


@dataclass(frozen=True)
class BudgetPolicy:
    """protected_pathsは「予算に数えるが削らない」パスの宣言であり、cut_steps・
    pinnedの対象パスと重ならないことを__post_init__で検証する（保護の実体は
    「cut_stepsの対象に含めない」ことそのものであり、宣言と実装がずれて
    protected_pathsに載っているパスが将来のcut_steps追加でうっかり削られる、
    という事故をこの検証で防ぐ）。

    reserve_chars: 予算を当てた後で応答に足されるもの（middlewareが同梱する宛先候補、
        呼び出し側が外側に付けるキー等）のために、hard_max_charsから空けておく字数。
        truncatedを付けた後の応答全体を hard_max_chars − reserve_chars 以内に収める。

    coverage_path・activity_pathはそれぞれcoverage dict・activity dictの
    置き場をドット区切りで指定する（フラットな形はどちらもトップレベルの
    キー名なのでデフォルトのままでよい）。
    """
    budget_chars: int
    hard_max_chars: int
    protected_paths: frozenset[str]
    capped_sections: tuple[CappedSection, ...]
    pinned: PinnedPolicy | None
    cut_steps: tuple[CutStep, ...]
    hard_max_pointer: Callable[[dict], list[dict]] | None = None
    reserve_chars: int = 0
    coverage_path: str = "coverage"
    activity_path: str = "activity"

    def __post_init__(self) -> None:
        cut_paths = {step.path for step in self.cut_steps}
        overlap = cut_paths & self.protected_paths
        if overlap:
            raise ValueError(f"protected_pathsとcut_stepsが重複している: {sorted(overlap)}")
        if self.pinned is not None and self.pinned.path in self.protected_paths:
            raise ValueError(f"protected_pathsにpinned.path（{self.pinned.path}）が含まれている")


def _uncounted_paths(policy: BudgetPolicy) -> set[str]:
    paths: set[str] = set()
    for section in policy.capped_sections:
        paths.update(section.paths)
    if policy.pinned is not None:
        paths.add(policy.pinned.path)
    return paths


def _total_chars(response: dict, uncounted: set[str]) -> int:
    return measure_chars(_excluding(response, uncounted))


def _rewrite_coverage_numerator(
    response: dict, coverage_path: str, key: str, new_numerator: int
) -> None:
    coverage = get_path(response, coverage_path)
    if not isinstance(coverage, dict):
        return
    value = coverage.get(key)
    if not isinstance(value, str) or "/" not in value:
        return
    _, _, denom = value.partition("/")
    coverage[key] = f"{new_numerator}/{denom}"


def _item_id(item: dict) -> int | None:
    return item.get("id_raw") if "id_raw" in item else item.get("id")


# 本文を省いても残す、古さを知らせる欄
_AGE_KEYS = ("validity_note", "evidence_age")
_STUB_KEYS = frozenset({"id_raw", "title", "chars", "next", *_AGE_KEYS})


def _stub(item: dict, chars: int) -> dict:
    """本文を省いた形。古いと知らせる1行だけは、本文を開く前に読めるよう残す。"""
    note = {key: item[key] for key in _AGE_KEYS if key in item}
    return {**note, "id_raw": _item_id(item), "title": item.get("title"), "chars": chars}


def _is_stub(item: dict) -> bool:
    """{id_raw, title, chars, next?, validity_note?, evidence_age?}のスタブ（stub_dict・pinnedの件数上限が作る形）か。"""
    return "chars" in item and set(item) <= _STUB_KEYS


def _apply_cut_step(
    response: dict,
    step: CutStep,
    budget_chars: int,
    uncounted: set[str],
    total: int,
    coverage_path: str,
) -> tuple[dict | None, int]:
    """1つのCutStepを適用する。呼び出し側が保持する実測総字数(total)を受け取り、
    更新後の総字数と併せて返す（tail_listモードでpopのたびに応答全体を
    再シリアライズするコストを避けるため、除去した要素自身の字数だけを引く
    近似で追跡し、ステップの終わりに一度だけ正確な値へ再同期する）。

    step.pathで得た値をin-place（pop / clear+update）で書き換えるため、
    途中の入れ子dictを再代入する必要が無く、ドット区切りのpathでもそのまま動く。
    """
    value = get_path(response, step.path)

    if step.mode == "tail_list":
        if not isinstance(value, list) or not value:
            return None, total
        original_len = len(value)
        while value and total > budget_chars:
            removed = value.pop()
            # 除去要素のJSON長＋区切りカンマ分を近似で差し引く。正確な値は
            # ループ終了後にresyncする（4.2節: 数%のずれは近似として許容する）。
            total -= measure_chars(removed) + 1
        cut = original_len - len(value)
        if cut == 0:
            return None, total
        total = _total_chars(response, uncounted)
        if step.coverage_key is not None:
            _rewrite_coverage_numerator(response, coverage_path, step.coverage_key, len(value))
        cut_info = {"section": step.path, "kept": len(value), "cut": cut}
        if step.pointer is not None:
            cut_info["next"] = step.pointer(response)
        return cut_info, total

    if step.mode == "stub_dict":
        if not isinstance(value, dict) or not value:
            return None, total
        if total <= budget_chars:
            return None, total
        if _is_stub(value):
            # hard_max段の2回目の削りで、既にスタブにしたものをもう一度スタブにしない
            # （charsがスタブ自身の字数に化け、cutが二重に数えられるため）
            return None, total
        original_chars = measure_chars(value)
        stub = _stub(value, original_chars)
        if step.pointer is not None:
            stub["next"] = step.pointer(response)
        value.clear()
        value.update(stub)
        total = _total_chars(response, uncounted)
        if step.coverage_key is not None:
            _rewrite_coverage_numerator(response, coverage_path, step.coverage_key, 0)
        return {"section": step.path, "kept": 0, "cut": 1}, total

    return None, total


# hard_max超過時にpinnedを縮めるときの余裕（JSONの区切り・スタブ・枠をまたぐ要素の
# 本文以外の欄の分）。
_PINNED_HARD_MAX_MARGIN_CHARS = 1000
# 縮めた結果を測り直して、まだ超えていたら枠を狭めてやり直す回数の上限。
_PINNED_HARD_MAX_PASSES = 4


def _pinned_stub(response: dict, pinned_policy: PinnedPolicy, child_key: str, item: dict) -> dict:
    stub = _stub(item, measure_chars(item))
    if pinned_policy.pointer is not None:
        stub["next"] = pinned_policy.pointer(response, child_key, _item_id(item))
    return stub


def _cap_pinned_count(response: dict, pinned_policy: PinnedPolicy) -> dict | None:
    """本文を持つpinnedの要素を、先頭からmax_items件までに絞る。超えた分はスタブにする。"""
    pinned = get_path(response, pinned_policy.path)
    if not isinstance(pinned, dict) or not pinned:
        return None
    kept = 0
    cut = 0
    for child_key, items in pinned.items():
        if child_key not in pinned_policy.content_field or not isinstance(items, list):
            continue
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            if kept < pinned_policy.max_items:
                kept += 1
                continue
            items[idx] = _pinned_stub(response, pinned_policy, child_key, item)
            cut += 1
    if cut == 0:
        return None
    return {"section": pinned_policy.path, "kept": kept, "cut": cut}


def _shrink_pinned(response: dict, pinned_policy: PinnedPolicy, slot_chars: int) -> dict | None:
    """pinnedを指定字数まで縮める。小さい要素から順に丸ごと残し、枠をまたぐ要素は
    先頭を残して切り、それ以降はスタブにする（種別をまたいだ小さい順）。
    """
    pinned = get_path(response, pinned_policy.path)
    if not isinstance(pinned, dict) or not pinned:
        return None
    if measure_chars(pinned) <= slot_chars:
        return None

    flat: list[tuple[str, int, dict, int]] = []
    for child_key, items in pinned.items():
        if not isinstance(items, list):
            continue
        for idx, item in enumerate(items):
            if isinstance(item, dict):
                flat.append((child_key, idx, item, measure_chars(item)))
    if not flat:
        return None
    flat.sort(key=lambda t: t[3])

    # 件数の上限で既にスタブにした要素は、残す・切るのどちらにも数えない
    # （その分は件数の上限の記録で数え済み）
    stub_keys = {(child_key, idx) for child_key, idx, item, _ in flat if _is_stub(item)}

    kept_keys: set[tuple[str, int]] = set()
    used = 0
    crossing_key: tuple[str, int] | None = None
    for child_key, idx, item, isize in flat:
        if used + isize <= slot_chars:
            kept_keys.add((child_key, idx))
            used += isize
            continue
        field = pinned_policy.content_field.get(child_key)
        if field and isinstance(item.get(field), str):
            # 枠をまたぐのは、先頭を残して切れる本文を持つ要素に限る
            crossing_key = (child_key, idx)
            break

    new_pinned: dict[str, list] = {}
    kept_small = 0
    for child_key, idx, item, isize in flat:
        key = (child_key, idx)
        if key in kept_keys or key in stub_keys:
            new_pinned.setdefault(child_key, []).append(item)
        elif key == crossing_key:
            field = pinned_policy.content_field.get(child_key)
            stub = dict(item)
            if field and isinstance(stub.get(field), str):
                remaining = max(slot_chars - used, 0)
                stub[field] = stub[field][:remaining]
                stub["content_truncated"] = True
            if pinned_policy.pointer is not None:
                stub["next"] = pinned_policy.pointer(response, child_key, _item_id(item))
            new_pinned.setdefault(child_key, []).append(stub)
        else:
            stub = _stub(item, isize)
            if pinned_policy.pointer is not None:
                stub["next"] = pinned_policy.pointer(response, child_key, _item_id(item))
            if measure_chars(stub) >= isize:
                # topic・activityのpinのように元が小さい要素は、スタブにすると
                # かえって大きくなるのでそのまま残す
                new_pinned.setdefault(child_key, []).append(item)
                kept_small += 1
                continue
            new_pinned.setdefault(child_key, []).append(stub)

    pinned.clear()
    pinned.update(new_pinned)
    kept_count = len(kept_keys - stub_keys) + kept_small
    return {
        "section": pinned_policy.path,
        "kept": kept_count,
        "cut": len(flat) - len(stub_keys) - kept_count,
    }


def _apply_hard_max(response: dict, policy: BudgetPolicy, overflow: int) -> bool:
    """ハード上限超過時の最後の手段: activity.descriptionの先頭を残して切る。

    overflowは、truncatedを付けた後の応答全体が上限を超えている字数。
    """
    activity = get_path(response, policy.activity_path)
    if not isinstance(activity, dict):
        return False
    desc = activity.get("description")
    if not isinstance(desc, str) or not desc:
        return False
    keep = max(len(desc) - overflow - 200, 200)
    if keep >= len(desc):
        return False
    activity["description"] = desc[:keep]
    activity["description_truncated"] = True
    if policy.hard_max_pointer is not None:
        activity["description_next"] = policy.hard_max_pointer(response)
    return True


def _build_truncated(
    policy: BudgetPolicy,
    before: int,
    after: int,
    control_flags: dict[str, bool],
    cuts: list[dict],
    hard_over: bool,
) -> dict[str, Any] | None:
    """truncatedキーの中身を組み立てる。どの手順も働いていなければNone。"""
    if before <= policy.budget_chars and not control_flags and not cuts and not hard_over:
        return None
    truncated: dict[str, Any] = {
        "budget": policy.budget_chars,
        "before": before,
        "after": after,
        "over_budget": after > policy.budget_chars,
        **control_flags,
    }
    if cuts:
        truncated["cuts"] = cuts
    if hard_over:
        truncated["hard_max"] = True
    return truncated


def _merge_cut(cuts: list[dict], cut: dict) -> None:
    """hard_max段で同じsectionをもう一度削ったとき、先の記録へ畳み込む。

    記録を2つ並べると先の記録のkeptが古いまま残り、呼び出し側が最初の記録を
    読むと実際の件数と食い違う。cutは足し合わせ、keptとnextは後の値で上書きする。
    """
    cut["hard_max"] = True
    for prev in cuts:
        if prev.get("section") == cut["section"]:
            prev["cut"] = prev.get("cut", 0) + cut.get("cut", 0)
            prev["kept"] = cut["kept"]
            if "next" in cut:
                prev["next"] = cut["next"]
            prev["hard_max"] = True
            return
    cuts.append(cut)


def apply_budget(response: dict, policy: BudgetPolicy) -> dict:
    """policyに従いresponseを予算内へ切り詰める（non-mutating、新しいdictを返す）。

    応答がエラーなら何もしない。手順は次のとおり。
    1. pinnedを件数の上限(max_items)まで絞る（字数は見ない）。
    2. capped_sectionsを天井で畳む（全体予算には数えない）。
    3. 総字数（capped_sectionsとpinnedを除く）がbudget_charsを超えていれば、
       cut_stepsの順に削る。
    4. truncatedを付けた後の応答全体が hard_max_chars − reserve_chars を超えていれば、
       pinnedを小さい要素から丸ごと残す形で縮め（枠をまたぐ要素は先頭を残して切る）、
       それでも超えていればcut_stepsを超過分だけ狭めた予算でもう一度回し、
       なお超えていればactivity.descriptionを切る（最後の防波堤）。
       この段で働いたcutには "hard_max": True が付く。それでも上限を超えていれば
       truncated.hard_max_unmet を立てる。
    どの手順も働かなければtruncatedキーは付けない。
    """
    if not isinstance(response, dict) or "error" in response:
        return response

    response = copy.deepcopy(response)
    uncounted = _uncounted_paths(policy)
    cuts: list[dict] = []

    if policy.pinned is not None:
        cut = _cap_pinned_count(response, policy.pinned)
        if cut:
            cuts.append(cut)

    control_flags: dict[str, bool] = {}
    for section in policy.capped_sections:
        # 枠の値そのものの字数を合算する（パス名で包んで測ると、天井以内でも
        # キー名の分だけ超えたことになり、畳まないのに旗だけ立つ）
        values = [get_path(response, p) for p in section.paths]
        size = sum(measure_chars(v) for v in values if v is not None)
        if size > section.cap_chars:
            control_flags[f"{section.name}_over"] = True
            if section.fold is not None:
                section.fold(response)

    before = _total_chars(response, uncounted)
    total = before

    for step in policy.cut_steps:
        if total <= policy.budget_chars:
            break
        cut, total = _apply_cut_step(
            response, step, policy.budget_chars, uncounted, total, policy.coverage_path
        )
        if cut:
            cuts.append(cut)

    limit = policy.hard_max_chars - policy.reserve_chars
    hard_over = False

    def _final_overflow(extra_cuts: list[dict], hard: bool) -> int:
        # truncatedを付けた後の応答全体で上限を測る。これから足すcutの記録・
        # hard_maxの旗も見込みに入れる
        truncated = _build_truncated(
            policy, before, _total_chars(response, uncounted), control_flags,
            cuts + extra_cuts, hard,
        )
        whole = response if truncated is None else {**response, "truncated": truncated}
        return measure_chars(whole) - limit

    overflow = _final_overflow([], False)
    if overflow > 0 and policy.pinned is not None:
        pinned = get_path(response, policy.pinned.path)
        if isinstance(pinned, dict) and pinned:
            original = copy.deepcopy(pinned)
            # 縮めた後に足すcutの記録の分を見込んでから枠を決める。残す要素の字数を
            # 足し合わせて枠と比べるので、JSONの区切り・スタブ・枠をまたぐ要素の
            # 本文以外の欄の分だけ実際は枠を少し超える。測り直して超えていれば、
            # 元のpinnedから枠を狭めてやり直す（縮めたものをさらに縮めると
            # 件数の記録が狂うため）
            placeholder = {"section": policy.pinned.path, "kept": 0, "cut": 0, "hard_max": True}
            slot = measure_chars(pinned) - _final_overflow([placeholder], False) - _PINNED_HARD_MAX_MARGIN_CHARS
            cut = None
            for _ in range(_PINNED_HARD_MAX_PASSES):
                pinned.clear()
                pinned.update(copy.deepcopy(original))
                cut = _shrink_pinned(response, policy.pinned, max(slot, 0))
                if cut:
                    cut["hard_max"] = True
                over = _final_overflow([cut] if cut else [], False)
                if over <= 0 or slot <= 0:
                    break
                slot -= over + _PINNED_HARD_MAX_MARGIN_CHARS
            if cut:
                _merge_cut(cuts, cut)
        overflow = _final_overflow([], False)
    if overflow > 0:
        # pinnedを縮めても収まらない（controlが大きい等）ときは、全体予算に数える枠を
        # 超過分だけ狭めた予算でもう一度削る
        total = _total_chars(response, uncounted)
        narrowed = max(total - overflow - _PINNED_HARD_MAX_MARGIN_CHARS, 0)
        for step in policy.cut_steps:
            if total <= narrowed:
                break
            cut, total = _apply_cut_step(
                response, step, narrowed, uncounted, total, policy.coverage_path
            )
            if cut:
                _merge_cut(cuts, cut)
        overflow = _final_overflow([], False)
    if overflow > 0:
        hard_over = _apply_hard_max(response, policy, _final_overflow([], True))
    # activity.descriptionはprotected（総字数に数える）なので、切った分だけ
    # after/over_budgetも実際の最終サイズへ合わせ直す
    after = _total_chars(response, uncounted)

    truncated = _build_truncated(policy, before, after, control_flags, cuts, hard_over)
    if _final_overflow([], hard_over) > 0:
        # 縮める手段を使い切っても上限を超えている。黙って返さず旗で知らせる
        if truncated is None:
            truncated = {
                "budget": policy.budget_chars, "before": before, "after": after,
                "over_budget": after > policy.budget_chars,
            }
        truncated["hard_max_unmet"] = True
    if truncated is None:
        return response
    response["truncated"] = truncated
    return response
