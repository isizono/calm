"""response_budget（全体予算切り詰めモジュール）のユニットテスト。

応答dictと方針(BudgetPolicy)だけを入力に取る、DBに触れない純粋なモジュールを
対象にする。ここでは check_in の実際の形に依存しない合成のpolicyを使い、
削る手順・pinnedの件数上限・capped_sections・ハード上限の各契約を検証する。
check_inの実際の応答形（coverage書き換えの対応表等）に対する検証は
tests/integration/test_checkin_tier_service.py 側で行う。
"""
import json

import pytest

from src.services import response_budget as rb


def _policy(**overrides) -> rb.BudgetPolicy:
    base = dict(
        budget_chars=100,
        hard_max_chars=100000,
        protected_paths=frozenset({"activity", "kept"}),
        capped_sections=(),
        pinned=None,
        cut_steps=(
            rb.CutStep(path="list_a", mode="tail_list"),
            rb.CutStep(path="list_b", mode="tail_list", coverage_key="b"),
        ),
    )
    base.update(overrides)
    return rb.BudgetPolicy(**base)


class TestMeasureChars:
    def test_matches_json_dumps_length(self):
        obj = {"a": "あ", "b": 1}
        assert rb.measure_chars(obj) == len(json.dumps(obj, ensure_ascii=False))


class TestApplyBudgetPassthrough:
    def test_error_response_untouched(self):
        response = {"error": {"code": "NOT_FOUND", "message": "x"}}
        out = rb.apply_budget(response, _policy())
        assert out == response

    def test_under_budget_no_truncated_key(self):
        response = {"activity": "a", "list_a": ["x"]}
        out = rb.apply_budget(response, _policy(budget_chars=10_000))
        assert "truncated" not in out

    def test_does_not_mutate_input(self):
        response = {"list_a": [str(i) * 20 for i in range(20)]}
        rb.apply_budget(response, _policy())
        assert len(response["list_a"]) == 20  # 呼び出し元の元dictは変えない


class TestCutSteps:
    def test_tail_list_removes_from_the_end(self):
        response = {"list_a": ["keep-1", "keep-2", "drop-3", "drop-4", "drop-5"]}
        # budget_charsを小さくして list_a だけで削らせる
        out = rb.apply_budget(response, _policy(budget_chars=40))
        assert out["list_a"][-1] != "drop-5"  # 末尾（新しい順の末尾=古いもの）から消える
        assert "truncated" in out
        cut_sections = [c["section"] for c in out["truncated"]["cuts"]]
        assert "list_a" in cut_sections

    def test_falsification_disabling_cut_step_leaves_over_budget(self):
        """cut_stepsを空にすると予算超過のまま残る（このテストがカバーする分岐が
        機能していないことを検出できる、という自己検証）。"""
        response = {"list_a": ["x" * 20] * 10}
        broken_policy = _policy(cut_steps=())
        out = rb.apply_budget(response, broken_policy)
        assert out["truncated"]["over_budget"] is True
        assert len(out["list_a"]) == 10  # 削られていない

    def test_coverage_numerator_rewritten_after_cut(self):
        response = {
            "coverage": {"b": "5/9"},
            "list_b": ["x" * 20] * 5,
        }
        out = rb.apply_budget(response, _policy(budget_chars=30))
        assert out["coverage"]["b"].endswith("/9")
        numerator = int(out["coverage"]["b"].split("/")[0])
        assert numerator == len(out["list_b"])
        assert numerator < 5

    def test_stub_dict_mode_replaces_with_stub(self):
        response = {"doc": {"id_raw": 7, "title": "T", "content": "x" * 500}}
        policy = _policy(
            budget_chars=50,
            cut_steps=(rb.CutStep(path="doc", mode="stub_dict", coverage_key=None),),
        )
        out = rb.apply_budget(response, policy)
        assert out["doc"] == {"id_raw": 7, "title": "T", "chars": rb.measure_chars(
            {"id_raw": 7, "title": "T", "content": "x" * 500}
        )}

    def test_pointer_attached_to_cut(self):
        response = {"list_a": ["x" * 20] * 10}
        policy = _policy(
            budget_chars=30,
            cut_steps=(
                rb.CutStep(
                    path="list_a", mode="tail_list",
                    pointer=lambda r: [{"tool": "get_map", "args": {"entity_id": 1}}],
                ),
            ),
        )
        out = rb.apply_budget(response, policy)
        assert out["truncated"]["cuts"][0]["next"] == [{"tool": "get_map", "args": {"entity_id": 1}}]


