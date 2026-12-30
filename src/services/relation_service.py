"""エンティティ間リレーション管理サービス"""
import logging
import sqlite3
from collections import defaultdict

from src.db import get_connection
from src.services import ask_lines
from src.services.citations_pure import check_target_exists
from src.services.pin_service import bump_updated_at_with_conn
from src.services.readable_id import strip_entity_id_inplace
from src.services.tag_service import (
    get_entity_tags_batch,
)

logger = logging.getLogger(__name__)

VALID_ENTITY_TYPES = {"topic", "activity", "material", "decision", "log"}
VALID_RELATION_TYPES = {"related", "depends_on", "supersedes", "belongs_to", "destabilizes"}

# 親帰属パターン: 子→親 (decision/log/material/activity → topic) を表す relations 行は
# 自動的に 'belongs_to' で書き込む。正規化制約により親が必ず target 側に来る
_PARENT_CHILD_TYPES = {"activity", "material", "decision", "log"}

# 必ず1つ以上の topic に属する種別。所属を0件にする削除は拒否する。
_MEMBERSHIP_REQUIRED_TYPES = {"decision", "log"}


class RelationEndpointNotFoundError(LookupError):
    """関係の両端のどちらかが存在しない。"""

    def __init__(self, entity_type: str, entity_id: int):
        super().__init__(f"{entity_type} with id {entity_id} not found")
        self.entity_type = entity_type
        self.entity_id = entity_id


def _ensure_living_supersede_source_with_conn(conn: sqlite3.Connection, source_id: int) -> None:
    """置き換えの新しい側が取り消し済みなら RetractedSupersedeSourceError。

    インポートは出どころの履歴（取り消し済みの後継からの辺）をそのまま写すので、これを通さない。
    """
    if conn.execute(
        "SELECT 1 FROM decisions WHERE id = ? AND retracted_at IS NOT NULL", (source_id,)
    ).fetchone():
        raise RetractedSupersedeSourceError(source_id)


class RetractedSupersedeSourceError(ValueError):
    """取り消し済みの決定を、置き換え（supersedes）の新しい側にしようとした。

    取り消した後継は置き換えに数えない（生きた置き換え）ので、張っても古い決定は有効なまま。
    それなのに pin だけが取り消し済みの側へ移ってしまうため、辺を張る前に拒否する。
    """

    def __init__(self, decision_id: int):
        super().__init__(f"decision {decision_id} is retracted and cannot supersede other decisions")
        self.decision_id = decision_id


class LastMembershipError(ValueError):
    """decision/log の唯一の topic 所属を外そうとした。"""


def _ensure_exists_with_conn(conn: sqlite3.Connection, entity_type: str, entity_ids) -> None:
    """関係の端が実在することを確かめる。無ければ RelationEndpointNotFoundError。"""
    for entity_id in entity_ids:
        if not check_target_exists(conn, entity_type, entity_id):
            raise RelationEndpointNotFoundError(entity_type, entity_id)


def _resolve_relation_type(n_stype: str, n_ttype: str, requested: str) -> str:
    """正規化後のペアと要求された relation_type から、実際に書き込む relation_type を決める。

    親帰属パターン (子 → topic) の 'related' は自動的に 'belongs_to' に格上げする。
    親帰属でないペアに対する 'belongs_to' の指定は呼び出し元側で弾く想定。
    """
    if n_ttype == "topic" and n_stype in _PARENT_CHILD_TYPES:
        return "belongs_to"
    return requested


def _validate_entity_type(entity_type: str) -> dict | None:
    """エンティティタイプをバリデーションする。不正な場合はエラーdictを返す。"""
    if entity_type not in VALID_ENTITY_TYPES:
        return {
            "error": {
                "code": "INVALID_ENTITY_TYPE",
                "message": f"Invalid entity type: '{entity_type}'. Must be one of {sorted(VALID_ENTITY_TYPES)}",
            }
        }
    return None


def _validate_targets(source_type: str, targets: list[dict]) -> dict | None:
    """targetsのバリデーション。不正な場合はエラーdictを返す。"""
    if not targets:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "targets must not be empty",
            }
        }
    for target in targets:
        if "type" not in target or "ids" not in target:
            return {
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Each target must have 'type' and 'ids' fields",
                }
            }
        err = _validate_entity_type(target["type"])
        if err:
            return err
        if not isinstance(target["ids"], list) or not target["ids"]:
            return {
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": f"'ids' for type '{target['type']}' must be a non-empty list",
                }
            }
    return None


def _normalize_pair(source_type: str, source_id: int, target_type: str, target_id: int):
    """source/targetペアを正規化する（source_type < target_type、同一typeならsource_id < target_id）。

    Returns:
        (source_type, source_id, target_type, target_id) or None（自己参照の場合）
    """
    if source_type == target_type and source_id == target_id:
        return None

    if source_type < target_type:
        return (source_type, source_id, target_type, target_id)
    elif source_type > target_type:
        return (target_type, target_id, source_type, source_id)
    else:
        # 同一type: id順で正規化
        if source_id < target_id:
            return (source_type, source_id, target_type, target_id)
        else:
            return (source_type, target_id, target_type, source_id)


