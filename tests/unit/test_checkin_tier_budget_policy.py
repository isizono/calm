"""checkin_tier_service.TIER_FORM_BUDGET_POLICY（tier形の全体予算方針）の単体テスト。

response_budget.py自体の汎用契約（削る手順・pinnedの縮小・capped_sections・
ハード上限）はtests/unit/test_response_budget.pyが合成policyで担保する。
ここではresponse_budgetに足したドット区切りパス対応が、実際のtier形方針
（anchor.pinned・env.tag_notes・env.coverage・anchor.activity等の入れ子）に
対して正しく機能することを、DBに触れずに検証する。

フィクスチャは実際の収集経路が作りうる形に合わせる（例: context.decisionsは
DECISIONS_FULL_LIMIT件まで、tag_notesは1タグあたり_TAG_NOTES_RATCHET_CEILING
字まで）。到達不能な形（例: 40件のcontrol.dependenciesが素のリストのまま）は
使わない。
"""
from src.config import (
    CHECKIN_BUDGET_CHARS,
    CHECKIN_CONTROL_CAP_CHARS,
    CHECKIN_TAG_NOTES_CAP_CHARS,
)
from src.infra import session_identity
from src.services import checkin_tier_service as cts
from src.services import response_budget as rb
from src.services import tag_service
from src.services.checkin_queries import DECISIONS_FULL_LIMIT
from src.services.tag_service import (
    _TAG_NOTES_RATCHET_CEILING,
    _decay_pointer_text,
    _fold_pointer_text,
)


def _activity(desc: str = "d") -> dict:
    return {
        "id_raw": 1, "title": "T", "description": desc,
        "status": "in_progress", "tags": ["domain:test"],
    }


def _base_response(**overrides) -> dict:
    """anchor.activity/control.goal/env.coverage/env.sessionだけを持つ最小形。"""
    response = {
        "anchor": {"activity": _activity()},
        "control": {"goal": {"label": "undefined"}},
        "env": {
            "coverage": {"decisions": "0/0", "materials": "0/0", "logs": "0/0"},
            "session": {"registered": False, "reason": "cli_unresolved"},
        },
    }
    for key, value in overrides.items():
        response[key] = value
    return response


def _long_decisions(count: int, body_chars: int) -> list[dict]:
    """titleを省略した場合の実際の形: decision本文がそのままtitleに入る
    （decision.titleは35字上限だがdecision本文自体には上限が無いため、長い
    本文がtitleフィールドに入ること自体は到達可能）。
    """
    return [{"id_raw": i, "title": "決定本文" + "z" * body_chars} for i in range(count)]


class TestTagNotesExcludedFromMainBudget:
    def test_tag_notes_under_cap_are_excluded_from_the_main_budget(self):
        """env.tag_notesは天井(6,000字)未満で畳まれないが、それでも全体予算
        (10,000字)には数えない。「envを含めた生の総字数は10,000字を超えるが、
        tag_notes抜きなら10,000字未満」という状況を作り、cutsが一切走らない
        ことを確認する（tag_notesが正しく除外されていないと、この場合は
        context.decisionsが削られてしまう）。
        """
        response = _base_response()
        # 1タグの上限(4,000字)未満に収め、天井(6,000字)超過によるfoldは起きない量にする
        response["env"]["tag_notes"] = [
            {"tag": "domain:huge", "notes": "x" * (_TAG_NOTES_RATCHET_CEILING - 100)}
        ]
        response["context"] = {"decisions": _long_decisions(12, 500)}

        without_tag_notes = {"env": {k: v for k, v in response["env"].items() if k != "tag_notes"}}
        without_tag_notes.update({k: v for k, v in response.items() if k != "env"})
        other_only = rb.measure_chars(without_tag_notes)
        raw_total = rb.measure_chars(response)
        assert other_only < CHECKIN_BUDGET_CHARS, "前提が崩れている: tag_notes抜きでも予算超過"
        assert raw_total > CHECKIN_BUDGET_CHARS, "前提が崩れている: tag_notes込みでも予算内に収まっている"

        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)

        assert out["context"]["decisions"] == response["context"]["decisions"]
        assert "truncated" not in out

    def test_over_cap_tag_notes_are_folded_to_fold_pointer(self):
        response = _base_response()
        # 2タグとも上限(4,000字)未満だが、合計は天井(6,000字)を超える
        response["env"]["tag_notes"] = [
            {"tag": "domain:huge-a", "notes": "x" * (_TAG_NOTES_RATCHET_CEILING - 100)},
            {"tag": "domain:huge-b", "notes": "y" * (_TAG_NOTES_RATCHET_CEILING - 100)},
        ]

        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)

        notes = out["env"]["tag_notes"]
        assert rb.measure_chars(notes) <= CHECKIN_TAG_NOTES_CAP_CHARS
        # 少なくとも1件は天井超過の1行ポインタへ縮退している（decayの文言とは別）
        assert any(n["notes"] == _fold_pointer_text(n["tag"]) for n in notes)
        assert not any(n["notes"] == _decay_pointer_text(n["tag"]) for n in notes)

    def test_falsification_small_tag_notes_are_not_folded(self):
        response = _base_response()
        response["env"]["tag_notes"] = [{"tag": "domain:small", "notes": "短い教訓"}]

        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)

        assert out["env"]["tag_notes"] == [{"tag": "domain:small", "notes": "短い教訓"}]
        assert "truncated" not in out


