"""feedback_rules の pure 関数群の単体テスト。

parse_condition / validate_condition / evaluate_condition を対象とする。
"""
import re

import pytest

from src.services.feedback_rules import (
    ConditionError,
    evaluate_condition,
    maintenance_hint,
    parse_condition,
    unresolvable_field_warnings,
    validate_condition,
)


class TestParseCondition:
    def test_dict_passthrough(self):
        assert parse_condition({"tool": None, "all": []}) == {"tool": None, "all": []}

    def test_json_string_parsed(self):
        assert parse_condition('{"tool": "Bash", "all": []}') == {"tool": "Bash", "all": []}

    def test_invalid_json_raises(self):
        with pytest.raises(ConditionError):
            parse_condition("{not json")

    def test_non_object_raises(self):
        with pytest.raises(ConditionError):
            parse_condition("[1, 2, 3]")


class TestValidateConditionFormat:
    def test_minimal_valid_condition_accepted(self):
        result = validate_condition({"tool": None, "all": []}, strength="notify", timing="tool_fail")
        assert result == {"tool": None, "all": []}

    def test_unknown_key_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition({"tool": None, "all": [], "extra": 1}, strength="notify", timing="tool_fail")

    def test_unknown_timing_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition({"tool": None, "all": []}, strength="notify", timing="post_tool")

    def test_tool_empty_string_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition({"tool": "", "all": []}, strength="notify", timing="tool_fail")

    def test_tool_non_string_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition({"tool": 123, "all": []}, strength="notify", timing="tool_fail")

    def test_tool_valid_on_pre_tool_accepted(self):
        result = validate_condition(
            {"tool": "Bash", "all": []}, strength="block", timing="pre_tool"
        )
        assert result["tool"] == "Bash"

    def test_utterance_tool_non_null_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition({"tool": "Bash", "all": []}, strength="notify", timing="utterance")

    def test_utterance_tool_null_accepted(self):
        result = validate_condition(
            {"tool": None, "all": [{"field": "prompt", "op": "len_gt", "value": 5}]},
            strength="notify",
            timing="utterance",
        )
        assert result["tool"] is None

    def test_all_over_3_clauses_rejected(self):
        clauses = [{"field": "x", "op": "len_gt", "value": 1} for _ in range(4)]
        with pytest.raises(ConditionError):
            validate_condition({"tool": None, "all": clauses}, strength="notify", timing="tool_fail")

    def test_all_not_a_list_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition({"tool": None, "all": "x"}, strength="notify", timing="tool_fail")

    def test_clause_missing_key_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition(
                {"tool": None, "all": [{"field": "x", "op": "len_gt"}]},
                strength="notify",
                timing="tool_fail",
            )

    def test_clause_extra_key_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition(
                {"tool": None, "all": [{"field": "x", "op": "len_gt", "value": 1, "extra": 1}]},
                strength="notify",
                timing="tool_fail",
            )

    def test_clause_field_empty_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition(
                {"tool": None, "all": [{"field": "", "op": "len_gt", "value": 1}]},
                strength="notify",
                timing="tool_fail",
            )

    def test_utterance_field_must_be_prompt(self):
        with pytest.raises(ConditionError):
            validate_condition(
                {"tool": None, "all": [{"field": "other", "op": "len_gt", "value": 1}]},
                strength="notify",
                timing="utterance",
            )

    def test_tool_fail_field_error_accepted(self):
        result = validate_condition(
            {"tool": None, "all": [{"field": "error", "op": "len_gt", "value": 1}]},
            strength="notify",
            timing="tool_fail",
        )
        assert result["all"][0]["field"] == "error"

    def test_op_out_of_range_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition(
                {"tool": None, "all": [{"field": "x", "op": "contains", "value": "a"}]},
                strength="notify",
                timing="tool_fail",
            )

    def test_regex_value_not_string_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition(
                {"tool": None, "all": [{"field": "x", "op": "regex", "value": 1}]},
                strength="notify",
                timing="tool_fail",
            )

    def test_regex_value_over_200_chars_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition(
                {"tool": None, "all": [{"field": "x", "op": "regex", "value": "a" * 201}]},
                strength="notify",
                timing="tool_fail",
            )

    def test_regex_invalid_pattern_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition(
                {"tool": None, "all": [{"field": "x", "op": "regex", "value": "("}]},
                strength="notify",
                timing="tool_fail",
            )

    def test_len_gt_value_not_numeric_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition(
                {"tool": None, "all": [{"field": "x", "op": "len_gt", "value": "5"}]},
                strength="notify",
                timing="tool_fail",
            )

    def test_len_gt_value_bool_rejected(self):
        """boolはintのサブクラスなので明示的に弾く必要がある。"""
        with pytest.raises(ConditionError):
            validate_condition(
                {"tool": None, "all": [{"field": "x", "op": "len_gt", "value": True}]},
                strength="notify",
                timing="tool_fail",
            )

    def test_block_with_null_tool_and_empty_all_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition({"tool": None, "all": []}, strength="block", timing="pre_tool")

    def test_block_with_tool_and_empty_all_accepted(self):
        result = validate_condition(
            {"tool": "Bash", "all": []}, strength="block", timing="pre_tool"
        )
        assert result == {"tool": "Bash", "all": []}

    def test_block_with_null_tool_and_nonempty_all_accepted(self):
        result = validate_condition(
            {"tool": None, "all": [{"field": "command", "op": "len_gt", "value": 0}]},
            strength="block",
            timing="pre_tool",
        )
        assert result["all"]


