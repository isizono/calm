"""HintService: 想起させたい意図を単一窓口に集約する

`get_hints(scope, target_id) -> list[Hint]` 統一API。
hintの種別と発火条件は仕様確定decisionに従う。

種別:
- recompose_bootstrap (immediate): tag scope, domain: namespaceのみ, decision累計 ≥ 30
- recompose_delta (immediate): tag scope, domain: namespaceのみ, pinned material以降の増分 ≥ 100
- logs_sparse (deferred): topic scope, log < 5 かつ decision > 0
- follow_up_after_decision (deferred): 直近turnでadd_decisions単独、他記録系なし
- record_missing (deferred): 一定turn記録系ツール未呼出
- direction_overflow (immediate): tag scope, domain: namespaceのみ,
  layer:direction decisionのactive件数 ≥ DIRECTION_OVERFLOW_THRESHOLD
- activity_cleanup (immediate): activity scope, activity固有のtagとは無関係な
  システム全体判定。pending/in_progress/shelved/snoozedのうち
  ACTIVITY_CLEANUP_STALE_DAYS日以上放置された件数 ≥ ACTIVITY_CLEANUP_COUNT_THRESHOLD
- notes_over_budget (immediate): tag scope, namespace不問（domain:に限らず素タグ等も対象）,
  tag notesの文字数がtag_serviceのラチェット天井（_TAG_NOTES_RATCHET_CEILING）を超過

tag scope由来のhint（recompose_bootstrap / recompose_delta / direction_overflow /
notes_over_budget、およびactivity scope経由で集約されるこれらのhint）は、対象タグが
archived（tags.archived_at IS NOT NULL）の場合は一切発火しない。activity_cleanupも
同様に、マーカーを置くactivity-managementタグがarchivedの場合は発火しない。

抑制:
- tag_notesに以下のハッシュタグマーカーがあれば該当hintをスキップ:
  #recompose-skipped, #recompose-bootstrap-skipped, #recompose-delta-skipped,
  #logs-sparse-ack, #direction-overflow-ack, #activity-cleanup-skipped,
  #notes-over-budget-ack
  (activity_cleanupの抑制マーカーはactivity-managementタグ(namespace無しの素タグ)
  のnotesに置く)
- 各マーカーは素の形（恒久抑制）に加えて `<marker>-until:YYYY-MM-DD` の形式
  （指定日当日まで有効な期限付き抑制）も受け付ける。不正な日付形式は無視される
  （フェイルオープン、抑制しない側に倒す）。判定は_is_marker_activeに集約する
- notes_over_budgetのみ例外で、素の形（恒久抑制）を認めない
  （`_is_marker_active(..., allow_permanent=False)`）。notesが長すぎる状態を
  恒久的に黙らせられるのは望ましくないため、超過が解消するまで発火し続ける
- recompose_bootstrap / recompose_delta / activity_cleanupはhintが実際に生成される
  都度、hint_cooldownsテーブル（tag_id, marker単位）へ当日日付を自動UPSERTする
  日次クールダウンを持つ（同日内の再発火を防ぐ）。tags.notes本文とは別の保存先
  に持つため、notes側のラチェット天井（migrations/0066、4000字）の影響を受けない。
  書き込みは_apply_cooldown_markerに集約する。get_hints_with_connに
  apply_cooldowns=Falseを渡した呼び出し側（check_in）は、返したhintのうち実際に
  届けたものだけをapply_hint_cooldowns_with_connで書く（届かなかったhintで
  当日の再発火を止めないため）。判定時はnotes本文の手書きマーカー
  （_is_marker_active）とhint_cooldownsテーブル（_is_auto_cooldown_active）の
  いずれかが有効ならtrue（OR条件）
- direction_overflow / notes_over_budgetはこの日次クールダウンの対象外
  （手動マーカーのみで抑制する）
- tags.notes本文に既に存在する自動マーカー（`<marker>-until:YYYY-MM-DD`）は
  hint_cooldownsへ移行しない。_is_marker_activeが従来どおりnotes本文も読むため、
  移行しなくても抑制は機能し続ける

severity値域: info | warn のみ (block不採用)

follow_up_after_decision / record_missing はevents.jsonl状態が必要なため
本moduleでは判定しない。Stop hookが既存ロジックで生成し、type名のみ統一する。

Edge cases (フェイルオープン):
- target_id不在/scope型不一致 → 空リスト
- DB失敗 → 空リスト + stderrログ
"""