def _has_dependency_path(conn: sqlite3.Connection, from_id: int, to_id: int) -> bool:
    """DFSでfrom_idからto_idへのdepends_on経路が存在するか判定する。

    activity_dependenciesテーブルを辿り、from_id → ... → to_id の到達可能性をチェックする。
    循環依存検出に使用: 新たに dependent→dependency を追加する前に、
    dependency→dependent への既存経路があればサイクルになる。
    """
    visited: set[int] = set()
    stack = [from_id]
    while stack:
        current = stack.pop()
        if current == to_id:
            return True
        if current in visited:
            continue
        visited.add(current)
        rows = conn.execute(
            "SELECT dependency_id FROM activity_dependencies WHERE dependent_id = ?",
            (current,),
        ).fetchall()
        for row in rows:
            stack.append(row["dependency_id"])
    return False


def _add_depends_on_with_conn(conn: sqlite3.Connection, source_id: int, target_ids: list[int]) -> int:
    """depends_onリレーションをactivity_dependenciesテーブルに追加する。

    循環依存を検出した場合はValueErrorを送出する。

    Args:
        conn: DB接続
        source_id: 依存元（dependent）のアクティビティID
        target_ids: 依存先（dependency）のアクティビティIDリスト

    Returns:
        追加件数

    Raises:
        ValueError: 循環依存が検出された場合
    """
    _ensure_exists_with_conn(conn, "activity", [source_id, *target_ids])
    added = 0
    for target_id in target_ids:
        # 自己参照はCHECK制約で弾かれるが、明示的にスキップ
        if source_id == target_id:
            continue

        # 循環チェック: target_id → source_id への経路が既に存在すればサイクル
        if _has_dependency_path(conn, target_id, source_id):
            raise ValueError(
                f"Circular dependency detected: adding {source_id}→{target_id} "
                f"would create a cycle"
            )

        conn.execute(
            "INSERT OR IGNORE INTO activity_dependencies (dependent_id, dependency_id) VALUES (?, ?)",
            (source_id, target_id),
        )
        if conn.execute("SELECT changes()").fetchone()[0] > 0:
            added += 1
    return added


def _add_relation_with_conn(
    conn: sqlite3.Connection,
    source_type: str,
    source_id: int,
    targets: list[dict],
    relation_type: str = "related",
) -> int:
    """conn共有版: リレーションを追加する。追加件数を返す。

    親帰属パターン (子 → topic) は自動的に 'belongs_to' に格上げされる。
    それ以外は relation_type 引数の値 (default: 'related') で書き込む。
    両端のどちらかが存在しなければ何も書かずに RelationEndpointNotFoundError を送出する。
    """
    _ensure_exists_with_conn(conn, source_type, [source_id])
    for target in targets:
        _ensure_exists_with_conn(conn, target["type"], target["ids"])
    added = 0
    for target in targets:
        target_type = target["type"]
        for target_id in target["ids"]:
            normalized = _normalize_pair(source_type, source_id, target_type, target_id)
            if normalized is None:
                # 自己参照はスキップ
                continue
            n_stype, n_sid, n_ttype, n_tid = normalized
            rtype = _resolve_relation_type(n_stype, n_ttype, relation_type)
            conn.execute(
                "INSERT OR IGNORE INTO relations (source_type, source_id, target_type, target_id, relation_type) VALUES (?, ?, ?, ?, ?)",
                (n_stype, n_sid, n_ttype, n_tid, rtype),
            )
            # INSERT OR IGNOREの場合、重複時はchanges()=0
            if conn.execute("SELECT changes()").fetchone()[0] > 0:
                added += 1
    return added


def _remove_depends_on_with_conn(conn: sqlite3.Connection, source_id: int, target_ids: list[int]) -> int:
    """depends_onリレーションをactivity_dependenciesテーブルから削除する。

    Args:
        conn: DB接続
        source_id: 依存元（dependent）のアクティビティID
        target_ids: 依存先（dependency）のアクティビティIDリスト

    Returns:
        削除件数
    """
    removed = 0
    for target_id in target_ids:
        # 自己参照はCHECK制約で存在し得ないが、明示的にスキップ
        if source_id == target_id:
            continue
        conn.execute(
            "DELETE FROM activity_dependencies WHERE dependent_id = ? AND dependency_id = ?",
            (source_id, target_id),
        )
        removed += conn.execute("SELECT changes()").fetchone()[0]
    return removed


def _remove_relation_with_conn(conn: sqlite3.Connection, source_type: str, source_id: int, targets: list[dict]) -> int:
    """conn共有版: リレーションを削除する。削除件数を返す。

    消した結果 decision/log の topic への所属が0件になるときは LastMembershipError を
    送出する（呼び出し元がロールバックする）。付け替えは新しい topic を足してから
    古い topic を外す。
    """
    removed = 0
    membership_touched: set[tuple[str, int]] = set()
    for target in targets:
        target_type = target["type"]
        for target_id in target["ids"]:
            normalized = _normalize_pair(source_type, source_id, target_type, target_id)
            if normalized is None:
                continue
            n_stype, n_sid, n_ttype, n_tid = normalized
            conn.execute(
                "DELETE FROM relations WHERE source_type = ? AND source_id = ? AND target_type = ? AND target_id = ?",
                (n_stype, n_sid, n_ttype, n_tid),
            )
            changed = conn.execute("SELECT changes()").fetchone()[0]
            removed += changed
            if changed and n_ttype == "topic" and n_stype in _MEMBERSHIP_REQUIRED_TYPES:
                membership_touched.add((n_stype, n_sid))
    for child_type, child_id in sorted(membership_touched):
        remaining = conn.execute(
            "SELECT COUNT(*) FROM relations WHERE source_type = ? AND source_id = ? "
            "AND target_type = 'topic' AND relation_type = 'belongs_to'",
            (child_type, child_id),
        ).fetchone()[0]
        if remaining == 0:
            raise LastMembershipError(
                f"{child_type} {child_id} would belong to no topic; "
                "add the new topic first, then remove the old one"
            )
    return removed