def _over_cap_response() -> dict:
    response = _base_response()
    response["env"]["tag_notes"] = [
        {"tag": "domain:huge-a", "notes": "x" * (_TAG_NOTES_RATCHET_CEILING - 100)},
        {"tag": "domain:huge-b", "notes": "y" * (_TAG_NOTES_RATCHET_CEILING - 100)},
    ]
    return response


def _folded_tag(out: dict) -> str:
    return next(n["tag"] for n in out["env"]["tag_notes"] if n["notes"] == _fold_pointer_text(n["tag"]))


class TestFoldedTagNotesLedger:
    """畳んだタグは配信済みにならず、ポインタは同じセッションで1回だけ出る。"""

    def _patch_session(self, monkeypatch, session_id: str = "sess-1"):
        monkeypatch.setattr(session_identity, "get_caller_session_id", lambda: session_id)

    def test_folded_tag_is_released_from_injected_tags(self, monkeypatch):
        self._patch_session(monkeypatch)
        tag_service._injected_tags.clear()
        tag_service._fold_pointer_shown.clear()
        tag_service._injected_tags["sess-1"] = {"domain:huge-a", "domain:huge-b"}

        out = rb.apply_budget(_over_cap_response(), cts.TIER_FORM_BUDGET_POLICY)

        folded = _folded_tag(out)
        assert folded not in tag_service._injected_tags["sess-1"]
        kept = {"domain:huge-a", "domain:huge-b"} - {folded}
        assert kept <= tag_service._injected_tags["sess-1"]

    def test_pointer_is_not_repeated_in_the_same_session(self, monkeypatch):
        self._patch_session(monkeypatch)
        tag_service._fold_pointer_shown.clear()

        first = rb.apply_budget(_over_cap_response(), cts.TIER_FORM_BUDGET_POLICY)
        second = rb.apply_budget(_over_cap_response(), cts.TIER_FORM_BUDGET_POLICY)

        folded = _folded_tag(first)
        second_tags = [n["tag"] for n in second.get("env", {}).get("tag_notes", [])]
        assert folded not in second_tags

    def test_tag_notes_key_is_removed_when_the_only_item_is_dropped(self, monkeypatch):
        self._patch_session(monkeypatch)
        tag_service._fold_pointer_shown.clear()
        tag_service._fold_pointer_shown["sess-1"] = {"domain:huge-a"}
        response = _base_response()
        response["env"]["tag_notes"] = [
            {"tag": "domain:huge-a", "notes": "x" * (CHECKIN_TAG_NOTES_CAP_CHARS + 100)}
        ]

        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)

        assert "tag_notes" not in out["env"]

    def test_always_inject_namespace_pointer_is_shown_every_time(self, monkeypatch):
        self._patch_session(monkeypatch)
        tag_service._fold_pointer_shown.clear()

        def response():
            r = _base_response()
            r["env"]["tag_notes"] = [
                {"tag": "intent:huge", "notes": "x" * (_TAG_NOTES_RATCHET_CEILING - 100)},
                {"tag": "domain:huge", "notes": "y" * (_TAG_NOTES_RATCHET_CEILING - 100)},
            ]
            return r

        for _ in range(2):
            out = rb.apply_budget(response(), cts.TIER_FORM_BUDGET_POLICY)
            by_tag = {n["tag"]: n["notes"] for n in out["env"]["tag_notes"]}
            # 大きさが同じなら先に畳まれるのは並びの先頭(intent)。毎回ポインタが出る
            assert by_tag["intent:huge"] == _fold_pointer_text("intent:huge")

    def test_subagent_and_parent_count_pointers_separately(self, monkeypatch):
        self._patch_session(monkeypatch)
        tag_service._fold_pointer_shown.clear()

        parent = rb.apply_budget(_over_cap_response(), cts.TIER_FORM_BUDGET_POLICY)
        token = session_identity.set_current_agent_id("agent-1")
        try:
            sub = rb.apply_budget(_over_cap_response(), cts.TIER_FORM_BUDGET_POLICY)
        finally:
            session_identity.reset_current_agent_id(token)

        assert _folded_tag(sub) == _folded_tag(parent)
        assert sub["env"]["tag_notes"] != []