import re
import sqlite3
import sys
from datetime import date
from typing import Any, Literal, TypedDict

from src.config import DIRECTION_OVERFLOW_THRESHOLD
from src.db import get_connection
from src.services.direction_service import count_direction_decisions
from src.services.tag_service import _TAG_NOTES_RATCHET_CEILING

# --- 型定義 ---

HintType = Literal[
    "recompose_bootstrap",
    "recompose_delta",
    "logs_sparse",
    "follow_up_after_decision",
    "record_missing",
    "direction_overflow",
    "activity_cleanup",
    "notes_over_budget",
]
Severity = Literal["info", "warn"]
DeliveryHint = Literal["immediate", "deferred"]
Scope = Literal["tag", "topic", "activity"]


class SuggestedAction(TypedDict, total=False):
    tool: str | None
    skill: str | None
    args_hint: dict[str, Any] | None
    natural_language: str


class Hint(TypedDict):
    type: HintType
    severity: Severity
    message: str
    suggested_action: SuggestedAction
    source: str
    delivery_hint: DeliveryHint


# --- 閾値 ---

RECOMPOSE_BOOTSTRAP_THRESHOLD = 30
RECOMPOSE_DELTA_THRESHOLD = 100
LOGS_SPARSE_LOG_THRESHOLD = 5
ACTIVITY_CLEANUP_STALE_DAYS = 7
ACTIVITY_CLEANUP_COUNT_THRESHOLD = 20


# --- 抑制マーカー ---

MARKER_RECOMPOSE_GENERIC = "#recompose-skipped"
MARKER_RECOMPOSE_BOOTSTRAP = "#recompose-bootstrap-skipped"
MARKER_RECOMPOSE_DELTA = "#recompose-delta-skipped"
MARKER_LOGS_SPARSE = "#logs-sparse-ack"
MARKER_DIRECTION_OVERFLOW = "#direction-overflow-ack"
MARKER_ACTIVITY_CLEANUP = "#activity-cleanup-skipped"
MARKER_NOTES_OVER_BUDGET = "#notes-over-budget-ack"

# マーカーは素の形（恒久抑制）に加えて `<marker>-until:YYYY-MM-DD`（期限付き抑制、
# 指定日当日まで有効）も受け付ける。判定は_is_marker_activeに集約する。
_DATED_MARKER_SUFFIX = "-until:"


def _dated_marker_pattern(marker: str) -> re.Pattern[str]:
    return re.compile(re.escape(marker) + re.escape(_DATED_MARKER_SUFFIX) + r"(\d{4}-\d{2}-\d{2})")


def _is_marker_active(notes: str, marker: str, allow_permanent: bool = True) -> bool:
    """notes内でmarkerが有効な抑制指示として存在するかを判定する。

    2形態をサポートする:
    - 素のmarker（例: "#recompose-skipped"）: 恒久抑制
    - 日付付き（例: "#recompose-skipped-until:2026-08-01"）: date.today() <= 指定日
      の間だけ抑制。不正な日付形式は無視する（フェイルオープン、抑制しない側に倒す）

    日付付きの出現は素のmarkerを部分文字列として含む（prefix関係）ため、日付付き
    パターンを先に検出して本文から除去してから素のmarker判定を行う。これを怠ると
    期限切れの日付付きマーカーが恒久マーカーとして誤って残り続けてしまう。
    日付の書き方が正規表現に合わない `<marker>-until:...` も同じ理由で除去する
    （不正な日付を恒久抑制として扱わない）。

    allow_permanent=Falseを渡すと素のmarkerによる恒久抑制を認めず、日付付きの
    期限付き抑制のみを判定する（notes_over_budgetのように、恒久的な抑制を許すべき
    でないhint向け）。
    """
    pattern = _dated_marker_pattern(marker)
    for date_str in pattern.findall(notes):
        try:
            until = date.fromisoformat(date_str)
        except ValueError:
            continue
        if date.today() <= until:
            return True
    if not allow_permanent:
        return False
    remainder = re.sub(re.escape(marker) + re.escape(_DATED_MARKER_SUFFIX) + r"\S*", "", notes)
    return marker in remainder


