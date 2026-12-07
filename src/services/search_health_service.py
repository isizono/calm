"""search_telemetry の直近記録から検索品質の劣化を検知する。

ベクトル検索が利用不可でキーワード検索のみへ縮退した状態、クエリ拡張が
発火しない状態は、どちらもsearch()の戻り値には現れず、後からsearch_telemetry
を手で集計しないと気づけない。本モジュールはSessionStart起動時にその集計を
代わりに行い、閾値超過時のみ結果を返す。

あわせて全文索引の不整合のうち安く数えられる2種（search_index に対応行の無い FTS5 の
行、取り下げ済みなのに search_index に残っている行）を数える。どちらも検索の戻り値には
現れにくく、数えないと誰も気づけない。数えられない壊れ方もある
（count_search_index_inconsistencies の docstring 参照）ので、0件は整合の保証ではない。
索引の照合は全文索引を全件走査するので、SessionStart ごとには行わない。スナップショットと
同じ間隔（SNAPSHOT_INTERVAL_HOURS）で1回にし、前回の結果を DB と同じ階層の状態ファイルに
残す（search_index_check_due）。前回不整合があったときは、直ったかを見るため毎回照合する。

DBの行数急減検知（backup_service.health_check/should_take_snapshot）と同じ
運用（呼び出し元が閾値超過時のみ注意を表示する、通常時は空扱い）に揃える。
"""
from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from src.services.citations_pure import TYPE_TO_TABLE, TYPES_WITH_RETRACT


@dataclass
class SearchHealthResult:
    """check_search_health() の結果。

    degraded_ratio/qe_fired_ratio は対応するサンプル数がmin_sample未満のとき
    None（評価不能、異常判定もFalse固定）になる。qe_sample_count/qe_fired_countは
    degraded=Trueの行を含まない（理由はcheck_search_health内のコメント参照）。
    """
    is_healthy: bool = True
    warnings: list[str] = field(default_factory=list)
    degraded_sample_count: int = 0
    degraded_count: int = 0
    degraded_ratio: float | None = None
    degraded_unhealthy: bool = False
    qe_sample_count: int = 0
    qe_fired_count: int = 0
    qe_fired_ratio: float | None = None
    qe_unhealthy: bool = False
    fts_orphan_count: int = 0
    retracted_indexed_count: int = 0
    retracted_indexed_refs: list[str] = field(default_factory=list)
    index_unhealthy: bool = False
    index_checked: bool = False


def count_search_index_inconsistencies(conn: sqlite3.Connection) -> tuple[int, int]:
    """全文索引の不整合を数える。

    Returns:
        (fts_orphan_count, retracted_indexed_count)
        fts_orphan_count: search_index_fts にあって search_index に対応行の無い行の数
        retracted_indexed_count: 取り下げ済みの記録なのに search_index に残っている行の数
    表が無いとき（古いスキーマ）は (0, 0)。

    数えられないもの: contentless FTS5 の全件走査は行の長さ表（docsize）にある rowid しか
    返さず、語の中身も読めない。そのため、(1) 孤立行の rowid を後から search_index の
    別の記録が使った行（2つの記録の語が1つの rowid に混ざる）は対応行ありに見え、
    (2) 挿入時と違う値で 'delete' された行の残り（docsize は消え、語だけが残る）は
    走査に現れない。どちらも見つけられず、索引の全量作り直し
    （rebuild_search_index_fts_with_conn）でしか消せない。
    """
    try:
        fts_orphan = conn.execute(
            "SELECT COUNT(*) FROM search_index_fts f "
            "WHERE NOT EXISTS (SELECT 1 FROM search_index s WHERE s.id = f.rowid)"
        ).fetchone()[0]
        retracted = 0
        for etype in sorted(TYPES_WITH_RETRACT):
            table = TYPE_TO_TABLE[etype]
            retracted += conn.execute(
                f"SELECT COUNT(*) FROM search_index s JOIN {table} e ON e.id = s.source_id "
                "WHERE s.source_type = ? AND e.retracted_at IS NOT NULL",
                (etype,),
            ).fetchone()[0]
    except sqlite3.OperationalError:
        return 0, 0
    return fts_orphan, retracted