def _validate_depends_on_constraints(source_type: str, targets: list[dict]) -> dict | None:
    """depends_onリレーションの制約をバリデーションする。activity→activityのみ有効。"""
    if source_type != "activity":
        return {
            "error": {
                "code": "INVALID_RELATION_TYPE",
                "message": "depends_on relation is only valid for activity→activity",
            }
        }
    for target in targets:
        if target["type"] != "activity":
            return {
                "error": {
                    "code": "INVALID_RELATION_TYPE",
                    "message": "depends_on relation is only valid for activity→activity",
                }
            }
    return None


def _validate_belongs_to_constraints(source_type: str, targets: list[dict]) -> dict | None:
    """belongs_toリレーションの制約をバリデーションする。
    親帰属パターン (子: decision/log/material/activity → 親: topic) のみ有効。
    """
    if source_type not in _PARENT_CHILD_TYPES:
        return {
            "error": {
                "code": "INVALID_RELATION_TYPE",
                "message": f"belongs_to is only valid for source_type in {sorted(_PARENT_CHILD_TYPES)} → 'topic'",
            }
        }
    for target in targets:
        if target["type"] != "topic":
            return {
                "error": {
                    "code": "INVALID_RELATION_TYPE",
                    "message": "belongs_to is only valid when target type is 'topic'",
                }
            }
    return None


def _validate_supersedes_constraints(source_type: str, targets: list[dict]) -> dict | None:
    """supersedesリレーションの制約をバリデーションする。decision→decisionのみ有効。"""
    if source_type != "decision":
        return {
            "error": {
                "code": "INVALID_RELATION_TYPE",
                "message": "supersedes relation is only valid for decision→decision",
            }
        }
    for target in targets:
        if target["type"] != "decision":
            return {
                "error": {
                    "code": "INVALID_RELATION_TYPE",
                    "message": "supersedes relation is only valid for decision→decision",
                }
            }
    return None


def _validate_destabilizes_constraints(source_type: str, targets: list[dict]) -> dict | None:
    """destabilizesリレーションの制約をバリデーションする。decision→decisionのみ有効。"""
    if source_type != "decision":
        return {
            "error": {
                "code": "INVALID_RELATION_TYPE",
                "message": "destabilizes relation is only valid for decision→decision",
            }
        }
    for target in targets:
        if target["type"] != "decision":
            return {
                "error": {
                    "code": "INVALID_RELATION_TYPE",
                    "message": "destabilizes relation is only valid for decision→decision",
                }
            }
    return None


def _has_supersede_or_destabilize_path(conn: sqlite3.Connection, from_id: int, to_id: int) -> bool:
    """DFSでfrom_idからto_idへの経路が存在するか判定する。

    decision_supersedesテーブルを辿る。このテーブルは'replaces'（supersedes）と
    'destabilizes'の両方のエッジをkind列で区別して保持しているが、本関数はkindを
    問わず全エッジを合算して辿る（循環禁止はkindを無視してエッジ全体で計算する。
    'A destabilizes B'と'B replaces A'が両立するとchain上循環になり得るため）。
    from_id → ... → to_id の到達可能性をチェックする。

    循環検出に使用: 新たに source→target を追加する前に、
    target→source への既存経路があればサイクルになる。
    """
    visited: set[int] = set()
    stack = [from_id]
    while stack:
        current = stack.pop()
        if current == to_id:
            return True
        if current in visited:
            continue
        visited.add(current)
        rows = conn.execute(
            "SELECT target_id FROM decision_supersedes WHERE source_id = ?",
            (current,),
        ).fetchall()
        for row in rows:
            stack.append(row["target_id"])
    return False


def _add_supersedes_with_conn(conn: sqlite3.Connection, source_id: int, target_ids: list[int]) -> tuple[int, int]:
    """supersedesリレーションをdecision_supersedesテーブルに追加する。

    循環を検出した場合はValueErrorを送出する。
    INSERT成功時のみ pins の付け替えを同一トランザクション内で実行する
    （重複add（changes()=0）では発火しない）。

    Args:
        conn: DB接続
        source_id: 上書き元（新）のdecision ID
        target_ids: 上書き先（旧）のdecision IDリスト

    Returns:
        (追加件数, pin付け替え件数)

    Raises:
        ValueError: 循環が検出された場合・狭い範囲の指示で広い範囲の決まりを置き換えようとした場合
    """
    # pin_service との循環import回避のためローカルimport
    from src.services import instruction_scope_service, warning_service
    from src.services.pin_service import _transfer_pins_with_conn

    _ensure_exists_with_conn(conn, "decision", [source_id, *target_ids])
    added = 0
    pins_transferred = 0
    for target_id in target_ids:
        # 自己参照はCHECK制約で弾かれるが、明示的にスキップ
        if source_id == target_id:
            continue

        # 循環チェック: target_id → source_id への経路が既に存在すればサイクル
        if _has_supersede_or_destabilize_path(conn, target_id, source_id):
            raise ValueError(
                f"Circular supersedes detected: adding {source_id}→{target_id} "
                f"would create a cycle"
            )
        instruction_scope_service.check_supersede_with_conn(conn, source_id, target_id)

        conn.execute(
            "INSERT OR IGNORE INTO decision_supersedes (source_id, target_id, kind) VALUES (?, ?, 'replaces')",
            (source_id, target_id),
        )
        if conn.execute("SELECT changes()").fetchone()[0] > 0:
            added += 1
            # INSERT成功時のみpin付け替えを実行（superseded側=target_id, superseder側=source_id）
            pins_transferred += _transfer_pins_with_conn(conn, "decision", target_id, source_id)
    if added:
        warning_service.refresh_obsolete(conn, target_ids)
        # 人が決めた決定で、聞かずに進めたことを後から置き換えたなら、その型を聞く側に戻す
        ask_lines.record_late_supersede_with_conn(conn, source_id)
    return added, pins_transferred


