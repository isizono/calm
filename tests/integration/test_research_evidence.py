"""調べものの要点の促しと、調べた結果の見た元・確かめ方の欄のテスト

hookの促しが記録を残さず続けたときに1回だけ出ること、記録が残れば数え直すこと、調べた結果の資料で欠けた
物を1回だけ尋ねること、読む応答に見た日からの古さが付くことを、サーバーの道具の応答とDBで見る。
"""
import asyncio
import contextlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta

import pytest
from fastmcp import Client

import src.main as main
from hooks import research_nudge_hook
from src.db import get_connection
from src.middleware import research_middleware
from src.services import mechanism_status_service, research_service
from src.services.precedent_pure import evidence_missing, parse_evidence

GOOD = (
    "まとめ\n\n検証:\n- 部品Xは使えない / https://example.com/a/b / 試した / 2026-12-01\n"
    "- 上限は毎分60回 / 公式の料金ページ / 記事の主張 / 2026-12-10 / 確かめ直す日 2026-12-20"
)
KEY = research_service.NOTICE_KEY


@pytest.fixture
def window(temp_db, disable_embedding, monkeypatch):
    _sql("INSERT INTO sessions (session_id, id_kind, cli_session_id) VALUES ('win', 'bridge', 'cli')")
    monkeypatch.setattr(research_middleware, "get_bridge_session_id", lambda: "win")
    monkeypatch.delenv("CALM_URL", raising=False)


def _sql(query, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(query, params).fetchall()
        conn.commit()
        return rows


def _call(tool, **args):
    async def go():
        async with Client(main.mcp) as client:
            return (await client.call_tool(tool, args)).structured_content

    return asyncio.run(go())


def _add(source="コード調査", content="部品Xは使えない", **extra):
    return _call("add_material", title="部品Xの調査", content=content, tags=["domain:test"], source=source, **extra)


def _web(n=1, **extra):
    data = {"session_id": "cli", "tool_name": "WebSearch", **extra}
    return [research_nudge_hook.nudge(data) for _ in range(n)]


class TestNudge:
    def test_nudges_once_before_the_call_after_the_fifth(self, window):
        said = _web(9)
        assert [bool(s) for s in said] == [False] * 5 + [True] + [False] * 3
        assert "5回" in said[5]

    def test_a_record_starts_the_count_over(self, window):
        _web(6)
        _add()
        assert not any(_web(5))
        assert _web()[0]
        assert [bool(r["saved_at"]) for r in _sql("SELECT saved_at FROM research_runs ORDER BY id")] == [True, False]

    def test_a_failed_write_does_not_count_as_saved(self, window):
        _web(5)
        _call("add_logs", items=[{"topic_id": 999, "content": "x"}])
        assert _web()[0]

    def test_a_subagents_record_does_not_close_the_window(self, window):
        _web(5)
        _add(_calm_agent_id="agent-1")
        assert _web()[0]

    def test_parallel_calls_nudge_once(self, window):
        _web(5)
        with ThreadPoolExecutor(8) as pool:
            said = list(pool.map(lambda _: _web()[0], range(8)))
        assert sum(map(bool, said)) == 1
        assert _sql("SELECT calls FROM research_runs")[0]["calls"] == 13

    def test_a_long_gap_starts_another_run(self, window):
        _web(5)
        _sql("UPDATE research_runs SET last_call_at = datetime('now', '-61 minutes')")
        assert not any(_web(5))
        _add()
        assert [bool(r["saved_at"]) for r in _sql("SELECT saved_at FROM research_runs ORDER BY id")] == [False, True]

    @pytest.mark.parametrize("extra", [{"agent_type": "researcher"}, {"session_id": "other"}, {"tool_name": "Read"}])
    def test_not_counted(self, window, extra):
        assert not any(_web(8, **extra))
        assert not _sql("SELECT 1 FROM research_runs")

    def test_remote_connection_does_nothing(self, window, monkeypatch):
        monkeypatch.setenv("CALM_URL", "https://example.com")
        assert not any(_web(8))

    def test_hook_adds_context_without_stopping_the_call(self, window, monkeypatch):
        _web(5)
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "cli", "tool_name": "WebFetch"})))
        out = io.StringIO()
        monkeypatch.setattr("sys.stdout", out)
        research_nudge_hook.main()
        said = json.loads(out.getvalue())["hookSpecificOutput"]
        assert "検証:" in said["additionalContext"] and "permissionDecision" not in said

    def test_broken_db_lets_the_call_through(self, window, monkeypatch, capsys):
        _sql("DROP TABLE research_runs")
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "cli", "tool_name": "WebFetch"})))
        research_nudge_hook.main()
        assert json.loads(capsys.readouterr().out) == {}

    def test_counts_nudged_and_saved(self, window):
        _web(6)
        _add()
        _web(6)
        entry = next(m for m in mechanism_status_service.get_status()["mechanisms"] if m["name"] == "research-saves")
        assert (entry["delivered"]["total"], entry["used"]["total"]) == (2, 1)