class TestProtectedPaths:
    def test_protected_path_never_cut_even_if_it_dominates_budget(self):
        response = {"activity": {"description": "x" * 500}, "list_a": ["y"] * 3}
        out = rb.apply_budget(response, _policy(budget_chars=50))
        assert out["activity"]["description"] == "x" * 500
        assert out["truncated"]["over_budget"] is True


class TestCappedSections:
    def test_capped_section_not_counted_toward_main_budget(self):
        response = {"control_a": "x" * 500, "list_a": ["y"]}
        policy = _policy(
            budget_chars=50,
            capped_sections=(
                rb.CappedSection(name="control", paths=("control_a",), cap_chars=100_000, fold=None),
            ),
        )
        out = rb.apply_budget(response, policy)
        # control_aは予算に数えないので、それだけでbudgetを超えていても
        # list_aは削られない(under budget)
        assert "truncated" not in out

    def test_capped_section_over_cap_sets_flag_without_fold(self):
        response = {"control_a": "x" * 50}
        policy = _policy(
            budget_chars=100_000,
            capped_sections=(
                rb.CappedSection(name="control", paths=("control_a",), cap_chars=10, fold=None),
            ),
        )
        out = rb.apply_budget(response, policy)
        assert out["truncated"]["control_over"] is True
        assert out["control_a"] == "x" * 50  # foldが無いので中身はそのまま

    def test_capped_section_fold_is_invoked_when_over_cap(self):
        calls = []

        def _fold(response):
            calls.append(True)
            response["control_a"] = "folded"

        response = {"control_a": "x" * 50}
        policy = _policy(
            budget_chars=100_000,
            capped_sections=(
                rb.CappedSection(name="control", paths=("control_a",), cap_chars=10, fold=_fold),
            ),
        )
        out = rb.apply_budget(response, policy)
        assert calls == [True]
        assert out["control_a"] == "folded"

    def test_falsification_fold_not_called_when_under_cap(self):
        calls = []

        def _fold(response):
            calls.append(True)

        response = {"control_a": "x" * 5}
        policy = _policy(
            budget_chars=100_000,
            capped_sections=(
                rb.CappedSection(name="control", paths=("control_a",), cap_chars=1000, fold=_fold),
            ),
        )
        rb.apply_budget(response, policy)
        assert calls == []