def supersede_decisions_with_conn(
    conn: sqlite3.Connection, source_id: int, target_ids: list[int]
) -> tuple[int, int]:
    """新しい decision（source）が古い decision 群を置き換える辺を、呼び出し側のトランザクションで張る。

    add_relation(relation_type="supersedes") と同じ副作用（pin の付け替え、増えたときの
    両端の updated_at）を持つ。add_decisions の supersedes と、揺らぎの「改訂」の解決が使う。
    端が無ければ RelationEndpointNotFoundError、source が取り消し済みなら RetractedSupersedeSourceError
    （ValueError の派生）、循環なら ValueError。

    Returns:
        (追加件数, pin付け替え件数)
    """
    _ensure_living_supersede_source_with_conn(conn, source_id)
    added, pins_transferred = _add_supersedes_with_conn(conn, source_id, target_ids)
    if added > 0:
        _bump_endpoints_with_conn(conn, "decision", source_id, [{"type": "decision", "ids": target_ids}])
    return added, pins_transferred


def _add_destabilizes_with_conn(conn: sqlite3.Connection, source_id: int, target_ids: list[int]) -> int:
    """destabilizesリレーションをdecision_supersedesテーブル（kind='destabilizes'）に追加する。

    循環を検出した場合はValueErrorを送出する。pin transferは行わない
    （結論の置き換えではないため。前提が揺らいだ段階でpin先を切り替えると、
    まだ再検証されていない中間状態に読者を飛ばすことになる）。

    Args:
        conn: DB接続
        source_id: 揺らぎの発生元（軸変更）のdecision ID
        target_ids: 前提が揺らぐ影響先のdecision IDリスト

    Returns:
        追加件数

    Raises:
        ValueError: 循環が検出された場合
    """
    _ensure_exists_with_conn(conn, "decision", [source_id, *target_ids])
    added = 0
    for target_id in target_ids:
        # 自己参照はCHECK制約で弾かれるが、明示的にスキップ
        if source_id == target_id:
            continue

        # 循環チェック: target_id → source_id への経路が既に存在すればサイクル（kind問わず合算判定）
        if _has_supersede_or_destabilize_path(conn, target_id, source_id):
            raise ValueError(
                f"Circular destabilizes detected: adding {source_id}→{target_id} "
                f"would create a cycle"
            )

        conn.execute(
            "INSERT OR IGNORE INTO decision_supersedes (source_id, target_id, kind) VALUES (?, ?, 'destabilizes')",
            (source_id, target_id),
        )
        if conn.execute("SELECT changes()").fetchone()[0] > 0:
            added += 1
    return added


def unsupersede_decisions_with_conn(conn: sqlite3.Connection, source_id: int, target_ids: list[int]) -> int:
    """置き換えの辺を、呼び出し側のトランザクションで外す（移ったピンは戻さない）。外した件数を返す。"""
    removed = _remove_supersedes_with_conn(conn, source_id, target_ids)
    if removed > 0:
        _bump_endpoints_with_conn(conn, "decision", source_id, [{"type": "decision", "ids": target_ids}])
    return removed


def _remove_supersedes_with_conn(conn: sqlite3.Connection, source_id: int, target_ids: list[int]) -> int:
    """supersedesリレーションをdecision_supersedesテーブルから削除する。

    kind='replaces'の行のみを対象とする。同一(source_id, target_id)ペアに
    'destabilizes'行が共存し得るため、kindを指定しないと巻き添えで削除してしまう。

    Args:
        conn: DB接続
        source_id: 上書き元のdecision ID
        target_ids: 上書き先のdecision IDリスト

    Returns:
        削除件数
    """
    removed = 0
    for target_id in target_ids:
        # 自己参照はCHECK制約で存在し得ないが、明示的にスキップ
        if source_id == target_id:
            continue
        conn.execute(
            "DELETE FROM decision_supersedes WHERE source_id = ? AND target_id = ? AND kind = 'replaces'",
            (source_id, target_id),
        )
        removed += conn.execute("SELECT changes()").fetchone()[0]
    if removed:
        from src.services import warning_service

        warning_service.refresh_obsolete(conn, target_ids)
    return removed