class TestQuestion:
    def test_web_source_without_evidence_is_asked_and_kept(self, window):
        made = _add(source="外部記事 https://example.com/post")
        assert next(iter(made)) == KEY
        assert _sql("SELECT 1 FROM materials WHERE id = ?", made["material_id"])
        again = _call("update_material", material_id=made["material_id"], content="足した", mode="append")
        assert KEY not in again

    def test_complete_evidence_is_not_asked(self, window):
        assert KEY not in _add(source="公式ドキュメント", content=GOOD)

    def test_bullets_of_a_later_chapter_are_not_evidence_lines(self, window):
        assert KEY not in _add(source="公式ドキュメント", content=f"{GOOD}\n\n## 次にすること\n- 設定を変える\n- 担当に渡す")

    def test_names_what_a_line_lacks(self, window):
        text = _add(source="Web検索", content="検証:\n- Xは使えない / https://example.com/a")[KEY]
        assert "試したか記事の主張か・見た日" in text and "「Xは使えない" in text

    @pytest.mark.parametrize(
        "source", ["コード調査", "ユーザー発言", "https://github.com/o/r/pull/3", "https://github.com/o/r/blob/main/a.py"]
    )
    def test_other_sources_are_not_asked(self, window, source):
        assert KEY not in _add(source=source)

    def test_first_material_after_research_is_asked_whatever_the_source(self, window):
        _web(5)
        assert KEY in _add(source="調査")
        assert KEY not in _add(source="調査")

    def test_record_only_window_is_not_asked(self, window, monkeypatch):
        monkeypatch.setattr(research_middleware, "is_record_only_caller", lambda: True)
        assert KEY not in _add(source="外部記事")

    def test_works_without_hooks(self, window, monkeypatch):
        monkeypatch.setattr(research_middleware, "get_bridge_session_id", lambda: None)
        assert KEY in _add(source="外部記事")


class TestLines:
    def test_reads_source_basis_and_dates(self):
        tried, claim = parse_evidence(GOOD)
        assert (tried["basis"], tried["date"], tried["recheck"]) == ("tried", "2026-12-01", None)
        assert (claim["basis"], claim["date"], claim["recheck"]) == ("claim", "2026-12-10", "2026-12-20")
        assert not evidence_missing(tried) and not evidence_missing(claim)

    def test_a_conclusion_that_says_tried_is_not_the_basis(self):
        (line,) = parse_evidence("検証:\n- 試したが動かない / https://example.com / 2026-12-01")
        assert evidence_missing(line) == ["試したか記事の主張か"]

    def test_only_a_recheck_day_is_not_the_day_it_was_seen(self):
        (line,) = parse_evidence("検証:\n- X / 記事A / 記事の主張 / 確かめ直す日 2026-12-20")
        assert evidence_missing(line) == ["見た日"]


    @pytest.mark.parametrize(("line", "expected"), [
        # 記事の公開日やURLの中の日付、結論の中の日付は見た日ではない
        ("X / https://b.example/2020-01-05/post / 記事の主張 / 2026-12-01", ("claim", "2026-12-01", [])),
        ("X / https://b.example/2020-01-05/post / 記事の主張", ("claim", None, ["見た日"])),
        ("X / 記事A（2024-03-01公開） / 記事の主張", ("claim", None, ["見た日"])),
        ("X / 2024-03-01の記事 / 記事の主張 / 2026-12-01", ("claim", "2026-12-01", [])),
        ("X / 2024-03-01に公開された記事 / 記事の主張", ("claim", None, ["見た日"])),
        ("X / 記事A / 記事の主張（2026-12-01）", ("claim", "2026-12-01", [])),
        # 見た元が確かめ方に似た語でも取り違えない
        ("X / 試した人のブログ / 記事の主張 / 2026-12-01", ("claim", "2026-12-01", [])),
        ("X / 公式の記載 / 試した / 2026-12-01", ("tried", "2026-12-01", [])),
        ("X / 手元 / **試した** / 2026-12-01", ("tried", "2026-12-01", [])),
        # 型をそのまま写した行と、確かめ直す日の「なし」
        ("X / 記事A / 試した か 記事の主張 / 2026-12-01", (None, "2026-12-01", ["試したか記事の主張か"])),
        ("X / 試した / 2026-12-01 / 確かめ直す日 なし", ("tried", "2026-12-01", ["見た元"])),
    ])
    def test_reads_each_field_for_what_it_is(self, line, expected):
        (got,) = parse_evidence(f"検証:\n- {line}")
        assert (got["basis"], got["date"], evidence_missing(got)) == expected

    def test_a_free_line_keeps_its_date(self):
        (got,) = parse_evidence("検証: 実機で起動 / 1355637 2026-12-01")
        assert got["date"] == "2026-12-01"