def _is_auto_cooldown_active(conn: sqlite3.Connection, tag_id: int, marker: str) -> bool:
    """hint_cooldownsテーブルに記録された自動クールダウンが有効かを判定する。

    date.today() <= until_date の間だけ抑制する。行が存在しない、または
    until_dateが不正な日付形式の場合は非アクティブ（フェイルオープン）とする。
    """
    row = conn.execute(
        "SELECT until_date FROM hint_cooldowns WHERE tag_id = ? AND marker = ?",
        (tag_id, marker),
    ).fetchone()
    if row is None:
        return False
    try:
        until = date.fromisoformat(row["until_date"])
    except ValueError:
        return False
    return date.today() <= until


def _apply_cooldown_marker(conn: sqlite3.Connection, tag_id: int, marker: str) -> None:
    """hint発火に伴い、対象tagのhint_cooldownsへ当日日付の日次クールダウンを
    UPSERTする。

    conn共有版の規約に従い、commitは呼び出し元に委ねる（本関数はcommitしない）。
    呼び出し元は本関数を呼ぶ前に対象markerが非アクティブであることを確認済みの
    ため、既存行があっても常にtoday基準へ上書きしてよい。

    書き込み失敗（想定外のDBエラー）はbest-effortとして握りつぶす。マーカー
    永続化の失敗によって、既に計算済みのhint（このtag分・集約元の他tag分を
    問わず）を呼び出し元で失わせないため。
    """
    try:
        conn.execute(
            """
            INSERT INTO hint_cooldowns (tag_id, marker, until_date)
            VALUES (?, ?, ?)
            ON CONFLICT(tag_id, marker) DO UPDATE SET
                until_date = excluded.until_date,
                updated_at = CURRENT_TIMESTAMP
            """,
            (tag_id, marker, date.today().isoformat()),
        )
    except sqlite3.Error as e:
        print(
            f"hint_service: cooldown write failed for tag {tag_id}: {e}",
            file=sys.stderr,
        )


# --- 文言 ---

HINT_LOGS_SPARSE_MESSAGE = (
    "このトピックはdecisionsに対してlogsが少ないです。"
    "議論の経緯をadd_logsで記録してください。"
    "決定事項だけでは、なぜその結論に至ったかが将来のセッションで失われます。"
    f"今は都合が悪い場合、対象topicのdomain:タグのnotesに"
    f"「{MARKER_LOGS_SPARSE}-until:YYYY-MM-DD」（任意の未来日）を追記すると、"
    f"その日まで一時的に黙らせられます。恒久的に不要なら日付なしの"
    f"「{MARKER_LOGS_SPARSE}」を追記してください。"
)


def _autotrigger_guard(skill_name: str) -> str:
    """指定skillの自発実行を抑止する定型文を生成する。

    hintを受け取ったセッション自身がユーザーの明示的な要求なしにskillを実行
    しないよう指示しつつ、別セッションでの実施は妨げない。自発実行を抑止したい
    skillごとにこの関数から定数を導出することで、文面の重複と drift を防ぐ。
    """
    return (
        "別セッションで実施することをおすすめする旨をユーザーに伝えてください。"
        "ユーザーがこのセッションでの実施を明示的に求めない限り、"
        f"このセッションで{skill_name} skillを自発的に実行してはいけません。"
    )


RECOMPOSE_AUTOTRIGGER_GUARD = _autotrigger_guard("recompose-context")