def _bump_endpoints_with_conn(
    conn: sqlite3.Connection, source_type: str, source_id: int, targets: list[dict]
) -> None:
    """add_relation/remove_relationのsource + target各entityのupdated_atを進める。

    relation自体にはupdated_atが無いため、代わりにsource/target両方のentityの
    updated_atを更新する。呼び出し元が実際に変化があった
    （added/removed > 0）ときのみ呼ぶこと。
    """
    bump_updated_at_with_conn(conn, source_type, source_id)
    seen = set()
    for target in targets:
        target_type = target["type"]
        for target_id in target["ids"]:
            key = (target_type, target_id)
            if key in seen:
                continue
            seen.add(key)
            bump_updated_at_with_conn(conn, target_type, target_id)


def add_relation(source_type: str, source_id: int, targets: list[dict], relation_type: str = "related") -> dict:
    """リレーションを追加する。

    Args:
        source_type: 起点エンティティのタイプ（"topic", "activity", "material", "decision", or "log"）
        source_id: 起点エンティティのID
        targets: ターゲットリスト [{"type": "topic", "ids": [1, 2]}, ...]
        relation_type: リレーションタイプ（"related", "depends_on", "supersedes", "belongs_to", or "destabilizes"）。
            "depends_on" はactivity同士のみ有効で、循環依存を検出した場合はエラーを返す。
            "supersedes" はdecision同士のみ有効で、循環を検出した場合はエラーを返す。
            "belongs_to" は子 (decision/log/material/activity) → 親 (topic) の親帰属表現にのみ有効。
            なお、"related" を渡しても親帰属パターン (子 → topic) は内部で自動的に "belongs_to"
            に格上げされる。
            "destabilizes" はdecision同士のみ有効。sourceがtargetの前提を揺るがし
            再検証が必要とマークする。"supersedes" と違いpin transferは行わず、targetの
            結論そのものは維持される。循環禁止は"supersedes"と合算して判定する
            （循環を検出した場合はCIRCULAR_DESTABILIZESエラーを返す）。
            source・targetのどれかが存在しなければ何も書かずNOT_FOUNDを返す。

    Returns:
        成功時: {"added": int}
        失敗時: {"error": {"code": ..., "message": ...}}
    """
    if relation_type not in VALID_RELATION_TYPES:
        return {
            "error": {
                "code": "INVALID_RELATION_TYPE",
                "message": f"Invalid relation_type: '{relation_type}'. Must be one of {sorted(VALID_RELATION_TYPES)}",
            }
        }

    err = _validate_entity_type(source_type)
    if err:
        return err
    err = _validate_targets(source_type, targets)
    if err:
        return err

    if relation_type == "depends_on":
        err = _validate_depends_on_constraints(source_type, targets)
        if err:
            return err

    if relation_type == "supersedes":
        err = _validate_supersedes_constraints(source_type, targets)
        if err:
            return err

    if relation_type == "belongs_to":
        err = _validate_belongs_to_constraints(source_type, targets)
        if err:
            return err

    if relation_type == "destabilizes":
        err = _validate_destabilizes_constraints(source_type, targets)
        if err:
            return err

    conn = get_connection()
    try:
        if relation_type == "depends_on":
            added = 0
            for target in targets:
                added += _add_depends_on_with_conn(conn, source_id, target["ids"])
            if added > 0:
                _bump_endpoints_with_conn(conn, source_type, source_id, targets)
            conn.commit()
            return {"added": added}
        elif relation_type == "supersedes":
            added = 0
            pins_transferred = 0
            _ensure_living_supersede_source_with_conn(conn, source_id)
            for target in targets:
                a, p = _add_supersedes_with_conn(conn, source_id, target["ids"])
                added += a
                pins_transferred += p
            if added > 0:
                _bump_endpoints_with_conn(conn, source_type, source_id, targets)
            from src.services import conflict_service
            from src.services.condition_resolution import notify_answered_asks

            settled = conflict_service.close_questions(conn, [i for t in targets for i in t["ids"]])
            conn.commit()
            notify_answered_asks(settled)
            result: dict = {"added": added}
            if pins_transferred > 0:
                result["pins_transferred"] = pins_transferred
                logger.info(
                    f"supersedes added: source_id={source_id}, "
                    f"added={added}, pins_transferred={pins_transferred}"
                )
            return result
        elif relation_type == "destabilizes":
            added = 0
            for target in targets:
                added += _add_destabilizes_with_conn(conn, source_id, target["ids"])
            if added > 0:
                _bump_endpoints_with_conn(conn, source_type, source_id, targets)
            conn.commit()
            return {"added": added}
        else:
            added = _add_relation_with_conn(conn, source_type, source_id, targets, relation_type)
            if added > 0:
                _bump_endpoints_with_conn(conn, source_type, source_id, targets)
        conn.commit()
        return {"added": added}
    except RelationEndpointNotFoundError as e:
        conn.rollback()
        return {"error": {"code": "NOT_FOUND", "message": str(e)}}
    except RetractedSupersedeSourceError as e:
        conn.rollback()
        return {"error": {"code": "VALIDATION_ERROR", "message": str(e)}}
    except ValueError as e:
        conn.rollback()
        logger.warning(f"add_relation rejected: {e}")
        if relation_type == "supersedes":
            code = "CIRCULAR_SUPERSEDES"
        elif relation_type == "destabilizes":
            code = "CIRCULAR_DESTABILIZES"
        else:
            code = "CIRCULAR_DEPENDENCY"
        return {"error": {"code": code, "message": str(e)}}
    except sqlite3.IntegrityError as e:
        conn.rollback()
        logger.error(f"add_relation failed: {e}")
        return {"error": {"code": "CONSTRAINT_VIOLATION", "message": str(e)}}
    except Exception as e:
        conn.rollback()
        logger.error(f"add_relation failed: {e}")
        return {"error": {"code": "ADD_RELATION_FAILED", "message": str(e)}}
    finally:
        conn.close()