class TestPinned:
    """pinnedは全体予算に数えず、本文ごと出す件数の上限だけを持つ。字数で縮むのは
    応答全体がhard_max_charsを超えたときだけ。"""

    def _pinned_policy(self, max_items=10):
        return rb.PinnedPolicy(
            path="pinned", max_items=max_items,
            content_field={"materials": "content"},
            pointer=lambda r, child_key, item_id: [{"tool": "get_material", "args": {"material_id": item_id}}],
        )

    def test_pinned_is_not_counted_in_budget_and_kept_whole(self):
        response = {
            "pinned": {"materials": [{"id_raw": 1, "title": "big", "content": "y" * 5000}]},
            "list_a": ["z" * 20] * 3,
        }
        policy = _policy(budget_chars=300, pinned=self._pinned_policy())
        out = rb.apply_budget(response, policy)
        assert out["pinned"] == response["pinned"]
        # pinnedを除けば予算内なので、他の枠も削られずtruncatedも付かない
        assert out["list_a"] == response["list_a"]
        assert "truncated" not in out

    def test_list_steps_cut_before_pinned_is_touched(self):
        """予算超過は削る手順の側で吸収し、pinnedには手を付けない。"""
        response = {
            "pinned": {"materials": [{"id_raw": 1, "title": "t", "content": "x" * 2000}]},
            "list_a": ["y" * 20] * 30,
        }
        policy = _policy(budget_chars=300, pinned=self._pinned_policy())
        out = rb.apply_budget(response, policy)
        assert out["pinned"] == response["pinned"]
        assert len(out["list_a"]) < 30
        assert [c["section"] for c in out["truncated"]["cuts"]] == ["list_a"]

    def test_items_over_max_items_become_stubs_with_pointer(self):
        response = {
            "pinned": {
                "materials": [
                    {"id_raw": i, "title": f"m{i}", "content": "x" * 10} for i in range(1, 5)
                ],
                "topics": [{"id_raw": 9, "title": "topic"}],
            }
        }
        policy = _policy(budget_chars=100_000, pinned=self._pinned_policy(max_items=2))
        out = rb.apply_budget(response, policy)
        items = out["pinned"]["materials"]
        assert [i.get("content") for i in items[:2]] == ["x" * 10, "x" * 10]
        assert items[2] == {
            "id_raw": 3, "title": "m3", "chars": rb.measure_chars(response["pinned"]["materials"][2]),
            "next": [{"tool": "get_material", "args": {"material_id": 3}}],
        }
        assert "content" not in items[3]
        # 本文を持たない種類は数えず、そのまま出す
        assert out["pinned"]["topics"] == response["pinned"]["topics"]
        assert out["truncated"]["cuts"] == [{"section": "pinned", "kept": 2, "cut": 2}]

    def test_pinned_shrinks_only_when_hard_max_is_exceeded(self):
        response = {
            "pinned": {
                "materials": [
                    {"id_raw": 1, "title": "small", "content": "x" * 10},
                    {"id_raw": 2, "title": "big", "content": "y" * 5000},
                ]
            },
            "activity": {"description": "d" * 300},
        }
        policy = _policy(budget_chars=100, hard_max_chars=3000, pinned=self._pinned_policy())
        out = rb.apply_budget(response, policy)
        items = {i["id_raw"]: i for i in out["pinned"]["materials"]}
        assert items[1]["content"] == "x" * 10  # 小さい方は丸ごと残る
        big = items[2]
        assert big["content_truncated"] is True
        assert big["content"] == ("y" * 5000)[: len(big["content"])]
        assert big["next"] == [{"tool": "get_material", "args": {"material_id": 2}}]
        # pinnedを縮めるだけで収まり、activity.descriptionには届かない
        assert out["activity"]["description"] == "d" * 300
        assert rb.measure_chars({k: v for k, v in out.items() if k != "truncated"}) <= 3000
        assert "hard_max" not in out["truncated"]


class TestHardMax:
    def test_description_cut_only_when_hard_max_exceeded(self):
        # activityは保護パス（cut_stepsでは削られない）なので、40,000字のdescriptionは
        # budget_chars(100)を超えたまま他の削る手順を使い切ってもover_budgetで残る。
        # そこをhard_max_chars(1000)が最後の手段として切る。
        response = {"activity": {"description": "d" * 40000}, "list_a": []}
        policy = _policy(budget_chars=100, hard_max_chars=1000)
        out = rb.apply_budget(response, policy)
        assert len(out["activity"]["description"]) < 40000
        assert out["activity"]["description_truncated"] is True
        assert out["truncated"]["hard_max"] is True

    def test_falsification_hard_max_not_applied_under_hard_max_chars(self):
        response = {"activity": {"description": "d" * 200}, "list_a": ["y" * 20] * 10}
        policy = _policy(budget_chars=30, hard_max_chars=100_000)
        out = rb.apply_budget(response, policy)
        assert out["activity"]["description"] == "d" * 200
        assert "hard_max" not in out.get("truncated", {})

    def test_after_reflects_actual_size_once_hard_max_cuts_description(self):
        """truncated.afterはhard_max発動後の実サイズと一致する（hard_max発動前の
        古い値のままにならない）。"""
        response = {"activity": {"description": "d" * 40000}, "list_a": []}
        policy = _policy(budget_chars=100, hard_max_chars=1000)
        out = rb.apply_budget(response, policy)
        assert out["truncated"]["hard_max"] is True
        # truncated自体を除いた実サイズ（apply_budget内でtotalを数える対象と同じ範囲）
        actual_size_without_truncated_key = rb.measure_chars(
            {k: v for k, v in out.items() if k != "truncated"}
        )
        assert out["truncated"]["after"] == actual_size_without_truncated_key
        assert out["truncated"]["after"] < 40000

    def test_falsification_after_stale_without_resync(self):
        """afterがhard_max前の値のまま（今回の修正が無効化された場合）だと、
        実サイズと食い違ってこのテストが落ちる、という裏取り。"""
        response = {"activity": {"description": "d" * 40000}, "list_a": []}
        policy = _policy(budget_chars=100, hard_max_chars=1000)
        stale_after = rb.measure_chars(response)  # hard_max適用前の（古い）total相当
        out = rb.apply_budget(response, policy)
        assert out["truncated"]["after"] != stale_after