def _recompose_bootstrap_message(tag_name: str, total_count: int) -> str:
    return (
        f"tag「{tag_name}」にdecisionが{total_count}件蓄積していますが、"
        f"統合material（recomposed material）がありません。"
        f"recompose-context skillでの初回整理をユーザーに提案してください。"
        f"{RECOMPOSE_AUTOTRIGGER_GUARD}"
        f"今は都合が悪い場合、tag notesに"
        f"「{MARKER_RECOMPOSE_BOOTSTRAP}-until:YYYY-MM-DD」（任意の未来日）を"
        f"追記すると、その日まで一時的に黙らせられます。恒久的に不要なら日付なしの"
        f"「{MARKER_RECOMPOSE_BOOTSTRAP}」を追記してください。"
    )


def _recompose_delta_message(tag_name: str, delta_count: int) -> str:
    return (
        f"tag「{tag_name}」はrecomposed materialの最終更新以降にdecisionが"
        f"{delta_count}件増えています。recompose-context skillでのメンテを"
        f"ユーザーに提案してください。"
        f"{RECOMPOSE_AUTOTRIGGER_GUARD}"
        f"今は都合が悪い場合、tag notesに"
        f"「{MARKER_RECOMPOSE_DELTA}-until:YYYY-MM-DD」（任意の未来日）を"
        f"追記すると、その日まで一時的に黙らせられます。恒久的に不要なら日付なしの"
        f"「{MARKER_RECOMPOSE_DELTA}」を追記してください。"
    )


def _notes_over_budget_message(tag_name: str, length: int) -> str:
    return (
        f"tag「{tag_name}」のnotesが{length}字あり、推奨の目安"
        f"（{_TAG_NOTES_RATCHET_CEILING}字）を超えています。notesが長すぎる状態は"
        f"望ましくないため、超過が解消するまで恒久的に黙らせることはできません。"
        f"demote_tag_notesで該当セクションを資材へ退避し、notesを縮めることを"
        f"ユーザーに提案してください。"
    )


def _direction_overflow_message(tag_name: str, count: int) -> str:
    return (
        f"tag「{tag_name}」の有効な方向性decision（layer:direction）が{count}件"
        f"あります。方向性decisionは少数に保つ運用のため、統合・supersede整理をユーザーに提案してください。"
        f"今は都合が悪い場合、tag notesに"
        f"「{MARKER_DIRECTION_OVERFLOW}-until:YYYY-MM-DD」（任意の未来日）を"
        f"追記すると、その日まで一時的に黙らせられます。恒久的に不要なら日付なしの"
        f"「{MARKER_DIRECTION_OVERFLOW}」を追記してください。"
    )


def _activity_cleanup_message(count: int) -> str:
    return (
        f"放置されているアクティビティが{count}件あります。"
        f"recompose-context skillの全体モード（--all）での棚卸しをユーザーに"
        f"提案してください。"
        f"{RECOMPOSE_AUTOTRIGGER_GUARD}"
        f"今は都合が悪い場合、activity-managementタグのnotesに"
        f"「{MARKER_ACTIVITY_CLEANUP}-until:YYYY-MM-DD」（任意の未来日）を"
        f"追記すると、その日まで一時的に黙らせられます。恒久的に不要なら日付なしの"
        f"「{MARKER_ACTIVITY_CLEANUP}」を追記してください。"
    )


# --- 公開API ---


def get_hints(scope: Scope, target_id: int) -> list[Hint]:
    """指定scope/target_idに該当するhintを返す。

    本関数は自前のconnを所有するため、クールダウンマーカー書き込みのcommitは
    ここで行う（conn共有版のget_hints_with_connはcommitしない）。
    """
    try:
        conn = get_connection()
        try:
            hints = get_hints_with_conn(conn, scope, target_id)
            conn.commit()
            return hints
        finally:
            conn.close()
    except Exception as e:
        print(f"hint_service.get_hints error: {e}", file=sys.stderr)
        return []


def get_hints_with_conn(
    conn: sqlite3.Connection, scope: Scope, target_id: int, apply_cooldowns: bool = True,
) -> list[Hint]:
    """conn共有版。サービス間呼び出し用。

    apply_cooldowns=Falseなら日次クールダウンを書かない。返したhintのうち実際に届けた
    ものだけをapply_hint_cooldowns_with_connで書く呼び出し側（check_in）向け。
    """
    if scope == "tag":
        return _get_hints_for_tag(conn, target_id, apply_cooldowns)
    if scope == "topic":
        return _get_hints_for_topic(conn, target_id)
    if scope == "activity":
        return _get_hints_for_activity(conn, target_id, apply_cooldowns)
    return []