class TestControlExcludedFromMainBudgetAndNeverFolded:
    def test_huge_control_sets_flag_but_is_never_shrunk(self):
        """control(goal/asks/dependencies)が天井(3,000字)を超えても、中身は
        削らずtruncated.control_overを立てるだけ（畳む手段を持たない）。
        askはASKS_MAX(5件)以内・answer_body無しの素朴な形にし、question本文の
        長さだけで天井を超えさせる（question自体に字数上限は無い）。
        """
        response = _base_response()
        response["control"]["asks"] = {
            "awaiting_answer": [
                {"id_raw": i, "question": "なぜこの実装が必要か" + "z" * 600, "last_seen_at": "2026-01-01"}
                for i in range(5)
            ],
            "awaiting_triage": [],
        }
        assert rb.measure_chars(response["control"]) > CHECKIN_CONTROL_CAP_CHARS
        original_asks = response["control"]["asks"]

        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)

        assert out["truncated"]["control_over"] is True
        assert out["control"]["asks"] == original_asks


class TestNestedCutSteps:
    def test_context_decisions_cut_reports_dotted_section_and_rewrites_coverage(self):
        response = _base_response()
        response["env"]["coverage"]["decisions"] = f"{DECISIONS_FULL_LIMIT}/{DECISIONS_FULL_LIMIT}"
        response["context"] = {"decisions": _long_decisions(DECISIONS_FULL_LIMIT, 700)}
        assert rb.measure_chars(response) > CHECKIN_BUDGET_CHARS

        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)

        sections = {c["section"] for c in out["truncated"]["cuts"]}
        assert "context.decisions" in sections
        kept = len(out["context"]["decisions"])
        assert kept < DECISIONS_FULL_LIMIT
        assert out["env"]["coverage"]["decisions"] == f"{kept}/{DECISIONS_FULL_LIMIT}"

    def test_catalog_map_cut_before_context_decisions(self):
        """削る順番どおり、catalog.mapがcontext.decisionsより先に削られる。

        catalog.map(実際の上限30件、隣接activity/topic/material由来の短い
        title)を予算超過ぎりぎりまで積み、context.decisionsは手を付けられずに
        残ることを確認する。
        """
        response = _base_response()
        # catalog.mapの実際の形: type/id_raw/title/tags/depth。titleは
        # activity(35字)・material(40字)・topic相当の短い文字列に留める
        response["catalog"] = {
            "map": [
                {
                    "type": "activity", "id_raw": i,
                    "title": f"隣接アクティビティ{i:02d}の作業内容確認",
                    "tags": ["domain:test"], "depth": 1,
                }
                for i in range(30)
            ],
        }
        # context.decisionsは予算内ぎりぎりに収まる量にしておき、catalog.mapの
        # 追加分だけで超過させる（件数はDECISIONS_FULL_LIMIT以内で到達可能）
        response["context"] = {"decisions": _long_decisions(DECISIONS_FULL_LIMIT, 600)}
        base_without_map = rb.measure_chars({k: v for k, v in response.items() if k != "catalog"})
        assert base_without_map < CHECKIN_BUDGET_CHARS, "前提が崩れている: catalog.map抜きで既に予算超過"
        assert rb.measure_chars(response) > CHECKIN_BUDGET_CHARS, "前提が崩れている: catalog.mapを足しても予算内"

        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)

        sections = [c["section"] for c in out["truncated"]["cuts"]]
        assert "catalog.map" in sections
        assert "context.decisions" not in sections
        assert out["context"]["decisions"] == response["context"]["decisions"]


