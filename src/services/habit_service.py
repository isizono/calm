"""振る舞い管理サービス"""
import logging
from typing import Any

from src.config import ALWAYS_POOL_CAPACITY, HABIT_MANIFEST_DECAY_DAYS
from src.db import get_connection, row_to_dict
from src.services import own_rule_writes, write_receipt_service
from src.services.decay_utils import is_decay_eligible

logger = logging.getLogger(__name__)

# always昇格ゲート: 昇格対象contentの上限文字数（境界の100字ちょうども拒否）
_ALWAYS_PROMOTION_MAX_CONTENT_CHARS = 100


def get_active_habit_contents_with_conn(conn) -> list[str]:
    """有効かつtrigger_mode='always'な振る舞いのcontent一覧を取得する（conn共有版）。

    有効は active=1 かつ status='active'。archived にしただけの habit も配らない
    （どちらの列を正にするかは未決のため、今は両方を見る）。
    id昇順で返す（habit_projectionのハッシュ比較が同一DB状態から決定論的な出力を
    要求するため）。

    Returns:
        [content, ...]
    """
    rows = conn.execute(
        "SELECT content FROM habits WHERE active = 1 AND status = 'active' "
        "AND trigger_mode = 'always' ORDER BY id"
    ).fetchall()
    return [r["content"] for r in rows]


def always_habits_text(conn) -> str:
    """常時の振る舞いを1件1行に並べた文（渡した版との比較に使う）。"""
    return "\n".join(" ".join(c.split()) for c in get_active_habit_contents_with_conn(conn))


def _importance_label(importance_score) -> str:
    """importance_scoreからマニフェスト表示用ラベルを導出する。

    1: critical, 2: important, それ以外（3等）: default。
    """
    if importance_score == 1:
        return "critical"
    if importance_score == 2:
        return "important"
    return "default"


def list_intelligently_habit_manifest_with_conn(conn) -> list[dict]:
    """trigger_mode='intelligently'な振る舞いのマニフェストを取得する（conn共有版）。

    タグに相当する仕組みが habits に存在しないため tags は含めない。
    title は description を優先し、未設定（棚卸し前等）なら content の
    先頭50文字にフォールバックする（50字を超える場合は末尾に省略記号を付す。
    切り詰め位置が空白なら末尾の空白を落とすため、切り詰め後の字数は50字未満になりうる）。
    importance_score昇順（同値はid昇順）で並べ、1(critical)を先頭に出す。
    status='archived'の振る舞いは除外する（activeとは独立した無効化軸）。
    created_atからHABIT_MANIFEST_DECAY_DAYSを超え、かつget_habits(habit_id=...)による
    on-demand参照実績（last_recalled_at）も同日数以内に更新されていないものはマニフェストから
    除外する（レンダー時decay。get_habits・searchの全件取得には引き続き出る）。

    Returns:
        [{habit_id, title, trigger_mode, importance_score, importance_label}, ...]
    """
    rows = conn.execute(
        "SELECT id, content, description, importance_score, created_at, last_recalled_at "
        "FROM habits WHERE trigger_mode = 'intelligently' AND active = 1 AND status = 'active' "
        "ORDER BY importance_score ASC, id ASC"
    ).fetchall()
    manifest = []
    for row in rows:
        if is_decay_eligible(row["created_at"], row["last_recalled_at"], HABIT_MANIFEST_DECAY_DAYS):
            continue
        content = row["content"]
        if row["description"]:
            title = row["description"]
        elif len(content) > 50:
            title = content[:50].rstrip() + "…"
        else:
            title = content
        manifest.append({
            "habit_id": row["id"],
            "title": title,
            "trigger_mode": "intelligently",
            "importance_score": row["importance_score"],
            "importance_label": _importance_label(row["importance_score"]),
        })
    return manifest


_VALID_IMPORTANCE_SCORES = (1, 2, 3)
_VALID_STATUSES = ("active", "archived")
_MAX_DESCRIPTION_LENGTH = 100