# 日次クールダウンを持つhintの種別と、そのクールダウンのマーカー
_COOLDOWN_MARKER_BY_TYPE: dict[str, str] = {
    "recompose_bootstrap": MARKER_RECOMPOSE_BOOTSTRAP,
    "recompose_delta": MARKER_RECOMPOSE_DELTA,
    "activity_cleanup": MARKER_ACTIVITY_CLEANUP,
}


def apply_hint_cooldowns_with_conn(conn: sqlite3.Connection, hints: list[Hint]) -> None:
    """get_hints_with_conn(apply_cooldowns=False)が返したhintのうち、渡したものの
    日次クールダウンを書く。commitは呼び出し元に委ねる。

    クールダウンを持つhintのsourceは「<type>:tag:<tag_id>」の形で、対象のtag_idを持つ。
    """
    for hint in hints:
        marker = _COOLDOWN_MARKER_BY_TYPE.get(hint["type"])
        if marker is None:
            continue
        _, _, tag_id = hint["source"].rpartition(":tag:")
        if tag_id.isdigit():
            _apply_cooldown_marker(conn, int(tag_id), marker)


# --- scope=tag ---


def _get_hints_for_tag(conn: sqlite3.Connection, tag_id: int, apply_cooldowns: bool = True) -> list[Hint]:
    """tagに対するrecompose_bootstrap/recompose_delta/direction_overflow/notes_over_budget判定。

    recompose_bootstrap/recompose_delta/direction_overflowはdomain: namespaceに限定する。
    notes_over_budgetはnamespace不問（素タグ等も対象。天井超過は所属namespaceを
    問わず気づかれるべきであるため）。archived済み（archived_at IS NOT NULL）
    のタグは判定自体を行わず空リストを返す。
    """
    tag_row = conn.execute(
        "SELECT id, namespace, name, notes, archived_at FROM tags WHERE id = ?",
        (tag_id,),
    ).fetchone()
    if tag_row is None:
        return []
    if tag_row["archived_at"] is not None:
        return []

    notes = tag_row["notes"] or ""
    tag_name = f"{tag_row['namespace']}:{tag_row['name']}" if tag_row["namespace"] else tag_row["name"]
    hints: list[Hint] = []

    if tag_row["namespace"] == "domain":
        base_time = _get_pinned_material_max_time(conn, tag_id)
        if base_time is not None:
            if not (_is_marker_active(notes, MARKER_RECOMPOSE_GENERIC)
                    or _is_marker_active(notes, MARKER_RECOMPOSE_DELTA)
                    or _is_auto_cooldown_active(conn, tag_id, MARKER_RECOMPOSE_DELTA)):
                delta = _count_tag_scope_decisions(conn, tag_id, after=base_time)
                if delta >= RECOMPOSE_DELTA_THRESHOLD:
                    hints.append({
                        "type": "recompose_delta",
                        "severity": "info",
                        "message": _recompose_delta_message(tag_name, delta),
                        "suggested_action": {
                            "skill": "recompose-context",
                            "args_hint": {"tag": tag_name},
                            "natural_language": (
                                f"tag「{tag_name}」のrecompose-context skillでメンテを提案する"
                            ),
                        },
                        "source": f"recompose_delta:tag:{tag_id}",
                        "delivery_hint": "immediate",
                    })
                    if apply_cooldowns:
                        _apply_cooldown_marker(conn, tag_id, MARKER_RECOMPOSE_DELTA)
        else:
            if not (_is_marker_active(notes, MARKER_RECOMPOSE_GENERIC)
                    or _is_marker_active(notes, MARKER_RECOMPOSE_BOOTSTRAP)
                    or _is_auto_cooldown_active(conn, tag_id, MARKER_RECOMPOSE_BOOTSTRAP)):
                total = _count_tag_scope_decisions(conn, tag_id)
                if total >= RECOMPOSE_BOOTSTRAP_THRESHOLD:
                    hints.append({
                        "type": "recompose_bootstrap",
                        "severity": "info",
                        "message": _recompose_bootstrap_message(tag_name, total),
                        "suggested_action": {
                            "skill": "recompose-context",
                            "args_hint": {"tag": tag_name},
                            "natural_language": (
                                f"tag「{tag_name}」の初回統合をrecompose-context skillで提案する"
                            ),
                        },
                        "source": f"recompose_bootstrap:tag:{tag_id}",
                        "delivery_hint": "immediate",
                    })
                    if apply_cooldowns:
                        _apply_cooldown_marker(conn, tag_id, MARKER_RECOMPOSE_BOOTSTRAP)

        if not _is_marker_active(notes, MARKER_DIRECTION_OVERFLOW):
            direction_count = count_direction_decisions(conn, domain_tag_ids=[tag_id])
            if direction_count >= DIRECTION_OVERFLOW_THRESHOLD:
                hints.append({
                    "type": "direction_overflow",
                    "severity": "info",
                    "message": _direction_overflow_message(tag_name, direction_count),
                    "suggested_action": {
                        "natural_language": (
                            f"tag「{tag_name}」の方向性decisionの統合・supersede整理を"
                            "ユーザーに提案する"
                        ),
                    },
                    "source": f"direction_overflow:tag:{tag_id}",
                    "delivery_hint": "immediate",
                })

    if not _is_marker_active(notes, MARKER_NOTES_OVER_BUDGET, allow_permanent=False):
        if len(notes) > _TAG_NOTES_RATCHET_CEILING:
            hints.append({
                "type": "notes_over_budget",
                "severity": "info",
                "message": _notes_over_budget_message(tag_name, len(notes)),
                "suggested_action": {
                    "tool": "demote_tag_notes",
                    "args_hint": {"tag": tag_name},
                    "natural_language": (
                        f"tag「{tag_name}」のnotesをdemote_tag_notesで資材へ退避し、"
                        "縮めることをユーザーに提案する"
                    ),
                },
                "source": f"notes_over_budget:tag:{tag_id}",
                "delivery_hint": "immediate",
            })

    return hints