# search_index の各行を元の表の現在値から FTS5 に入れ直す SELECT。式は各 INSERT トリガーと
# 同じ（decision は FTS の title に本文、body に理由）。元の行が無い search_index の行は入れない
# （title/body が NULL の行を作らない）。手順は migration 0072・0097 と同じ。
_REBUILD_FTS_SELECT = """
SELECT
  si.id,
  CASE si.source_type
    WHEN 'decision' THEN d.decision
    WHEN 'log' THEN l.title
    WHEN 'material' THEN m.title
    WHEN 'topic' THEN t.title
    WHEN 'activity' THEN a.title
  END,
  CASE si.source_type
    WHEN 'decision' THEN d.reason
    WHEN 'log' THEN l.content
    WHEN 'material' THEN m.content
    WHEN 'topic' THEN t.description
    WHEN 'activity' THEN a.description
  END
FROM search_index si
LEFT JOIN decisions d ON si.source_type = 'decision' AND si.source_id = d.id
LEFT JOIN discussion_logs l ON si.source_type = 'log' AND si.source_id = l.id
LEFT JOIN materials m ON si.source_type = 'material' AND si.source_id = m.id
LEFT JOIN discussion_topics t ON si.source_type = 'topic' AND si.source_id = t.id
LEFT JOIN activities a ON si.source_type = 'activity' AND si.source_id = a.id
WHERE COALESCE(d.id, l.id, m.id, t.id, a.id) IS NOT NULL
"""


def purge_retracted_from_search_index_with_conn(conn: sqlite3.Connection) -> int:
    """取り下げ済みなのに search_index に残っている行を、vec_index の行ごと消し、消した数を返す。

    retract が索引から物理削除するようになる前に取り下げた記録の残り。検索は取り下げを
    索引から消えていることで除いているので、残った行は取り下げ済みの記録として検索結果に
    出てしまう。FTS5 の行はここでは消さない（contentless FTS5 の削除には挿入時の値が要り、
    古い行では合う保証が無い）ので、同じトランザクションで続けて
    rebuild_search_index_fts_with_conn を呼んで全量で作り直す。commit は呼び出し側。
    vec_index の表が無い DB では search_index の行だけを消す。vec_index があるのに接続が
    sqlite-vec を読み込んでいないときは、ベクトルだけが残らないよう何も消さずに RuntimeError を出す。
    """
    ids: list[int] = []
    for etype in sorted(TYPES_WITH_RETRACT):
        table = TYPE_TO_TABLE[etype]
        ids.extend(
            r[0]
            for r in conn.execute(
                f"SELECT s.id FROM search_index s JOIN {table} e ON e.id = s.source_id "
                "WHERE s.source_type = ? AND e.retracted_at IS NOT NULL",
                (etype,),
            )
        )
    if not ids:
        return 0
    has_vec = (
        conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'vec_index'").fetchone() is not None
    )
    if has_vec:
        try:
            conn.execute("SELECT vec_version()")
        except sqlite3.OperationalError as e:
            raise RuntimeError("vec_index の行を消すには sqlite-vec を読み込んだ接続が要る") from e
    for search_index_id in ids:
        if has_vec:
            conn.execute("DELETE FROM vec_index WHERE rowid = ?", (search_index_id,))
        conn.execute("DELETE FROM search_index WHERE id = ?", (search_index_id,))
    return len(ids)


def rebuild_search_index_fts_with_conn(conn: sqlite3.Connection) -> int:
    """search_index_fts を全量で作り直し、入れ直した行数を返す。commit は呼び出し側。

    contentless FTS5 は 'rebuild' が使えないので 'delete-all' で全消去し、search_index の
    各行を元の表の現在値から入れ直す。search_index に対応行の無い孤立行や、rowid の衝突・
    削除値の食い違いで語が混ざった行もこれで消える。取り下げ済みなのに search_index に
    残る行はここでは消さない（vec_index と一緒に消すため、先に
    purge_retracted_from_search_index_with_conn を呼ぶ）。
    保守スクリプト scripts/rebuild_search_index_fts.py から呼ぶ。
    """
    conn.execute("INSERT INTO search_index_fts(search_index_fts) VALUES('delete-all')")
    cur = conn.execute("INSERT INTO search_index_fts (rowid, title, body)" + _REBUILD_FTS_SELECT)
    return cur.rowcount