class TestAge:
    def test_age_line(self):
        assert research_service.age_line(GOOD, date(2026, 12, 29)) == (
            "いちばん古い見た日 2026-12-01（28日前）。確かめ直す日 2026-12-20を9日過ぎた。試した1件・記事の主張1件"
        )

    @pytest.mark.parametrize("content", ["", "本文だけ", "検証: 目視", "検証: 目視 / 2026-13-45"])
    def test_no_line_without_a_real_date(self, content):
        assert research_service.age_line(content) is None

    def test_a_chapter_added_later_does_not_change_the_age(self, window):
        made = _add(source="公式ドキュメント", content=GOOD)["material_id"]
        before = _call("get_material", material_id=made)[research_service.FRESHNESS_KEY]
        _call("update_material", material_id=made, content="## 経緯\n- 2025-08-24 に話が出た", mode="append")
        after = _call("get_material", material_id=made)
        assert "2025-08-24" in after["content"]
        assert after[research_service.FRESHNESS_KEY] == before

    def test_every_reading_response_carries_it(self, window):
        seen = datetime.now(UTC).date() - timedelta(days=10)
        activity = _call("add_activity", title="[調査] 部品X", description="d", tags=["domain:test", "intent:investigate"])
        made = _call(
            "add_material", title="部品Xの調査", tags=["domain:test"], source="コード調査",
            content=f"部品Xの話\n\n検証:\n- 使えない / 手元 / 試した / {seen}",
            related=[{"type": "activity", "ids": [activity["activity_id"]]}],
        )["material_id"]
        plain = _add()["material_id"]
        key = research_service.FRESHNESS_KEY
        assert "（10日前）" in _call("get_material", material_id=made)[key]
        assert key not in _call("get_material", material_id=plain)
        got = _call("get_by_ids", items=[{"type": "material", "id": made}])["results"][0]["data"]
        assert "（10日前）" in got[key]
        opened = _call("check_in", activity_id=activity["activity_id"])
        assert "（10日前）" in json.dumps(opened["context"]["materials"], ensure_ascii=False)
        found = {r["id_raw"]: r for r in _call("search", keyword="部品Xの", entity_type="material")["results"]}
        assert "（10日前）" in found[made][key] and key not in found[plain]


class TestWithValidity:
    """確かめ方の行を頼む応答と、期限の欄を頼む応答を重ねない。"""

    def test_asking_for_evidence_does_not_also_ask_for_validity(self, window):
        result = _add(source="Web検索", content="部品Xは12月末まで使える。v2.1.0の話")
        assert "research_evidence" in result
        assert "validity_request" not in result

    def test_a_recheck_date_in_the_body_counts_as_the_expiry(self, window):
        content = "部品Xは12月末まで使える\n- 検証: 記事の主張 / 2026-12-01 / https://example.com / 確かめ直す日 2027-01-01"
        assert "validity_request" not in _add(source="Web検索", content=content)