def remove_relation(source_type: str, source_id: int, targets: list[dict], relation_type: str = "related") -> dict:
    """リレーションを削除する。

    Args:
        source_type: 起点エンティティのタイプ（"topic", "activity", "material", "decision", or "log"）
        source_id: 起点エンティティのID
        targets: ターゲットリスト [{"type": "topic", "ids": [1, 2]}, ...]
        relation_type: リレーションタイプ（"related", "depends_on", "supersedes", or "belongs_to"）。
            "depends_on" はactivity同士のみ有効で、activity_dependenciesテーブルから削除する。
            "supersedes" はdecision同士のみ有効で、decision_supersedesテーブルから削除する。
            "destabilizes" は削除不可（下記参照）。
            それ以外（"related" / "belongs_to"）は、relation_typeの値に関わらず
            source/targetが一致するrelations行を削除する（belongs_toで書き込まれた
            行もrelated指定で削除される）。decision/logの唯一のtopic所属を外す
            削除は何も消さずLAST_TOPIC_MEMBERSHIPを返す。

    Returns:
        成功時: {"removed": int}
        失敗時: {"error": {"code": ..., "message": ...}}
    """
    if relation_type not in VALID_RELATION_TYPES:
        return {
            "error": {
                "code": "INVALID_RELATION_TYPE",
                "message": f"Invalid relation_type: '{relation_type}'. Must be one of {sorted(VALID_RELATION_TYPES)}",
            }
        }

    if relation_type == "destabilizes":
        return {
            "error": {
                "code": "INVALID_RELATION_TYPE",
                "message": "destabilizes edges cannot be removed via remove_relation; use resolve_destabilization instead",
            }
        }

    err = _validate_entity_type(source_type)
    if err:
        return err
    err = _validate_targets(source_type, targets)
    if err:
        return err

    if relation_type == "depends_on":
        err = _validate_depends_on_constraints(source_type, targets)
        if err:
            return err

    if relation_type == "supersedes":
        err = _validate_supersedes_constraints(source_type, targets)
        if err:
            return err

    conn = get_connection()
    try:
        if relation_type == "depends_on":
            removed = 0
            for target in targets:
                removed += _remove_depends_on_with_conn(conn, source_id, target["ids"])
        elif relation_type == "supersedes":
            removed = 0
            for target in targets:
                removed += _remove_supersedes_with_conn(conn, source_id, target["ids"])
        else:
            removed = _remove_relation_with_conn(conn, source_type, source_id, targets)
        if removed > 0:
            _bump_endpoints_with_conn(conn, source_type, source_id, targets)
        conn.commit()
        return {"removed": removed}
    except LastMembershipError as e:
        conn.rollback()
        return {"error": {"code": "LAST_TOPIC_MEMBERSHIP", "message": str(e)}}
    except Exception as e:
        conn.rollback()
        logger.error(f"remove_relation failed: {e}")
        return {"error": {"code": "REMOVE_RELATION_FAILED", "message": str(e)}}
    finally:
        conn.close()