def _add_habit_with_conn(
    conn, content: str, importance_score: int = 3, status: str = "active"
) -> int:
    """振る舞いをINSERTしてhabit_idを返す（conn共有版）。バリデーションエラー時はValueError。

    新規habitはtrigger_mode='intelligently'（マニフェスト表示、詳細はon-demand取得）で
    作成される。常時注入層（'always'）への入場はupdate_habitのtrigger_mode変更経由の
    昇格ゲートを通過した場合のみ。
    """
    if not content or not content.strip():
        raise ValueError("content must not be empty")
    if importance_score not in _VALID_IMPORTANCE_SCORES:
        raise ValueError(
            f"importance_score must be one of: {', '.join(map(str, _VALID_IMPORTANCE_SCORES))}"
        )
    if status not in _VALID_STATUSES:
        raise ValueError(f"status must be one of: {', '.join(_VALID_STATUSES)}")
    cursor = conn.execute(
        "INSERT INTO habits (content, trigger_mode, importance_score, status) "
        "VALUES (?, ?, ?, ?)",
        (content, "intelligently", importance_score, status),
    )
    habit_id = cursor.lastrowid
    return habit_id


def add_habit(content: str, importance_score: int = 3, status: str = "active") -> dict:
    """振る舞いを追加する。

    Args:
        content: 振る舞いの内容（空文字不可）
        importance_score: 優先度（1/2/3のいずれか、既定3）
        status: 'active'/'archived'のいずれか（既定'active'）

    Returns:
        作成された振る舞い情報。DB更新成功後に~/.claude/rules配下への投影ファイル
        書き出しを試み、失敗時のみ"rules_projection"キーが付く（DB更新自体の成否には
        影響しない）
    """
    if not content or not content.strip():
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "content must not be empty",
            }
        }

    if importance_score not in _VALID_IMPORTANCE_SCORES:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": (
                    f"importance_score must be one of: "
                    f"{', '.join(map(str, _VALID_IMPORTANCE_SCORES))}"
                ),
            }
        }

    if status not in _VALID_STATUSES:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": f"status must be one of: {', '.join(_VALID_STATUSES)}",
            }
        }

    conn = get_connection()
    try:
        habit_id = _add_habit_with_conn(
            conn, content, importance_score=importance_score, status=status
        )
        write_receipt_service.mark_with_conn(conn, [("habit", habit_id)])
        conn.commit()

        result = {"habit_id": habit_id}

        from src.services import habit_projection
        habit_projection.export_and_annotate(result)

        return result

    except Exception as e:
        conn.rollback()
        return {
            "error": {
                "code": "DATABASE_ERROR",
                "message": str(e),
            }
        }
    finally:
        conn.close()


def get_habits(active: bool = True, habit_id: int | None = None) -> dict:
    """振る舞い一覧を取得する。habit_id指定時はその1件のみを取得する。

    Args:
        active: habit_id未指定時のみ有効。Trueのとき（既定）active=1の振る舞いのみ返す。
            全件（無効化済み含む）取得したい場合はFalseを明示的に渡す。
        habit_id: 指定時は該当habitのみ返す（activeは無視される）。取得と同時に
            last_recalled_atを現在時刻に更新する（intelligently層の参照実績記録）。

    Returns:
        振る舞い一覧とtotal_count（habit_id指定時はhabitsが0件または1件）
    """
    conn = get_connection()
    try:
        if habit_id is not None:
            conn.execute(
                "UPDATE habits SET last_recalled_at = CURRENT_TIMESTAMP WHERE id = ?",
                (habit_id,),
            )
            conn.commit()
            rows = conn.execute(
                "SELECT * FROM habits WHERE id = ?", (habit_id,)
            ).fetchall()
        elif active:
            rows = conn.execute(
                "SELECT * FROM habits WHERE active = 1 ORDER BY id"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM habits ORDER BY id"
            ).fetchall()

        habits = []
        for row in rows:
            habit = row_to_dict(row)
            habits.append({
                "habit_id": habit["id"],
                "content": habit["content"],
                "active": habit["active"],
                "created_at": habit["created_at"],
                "trigger_mode": habit["trigger_mode"],
                "description": habit["description"],
                "importance_score": habit["importance_score"],
                "last_recalled_at": habit["last_recalled_at"],
                "status": habit["status"],
            })

        result = {
            "habits": habits,
            "total_count": len(habits),
        }
        if habit_id is not None:
            # last_recalled_atの更新で、減衰してマニフェストから外れていたhabitが
            # 戻りうる。投影ファイルにも反映する（本文が変わらなければハッシュ一致で書かない）
            from src.services import habit_projection
            habit_projection.export_and_annotate(result)
        return result

    except Exception as e:
        return {
            "error": {
                "code": "DATABASE_ERROR",
                "message": str(e),
            }
        }
    finally:
        conn.close()