class TestEvaluateConditionDotPath:
    def test_single_key_path_matches(self):
        cond = {"tool": None, "all": [{"field": "command", "op": "regex", "value": "rm -rf"}]}
        assert evaluate_condition(
            cond, timing="pre_tool", tool_input={"command": "rm -rf /tmp"}
        )

    def test_nested_key_path_matches(self):
        cond = {"tool": None, "all": [{"field": "a.b", "op": "len_gt", "value": 2}]}
        assert evaluate_condition(cond, timing="pre_tool", tool_input={"a": {"b": "xyz"}})

    def test_missing_key_does_not_match(self):
        cond = {"tool": None, "all": [{"field": "missing", "op": "len_gt", "value": 0}]}
        assert not evaluate_condition(cond, timing="pre_tool", tool_input={"a": 1})

    def test_path_through_list_does_not_match(self):
        """途中でlistに当たる場合は不一致（例外にしない）。"""
        cond = {"tool": None, "all": [{"field": "items.x", "op": "len_gt", "value": 0}]}
        assert not evaluate_condition(cond, timing="pre_tool", tool_input={"items": [1, 2, 3]})

    def test_terminal_list_value_is_stringified(self):
        """最終的に解決された値がlistの場合はstr()化してから評価する（途中で当たるのとは別）。"""
        cond = {"tool": None, "all": [{"field": "items", "op": "regex", "value": r"\[1, 2, 3\]"}]}
        assert evaluate_condition(cond, timing="pre_tool", tool_input={"items": [1, 2, 3]})

    def test_non_string_value_is_stringified(self):
        cond = {"tool": None, "all": [{"field": "count", "op": "regex", "value": "^42$"}]}
        assert evaluate_condition(cond, timing="pre_tool", tool_input={"count": 42})

    def test_null_value_is_stringified_to_none(self):
        cond = {"tool": None, "all": [{"field": "x", "op": "regex", "value": "^None$"}]}
        assert evaluate_condition(cond, timing="pre_tool", tool_input={"x": None})

    def test_tool_input_not_a_dict_does_not_match(self):
        cond = {"tool": None, "all": [{"field": "x", "op": "len_gt", "value": 0}]}
        assert not evaluate_condition(cond, timing="pre_tool", tool_input="not a dict")

    def test_tool_input_none_does_not_match(self):
        cond = {"tool": None, "all": [{"field": "x", "op": "len_gt", "value": 0}]}
        assert not evaluate_condition(cond, timing="pre_tool", tool_input=None)