def _get_pinned_material_max_time(
    conn: sqlite3.Connection, tag_id: int
) -> str | None:
    """tagにpinされたmaterialの最終更新時刻T (複数あればmax)。取り下げたmaterialは数えない。"""
    # MAX() は集約関数なのでマッチ行ゼロでも1行 (t=NULL) を返す。
    # よって row[\"t\"] が None の場合がpin不在を表す。
    row = conn.execute(
        """
        SELECT MAX(COALESCE(m.updated_at, m.created_at)) AS t
        FROM pins p
        JOIN materials m ON m.id = p.target_id
        WHERE p.source_type = 'tag' AND p.source_id = ?
          AND p.target_type = 'material'
          AND m.retracted_at IS NULL
        """,
        (tag_id,),
    ).fetchone()
    return row["t"] if row else None


def _count_tag_scope_decisions(
    conn: sqlite3.Connection, tag_id: int, after: str | None = None
) -> int:
    """tagスコープのdecision件数 (retracted除外)。

    tagスコープは decision_tags 直付け OR relations.belongs_to 経由で
    親 topic の topic_tags 継承の和。
    """
    sql = """
        SELECT COUNT(*) FROM decisions d
        WHERE d.retracted_at IS NULL
          AND (
            EXISTS (
                SELECT 1 FROM decision_tags dt
                WHERE dt.decision_id = d.id AND dt.tag_id = ?
            )
            OR EXISTS (
                SELECT 1 FROM relations r
                JOIN topic_tags tt ON tt.topic_id = r.target_id
                WHERE r.source_type = 'decision' AND r.source_id = d.id
                  AND r.target_type = 'topic'
                  AND r.relation_type = 'belongs_to'
                  AND tt.tag_id = ?
            )
          )
    """
    params: list = [tag_id, tag_id]
    if after is not None:
        sql += " AND d.created_at > ?"
        params.append(after)
    row = conn.execute(sql, tuple(params)).fetchone()
    return row[0] if row else 0