SEARCH_INDEX_CHECK_STATE_FILENAME = "search_index_check.json"


def search_index_check_state_path(db_path: str) -> Path:
    """索引の照合の前回結果を置く状態ファイルのパス（DB と同じ階層。スナップショットと同じ置き方）。"""
    return Path(db_path).parent / SEARCH_INDEX_CHECK_STATE_FILENAME


def search_index_check_due(
    state_path: Path,
    *,
    now: datetime | None = None,
    interval_hours: int | None = None,
) -> bool:
    """全文索引の照合（count_search_index_inconsistencies）を今回行うべきならTrue。

    前回の照合から interval_hours（既定は SNAPSHOT_INTERVAL_HOURS）経っていない、かつ前回
    不整合が0件だったときだけ False。状態ファイルが無い・読めない・時刻が先にあるときと、
    前回不整合があったとき（直ったかを毎回見る）は True。
    """
    from src.config import SNAPSHOT_INTERVAL_HOURS

    interval_hours = SNAPSHOT_INTERVAL_HOURS if interval_hours is None else interval_hours
    now = datetime.now(UTC) if now is None else now
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        checked_at = datetime.fromisoformat(state["checked_at"])
        clean = state["fts_orphan"] == 0 and state["retracted_indexed"] == 0
    except (OSError, ValueError, TypeError, KeyError):
        return True
    if checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=UTC)
    elapsed = now - checked_at
    if not clean or elapsed < timedelta(0):
        return True
    return elapsed >= timedelta(hours=interval_hours)


def record_search_index_check(
    state_path: Path,
    fts_orphan: int,
    retracted_indexed: int,
    *,
    now: datetime | None = None,
) -> None:
    """照合の結果を状態ファイルに残す。書けなくても例外にしない（次回また照合するだけ）。"""
    now = datetime.now(UTC) if now is None else now
    payload = {"checked_at": now.isoformat(), "fts_orphan": fts_orphan, "retracted_indexed": retracted_indexed}
    tmp = state_path.with_name(state_path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, state_path)
    except OSError:
        tmp.unlink(missing_ok=True)


_RETRACTED_INDEXED_REF_LIMIT = 3


def list_retracted_indexed_refs(conn: sqlite3.Connection, limit: int = _RETRACTED_INDEXED_REF_LIMIT) -> list[str]:
    """取り下げ済みなのに search_index に残っている記録を「種別 id」の形で最大limit件返す。

    健全性チェックの注意に、どの記録が残っているかを添えるために使う。
    """
    refs: list[str] = []
    try:
        for etype in sorted(TYPES_WITH_RETRACT):
            if len(refs) >= limit:
                break
            table = TYPE_TO_TABLE[etype]
            rows = conn.execute(
                f"SELECT e.id FROM search_index s JOIN {table} e ON e.id = s.source_id "
                "WHERE s.source_type = ? AND e.retracted_at IS NOT NULL ORDER BY e.id LIMIT ?",
                (etype, limit - len(refs)),
            ).fetchall()
            refs.extend(f"{etype} {r[0]}" for r in rows)
    except sqlite3.OperationalError:
        return []
    return refs


def _usable_diagnostics(raw: str | None) -> dict | None:
    """diagnostics_json列の1行をparseし、degraded/qe_expansionsキーが揃っているものだけ返す。

    両キーが揃わない行（旧スキーマ・想定外の壊れたJSON）は判定材料に混ぜず
    サンプルから除外する（どちらの比率も歪めない安全側の判断）。
    """
    if not raw:
        return None
    try:
        diag = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(diag, dict):
        return None
    if "degraded" not in diag or "qe_expansions" not in diag:
        return None
    return diag