class TestEvaluateConditionToolMatch:
    def test_tool_none_matches_any_tool(self):
        cond = {"tool": None, "all": []}
        assert evaluate_condition(cond, timing="pre_tool", tool_name="Bash", tool_input={})

    def test_tool_exact_match(self):
        cond = {"tool": "Bash", "all": []}
        assert evaluate_condition(cond, timing="pre_tool", tool_name="Bash", tool_input={})

    def test_tool_mismatch_does_not_match(self):
        cond = {"tool": "Bash", "all": []}
        assert not evaluate_condition(cond, timing="pre_tool", tool_name="Write", tool_input={})

    def test_tool_set_on_utterance_never_matches(self):
        """write時に拒否されるはずの組み合わせだが、評価器側も防御的にFalseにする。"""
        cond = {"tool": "Bash", "all": []}
        assert not evaluate_condition(cond, timing="utterance", prompt_text="hello")

    def test_tool_regex_matches_whole_tool_name(self):
        """toolはツール名全体への正規表現。MCPツール群を1件で指せる。"""
        cond = validate_condition(
            {"tool": "mcp__claude_ai_calm__.*", "all": [{"field": "error", "op": "regex", "value": "Missing session ID"}]},
            strength="notify", timing="tool_fail",
        )
        assert evaluate_condition(
            cond, timing="tool_fail", tool_name="mcp__claude_ai_calm__check_in", error_text="Missing session ID"
        )
        assert not evaluate_condition(
            cond, timing="tool_fail", tool_name="mcp__other__check_in", error_text="Missing session ID"
        )

    def test_plain_tool_name_does_not_match_as_prefix(self):
        """記号を含まない名前は完全一致のまま（BashがBashOutputに当たらない）。"""
        cond = {"tool": "Bash", "all": []}
        assert not evaluate_condition(cond, timing="pre_tool", tool_name="BashOutput", tool_input={})

    def test_stored_tool_that_is_not_a_regex_falls_back_to_equality(self):
        """正規表現を検査する前に書かれた保存済みのtoolは、文字どおりの一致で比べる。"""
        cond = {"tool": "Bash(", "all": []}
        assert evaluate_condition(cond, timing="pre_tool", tool_name="Bash(", tool_input={})
        assert not evaluate_condition(cond, timing="pre_tool", tool_name="Bash", tool_input={})


class TestValidateConditionTool:
    def test_surrounding_whitespace_is_stripped(self):
        """'Bash ' を保存すると'Bash'に当たらず、blockが黙って効かなくなるので除いて保存する。"""
        cond = validate_condition({"tool": " Bash ", "all": []}, strength="block", timing="pre_tool")
        assert cond == {"tool": "Bash", "all": []}
        assert evaluate_condition(cond, timing="pre_tool", tool_name="Bash", tool_input={})

    def test_invalid_tool_regex_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition({"tool": "mcp__(", "all": []}, strength="notify", timing="tool_fail")

    @pytest.mark.parametrize("tool", [".*", ".+", "\\w+"])
    def test_block_with_match_all_tool_and_empty_all_rejected(self, tool):
        """どのツールにも当たる正規表現でallが空のblockは、tool=nullと同じく無条件で全ツールを止めるので拒否する。"""
        with pytest.raises(ConditionError):
            validate_condition({"tool": tool, "all": []}, strength="block", timing="pre_tool")

    def test_block_with_narrow_tool_regex_and_empty_all_accepted(self):
        cond = validate_condition({"tool": "mcp__calm__.*", "all": []}, strength="block", timing="pre_tool")
        assert cond["tool"] == "mcp__calm__.*"