class TestBudgetPolicyValidation:
    """protected_pathsは宣言だけでなく、cut_steps/pinnedとの重複が無いことを
    構築時に検証する（宣言と実装のずれを事故る前に検出する）。"""

    def test_rejects_cut_step_targeting_a_protected_path(self):
        with pytest.raises(ValueError):
            rb.BudgetPolicy(
                budget_chars=100, hard_max_chars=1000,
                protected_paths=frozenset({"activity"}),
                capped_sections=(), pinned=None,
                cut_steps=(rb.CutStep(path="activity", mode="tail_list"),),
            )

    def test_rejects_pinned_path_that_is_also_protected(self):
        with pytest.raises(ValueError):
            rb.BudgetPolicy(
                budget_chars=100, hard_max_chars=1000,
                protected_paths=frozenset({"pinned"}),
                capped_sections=(),
                pinned=rb.PinnedPolicy(path="pinned", max_items=10, content_field={}),
                cut_steps=(),
            )

    def test_falsification_non_overlapping_policy_still_constructs(self):
        policy = _policy()  # protected_paths={"activity","kept"}, cut_steps targets list_a/list_b
        assert policy.protected_paths == frozenset({"activity", "kept"})


class TestGetPath:
    def test_returns_nested_value_for_dotted_path(self):
        assert rb.get_path({"a": {"b": {"c": 1}}}, "a.b.c") == 1

    def test_missing_key_returns_none(self):
        assert rb.get_path({"a": {"b": 1}}, "a.x") is None

    def test_non_dict_intermediate_node_returns_none(self):
        assert rb.get_path({"a": "not-a-dict"}, "a.b") is None

    def test_no_dot_behaves_like_top_level_key(self):
        assert rb.get_path({"a": 1}, "a") == 1


class TestDottedCutStepPaths:
    """CutStep.pathがドット区切りで入れ子キーを指すとき、response直下のキーと
    同じ手順（tail_list/stub_dict）が入れ子の値にもそのまま働くことを確認する。
    """

    def test_tail_list_cuts_nested_list(self):
        response = {"container": {"list_a": ["x" * 20] * 10}}
        policy = _policy(
            budget_chars=40,
            cut_steps=(rb.CutStep(path="container.list_a", mode="tail_list"),),
        )
        out = rb.apply_budget(response, policy)
        assert len(out["container"]["list_a"]) < 10
        assert out["truncated"]["cuts"][0]["section"] == "container.list_a"

    def test_stub_dict_replaces_nested_dict(self):
        response = {"container": {"doc": {"id_raw": 7, "title": "T", "content": "x" * 500}}}
        policy = _policy(
            budget_chars=50,
            cut_steps=(rb.CutStep(path="container.doc", mode="stub_dict"),),
        )
        out = rb.apply_budget(response, policy)
        assert out["container"]["doc"] == {
            "id_raw": 7, "title": "T",
            "chars": rb.measure_chars({"id_raw": 7, "title": "T", "content": "x" * 500}),
        }

    def test_falsification_top_level_path_does_not_reach_nested_list(self):
        """CutStep.pathをドット無しの"list_a"のままにすると、container配下の
        リストは見つからず削られない（ドット区切りpathが実際に入れ子を
        探索していることの裏取り）。"""
        response = {"container": {"list_a": ["x" * 20] * 10}}
        policy = _policy(budget_chars=40, cut_steps=(rb.CutStep(path="list_a", mode="tail_list"),))
        out = rb.apply_budget(response, policy)
        assert len(out["container"]["list_a"]) == 10
        assert out["truncated"]["over_budget"] is True