# --- scope=topic ---


def _get_hints_for_topic(conn: sqlite3.Connection, topic_id: int) -> list[Hint]:
    """topicに対するlogs_sparse判定 (素朴閾値: log<5 かつ decision>0)。"""
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt FROM decisions d
        JOIN relations r
          ON r.source_type = 'decision' AND r.source_id = d.id
         AND r.target_type = 'topic'
         AND r.relation_type = 'belongs_to'
         AND r.target_id = ?
        WHERE d.retracted_at IS NULL
        """,
        (topic_id,),
    ).fetchone()
    decision_count = row["cnt"] if row else 0
    if decision_count == 0:
        return []

    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt FROM discussion_logs dl
        JOIN relations r
          ON r.source_type = 'log' AND r.source_id = dl.id
         AND r.target_type = 'topic'
         AND r.relation_type = 'belongs_to'
         AND r.target_id = ?
        WHERE dl.retracted_at IS NULL
        """,
        (topic_id,),
    ).fetchone()
    log_count = row["cnt"] if row else 0
    if log_count >= LOGS_SPARSE_LOG_THRESHOLD:
        return []

    for notes in _get_topic_domain_tag_notes(conn, topic_id):
        if _is_marker_active(notes, MARKER_LOGS_SPARSE):
            return []

    return [{
        "type": "logs_sparse",
        "severity": "info",
        "message": HINT_LOGS_SPARSE_MESSAGE,
        "suggested_action": {
            "tool": "add_logs",
            "args_hint": {"topic_id": topic_id},
            "natural_language": "議論の経緯をadd_logsで記録するようユーザーに提案する",
        },
        "source": f"logs_sparse:topic:{topic_id}",
        "delivery_hint": "deferred",
    }]


def _get_topic_domain_tag_notes(
    conn: sqlite3.Connection, topic_id: int
) -> list[str]:
    """topicに紐づくdomain:タグのnotesを返す。

    抑制マーカーはdomain:タグの notes に書く設計。よって同じdomain:タグを持つ
    別topicにも suppress が波及することは仕様で、軽量記述を優先した結果である
    (トピック単位の抑制は意図的にサポートしない)。
    """
    rows = conn.execute(
        """
        SELECT t.notes FROM tags t
        JOIN topic_tags tt ON tt.tag_id = t.id
        WHERE tt.topic_id = ? AND t.namespace = 'domain' AND t.notes IS NOT NULL
        """,
        (topic_id,),
    ).fetchall()
    return [r["notes"] for r in rows]


# --- activity_cleanup (システム全体の放置件数判定) ---


def _count_stale_activities(conn: sqlite3.Connection) -> int:
    """active(pending/in_progress)+shelved+snoozedのうち、
    MAX(updated_at, COALESCE(last_heartbeat_at, '')) が
    ACTIVITY_CLEANUP_STALE_DAYS日を超えて更新されていない件数を返す。

    completedのactivityは母集団から除外する。
    CALMが自動で棚上げ（closed_by='auto'）し、その後だれも戻していないshelvedも
    除外する。人が手で棚上げすると閉じた記録は消えるため（update_activity）、
    手で棚上げしたものは従来どおり数える。
    last_heartbeat_atがNULLの行はCOALESCEで''に正規化する。これを外すと
    MAX()の結果がNULLになり、当該行が誤ってカウントから漏れる。
    """
    cursor = conn.execute(
        """
        SELECT COUNT(*) FROM activities a
        WHERE a.status IN ('pending', 'in_progress', 'shelved', 'snoozed')
          AND NOT (a.status = 'shelved' AND COALESCE(a.closed_by, '') = 'auto')
          AND MAX(a.updated_at, COALESCE(a.last_heartbeat_at, ''))
              < datetime('now', '-' || ? || ' days')
        """,
        (ACTIVITY_CLEANUP_STALE_DAYS,),
    )
    return cursor.fetchone()[0]