_VALID_TRIGGER_MODES = ("always", "intelligently")


def _always_pool_total_with_conn(conn) -> int:
    """有効（active=1 かつ status='active'）でtrigger_mode='always'なhabitのcontent合計文字数を返す。

    配信する集合（get_active_habit_contents_with_conn）と同じ条件で数える。
    """
    row = conn.execute(
        "SELECT COALESCE(SUM(LENGTH(content)), 0) AS total FROM habits "
        "WHERE active = 1 AND status = 'active' AND trigger_mode = 'always'"
    ).fetchone()
    return row["total"]


def _check_always_promotion_gate_with_conn(
    conn,
    *,
    pre_content: str,
    pre_trigger_mode: str,
    pre_active,
    content: str | None,
    trigger_mode: str | None,
    active: bool | None,
    pre_status: str = "active",
    status: str | None = None,
) -> dict | None:
    """always昇格ゲートを検査する。違反時はエラー辞書、問題なければNoneを返す。

    降格（'always'→'intelligently'）は無条件で通す。
    content・trigger_modeのいずれも指定しない純粋なactiveトグル（無効化/再有効化）は、
    既存データ（棚卸し未実施等）を巻き込まないよう短さ検査の対象外とする。
    それ以外——post_trigger_mode='always'として保存されるcontentを、content または
    trigger_modeの明示的な指定を伴って確定させる更新（昇格の瞬間・既にalwaysな
    habitへのcontent更新・trigger_mode='always'とactive=Falseの同時指定を含む）——は
    すべて、active状態に関わらず短さ検査（100字未満）を課す。これにより、
    「trigger_mode='always'とactive=Falseを同時指定してゲートをすり抜けてから
    再有効化する」経路、および「昇格後にtrigger_modeを指定せずcontentだけを
    100字以上へ伸長する」経路の両方を塞ぐ。
    プール合計の増分についてのラチェット検査は、更新後に active=True かつ
    status='active' の場合のみ課す（無効化・archived のentryは実際のプール集計に
    含まれないため）。
    """
    post_content = content if content is not None else pre_content
    post_trigger_mode = trigger_mode if trigger_mode is not None else pre_trigger_mode
    post_active = active if active is not None else bool(pre_active)
    post_status = status if status is not None else pre_status

    if post_trigger_mode != "always":
        return None

    is_content_or_mode_change = content is not None or trigger_mode is not None

    if is_content_or_mode_change and len(post_content) >= _ALWAYS_PROMOTION_MAX_CONTENT_CHARS:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": (
                    "trigger_mode='always'のcontentは"
                    f"{_ALWAYS_PROMOTION_MAX_CONTENT_CHARS}字未満である必要があります"
                    f"（現在{len(post_content)}字）。contentを圧縮するか、"
                    "要旨をdescriptionに分けてcontentを短くしてください。"
                ),
            }
        }

    if not post_active or post_status != "active":
        return None

    old_total = _always_pool_total_with_conn(conn)
    pre_in_pool = bool(pre_active) and pre_status == "active" and pre_trigger_mode == "always"
    new_total = old_total - (len(pre_content) if pre_in_pool else 0) + len(post_content)
    capacity = ALWAYS_POOL_CAPACITY

    if new_total > max(old_total, capacity):
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": (
                    f"この変更でalwaysプール合計が{new_total}字になり、"
                    f"定員{capacity}字・変更前合計{old_total}字のいずれも超えるため"
                    "拒否しました。contentを圧縮するか、他のalways振る舞いを"
                    "trigger_mode='intelligently'に降格してから再度実行してください。"
                ),
            }
        }

    return None