class TestDottedCappedSectionExclusion:
    """capped_sections.pathsがドット区切りで、同じ祖先を共有する複数の入れ子pathを
    指すとき、両方とも全体予算から除外される（片方だけでは除外し切れない）ことを
    確認する。
    """

    def test_multiple_nested_paths_sharing_an_ancestor_are_both_excluded(self):
        response = {"env": {"tag_notes": "n" * 300, "hints": "h" * 300, "kept_sibling": "k" * 5}}
        policy = _policy(
            budget_chars=50,
            cut_steps=(),
            capped_sections=(
                rb.CappedSection(
                    name="capped", paths=("env.tag_notes", "env.hints"),
                    cap_chars=100_000, fold=None,
                ),
            ),
        )
        out = rb.apply_budget(response, policy)
        # tag_notes/hints抜きならenv.kept_sibling(5字)だけなので予算(50字)内に収まる
        assert "truncated" not in out
        # 祖先(env)自体はコピーとして残り、除外対象でない兄弟キーは保たれる
        assert out["env"]["kept_sibling"] == "k" * 5

    def test_sibling_key_under_shared_ancestor_still_counted(self):
        """除外対象に指定していない兄弟キー(env.other)は、祖先を共有していても
        引き続き全体予算に数えられる。"""
        response = {"env": {"tag_notes": "n" * 5, "other": "o" * 200}}
        policy = _policy(
            budget_chars=50,
            cut_steps=(),
            capped_sections=(
                rb.CappedSection(name="capped", paths=("env.tag_notes",), cap_chars=100_000, fold=None),
            ),
        )
        out = rb.apply_budget(response, policy)
        assert out["truncated"]["over_budget"] is True  # env.otherだけで予算超過

    def test_falsification_excluding_only_one_of_two_nested_paths_still_over_budget(self):
        """env.tag_notes/env.hintsの片方だけを除外指定すると、除外し損ねた方が
        残って予算超過のままになる（上のテストが両方の除外を見ていることの裏取り）。"""
        response = {"env": {"tag_notes": "n" * 300, "hints": "h" * 300}}
        policy = _policy(
            budget_chars=50,
            cut_steps=(),
            capped_sections=(
                rb.CappedSection(name="capped", paths=("env.tag_notes",), cap_chars=100_000, fold=None),
            ),
        )
        out = rb.apply_budget(response, policy)
        assert out["truncated"]["over_budget"] is True


class TestNonDefaultCoveragePath:
    def test_coverage_numerator_rewritten_at_nested_coverage_path(self):
        response = {
            "env": {"coverage": {"b": "5/9"}},
            "list_b": ["x" * 20] * 5,
        }
        policy = _policy(budget_chars=30, coverage_path="env.coverage")
        out = rb.apply_budget(response, policy)
        assert out["env"]["coverage"]["b"].endswith("/9")
        numerator = int(out["env"]["coverage"]["b"].split("/")[0])
        assert numerator == len(out["list_b"])
        assert numerator < 5

    def test_falsification_default_coverage_path_does_not_reach_nested_coverage(self):
        """coverage_pathを明示せず既定値"coverage"のままだと、env.coverage配下は
        見つからずnumeratorが書き換わらない（coverage_pathの指定が実際に
        効いていることの裏取り。list_bの切り詰め自体はcoverage解決と独立に起きる）。"""
        response = {
            "env": {"coverage": {"b": "5/9"}},
            "list_b": ["x" * 20] * 5,
        }
        policy = _policy(budget_chars=30)  # coverage_pathは既定値"coverage"のまま
        out = rb.apply_budget(response, policy)
        assert out["env"]["coverage"]["b"] == "5/9"
        assert len(out["list_b"]) < 5


class TestNonDefaultActivityPath:
    def test_hard_max_cuts_description_at_nested_activity_path(self):
        response = {"anchor": {"activity": {"description": "d" * 40000}}, "list_a": []}
        policy = _policy(budget_chars=100, hard_max_chars=1000, activity_path="anchor.activity")
        out = rb.apply_budget(response, policy)
        assert len(out["anchor"]["activity"]["description"]) < 40000
        assert out["anchor"]["activity"]["description_truncated"] is True
        assert out["truncated"]["hard_max"] is True

    def test_falsification_default_activity_path_does_not_reach_nested_activity(self):
        """activity_pathを明示せず既定値"activity"のままだと、anchor.activity配下は
        見つからずhard_maxが発動しない（activity_pathの指定が実際に効いている
        ことの裏取り）。"""
        response = {"anchor": {"activity": {"description": "d" * 40000}}, "list_a": []}
        policy = _policy(budget_chars=100, hard_max_chars=1000)  # activity_pathは既定値のまま
        out = rb.apply_budget(response, policy)
        assert "hard_max" not in out.get("truncated", {})
        assert len(out["anchor"]["activity"]["description"]) == 40000


