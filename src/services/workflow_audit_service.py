"""ワークフローの詰まり・摩擦を件数で点検するサービス。

判定はすべてサーバー側の集計で行い、LLMの解釈を挟まない。既定は読み取り専用で、
検出中の接続には PRAGMA query_only を掛ける。record=True のときだけ、結果を資材1本
（タグ workflow-audit）に残し、前回の資材より増えた検出を signal に積む。

前回比の基準はこの資材の末尾に置くJSONスナップショットで、専用のテーブルは持たない。
基準は検出器ごとに引く。detectors を絞った記録や、途中で失敗した検出器がある記録を
挟んでも、他の検出器の前回比が「0件からの増加」に化けないようにするため。
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from src.db import get_connection
from src.middleware.arg_alias_middleware import is_known_alias
from src.services.ask_constants import (
    AUTO_ASK_EXPECTED_WITHDRAW_REASONS,
    AUTO_ASK_TAG,
    minor_ask_sql,
)
from src.services.material_service import add_material
from src.services.signal_service import record_signal
from src.services.tag_service import resolve_tag_ids
from src.services.wait_evidence_service import (
    HUMAN_WAIT_CONDITION_WHERE,
    HUMAN_WAIT_SINCE_SQL,
    ask_bound_to_human_wait_sql,
)

DEFAULT_DAYS = 7
MAX_DAYS = 3650
MAX_EXAMPLES = 5

AUDIT_TAG = "workflow-audit"
SMELL_KIND = "custom:workflow_smell"
SIGNAL_SOURCE = "tool:audit_workflow"

# サブエージェントが親へ結果を返すときにハーネスが呼ぶツールの名前。
HANDBACK_TOOL = "SubagentHandback"

# hooks/preblock_hook.py の発火ログ（1ブロック1行）。signal_events の guard_block は
# 同じ規則のブロックを1行に畳み、detail（ツール名）は最後の1回で上書きされるため、
# ツール別の回数はこのログからしか数えられない。
PREBLOCK_LOG_PATH = Path.home() / ".cc-memory" / "logs" / "preblock_hook.jsonl"

_SNAPSHOT_SCHEMA = 1
# 基準を探して遡る資材の本数。日次で記録しても1か月分に届く。
_BASELINE_LOOKBACK = 40
_TITLE_MAX_CHARS = 60

_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

# severity の読み方: low は気づいたときに片付ければよい、medium は棚卸しする量がある、
# high は人や仕組みが止まっていて今見たほうがよい。
#
# しきい値は2026-12-02の実データを見て決めた。それまでは件数や最古の日数だけで見ていて、
# 古い残りが積もると窓の長さに関わらず high に張り付いた。
#
# 停滞と人待ちは、窓ではなく絶対の日数で「1か月以上止まっているもの」を数える。窓を短くして
# 数日前のものが増えても severity は上がらず、古いものを片付ければ下がる。
# - 停滞した in_progress（実測15件。30日超12件、残りは14日未満）: 止まって困るのは宣言が
#   実態とずれることだけなので、30日超が5件で medium、20件で high。数だけ多いときも medium
# - 人待ち（実測11件。30日超5件、残りは6日以下）: 待つ相手がいる分だけ重い。1か月以上
#   待つものが5件あれば、個別の待ちではなく人に届いていないとみて high。2週間待つものが
#   1件でもあれば medium
_LONG_DAYS = 30
_STALE_LONG_MEDIUM, _STALE_LONG_HIGH, _STALE_TOTAL_MEDIUM = 5, 20, 20
_WAIT_OVERDUE_DAYS = 14
_WAIT_LONG_HIGH = 5
# 判定済みgoalの残り（実測44件、約2か月で溜まった量）: 誰も止めないので件数を緩く取り、
# 1日1件弱の漏れが溜まっている量を medium、その倍以上の速さを疑う量を high とする。
_LEFTOVER_MEDIUM, _LEFTOVER_HIGH = 20, 100
# 引数エラー: 窓あたりの回数で見る。日に1回を超えて続いていれば high。
_MISUSE_MEDIUM, _MISUSE_HIGH = 3, 10


@dataclass(frozen=True)
class _Window:
    """点検の窓。基準時刻は1回だけ読み、全検出器で同じ値を使う。"""

    days: int
    now: datetime

    @property
    def since(self) -> datetime:
        return self.now - timedelta(days=self.days)

    @property
    def now_str(self) -> str:
        return self.now.strftime(_TIME_FORMAT)

    @property
    def since_str(self) -> str:
        return self.since.strftime(_TIME_FORMAT)

    def age_days(self, timestamp: str) -> int:
        return (self.now - datetime.fromisoformat(timestamp).replace(tzinfo=UTC)).days


@dataclass
class _Finding:
    """検出1件。key は前回比とsignalの集約の単位（検出器名、ツール別のものは「検出器名:ツール名」）。"""

    key: str
    detector: str
    severity: str
    count: int
    examples: list[dict]
    why: str
    fix_hint: dict


@dataclass
class _Detection:
    """検出器1つの結果。

    values は前回比に使う測定値で、件数0でfindingを出さないkeyも含める。含めないと、
    次に再び現れたときの増分が0からの増加として数えられる。
    """

    findings: list[_Finding] = field(default_factory=list)
    values: dict[str, int] = field(default_factory=dict)
    misuse_args: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Baseline:
    values: dict[str, int]
    misuse_args: frozenset[str]


class _Skip(Exception):
    """検出器が前提を満たさず、件数を出せない。0件とは区別してskippedに載せる。"""


# 「#798の方針」のように番号で始まる本文は見出しではない。
_HEADING = re.compile(r"#{1,6}(?:\s+|$)")


def _one_line(text: str) -> str:
    """見出し行を飛ばし、最初の本文行を表示用の長さに切る。見出ししか無ければ見出しの文にする。"""
    heading = ""
    for raw in text.splitlines():
        line = raw.strip()
        match = _HEADING.match(line)
        if match:
            heading = heading or line[match.end():]
        elif line:
            heading = line.removeprefix("- ").strip()
            break
    return heading if len(heading) <= _TITLE_MAX_CHARS else heading[: _TITLE_MAX_CHARS - 1] + "…"


def _example(type_: str, id_: int | None, title: str, age_days: int) -> dict:
    return {"type": type_, "id_raw": id_, "title": _one_line(title), "age_days": age_days}


def _by_threshold(value: float, *, medium: float, high: float) -> str:
    if value >= high:
        return "high"
    return "medium" if value >= medium else "low"


# ========================================
# 検出器
# ========================================


def _detect_stale_in_progress(conn: sqlite3.Connection, window: _Window, _: _Baseline | None) -> _Detection:
    """max(updated_at, last_heartbeat_at) が窓より古い in_progress。"""
    # COALESCEを外すと、heartbeatを一度も打っていない行でmax()がNULLになり検出から漏れる。
    rows = conn.execute(
        """
        SELECT id, title, MAX(updated_at, COALESCE(last_heartbeat_at, '')) AS last_touch
        FROM activities
        WHERE status = 'in_progress'
          AND MAX(updated_at, COALESCE(last_heartbeat_at, '')) < :since
        ORDER BY last_touch ASC, id ASC
        """,
        {"since": window.since_str},
    ).fetchall()
    key = "stale_in_progress"
    detection = _Detection(values={key: len(rows)})
    if rows:
        oldest = rows[0]
        long_stale = sum(window.age_days(r["last_touch"]) >= _LONG_DAYS for r in rows)
        severity = _by_threshold(long_stale, medium=_STALE_LONG_MEDIUM, high=_STALE_LONG_HIGH)
        if severity == "low" and len(rows) >= _STALE_TOTAL_MEDIUM:
            severity = "medium"
        detection.findings.append(_Finding(
            key=key,
            detector=key,
            severity=severity,
            count=len(rows),
            examples=[
                _example("activity", r["id"], r["title"], window.age_days(r["last_touch"]))
                for r in rows[:MAX_EXAMPLES]
            ],
            why=(
                f"in_progressのまま{window.days}日以上動いていないアクティビティが{len(rows)}件ある"
                f"（うち{_LONG_DAYS}日以上が{long_stale}件）"
            ),
            fix_hint={"tool": "check_in", "args": {"activity_id": oldest["id"]}},
        ))
    return detection


def _detect_closed_goal_leftover(conn: sqlite3.Connection, window: _Window, _: _Baseline | None) -> _Detection:
    """判定済みgoalに残ったopen条件。

    判定済みは verdict ではなく closed で見る。差し戻したgoalは verdict を残したまま
    closed=0 に戻り、その条件は生きているため。judge_goal は判定時に残りの条件を
    waived にするので、新しく判定したgoalはここに出ない。出るのはそうなる前に判定した
    旧データと、判定後に直接書き換えられた条件で、旧データは保守スクリプト
    scripts/waive_closed_goal_leftovers.py で一度だけ片付ける。
    """
    rows = conn.execute(
        """
        SELECT gc.id, gc.statement, g.id AS goal_id, g.judged_at
        FROM goal_conditions gc
        JOIN goals g ON g.id = gc.goal_id
        WHERE gc.state = 'open' AND g.closed = 1
        ORDER BY g.judged_at ASC, gc.id ASC
        """
    ).fetchall()
    key = "closed_goal_leftover"
    detection = _Detection(values={key: len(rows)})
    if rows:
        detection.findings.append(_Finding(
            key=key,
            detector=key,
            severity=_by_threshold(len(rows), medium=_LEFTOVER_MEDIUM, high=_LEFTOVER_HIGH),
            count=len(rows),
            examples=[
                _example("goal_condition", r["id"], r["statement"], window.age_days(r["judged_at"]))
                for r in rows[:MAX_EXAMPLES]
            ],
            why=f"判定済みのgoalにopenのままの条件が{len(rows)}件残っている",
            fix_hint={"tool": "get_goal", "args": {"goal_id": rows[0]["goal_id"]}},
        ))
    return detection


def _detect_human_wait_age(conn: sqlite3.Connection, window: _Window, _: _Baseline | None) -> _Detection:
    """open ask と、未判定goalの人担当のopen条件を、待ち始めの古い順に1列で並べる。

    askは初出時刻、条件は作った時刻（開き直した条件は最後に満たした時刻）から数える
    （HUMAN_WAIT_SINCE_SQL。get_overviewの経過日数と同じ）。askを結ぶ・noteを直すと
    いった待ちが続いたままの操作では数え直さない。紐づく作業が無いgoalの条件も数える（get_overviewの
    goal_human_staleと同じ集合）。判定済みgoalの条件は closed_goal_leftover で数える。
    人待ちの正本は条件なので、人待ちの条件に束縛されたopenのaskは並べない（条件の行で数える）。
    人に聞くほどではないask（minor_ask_sql）も並べない（Claudeがおすすめで決めて閉じる）。
    """
    rows = conn.execute(
        """
        SELECT 'ask' AS type, k.id AS id, k.question AS title, k.first_seen_at AS since,
               NULL AS goal_id
        FROM asks k
        WHERE k.status = 'open' AND NOT """ + minor_ask_sql("k") + """
          AND NOT """ + ask_bound_to_human_wait_sql("k") + """
        UNION ALL
        SELECT 'goal_condition', gc.id, gc.statement, """ + HUMAN_WAIT_SINCE_SQL + """, g.id
        FROM goal_conditions gc
        JOIN goals g ON g.id = gc.goal_id
        WHERE """ + HUMAN_WAIT_CONDITION_WHERE + """
        ORDER BY since ASC, type ASC, id ASC
        """
    ).fetchall()
    key = "human_wait_age"
    detection = _Detection(values={key: len(rows)})
    if rows:
        oldest = rows[0]
        ages = [window.age_days(r["since"]) for r in rows]
        long_wait = sum(age >= _LONG_DAYS for age in ages)
        if long_wait >= _WAIT_LONG_HIGH:
            severity = "high"
        else:
            severity = "medium" if ages[0] >= _WAIT_OVERDUE_DAYS else "low"
        hint = (
            {"tool": "get_asks", "args": {"ids": [oldest["id"]], "status": None}}
            if oldest["type"] == "ask"
            else {"tool": "get_goal", "args": {"goal_id": oldest["goal_id"]}}
        )
        detection.findings.append(_Finding(
            key=key,
            detector=key,
            severity=severity,
            count=len(rows),
            examples=[
                _example(r["type"], r["id"], r["title"], window.age_days(r["since"]))
                for r in rows[:MAX_EXAMPLES]
            ],
            why=(
                f"人の回答・行動を待っているものが{len(rows)}件あり、最も古いものは{ages[0]}日待っている"
                f"（{_LONG_DAYS}日以上が{long_wait}件）"
            ),
            fix_hint=hint,
        ))
    return detection


def _detect_auto_ask_noise(conn: sqlite3.Connection, window: _Window, _: _Baseline | None) -> _Detection:
    """期間内に作られたaskのうち自動askの割合と、自動askの取り下げ率。"""
    tag_ids = resolve_tag_ids(conn, [("", AUTO_ASK_TAG)])
    if not tag_ids:
        raise _Skip(f"タグ {AUTO_ASK_TAG} が無い（自動askの仕組みが使われていない）")

    total = conn.execute(
        # その場で決めた判断の記録（origin='inline'）は積まれた問いではないので数えない
        "SELECT COUNT(*) FROM asks WHERE first_seen_at >= ? AND origin = 'inbox'",
        (window.since_str,),
    ).fetchone()[0]
    rows = conn.execute(
        """
        SELECT k.id, k.question, k.status, k.first_seen_at
        FROM asks k
        JOIN ask_tags at ON at.ask_id = k.id AND at.tag_id = ?
        WHERE k.first_seen_at >= ? AND k.origin = 'inbox'
          AND NOT (k.status = 'withdrawn' AND k.withdraw_reason IN (?, ?))
        ORDER BY (k.status = 'withdrawn') DESC, k.first_seen_at DESC, k.id DESC
        """,
        (tag_ids[0], window.since_str, *AUTO_ASK_EXPECTED_WITHDRAW_REASONS),
    ).fetchall()
    key = "auto_ask_noise"
    detection = _Detection(values={key: len(rows)})
    if rows:
        withdrawn = sum(r["status"] == "withdrawn" for r in rows)
        share = len(rows) / total
        withdrawn_rate = withdrawn / len(rows)
        noisy = withdrawn_rate >= 0.5
        if noisy and len(rows) >= 5:
            severity = "high"
        else:
            severity = "medium" if noisy or share >= 0.3 else "low"
        detection.findings.append(_Finding(
            key=key,
            detector=key,
            severity=severity,
            count=len(rows),
            examples=[
                _example("ask", r["id"], r["question"], window.age_days(r["first_seen_at"]))
                for r in rows[:MAX_EXAMPLES]
            ],
            why=(
                f"期間内のask {total}件のうち{len(rows)}件（{share:.0%}）が自動askで、"
                f"そのうち{withdrawn}件（{withdrawn_rate:.0%}）が取り下げられた"
            ),
            fix_hint={"tool": "get_asks", "args": {"tags": [AUTO_ASK_TAG], "status": None}},
        ))
    return detection


# ツール引数の誤りとして記録される例外の形。pydanticの引数検証（call[ツール名]）と、
# ArgAliasMiddlewareの例つきエラーの2種類。それ以外の machine_error は数えない。
_CALL_VALIDATION = re.compile(r"^ValidationError: \d+ validation errors? for call\[")
_ALIAS_ERROR = re.compile(
    r"^ToolError: \w+: (?:必須引数 .+ がありません|.+ の別名で、値が食い違っています"
    r"|引数 .+ は受けません|引数 .+ は種別が分かりません)",
    re.S,
)
# 引数名は行頭、種別は次の行の [type=...]。input_value には呼び出しの実値が入るため、
# 引数名と種別のほかは読まない。"__" で始まる名前はハーネスが引数を解釈できなかった印で、
# 呼び出し側が書いた引数名ではない。
_FIELD_ERROR = re.compile(
    r"^(?P<arg>[A-Za-z][A-Za-z0-9_]*)\n[^\n]*\[type=(?P<type>[a-z_]+)", re.M
)


def _unexpected_args(text: str) -> set[str]:
    return {
        m["arg"] for m in _FIELD_ERROR.finditer(text) if m["type"] == "unexpected_keyword_argument"
    }


def is_arg_error(summary: str) -> bool:
    """signalのsummaryが、ツール引数の渡し間違いとして記録されたものか。"""
    return bool(_CALL_VALIDATION.match(summary) or _ALIAS_ERROR.match(summary))


def _arg_error_label(summary: str) -> str:
    """signal1行を、呼び出しの実値を含まない短い見出しにする。"""
    if summary.startswith("ToolError"):
        first_line = summary.split("\n", 1)[0]
        if "は受けません" in first_line:
            return "別のツール向けの引数"
        if "は種別が分かりません" in first_line:
            return "種別の無いid"
        return "必須引数の不足か、別名の食い違い"
    fields = [(m["arg"], m["type"]) for m in _FIELD_ERROR.finditer(summary)]
    if not fields:
        return "引数の検証エラー"
    return "、".join(f"{arg}: {type_}" for arg, type_ in fields)


def _detect_tool_misuse(conn: sqlite3.Connection, window: _Window, baseline: _Baseline | None) -> _Detection:
    """dismissed以外のツール引数エラーを、ツール別に1件ずつのfindingにする。

    前回比はツール別の累計の差で測る。signal_eventsは同じ内容の再発を1行に畳むため、
    期間内の行のoccurrence_countには期間より前の発生も含まれる（countは上限値）。
    累計の差なら、前回の記録以降に増えた回数になる。
    """
    rows = conn.execute(
        """
        SELECT id, source, summary, detail, occurrence_count, first_seen_at, last_seen_at
        FROM signal_events
        WHERE kind = 'machine_error' AND status <> 'dismissed' AND source LIKE 'tool:%'
        ORDER BY occurrence_count DESC, last_seen_at DESC, id DESC
        """
    ).fetchall()
    by_tool: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        if is_arg_error(row["summary"]):
            by_tool.setdefault(row["source"].removeprefix("tool:"), []).append(row)

    detection = _Detection()
    seen_before = baseline.misuse_args if baseline else frozenset()
    all_args: set[str] = set()
    for tool in sorted(by_tool):
        tool_rows = by_tool[tool]
        key = f"tool_misuse:{tool}"
        total = sum(r["occurrence_count"] for r in tool_rows)
        detection.values[key] = total

        recent = [r for r in tool_rows if r["last_seen_at"] >= window.since_str]
        recent_ids = {r["id"] for r in recent}
        first_signal: dict[str, sqlite3.Row] = {}
        for r in tool_rows:
            for arg in _unexpected_args(r["summary"] + "\n" + (r["detail"] or "")):
                all_args.add(f"{tool}.{arg}")
                if r["id"] in recent_ids:
                    first_signal.setdefault(arg, r)
        if not recent:
            continue

        candidates = [
            (arg, first_signal[arg]) for arg in sorted(first_signal)
            if f"{tool}.{arg}" not in seen_before and not is_known_alias(tool, arg)
        ]
        count = sum(r["occurrence_count"] for r in recent)
        # 期間内に初めて出た行は全回数が期間内、それより前からある行は最後の1回だけが確実。
        # 前回の記録が無いうちは、この下限で見る。累計で見ると、期間より前に積もった回数が
        # そのまま増分として扱われる。
        certain = sum(
            r["occurrence_count"] if r["first_seen_at"] >= window.since_str else 1 for r in recent
        )
        increase = total - baseline.values.get(key, 0) if baseline else certain
        examples = [
            _example("arg_alias_candidate", r["id"], f"{tool}({arg}=…)", window.age_days(r["last_seen_at"]))
            for arg, r in candidates
        ] + [
            _example("signal", r["id"], _arg_error_label(r["summary"]), window.age_days(r["last_seen_at"]))
            for r in recent
        ]
        why = f"{tool} の引数エラーが期間内に少なくとも{certain}回ある（該当行の累計{count}回）"
        if candidates:
            why += "。別名の候補: " + ", ".join(arg for arg, _ in candidates)
        detection.findings.append(_Finding(
            key=key,
            detector="tool_misuse",
            severity=_by_threshold(increase, medium=_MISUSE_MEDIUM, high=_MISUSE_HIGH),
            count=count,
            examples=examples[:MAX_EXAMPLES],
            why=why,
            fix_hint={
                "tool": "get_signals",
                "args": {"ids": [r["id"] for r in recent[:20]], "status": None},
            },
        ))
    detection.misuse_args = sorted(all_args)
    return detection


def _iter_handback_blocks(lines: Iterable[str], window: _Window) -> Iterable[tuple[datetime, dict]]:
    for line in lines:
        if HANDBACK_TOOL not in line:
            continue
        try:
            event = json.loads(line)
            at = datetime.fromisoformat(event["timestamp"])
        except (ValueError, KeyError, TypeError):
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        if (
            event.get("tool_name") == HANDBACK_TOOL
            and event.get("decision") == "block"
            and window.since <= at <= window.now
        ):
            yield at, event


def _detect_handback_friction(conn: sqlite3.Connection, window: _Window, _: _Baseline | None) -> _Detection:
    """内部IDガードがSubagentHandbackを止めた回数。発火ログから数える。"""
    try:
        with PREBLOCK_LOG_PATH.open(encoding="utf-8", errors="replace") as fp:
            blocks = list(_iter_handback_blocks(fp, window))
    except FileNotFoundError:
        raise _Skip("内部IDガードの発火ログが無い（このサーバーの機械で一度も発火していない）") from None
    except OSError as e:
        raise _Skip(f"内部IDガードの発火ログを読めない: {type(e).__name__}") from None

    key = "handback_friction"
    detection = _Detection(values={key: len(blocks)})
    if blocks:
        blocks.sort(key=lambda b: b[0], reverse=True)
        detection.findings.append(_Finding(
            key=key,
            detector=key,
            severity=_by_threshold(len(blocks), medium=5, high=20),
            count=len(blocks),
            # 止めた内部ID（matches）は載せない。
            examples=[
                _example(
                    "guard_block", None,
                    "止めた欄: " + ", ".join(str(f) for f in event.get("tool_input_field") or ["不明"]),
                    (window.now - at).days,
                )
                for at, event in blocks[:MAX_EXAMPLES]
            ],
            why=f"サブエージェントの引き渡しが内部IDガードに{len(blocks)}回止められた",
            fix_hint={"tool": "get_signals", "args": {"kind": "guard_block", "status": None}},
        ))
    return detection


_Detector = Callable[[sqlite3.Connection, _Window, "_Baseline | None"], _Detection]

_DETECTORS: dict[str, _Detector] = {
    "stale_in_progress": _detect_stale_in_progress,
    "closed_goal_leftover": _detect_closed_goal_leftover,
    "human_wait_age": _detect_human_wait_age,
    "auto_ask_noise": _detect_auto_ask_noise,
    "tool_misuse": _detect_tool_misuse,
    "handback_friction": _detect_handback_friction,
}

# 測定値が窓の長さに依存する検出器。days が違う記録とは比べない。
_WINDOWED = frozenset({"stale_in_progress", "auto_ask_noise", "handback_friction"})


# ========================================
# 前回の記録（基準）
# ========================================

_SNAPSHOT_BLOCK = re.compile(r"^```json\n(?P<body>.*?)\n```\s*\Z", re.S | re.M)


def _parse_snapshot(content: str) -> dict | None:
    """資材の末尾のJSONブロックを読む。手で編集されて読めない資材は基準に使わない。"""
    match = _SNAPSHOT_BLOCK.search(content)
    if match is None:
        return None
    try:
        snapshot = json.loads(match["body"])
    except ValueError:
        return None
    if not isinstance(snapshot, dict) or snapshot.get("schema") != _SNAPSHOT_SCHEMA:
        return None
    values = snapshot.get("values")
    if (
        not isinstance(snapshot.get("days"), int)
        or not isinstance(snapshot.get("detectors"), list)
        or not isinstance(snapshot.get("misuse_args"), list)
        or not isinstance(values, dict)
        or not all(isinstance(v, int) for v in values.values())
    ):
        return None
    return snapshot


def _load_baselines(conn: sqlite3.Connection, names: list[str], window: _Window) -> dict[str, _Baseline]:
    """検出器ごとに、それを測った最新の記録を引く。"""
    tag_ids = resolve_tag_ids(conn, [("", AUDIT_TAG)])
    if not tag_ids:
        return {}
    rows = conn.execute(
        """
        SELECT m.content FROM materials m
        JOIN material_tags mt ON mt.material_id = m.id AND mt.tag_id = ?
        WHERE m.retracted_at IS NULL
        ORDER BY m.id DESC
        LIMIT ?
        """,
        (tag_ids[0], _BASELINE_LOOKBACK),
    ).fetchall()

    baselines: dict[str, _Baseline] = {}
    for row in rows:
        snapshot = _parse_snapshot(row["content"])
        if snapshot is None:
            continue
        for name in names:
            if name in baselines or name not in snapshot["detectors"]:
                continue
            if name in _WINDOWED and snapshot["days"] != window.days:
                continue
            baselines[name] = _Baseline(
                values={
                    k: v for k, v in snapshot["values"].items()
                    if k == name or k.startswith(name + ":")
                },
                misuse_args=frozenset(str(a) for a in snapshot["misuse_args"]),
            )
        if len(baselines) == len(names):
            break
    return baselines


# ========================================
# 実行と記録
# ========================================


@dataclass
class _Audit:
    window: _Window
    findings: list[tuple[_Finding, int | None]] = field(default_factory=list)
    values: dict[str, int] = field(default_factory=dict)
    misuse_args: list[str] = field(default_factory=list)
    ran: list[str] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)


def _run(conn: sqlite3.Connection, names: list[str], window: _Window) -> _Audit:
    baselines = _load_baselines(conn, names, window)
    audit = _Audit(window=window)
    for name in names:
        baseline = baselines.get(name)
        try:
            detection = _DETECTORS[name](conn, window, baseline)
        except _Skip as e:
            audit.skipped.append({"detector": name, "reason": str(e)})
            continue
        except Exception as e:
            # 1つの検出器の失敗で他の結果まで失わない。失敗は0件と区別してskippedに残す。
            audit.skipped.append({"detector": name, "reason": f"検出器の失敗: {type(e).__name__}: {e}"})
            continue
        audit.ran.append(name)
        audit.values.update(detection.values)
        audit.misuse_args.extend(detection.misuse_args)
        for finding in detection.findings:
            delta = (
                detection.values[finding.key] - baseline.values.get(finding.key, 0)
                if baseline else None
            )
            audit.findings.append((finding, delta))
    return audit


def _finding_to_response(finding: _Finding, delta: int | None) -> dict:
    return {
        "detector": finding.detector,
        "severity": finding.severity,
        "count": finding.count,
        "delta_vs_last": delta,
        "examples": finding.examples,
        "why": finding.why,
        "fix_hint": finding.fix_hint,
    }


def _build_material_content(audit: _Audit) -> str:
    """人が読む要約と、次回の基準になるJSONスナップショットを並べる。

    askの本文などの実例は写さない。元の記録に残っており、資材は検索や他インスタンスへの
    書き出しの対象になるため。
    """
    window = audit.window
    lines = [
        f"ワークフロー点検（{window.now_str} UTC、窓{window.days}日）の結果。"
        f"検出{len(audit.findings)}件、スキップ{len(audit.skipped)}件。"
        "末尾のJSONは次回の前回比の基準なので編集しない。",
        "",
        "## 検出",
    ]
    for finding, delta in audit.findings:
        shown = "前回の記録なし" if delta is None else f"前回比{delta:+d}"
        lines.append(f"- {finding.severity} {finding.key}: {finding.why}（{shown}）")
    if not audit.findings:
        lines.append("- なし")
    if audit.skipped:
        lines += ["", "## スキップ"]
        lines += [f"- {s['detector']}: {s['reason']}" for s in audit.skipped]
    snapshot = {
        "schema": _SNAPSHOT_SCHEMA,
        "days": window.days,
        "detectors": audit.ran,
        "values": audit.values,
        "misuse_args": sorted(set(audit.misuse_args)),
    }
    lines += ["", "## スナップショット", "```json", json.dumps(snapshot, ensure_ascii=False), "```"]
    return "\n".join(lines)


def _record(audit: _Audit, session_id: str | None) -> dict:
    """結果を資材に残し、前回より増えた検出だけをsignalに積む。

    前回の記録が無い検出器の結果は積まない。比べる相手が無いまま全件を「新規」として積むと、
    最初の1回で以前からあった問題が一斉に並ぶため、初回は基準を作るだけにする。
    """
    material = add_material(
        title=f"ワークフロー点検 {audit.window.now:%Y-%m-%d}",
        content=_build_material_content(audit),
        tags=[AUDIT_TAG],
        source="audit_workflow(record=True) によるサーバー側の集計",
        caller_session_id=session_id,
    )
    if "error" in material:
        return {"error": material["error"]}

    recorded: dict = {"material_id": material["material_id"], "signals": []}
    try:
        for finding, delta in audit.findings:
            if delta is None or delta <= 0:
                continue
            recorded["signals"].append(record_signal(
                SMELL_KIND,
                # 件数を含めない。含めると件数が変わるたびにdedupが効かず別の行になる。
                f"audit_workflow: {finding.key} が新規または悪化",
                source=SIGNAL_SOURCE,
                detail=finding.why,
                refs=[{"type": "material", "id": material["material_id"]}],
                context={
                    "detector": finding.detector, "key": finding.key, "severity": finding.severity,
                    "count": finding.count, "delta_vs_last": delta,
                },
                session_id=session_id,
            ))
    except sqlite3.Error as e:
        # 資材は保存済み。signalに積めなかったことを黙って落とさない。
        recorded["error"] = {"code": "DATABASE_ERROR", "message": str(e)}
    return recorded


def _invalid_parameter(message: str) -> dict:
    return {"error": {"code": "INVALID_PARAMETER", "message": message}}


def audit_workflow(
    days: int = DEFAULT_DAYS,
    detectors: list[str] | None = None,
    record: bool = False,
    session_id: str | None = None,
) -> dict:
    """ワークフローの点検を行い、検出結果を返す。

    Args:
        days: 窓の日数。stale_in_progressでは停滞とみなす日数
        detectors: 使う検出器の名前。Noneで全部
        record: Trueのとき結果を資材に残し、前回より増えた検出をsignalに積む
        session_id: 記録に残す呼び出し元セッション

    Returns:
        {"generated_at", "window", "findings", "skipped"}。record=Trueのとき
        "recorded"（{"material_id", "signals"}。保存に失敗したときは"error"）が加わる。
        失敗時: {"error": {"code": "INVALID_PARAMETER" | "DATABASE_ERROR", "message": str}}
    """
    if not 1 <= days <= MAX_DAYS:
        return _invalid_parameter(f"days must be between 1 and {MAX_DAYS}, got {days}")
    if detectors is not None and not detectors:
        return _invalid_parameter("detectors must not be empty")
    names = list(dict.fromkeys(detectors)) if detectors is not None else list(_DETECTORS)
    unknown = [n for n in names if n not in _DETECTORS]
    if unknown:
        return _invalid_parameter(f"unknown detectors: {unknown}. Must be one of {list(_DETECTORS)}")

    window = _Window(days=days, now=datetime.now(UTC).replace(microsecond=0))
    conn = get_connection()
    try:
        conn.execute("PRAGMA query_only = ON")
        audit = _run(conn, names, window)
    except sqlite3.Error as e:
        return {"error": {"code": "DATABASE_ERROR", "message": str(e)}}
    finally:
        conn.close()

    result: dict = {
        "generated_at": window.now_str,
        "window": {"days": days, "since": window.since_str, "until": window.now_str},
        "findings": [_finding_to_response(f, d) for f, d in audit.findings],
        "skipped": audit.skipped,
    }
    if record:
        result["recorded"] = _record(audit, session_id)
    return result