def _traverse_relations_with_conn(
    conn: sqlite3.Connection,
    roots: list[tuple[str, int]],
    max_depth: int,
    catalog_types: set[str],
    min_depth: int = 0,
    exclude_retracted: bool = False,
) -> list[dict]:
    """conn共有版: 再帰CTEでrelations_viewと同じ辺を辿り、到達可能な(type, id, depth)を返す。

    複数rootsを起点にでき（同一エンティティが複数経路で到達する場合はMIN(depth)を採用）、
    catalog_typesで最終的にカタログへ含める型を絞る。decision/logを経由ノードとしてのみ
    使いたい場合（get_map）はcatalog_typesから除外し、カタログ本体に含めたい場合
    （collect_export_candidates）は含める。走査自体（再帰CTEの経由）は常に全種別を辿る。

    Args:
        roots: [(entity_type, entity_id), ...] 起点（重複可、空なら空リストを返す）
        max_depth: 最大深度
        catalog_types: 最終的にカタログへ含める entity_type の集合
        min_depth: 最小深度（デフォルト0）
        exclude_retracted: Trueなら取り消し済みのdecision/log/materialへは進まない
            （カタログにも経由にも使わない）。起点はそのまま扱う

    Returns:
        [{"entity_type": str, "entity_id": int, "depth": int}, ...]（(type, id)で重複なし）
    """
    if not roots:
        return []

    values_clause = ",".join(["(?,?,0)"] * len(roots))
    root_params: list = []
    for etype, eid in roots:
        root_params.extend([etype, eid])

    type_list = sorted(catalog_types)
    type_placeholders = ",".join("?" * len(type_list))

    def _not_retracted(type_expr: str, id_expr: str) -> str:
        # 次に進む先が取り消し済みのdecision/log/materialなら辺を辿らない
        if not exclude_retracted:
            return ""
        return f"""
              AND NOT (
                ({type_expr} = 'decision' AND EXISTS (
                    SELECT 1 FROM decisions x WHERE x.id = {id_expr} AND x.retracted_at IS NOT NULL))
                OR ({type_expr} = 'log' AND EXISTS (
                    SELECT 1 FROM discussion_logs x WHERE x.id = {id_expr} AND x.retracted_at IS NOT NULL))
                OR ({type_expr} = 'material' AND EXISTS (
                    SELECT 1 FROM materials x WHERE x.id = {id_expr} AND x.retracted_at IS NOT NULL))
              )"""

    rows = conn.execute(
        f"""
        WITH RECURSIVE reachable(entity_type, entity_id, depth) AS (
            VALUES {values_clause}
            -- relations_viewの4本の脚を再帰項として直接書く。ビュー（UNION ALLの複合）に
            -- 再帰CTEを結合すると、ビュー全体を毎回実体化して自動インデックスを張るため、
            -- relationsの件数に比例して遅くなる。辿る辺の集合はビューと同じにする
            -- （ビューの定義を変えたらここも揃える。テストがビューとの一致を見ている）。
            UNION
            SELECT r.target_type, r.target_id, re.depth + 1
            FROM reachable re
            JOIN relations r
              ON r.source_type = re.entity_type AND r.source_id = re.entity_id
            WHERE re.depth < ? AND r.relation_type <> 'about'{_not_retracted("r.target_type", "r.target_id")}
            UNION
            SELECT r.source_type, r.source_id, re.depth + 1
            FROM reachable re
            JOIN relations r
              ON r.target_type = re.entity_type AND r.target_id = re.entity_id
            WHERE re.depth < ? AND r.relation_type <> 'about'{_not_retracted("r.source_type", "r.source_id")}
            UNION
            SELECT 'activity', ad.dependency_id, re.depth + 1
            FROM reachable re
            JOIN activity_dependencies ad ON ad.dependent_id = re.entity_id
            WHERE re.depth < ? AND re.entity_type = 'activity'
            UNION
            SELECT 'decision', ds.target_id, re.depth + 1
            FROM reachable re
            JOIN decision_supersedes ds ON ds.source_id = re.entity_id
            WHERE re.depth < ? AND re.entity_type = 'decision'{_not_retracted("'decision'", "ds.target_id")}
        )
        SELECT DISTINCT entity_type, entity_id, MIN(depth) AS depth
        FROM reachable
        WHERE depth >= ? AND entity_type IN ({type_placeholders})
        GROUP BY entity_type, entity_id
        """,
        (*root_params, max_depth, max_depth, max_depth, max_depth, min_depth, *type_list),
    ).fetchall()

    return [
        {"entity_type": row["entity_type"], "entity_id": row["entity_id"], "depth": row["depth"]}
        for row in rows
    ]


def _fetch_belongs_to_ids_with_conn(
    conn: sqlite3.Connection, etype: str, ids: list[int]
) -> dict[int, list[int]]:
    """子(decision/log/material/activity)→topicのbelongs_to先topic_idを一括取得する。"""
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(
        "SELECT source_id AS entity_id, target_id AS topic_id FROM relations "
        "WHERE relation_type = 'belongs_to' AND source_type = ? AND target_type = 'topic' "
        f"AND source_id IN ({placeholders})",
        (etype, *ids),
    ).fetchall()
    result: dict[int, list[int]] = defaultdict(list)
    for row in rows:
        result[row["entity_id"]].append(row["topic_id"])
    return result


def _fetch_related_ids_with_conn(
    conn: sqlite3.Connection, etype: str, ids: list[int]
) -> dict[int, list[tuple[str, int]]]:
    """related(相互リンク)先を型を問わず一括取得する。"""
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(
        "SELECT source_id AS entity_id, target_type, target_id FROM relations_view "
        f"WHERE relation_type = 'related' AND source_type = ? AND source_id IN ({placeholders})",
        (etype, *ids),
    ).fetchall()
    result: dict[int, list[tuple[str, int]]] = defaultdict(list)
    for row in rows:
        result[row["entity_id"]].append((row["target_type"], row["target_id"]))
    return result


def _fetch_depends_on_with_conn(conn: sqlite3.Connection, activity_ids: list[int]) -> dict[int, list[int]]:
    """activity→activityのdepends_on先activity_idを一括取得する。"""
    if not activity_ids:
        return {}
    placeholders = ",".join("?" * len(activity_ids))
    rows = conn.execute(
        "SELECT dependent_id, dependency_id FROM activity_dependencies "
        f"WHERE dependent_id IN ({placeholders})",
        activity_ids,
    ).fetchall()
    result: dict[int, list[int]] = defaultdict(list)
    for row in rows:
        result[row["dependent_id"]].append(row["dependency_id"])
    return result