def check_search_health(
    conn: sqlite3.Connection,
    *,
    window_days: int | None = None,
    max_sample: int | None = None,
    min_sample: int | None = None,
    degraded_threshold: float | None = None,
    qe_fire_floor: float | None = None,
    check_index: bool = True,
) -> SearchHealthResult:
    """直近search_telemetryのdiagnostics_jsonから縮退率・クエリ拡張発火率を集計し、
    全文索引の不整合を数える（count_search_index_inconsistencies）。

    check_index=False のときは索引を照合しない（全件走査を省く。index_checked=False で返る）。

    window_days以内かつ最大max_sample件（timestamp降順）を対象にする。
    各比率はサンプル数がmin_sample未満のときは評価せず常に健全扱いにする
    （誤検知を避けるための安全側の下限）。省略した引数はsrc.configの既定値を使う。
    """
    from src import config

    window_days = config.SEARCH_HEALTH_WINDOW_DAYS if window_days is None else window_days
    max_sample = config.SEARCH_HEALTH_MAX_SAMPLE if max_sample is None else max_sample
    min_sample = config.SEARCH_HEALTH_MIN_SAMPLE if min_sample is None else min_sample
    degraded_threshold = (
        config.SEARCH_HEALTH_DEGRADED_RATIO if degraded_threshold is None else degraded_threshold
    )
    qe_fire_floor = (
        config.SEARCH_HEALTH_QE_FIRE_FLOOR if qe_fire_floor is None else qe_fire_floor
    )

    try:
        cutoff = (datetime.now(UTC) - timedelta(days=window_days)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        rows = conn.execute(
            "SELECT diagnostics_json FROM search_telemetry "
            "WHERE timestamp >= ? AND diagnostics_json IS NOT NULL "
            "ORDER BY timestamp DESC LIMIT ?",
            (cutoff, max_sample),
        ).fetchall()
    except sqlite3.OperationalError:
        # search_telemetryテーブル自体が無い等。計測不能なだけで異常ではない
        # （索引の整合は下で別に数える）。
        rows = []

    degraded_sample = 0
    degraded_count = 0
    qe_sample = 0
    qe_fired_count = 0
    for row in rows:
        diag = _usable_diagnostics(row["diagnostics_json"])
        if diag is None:
            continue
        degraded_sample += 1
        if diag["degraded"]:
            degraded_count += 1
            # クエリ拡張（_expand_query_with_tags）もembedding_service経由で
            # tag_vecをKNN検索するため、ベクトル検索自体が利用不可な行は
            # 必然的にqe_expansionsが空になる。QEの母集団に含めると
            # embedding停止がQE側の異常としても二重に数えられ、
            # tag_vec側固有の不具合と区別できなくなるため除外する。
            continue
        qe_sample += 1
        if diag["qe_expansions"]:
            qe_fired_count += 1

    result = SearchHealthResult(
        degraded_sample_count=degraded_sample,
        degraded_count=degraded_count,
        qe_sample_count=qe_sample,
        qe_fired_count=qe_fired_count,
    )

    if degraded_sample >= min_sample:
        result.degraded_ratio = degraded_count / degraded_sample
        if result.degraded_ratio >= degraded_threshold:
            result.degraded_unhealthy = True
            result.warnings.append(
                f"- 検索の縮退率: {result.degraded_ratio:.0%}"
                f"（直近{degraded_sample}件中{degraded_count}件、閾値{degraded_threshold:.0%}）"
            )

    if qe_sample >= min_sample:
        result.qe_fired_ratio = qe_fired_count / qe_sample
        if result.qe_fired_ratio <= qe_fire_floor:
            result.qe_unhealthy = True
            result.warnings.append(
                f"- クエリ拡張の発火率: {result.qe_fired_ratio:.0%}"
                f"（直近{qe_sample}件中{qe_fired_count}件、閾値{qe_fire_floor:.0%}以下）"
            )

    if not check_index:
        result.is_healthy = not (result.degraded_unhealthy or result.qe_unhealthy)
        return result

    result.index_checked = True
    fts_orphan, retracted_indexed = count_search_index_inconsistencies(conn)
    result.fts_orphan_count = fts_orphan
    result.retracted_indexed_count = retracted_indexed
    if retracted_indexed:
        result.retracted_indexed_refs = list_retracted_indexed_refs(conn)
    if fts_orphan or retracted_indexed:
        result.index_unhealthy = True
        result.warnings.append(
            f"- 全文索引の不整合: 対応行の無い行{fts_orphan}件、取り下げ済みで残る行{retracted_indexed}件"
        )

    result.is_healthy = not (result.degraded_unhealthy or result.qe_unhealthy or result.index_unhealthy)
    return result