class TestHardMaxCountsTruncated:
    """ハード上限は、truncatedを付けた後の応答全体で見る。"""

    def _pinned_policy(self):
        return rb.PinnedPolicy(
            path="pinned", max_items=10,
            content_field={"materials": "content"},
            pointer=lambda r, child_key, item_id: [{"tool": "get_material", "args": {"material_id": item_id}}],
        )

    def _pointer_heavy(self, response):
        # 削った枠のポインタが長い（topicが多い）状況を模す
        return [{"tool": "get_logs", "args": {"entity_type": "topic", "entity_id": i}} for i in range(40)]

    def test_whole_response_including_truncated_is_within_hard_max(self):
        response = {
            "pinned": {"materials": [{"id_raw": i, "title": "m", "content": "y" * 4000} for i in range(3)]},
            "list_a": ["z" * 50] * 20,
            "activity": {"description": "d" * 300},
        }
        policy = _policy(
            budget_chars=200, hard_max_chars=8000, pinned=self._pinned_policy(),
            cut_steps=(rb.CutStep(path="list_a", mode="tail_list", pointer=self._pointer_heavy),),
        )
        out = rb.apply_budget(response, policy)
        assert rb.measure_chars(out["truncated"]) > 1000, "前提が崩れている: truncatedが小さい"
        assert rb.measure_chars(out) <= 8000

    def test_reserve_chars_is_left_free(self):
        response = {
            "pinned": {"materials": [{"id_raw": i, "title": "m", "content": "y" * 4000} for i in range(3)]},
            "activity": {"description": "d" * 300},
        }
        policy = _policy(budget_chars=100_000, hard_max_chars=10_000, reserve_chars=3000, pinned=self._pinned_policy())
        out = rb.apply_budget(response, policy)
        assert rb.measure_chars(out) <= 7000
        assert any(c.get("hard_max") for c in out["truncated"]["cuts"])

    def test_falsification_no_reserve_keeps_more(self):
        response = {
            "pinned": {"materials": [{"id_raw": i, "title": "m", "content": "y" * 4000} for i in range(3)]},
            "activity": {"description": "d" * 300},
        }
        policy = _policy(budget_chars=100_000, hard_max_chars=10_000, pinned=self._pinned_policy())
        out = rb.apply_budget(response, policy)
        assert 7000 < rb.measure_chars(out) <= 10_000


class TestHardMaxUnmet:
    def test_flag_set_when_nothing_can_be_shrunk(self):
        """pinnedもdescriptionも無く、削る枠も無いのに上限を超えるときは旗を立てる。"""
        response = {"kept": "k" * 2000}
        policy = _policy(budget_chars=100_000, hard_max_chars=1000)
        out = rb.apply_budget(response, policy)
        assert out["truncated"]["hard_max_unmet"] is True
        assert out["kept"] == response["kept"]

    def test_falsification_flag_absent_when_within_hard_max(self):
        response = {"activity": {"description": "d" * 40000}, "list_a": []}
        policy = _policy(budget_chars=100, hard_max_chars=1000)
        out = rb.apply_budget(response, policy)
        assert out["truncated"]["hard_max"] is True
        assert "hard_max_unmet" not in out["truncated"]


class TestShrinkPinnedKeepsSmallItems:
    def test_item_smaller_than_its_stub_is_kept_whole(self):
        pinned_policy = rb.PinnedPolicy(
            path="pinned", max_items=10,
            content_field={"materials": "content"},
            pointer=lambda r, child_key, item_id: [{"tool": "get_material", "args": {"material_id": item_id}}],
        )
        response = {
            "pinned": {
                "materials": [{"id_raw": 1, "title": "big", "content": "y" * 5000}],
                "topics": [{"id_raw": 9, "title": "t"}],
            },
        }
        cut = rb._shrink_pinned(response, pinned_policy, 0)
        assert response["pinned"]["topics"] == [{"id_raw": 9, "title": "t"}]
        assert "content" not in response["pinned"]["materials"][0] or response["pinned"]["materials"][0]["content"] == ""
        assert cut["kept"] == 1 and cut["cut"] == 1