class TestAnchorProtectedAndHardMax:
    def test_anchor_activity_description_untouched_until_hard_max(self):
        response = _base_response()
        response["anchor"]["activity"]["description"] = "d" * 40_000

        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)

        assert out["truncated"]["hard_max"] is True
        assert len(out["anchor"]["activity"]["description"]) < 40_000
        assert out["anchor"]["activity"]["description_truncated"] is True
        assert out["anchor"]["activity"]["description_next"] == [
            {"tool": "get_by_ids", "args": {"items": [{"type": "activity", "id": 1}]}}
        ]

    def test_env_hints_survive_even_when_everything_else_is_exhausted(self):
        """V10: 予算を使い切ってもenv.hintsは削られない（protected_paths）。"""
        response = _base_response()
        response["env"]["hints"] = ["recomposeをおすすめします"]
        response["context"] = {"decisions": _long_decisions(DECISIONS_FULL_LIMIT, 700)}

        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)

        assert out["truncated"].get("cuts"), "前提が崩れている: 削る手順が一度も走っていない"
        assert out["env"]["hints"] == ["recomposeをおすすめします"]


class TestWholeResponseStaysUnderHardMax:
    """truncated（cutごとのnextポインタを含む）を付けた後の応答全体が、ハード上限から
    予算後に足されるものの分を空けた字数に収まる。pinを予算の外に出したので、
    大きなpinでハード上限の手前まで埋まるのは普通の経路になる。"""

    LIMIT = cts.TIER_FORM_BUDGET_POLICY.hard_max_chars - cts.TIER_FORM_BUDGET_POLICY.reserve_chars

    def _with_pins(self, count: int, body_chars: int) -> dict:
        response = _base_response()
        response["anchor"]["pinned"] = {
            "materials": [
                {"id_raw": 100 + i, "title": f"資材{i}", "content": "m" * body_chars}
                for i in range(count)
            ],
        }
        return response

    def _with_many_topics_and_logs(self, response: dict, topics: int) -> dict:
        response["context"] = {
            "topics": [{"id_raw": 1000 + i, "title": f"トピック{i:02d}の議題"} for i in range(topics)],
            "decisions": _long_decisions(DECISIONS_FULL_LIMIT, 300),
        }
        response["catalog"] = {
            "logs": [
                {"id_raw": 5000 + i, "title": f"ログ{i:02d}の見出し" + "l" * 60, "topic_id_raw": 1000 + i % topics}
                for i in range(30)
            ],
        }
        return response

    def test_ten_pins_of_five_thousand_chars(self):
        response = self._with_pins(10, 5000)
        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)
        assert rb.measure_chars(out) <= self.LIMIT

    def test_three_huge_pins_with_thirty_topics(self):
        response = self._with_many_topics_and_logs(self._with_pins(3, 40_000), topics=30)
        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)
        assert out["truncated"]["cuts"], "前提が崩れている: 削る手順が働いていない"
        assert rb.measure_chars(out) <= self.LIMIT

    def test_huge_control_with_huge_pins(self):
        response = self._with_many_topics_and_logs(self._with_pins(3, 40_000), topics=30)
        response["control"]["asks"] = {
            "awaiting_answer": [
                {"id_raw": i, "question": "問い" + "q" * 4000, "last_seen_at": "2026-01-01"}
                for i in range(5)
            ],
            "awaiting_triage": [],
        }
        assert rb.measure_chars(response["control"]) > 20_000
        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)
        assert rb.measure_chars(out) <= self.LIMIT

    def test_topic_pointers_in_cuts_are_capped(self):
        response = self._with_many_topics_and_logs(self._with_pins(3, 40_000), topics=30)
        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)
        logs_cut = next(c for c in out["truncated"]["cuts"] if c["section"] == "catalog.logs")
        assert 0 < len(logs_cut["next"]) <= cts._POINTER_TOPICS_MAX

    def test_falsification_without_reserve_and_final_check_would_exceed(self):
        """truncatedを数えずに本文だけで測っていた頃の形（本文が上限ぎりぎり）だと、
        truncatedを足した全体は上限を超える、という裏取り。"""
        response = self._with_many_topics_and_logs(self._with_pins(3, 40_000), topics=30)
        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)
        body = {k: v for k, v in out.items() if k != "truncated"}
        assert rb.measure_chars(out) - rb.measure_chars(body) > 0