class TestUnresolvableFieldWarnings:
    def test_output_field_on_tool_fail_is_warned(self):
        """hookはツールの出力を受け取らないので、'output'は決して解決されない。"""
        cond = {"tool": "Bash", "all": [{"field": "output", "op": "regex", "value": "Bootstrap failed"}]}
        warnings = unresolvable_field_warnings(cond, timing="tool_fail")
        assert len(warnings) == 1
        assert "'output'" in warnings[0]

    def test_error_field_on_pre_tool_is_warned(self):
        cond = {"tool": "Bash", "all": [{"field": "error", "op": "regex", "value": "x"}]}
        assert len(unresolvable_field_warnings(cond, timing="pre_tool")) == 1

    def test_key_missing_from_known_tool_input_is_warned(self):
        cond = {"tool": "Bash", "all": [{"field": "cmd", "op": "regex", "value": "rm"}]}
        warnings = unresolvable_field_warnings(cond, timing="pre_tool")
        assert len(warnings) == 1
        assert "command" in warnings[0]

    @pytest.mark.parametrize("cond, timing", [
        ({"tool": "Bash", "all": [{"field": "command", "op": "regex", "value": "rm"}]}, "pre_tool"),
        ({"tool": "Bash", "all": [{"field": "error", "op": "regex", "value": "x"}]}, "tool_fail"),
        ({"tool": None, "all": [{"field": "$repo", "op": "regex", "value": "a/b"}]}, "pre_tool"),
        ({"tool": "mcp__x__y", "all": [{"field": "payload.id", "op": "regex", "value": "1"}]}, "pre_tool"),
        ({"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "x"}]}, "utterance"),
    ])
    def test_resolvable_fields_are_not_warned(self, cond, timing):
        assert unresolvable_field_warnings(cond, timing=timing) == []


class TestEvaluateConditionUtteranceAndToolFail:
    def test_utterance_prompt_field_matches(self):
        cond = {"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "help"}]}
        assert evaluate_condition(cond, timing="utterance", prompt_text="please help me")

    def test_tool_fail_error_field_matches(self):
        cond = {"tool": None, "all": [{"field": "error", "op": "regex", "value": "timeout"}]}
        assert evaluate_condition(cond, timing="tool_fail", error_text="connection timeout")

    def test_tool_fail_non_error_field_uses_tool_input(self):
        cond = {"tool": None, "all": [{"field": "file_path", "op": "regex", "value": r"\.py$"}]}
        assert evaluate_condition(
            cond, timing="tool_fail", tool_input={"file_path": "foo.py"}, error_text="boom"
        )


class TestEvaluateConditionTruncation:
    def test_text_truncated_before_len_gt(self):
        long_text = "a" * 25_000
        cond = {"tool": None, "all": [{"field": "prompt", "op": "len_gt", "value": 20_000}]}
        # 20,000字で切り詰められるため、25,000字でも20,000を超えない
        assert not evaluate_condition(cond, timing="utterance", prompt_text=long_text)

    def test_regex_only_searches_within_truncated_prefix(self):
        text = "a" * 20_000 + "NEEDLE"
        cond = {"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "NEEDLE"}]}
        assert not evaluate_condition(cond, timing="utterance", prompt_text=text)


class TestEvaluateConditionCorruptedStoredRegex:
    def test_invalid_stored_regex_raises(self):
        """保存後に壊れた正規表現（write時検証をすり抜けた想定）はre.errorを送出する。

        呼び出し側(hook)がエントリ単位でtry/exceptし、そのエントリだけ
        スキップする設計を前提にしているため、ここでは握りつぶさない。
        """
        cond = {"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "("}]}
        with pytest.raises(re.error):
            evaluate_condition(cond, timing="utterance", prompt_text="anything")


class TestEvaluateConditionAllClauses:
    def test_all_clauses_must_match(self):
        cond = {
            "tool": None,
            "all": [
                {"field": "a", "op": "len_gt", "value": 0},
                {"field": "b", "op": "len_gt", "value": 0},
            ],
        }
        assert not evaluate_condition(cond, timing="pre_tool", tool_input={"a": "x"})
        assert evaluate_condition(cond, timing="pre_tool", tool_input={"a": "x", "b": "y"})

    def test_empty_all_with_tool_match_matches(self):
        cond = {"tool": "Bash", "all": []}
        assert evaluate_condition(cond, timing="pre_tool", tool_name="Bash", tool_input={})


class TestMaintenanceHint:
    def test_review_multiple_of_10_returns_review_line_only(self):
        for result in (maintenance_hint(10, 0), maintenance_hint(20, 0)):
            assert "見直し時期" in result
            assert "未処理の躓き" not in result
            assert "\n" not in result

    def test_just_below_or_above_10_returns_empty(self):
        assert maintenance_hint(9, 0) == ""
        assert maintenance_hint(11, 0) == ""

    def test_delivered_n_zero_returns_empty(self):
        assert maintenance_hint(0, 0) == ""

    def test_pending_stumbles_at_promote_threshold_returns_promote_line(self):
        result = maintenance_hint(1, 1)
        assert "未処理の躓き1件" in result
        assert "見直し時期" not in result

    def test_no_pending_stumbles_returns_empty(self):
        assert maintenance_hint(1, 0) == ""

    def test_override_line_when_block_is_overridden_more_than_half(self):
        """10回以上配達して半分を超えて押し切られたblockには、見直しの行を添える。"""
        result = maintenance_hint(11, 0, overridden_count=6)
        assert "押し切り6/10回" in result

    def test_no_override_line_at_half_or_before_ten_deliveries(self):
        assert maintenance_hint(11, 0, overridden_count=5) == ""
        assert maintenance_hint(10, 0, overridden_count=9) == maintenance_hint(10, 0)

    def test_both_conditions_join_review_then_promote_no_edge_newlines(self):
        result = maintenance_hint(10, 1)
        lines = result.split("\n")
        assert len(lines) == 2
        assert "見直し時期" in lines[0]
        assert "未処理の躓き1件" in lines[1]
        assert not result.startswith("\n")
        assert not result.endswith("\n")


class TestOutputTiming:
    _TEXT_COND = {"tool": None, "all": [{"field": "text", "op": "regex", "value": "既に記録"}]}

    def test_valid_output_condition_accepted(self):
        assert validate_condition(self._TEXT_COND, strength="notify", timing="output")["tool"] is None

    def test_output_tool_non_null_rejected(self):
        with pytest.raises(ConditionError):
            validate_condition({"tool": "Bash", "all": []}, strength="notify", timing="output")

    def test_output_field_must_be_text(self):
        cond = {"tool": None, "all": [{"field": "prompt", "op": "len_gt", "value": 0}]}
        with pytest.raises(ConditionError):
            validate_condition(cond, strength="notify", timing="output")

    def test_evaluates_against_output_text_only(self):
        assert evaluate_condition(self._TEXT_COND, timing="output", output_text="これは既に記録済み")
        assert not evaluate_condition(self._TEXT_COND, timing="output", output_text="無関係")
        assert not evaluate_condition(self._TEXT_COND, timing="output", prompt_text="既に記録")


# 予約名を使わない既存の書式の条件。(condition, timing, 評価の引数, 期待値)
_LEGACY_CASES = [
    ({"tool": "Bash", "all": [{"field": "command", "op": "regex", "value": "git push"}]},
     "pre_tool", {"tool_name": "Bash", "tool_input": {"command": "git push"}}, True),
    ({"tool": "Bash", "all": [{"field": "command", "op": "regex", "value": "git push"}]},
     "pre_tool", {"tool_name": "Bash", "tool_input": {"command": "ls"}}, False),
    ({"tool": None, "all": [{"field": "content", "op": "len_gt", "value": 3}]},
     "pre_tool", {"tool_name": "Write", "tool_input": {"content": "abcd"}}, True),
    ({"tool": None, "all": [{"field": "error", "op": "regex", "value": "timeout"}]},
     "tool_fail", {"tool_input": {}, "error_text": "read timeout"}, True),
    ({"tool": "Bash", "all": []}, "pre_tool", {"tool_name": "Bash", "tool_input": {}}, True),
    ({"tool": "Bash", "all": []}, "pre_tool", {"tool_name": "Read", "tool_input": {}}, False),
    ({"tool": None, "all": []}, "tool_fail", {}, True),
    ({"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "覚えて"}]},
     "utterance", {"prompt_text": "これ覚えて"}, True),
    ({"tool": None, "all": [{"field": "text", "op": "regex", "value": "記録済み"}]},
     "output", {"output_text": "記録済み"}, True),
    ({"tool": None, "all": [{"field": "cwd", "op": "regex", "value": "^/in-input$"}]},
     "pre_tool", {"tool_input": {"cwd": "/in-input"}}, True),
    ({"tool": None, "all": [{"field": "repo", "op": "regex", "value": "^in/input$"}]},
     "pre_tool", {"tool_input": {"repo": "in/input"}}, True),
    ({"tool": None, "all": [{"field": "a.cwd", "op": "regex", "value": "^/nested$"}]},
     "tool_fail", {"tool_input": {"a": {"cwd": "/nested"}}}, True),
    ({"tool": None, "all": [{"field": "cwd", "op": "regex", "value": "from-hook"}]},
     "pre_tool", {"tool_input": {}}, False),
]


@pytest.mark.parametrize("cwd", [None, "/from-hook"])
@pytest.mark.parametrize("condition,timing,kwargs,expected", _LEGACY_CASES)
def test_conditions_without_reserved_fields_ignore_cwd(condition, timing, kwargs, expected, cwd):
    extra = {} if cwd is None else {"cwd": cwd}
    assert evaluate_condition(condition, timing=timing, **kwargs, **extra) is expected


def _field_cond(field: str, value: str = "calm") -> dict:
    return {"tool": None, "all": [{"field": field, "op": "regex", "value": value}]}


class TestReservedFields:
    @pytest.mark.parametrize("timing", ["pre_tool", "tool_fail"])
    def test_cwd_match_and_mismatch(self, timing):
        assert evaluate_condition(_field_cond("$cwd"), timing=timing, cwd="/w/calm")
        assert not evaluate_condition(_field_cond("$cwd"), timing=timing, cwd="/w/other")

    @pytest.mark.parametrize("field", ["$cwd", "$repo"])
    @pytest.mark.parametrize("cwd", [None, "", 123, ["/w/calm"]])
    def test_unusable_cwd_never_matches(self, field, cwd):
        assert not evaluate_condition(_field_cond(field, ".*"), timing="pre_tool", cwd=cwd)

    def test_cwd_does_not_read_tool_input_key(self):
        assert not evaluate_condition(_field_cond("$cwd"), timing="pre_tool", tool_input={"$cwd": "calm"})

    def test_stored_unknown_dollar_field_is_a_dot_path(self):
        assert evaluate_condition(_field_cond("$foo"), timing="pre_tool", tool_input={"$foo": "calm"})

    @pytest.mark.parametrize("field", ["$cwd", "$repo"])
    @pytest.mark.parametrize("timing", ["pre_tool", "tool_fail"])
    def test_validate_accepts_reserved_fields(self, field, timing):
        cond = _field_cond(field)
        assert validate_condition(cond, strength="notify", timing=timing) == cond

    @pytest.mark.parametrize("field", ["$cwd", "$repo"])
    @pytest.mark.parametrize("timing", ["utterance", "output"])
    def test_validate_rejects_reserved_fields_on_text_timings(self, field, timing):
        with pytest.raises(ConditionError):
            validate_condition(_field_cond(field), strength="notify", timing=timing)

    @pytest.mark.parametrize("field", ["$foo", "$cwd.x", "$"])
    def test_validate_rejects_unknown_dollar_field(self, field):
        with pytest.raises(ConditionError, match="field"):
            validate_condition(_field_cond(field), strength="notify", timing="pre_tool")