def _get_map_with_conn(
    conn: sqlite3.Connection,
    entity_type: str,
    entity_id: int,
    min_depth: int = 0,
    max_depth: int = 2,
) -> list[dict]:
    """conn共有版: 再帰CTEでリレーショングラフを走査し、到達可能エンティティを返す。

    decision/logは_traverse_relations_with_connの走査（経由ノード）には使われるが、
    catalog_typesを{topic, activity, material}に絞っているため返却カタログには含まれない。
    取り消し済みのdecision/log/materialは、ノードにも経由にも使わない。
    """
    rows = _traverse_relations_with_conn(
        conn,
        [(entity_type, entity_id)],
        max_depth,
        catalog_types={"topic", "activity", "material"},
        min_depth=min_depth,
        exclude_retracted=True,
    )

    # エンティティのタイプ別にIDを収集
    topic_ids = [row["entity_id"] for row in rows if row["entity_type"] == "topic"]
    activity_ids = [row["entity_id"] for row in rows if row["entity_type"] == "activity"]
    material_ids = [row["entity_id"] for row in rows if row["entity_type"] == "material"]

    # タイトルをバッチ取得
    topic_titles = {}
    if topic_ids:
        placeholders = ",".join("?" * len(topic_ids))
        title_rows = conn.execute(
            f"SELECT id, title FROM discussion_topics WHERE id IN ({placeholders})",
            tuple(topic_ids),
        ).fetchall()
        topic_titles = {r["id"]: r["title"] for r in title_rows}

    activity_titles = {}
    if activity_ids:
        placeholders = ",".join("?" * len(activity_ids))
        title_rows = conn.execute(
            f"SELECT id, title FROM activities WHERE id IN ({placeholders})",
            tuple(activity_ids),
        ).fetchall()
        activity_titles = {r["id"]: r["title"] for r in title_rows}

    material_titles = {}
    if material_ids:
        placeholders = ",".join("?" * len(material_ids))
        title_rows = conn.execute(
            f"SELECT id, title FROM materials WHERE id IN ({placeholders})",
            tuple(material_ids),
        ).fetchall()
        material_titles = {r["id"]: r["title"] for r in title_rows}

    # タグをバッチ取得
    topic_tags_map = get_entity_tags_batch(conn, "topic_tags", "topic_id", topic_ids) if topic_ids else {}
    activity_tags_map = get_entity_tags_batch(conn, "activity_tags", "activity_id", activity_ids) if activity_ids else {}
    material_tags_map = get_entity_tags_batch(conn, "material_tags", "material_id", material_ids) if material_ids else {}

    # topicエンティティの重力カウント（decisions/materials）をバッチ取得
    # topic_service → relation_service の循環import回避のためローカルimport
    from src.services.topic_service import (
        count_decisions_per_topic,
        count_materials_per_topic,
    )
    topic_decisions_counts = count_decisions_per_topic(conn, topic_ids) if topic_ids else {}
    topic_materials_counts = count_materials_per_topic(conn, topic_ids) if topic_ids else {}

    # 存在するIDのセットを構築（存在しないIDを除外するため）
    existing_ids: set[tuple[str, int]] = set()
    existing_ids.update(("topic", tid) for tid in topic_titles)
    existing_ids.update(("activity", aid) for aid in activity_titles)
    existing_ids.update(("material", mid) for mid in material_titles)

    # カタログ構築（存在しないエンティティは除外）
    entities = []
    for row in rows:
        etype = row["entity_type"]
        eid = row["entity_id"]
        depth = row["depth"]

        if (etype, eid) not in existing_ids:
            continue

        if etype == "topic":
            title = topic_titles[eid]
            tags = topic_tags_map.get(eid, [])
        elif etype == "activity":
            title = activity_titles[eid]
            tags = activity_tags_map.get(eid, [])
        elif etype == "material":
            title = material_titles[eid]
            tags = material_tags_map.get(eid, [])
        else:
            continue

        entity = {
            "type": etype,
            "id": eid,
            "title": title,
            "tags": tags,
            "depth": depth,
        }

        # topicのみ重力カウントを付与（activity/materialには付与しない）
        if etype == "topic":
            entity["decisions_count"] = topic_decisions_counts.get(eid, 0)
            entity["materials_count"] = topic_materials_counts.get(eid, 0)

        # id を削除し、整数 id を id_raw に退避する
        strip_entity_id_inplace(entity)
        entities.append(entity)

    # depth順、同depth内はtype→id順でソート（id_raw は strip_entity_id_inplace後も整数で残るのでそれを使う）
    entities.sort(key=lambda e: (e["depth"], e["type"], e["id_raw"]))

    return entities


def get_map(entity_type: str, entity_id: int, min_depth: int = 0, max_depth: int = 2) -> dict:
    """リレーショングラフを走査し、到達可能エンティティのカタログを返す。

    decision/logノードはグラフ走査の経由ノードとして使用するが、
    返却するカタログにはtopic/activity/materialのみ含める。

    Args:
        entity_type: 起点エンティティのタイプ（"topic", "activity", "material", "decision", or "log"）
        entity_id: 起点エンティティのID
        min_depth: 最小深度（デフォルト: 0）
        max_depth: 最大深度（デフォルト: 2）

    Returns:
        成功時: {"entities": [...], "total_count": int}
        失敗時: {"error": {"code": ..., "message": ...}}
    """
    err = _validate_entity_type(entity_type)
    if err:
        return err

    if min_depth < 0:
        return {
            "error": {
                "code": "INVALID_PARAMETER",
                "message": "min_depth must be >= 0",
            }
        }
    if max_depth < min_depth:
        return {
            "error": {
                "code": "INVALID_PARAMETER",
                "message": "max_depth must be >= min_depth",
            }
        }
    if max_depth > 10:
        return {
            "error": {
                "code": "INVALID_PARAMETER",
                "message": "max_depth must be <= 10",
            }
        }

    conn = get_connection()
    try:
        entities = _get_map_with_conn(conn, entity_type, entity_id, min_depth, max_depth)
        return {
            "entities": entities,
            "total_count": len(entities),
        }
    except Exception as e:
        logger.error(f"get_map failed: {e}")
        return {
            "error": {
                "code": "DATABASE_ERROR",
                "message": str(e),
            }
        }
    finally:
        conn.close()