def _pinned_decisions_response(count: int, reason_chars: int) -> dict:
    return _base_response(
        anchor={
            "activity": _activity(),
            "pinned": {
                "decisions": [
                    {"id_raw": 100 + i, "title": f"dec {i}", "reason": "r" * reason_chars}
                    for i in range(count)
                ]
            },
        },
    )


class TestPinnedCutAccounting:
    """件数の上限でスタブにした後、ハード上限でさらに縮めたときのcutsの記録。"""

    def test_pinned_cut_is_reported_in_a_single_row(self):
        """件数の上限で切った行とハード上限で縮めた行を、anchor.pinnedの1行に畳む
        （2行並ぶと先の行のkeptが古いまま残り、実際の件数と食い違う）。"""
        out = rb.apply_budget(_pinned_decisions_response(12, 3500), cts.TIER_FORM_BUDGET_POLICY)
        rows = [c for c in out["truncated"]["cuts"] if c["section"] == "anchor.pinned"]
        assert len(rows) == 1
        assert rows[0]["hard_max"] is True
        decisions = out["anchor"]["pinned"]["decisions"]
        full = [d for d in decisions if "reason" in d and not d.get("content_truncated")]
        # keptは本文を全文のまま残した要素の数。件数の上限で先にスタブにした要素は数えない
        assert rows[0]["kept"] == len(full)
        assert rows[0]["kept"] + rows[0]["cut"] == 12


class TestStubDictIsNotStubbedTwice:
    def test_latest_log_stubbed_once_keeps_original_chars(self):
        """ハード上限の2回目の削りでも、既にスタブにしたcontext.latest_logは
        もう一度スタブにしない（charsが元の本文の字数のまま、cutは1件）。"""
        latest_log = {"id_raw": 9, "title": "log", "content": "L" * 12000}
        original_chars = rb.measure_chars(latest_log)
        response = _base_response(
            control={"goal": {"label": "undefined", "big": "g" * 40000}},
            context={"latest_log": latest_log},
        )
        response["anchor"]["activity"]["description"] = "d" * 50
        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)
        stub = out["context"]["latest_log"]
        assert stub["chars"] == original_chars
        assert stub["title"] == "log"
        row = next(c for c in out["truncated"]["cuts"] if c["section"] == "context.latest_log")
        assert row["cut"] == 1


class TestCappedSectionFlagMeasuresTheValue:
    def test_tag_notes_just_under_cap_raise_no_flag(self):
        """天井はenv.tag_notesの値そのものの字数で測る。値が天井以内なら畳まず、旗も立てない。"""
        item = {"tag": "domain:x", "notes": ""}
        item["notes"] = "n" * (CHECKIN_TAG_NOTES_CAP_CHARS - rb.measure_chars([item]) - 5)
        assert rb.measure_chars([item]) <= CHECKIN_TAG_NOTES_CAP_CHARS
        response = _base_response(env={
            "tag_notes": [dict(item)],
            "coverage": {"decisions": "0/0", "materials": "0/0", "logs": "0/0"},
            "session": {},
        })
        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)
        assert out["env"]["tag_notes"] == [item]
        assert "truncated" not in out

    def test_falsification_tag_notes_over_cap_raise_the_flag(self):
        item = {"tag": "domain:x", "notes": "n" * (CHECKIN_TAG_NOTES_CAP_CHARS + 10)}
        response = _base_response(env={
            "tag_notes": [item],
            "coverage": {"decisions": "0/0", "materials": "0/0", "logs": "0/0"},
            "session": {},
        })
        out = rb.apply_budget(response, cts.TIER_FORM_BUDGET_POLICY)
        assert out["truncated"]["tag_notes_over"] is True