def _get_tag_id_and_notes(conn: sqlite3.Connection, tag_name: str) -> tuple[int | None, str]:
    """素タグ(namespace='')のtag_nameからtag_idとnotesを引く。

    tagsはUNIQUE(namespace, name)であり、nameだけでは一意でない。
    activity-managementはnamespace無しの素タグとして運用する決定に基づき、
    namespace=''に絞って検索する。これにより、将来同名の`domain:activity-management`
    のような別namespaceのタグが作られても、本ヘルパーの解決結果には影響しない。
    既存に同等のヘルパーが無いため新設する。見つからなければ(None, "")を返す
    (タグ未作成、またはarchived済みの場合はhint判定自体を静かにスキップする)。
    """
    row = conn.execute(
        "SELECT id, notes FROM tags WHERE name = ? AND namespace = '' AND archived_at IS NULL",
        (tag_name,),
    ).fetchone()
    if row is None:
        return None, ""
    return row["id"], row["notes"] or ""


def _get_activity_cleanup_hint(conn: sqlite3.Connection, apply_cooldowns: bool = True) -> Hint | None:
    """放置activityの件数がACTIVITY_CLEANUP_COUNT_THRESHOLD以上のとき、
    recompose-context skillの全体モードでの棚卸しを促すhintを返す。

    抑制マーカーはactivity-managementタグのnotesに置く。判定順序は
    recompose_bootstrap/deltaと同じ(マーカーチェック→件数計算→hint組み立て
    →クールダウン書き込み)。activity-managementタグが未作成、またはarchived済み
    の場合は判定不能としてNoneを返す(恒久沈黙ではない)。
    """
    tag_id, notes = _get_tag_id_and_notes(conn, "activity-management")
    if tag_id is None:
        return None
    if _is_marker_active(notes, MARKER_ACTIVITY_CLEANUP) or _is_auto_cooldown_active(
        conn, tag_id, MARKER_ACTIVITY_CLEANUP
    ):
        return None
    count = _count_stale_activities(conn)
    if count < ACTIVITY_CLEANUP_COUNT_THRESHOLD:
        return None
    if apply_cooldowns:
        _apply_cooldown_marker(conn, tag_id, MARKER_ACTIVITY_CLEANUP)
    return {
        "type": "activity_cleanup",
        "severity": "info",
        "message": _activity_cleanup_message(count),
        "suggested_action": {
            "skill": "recompose-context",
            "natural_language": "recompose-context skillの全体モード（--all）での棚卸しをユーザーに提案する",
        },
        "source": f"activity_cleanup:tag:{tag_id}",
        "delivery_hint": "immediate",
    }


# --- scope=activity ---


def _get_hints_for_activity(
    conn: sqlite3.Connection, activity_id: int, apply_cooldowns: bool = True
) -> list[Hint]:
    """activityに紐づく全tagを展開して_get_hints_for_tag判定を集約し、
    activity固有のtagとは独立したactivity_cleanup(システム全体の放置件数判定)
    も追加する。

    domain:namespace限定のrecompose系hintと、namespace不問のnotes_over_budgetの
    両方を同じループで拾うため、namespaceで絞らず全tagを対象にする
    （namespace限定は_get_hints_for_tag側の判定に委ねる）。
    """
    rows = conn.execute(
        """
        SELECT t.id FROM tags t
        JOIN activity_tags at ON at.tag_id = t.id
        WHERE at.activity_id = ?
        """,
        (activity_id,),
    ).fetchall()
    hints: list[Hint] = []
    seen_sources: set[str] = set()
    for r in rows:
        for hint in _get_hints_for_tag(conn, r["id"], apply_cooldowns):
            if hint["source"] not in seen_sources:
                seen_sources.add(hint["source"])
                hints.append(hint)

    # activity_cleanupはこのactivity固有のtagとは無関係なグローバル判定のため、
    # domain:tag展開ループとは独立して1回だけ呼び出す。
    cleanup_hint = _get_activity_cleanup_hint(conn, apply_cooldowns)
    if cleanup_hint is not None:
        hints.append(cleanup_hint)

    return hints