def update_habit(
    habit_id: int,
    content: str | None = None,
    active: bool | None = None,
    trigger_mode: str | None = None,
    description: str | None = None,
    importance_score: int | None = None,
    status: str | None = None,
) -> dict:
    """振る舞いを更新する。

    Args:
        habit_id: 振る舞いID
        content: 新しい内容（optional）
        active: 有効/無効フラグ（True/False、optional）
        trigger_mode: 'always'（全文を常時配信）または
            'intelligently'（マニフェストのみ表示、詳細はget_habits(habit_id=...)で
            on-demand取得）のいずれか（optional）。'intelligently'から'always'への
            昇格は_check_always_promotion_gate_with_connの検査を通過する必要がある
        description: intelligently層のマニフェスト表示に使う要旨（100文字以内、optional）
        importance_score: 優先度（1/2/3のいずれか、optional）
        status: 'active'/'archived'のいずれか（optional）

    Returns:
        更新された振る舞い情報。DB更新成功後に~/.claude/rules配下への投影ファイル
        書き出しを試み、失敗時のみ"rules_projection"キーが付く（DB更新自体の成否には
        影響しない）
    """
    if (
        content is None
        and active is None
        and trigger_mode is None
        and description is None
        and importance_score is None
        and status is None
    ):
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": (
                    "At least one of content, active, trigger_mode, description, "
                    "importance_score or status must be provided"
                ),
            }
        }

    if content is not None and not content.strip():
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "content must not be empty",
            }
        }

    if active is not None and not isinstance(active, bool):
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "active must be True or False",
            }
        }

    if trigger_mode is not None and trigger_mode not in _VALID_TRIGGER_MODES:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": f"trigger_mode must be one of: {', '.join(_VALID_TRIGGER_MODES)}",
            }
        }

    if description is not None and len(description) > _MAX_DESCRIPTION_LENGTH:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": f"description must be at most {_MAX_DESCRIPTION_LENGTH} characters",
            }
        }

    if importance_score is not None and importance_score not in _VALID_IMPORTANCE_SCORES:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": (
                    f"importance_score must be one of: "
                    f"{', '.join(map(str, _VALID_IMPORTANCE_SCORES))}"
                ),
            }
        }

    if status is not None and status not in _VALID_STATUSES:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": f"status must be one of: {', '.join(_VALID_STATUSES)}",
            }
        }

    conn = get_connection()
    try:
        # 存在チェックとalwaysプールのラチェット検査を書き込みと同じトランザクションで
        # 行う。DEFERREDのままだと並行する2つの昇格が同じ変更前合計を読んで両方通り、
        # プールがmax(変更前合計, 定員)を超えうる
        conn.execute("BEGIN IMMEDIATE")
        # 存在チェック
        row = conn.execute(
            "SELECT * FROM habits WHERE id = ?",
            (habit_id,),
        ).fetchone()
        if not row:
            conn.rollback()
            return {
                "error": {
                    "code": "NOT_FOUND",
                    "message": f"Habit with id {habit_id} not found",
                }
            }

        gate_error = _check_always_promotion_gate_with_conn(
            conn,
            pre_content=row["content"],
            pre_trigger_mode=row["trigger_mode"],
            pre_active=row["active"],
            content=content,
            trigger_mode=trigger_mode,
            active=active,
            pre_status=row["status"],
            status=status,
        )
        if gate_error is not None:
            conn.rollback()
            return gate_error

        # 動的SQL構築
        set_parts: list[str] = []
        values: list[Any] = []

        if content is not None:
            set_parts.append("content = ?")
            values.append(content)

        if active is not None:
            set_parts.append("active = ?")
            values.append(active)

        if trigger_mode is not None:
            set_parts.append("trigger_mode = ?")
            values.append(trigger_mode)

        if description is not None:
            set_parts.append("description = ?")
            values.append(description)

        if importance_score is not None:
            set_parts.append("importance_score = ?")
            values.append(importance_score)

        if status is not None:
            set_parts.append("status = ?")
            values.append(status)

        set_clause = ", ".join(set_parts)
        values.append(habit_id)

        always_before = always_habits_text(conn)
        conn.execute(
            f"UPDATE habits SET {set_clause} WHERE id = ?",
            tuple(values),
        )
        always_after = always_habits_text(conn)
        conn.commit()
        own_rule_writes.note(
            own_rule_writes.RuleWrite(own_rule_writes.HABITS, "", always_before, always_after)
        )

        # 更新後の振る舞いを取得
        row = conn.execute(
            "SELECT * FROM habits WHERE id = ?",
            (habit_id,),
        ).fetchone()
        if not row:
            raise Exception("Failed to retrieve updated habit")

        habit = row_to_dict(row)
        result = {
            "habit_id": habit["id"],
            "content": habit["content"],
            "active": habit["active"],
            "created_at": habit["created_at"],
            "trigger_mode": habit["trigger_mode"],
            "description": habit["description"],
            "importance_score": habit["importance_score"],
            "status": habit["status"],
        }

        from src.services import habit_projection
        habit_projection.export_and_annotate(result)

        return result

    except Exception as e:
        conn.rollback()
        return {
            "error": {
                "code": "DATABASE_ERROR",
                "message": str(e),
            }
        }
    finally:
        conn.close()
