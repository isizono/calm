"""手順カードのMCPツール2本（引く・開く / 書く）の実装。

カードの本文とタイトルは資材（materials）に置き、配達条件・状態・使われ方の数は
skill_cards に置く。本文が資材なので、検索・埋め込み・取り消し・書き出しは資材の
仕組みがそのまま効く。配達は hooks/skill_card_hook.py が行う。

ファイル由来のカード（~/.claude/skills/<名前>/ や ~/.claude/rules/*.md を取り込んだ
もの）は、元の場所を source_path に持つ。アーカイブ（または取り込み時の退避）で
元のファイルを CALM のデータディレクトリの下へ移し、Claude Code に読み込まれない
ようにする。移した先は archived_path に持ち、restore_file で元の場所へ戻せる。
ファイルの操作はこのサーバーが動いている機械の上で行う（リモート接続のクライアント
から呼んでも、動かすのはサーバー側の機械の ~/.claude である）。git の作業ツリーの
中のファイル（リポジトリに入っている .claude/rules 等）は移さない。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
from pathlib import Path

import yaml

from src import config
from src.db import get_connection, get_db_path
from src.services import subject_service
from src.services.embedding_service import (
    build_embedding_text,
    generate_and_store_embedding,
)
from src.services.material_service import _add_material_with_conn, update_material
from src.services.skill_card_rules import validate_triggers
from src.services.tag_service import validate_and_parse_tags
from src.services.title_validation import validate_title

_NAME_RE = re.compile(r"[a-z0-9-]{1,64}")
_VALID_KINDS = ("skill", "workflow", "rule")
_VALID_ORIGINS = ("ai", "human")
SUMMARY_MAX_LEN = 120
REASON_MAX_LEN = 200
CARD_TAG = "skill-card"
MATERIAL_SOURCE = "skill-card"
ARCHIVE_DIRNAME = "archived-files"

_FIX_HINTS = {
    "VALIDATION_ERROR": "引数を見直す",
    "NOT_FOUND": "get_skill_cardsで名前を確かめる（archivedはinclude_archived=Trueで出る）",
    "DUPLICATE": "既存のカードを直すときはaction='update'を使う",
    "CONFLICT": "get_skill_cardsで今の状態を確かめてからやり直す",
    "FILE_ERROR": "パスとファイルの状態を確かめる",
    "DATABASE_ERROR": "エラーメッセージを確認して引数を見直す",
}


def _reject(code: str, message: str, fix: str | None = None) -> dict:
    return {
        "ok": False,
        "error": {"code": code, "message": message, "fix": fix or _FIX_HINTS.get(code, "引数を見直す")},
    }


# ---------------------------------------------------------------------------
# 共通ヘルパー
# ---------------------------------------------------------------------------


def _fetch_card(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT c.*, m.title AS title, m.content AS body, m.retracted_at AS material_retracted_at "
        "FROM skill_cards c JOIN materials m ON m.id = c.material_id WHERE c.name = ?",
        (name,),
    ).fetchone()


def _card_to_dict(row: sqlite3.Row, *, with_body: bool) -> dict:
    card = {
        "name": row["name"],
        "title": row["title"],
        "summary": row["summary"],
        "kind": row["kind"],
        "triggers": json.loads(row["triggers_json"]),
        "origin": row["origin"],
        "status": row["status"],
        "source_path": row["source_path"],
        "archived_path": row["archived_path"],
        "archived_at": row["archived_at"],
        "archived_reason": row["archived_reason"],
        "delivered_count": row["delivered_count"],
        "inlined_count": row["inlined_count"],
        "opened_count": row["opened_count"],
        "last_delivered_at": row["last_delivered_at"],
        "last_opened_at": row["last_opened_at"],
        "body_chars": len(row["body"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if row["material_retracted_at"]:
        card["body_retracted"] = True
    if with_body:
        card["body"] = row["body"]
    return card


def _validate_summary(summary: str | None) -> str | None:
    if summary is None or not summary.strip():
        return "summary（いつ・何に使うかの一行）は必須です"
    if len(summary) > SUMMARY_MAX_LEN:
        return f"summary は{SUMMARY_MAX_LEN}字以内にしてください（{len(summary)}字）"
    return None


def _parse_triggers(triggers) -> dict:
    if isinstance(triggers, str):
        try:
            triggers = json.loads(triggers)
        except json.JSONDecodeError as e:
            raise ValueError(f"triggers のJSONが読めません: {e}") from e
    return validate_triggers(triggers)


def _with_card_tag(tags: list[str]) -> list[str]:
    return tags if CARD_TAG in [t.strip() for t in tags] else [*tags, CARD_TAG]


def _archive_root() -> Path:
    return Path(get_db_path()).expanduser().parent / ARCHIVE_DIRNAME


def _resolve_source(path: str) -> tuple[Path, str]:
    """取り込み・退避の対象にしてよいファイルかを確かめ、(実体のパス, kind) を返す。

    対象は次の2つだけ（プラグインの skill と、habits の投影ファイルは対象外）:
    - <どこか>/.claude/skills/<名前>/ （SKILL.md を持つディレクトリ。SKILL.md を指してもよい）
    - <どこか>/.claude/rules/ の下の .md ファイル

    場所の形は、渡されたパス（リンクを辿る前）と実体のパスのどちらかで満たせばよい。
    ~/.claude/skills や ~/.claude/rules を dotfiles へのリンクで置く構成でも、Claude Code が
    読んでいる場所を指せば扱える。ただし指した先そのもの（skill のディレクトリ・ルールの
    ファイル）がリンクなら扱わない。返すのは実体のパス。
    """
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise ValueError("path は絶対パスにしてください")
    if p.is_symlink():
        raise ValueError("シンボリックリンクは扱いません。リンク先を指してください")
    if p.name == "SKILL.md":
        p = p.parent
        if p.is_symlink():
            raise ValueError("シンボリックリンクは扱いません。リンク先を指してください")
    resolved = p.resolve()
    # '..' を含むパスは、リンクを辿る前の字面と実体とで指す場所が食い違いうる
    # （リンクの下の '..' はリンク先の親へ行く）ので、字面の形では認めない
    candidates = (resolved,) if ".." in p.parts else (Path(os.path.normpath(p)), resolved)
    if resolved.is_dir():
        if not (resolved / "SKILL.md").is_file():
            raise ValueError(f"{resolved} に SKILL.md がありません")
        if not any(c.parent.name == "skills" and c.parent.parent.name == ".claude" for c in candidates):
            raise ValueError("skill は .claude/skills/<名前>/ の形の場所だけ扱えます（プラグインの skill は対象外）")
        return resolved, "skill"
    if resolved.is_file():
        if resolved.suffix != ".md":
            raise ValueError("ルールは .md ファイルだけ扱えます")
        habits_path = Path(config.HABITS_RULES_PATH).expanduser().resolve()
        if resolved == habits_path:
            raise ValueError("habits の投影ファイルはカードにせず、habit 側で止めてください")
        for candidate in candidates:
            for parent in candidate.parents:
                if parent.name == "rules" and parent.parent.name == ".claude":
                    return resolved, "rule"
        raise ValueError("ルールは .claude/rules/ の下の .md ファイルだけ扱えます")
    raise ValueError(f"{resolved} が見つかりません")


def _read_source_text(p: Path) -> str:
    target = p / "SKILL.md" if p.is_dir() else p
    return target.read_text(encoding="utf-8")


def _frontmatter(text: str) -> dict:
    """先頭の YAML frontmatter から name / description を読む（文字列のものだけ）。"""
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    try:
        data = yaml.safe_load(text[3:end])
    except yaml.YAMLError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        key: " ".join(data[key].split())
        for key in ("name", "description")
        if isinstance(data.get(key), str) and data[key].strip()
    }


def _inside_git_worktree(p: Path) -> bool:
    return any((parent / ".git").exists() for parent in [p, *p.parents])


def _retire_refusal(name: str, source: Path) -> str | None:
    """何も動かす前に分かる、退避しない理由。退避してよければ None。

    git の作業ツリーの中にあるファイルは移さない（リポジトリから消すことになる）。
    """
    if _inside_git_worktree(source):
        return f"{source} は git の作業ツリーの中にあるので移しません（リポジトリ側で消してください）"
    dest = _archive_root() / name / source.name
    if dest.exists():
        return f"退避先 {dest} が既にあります"
    return None


def _retire_file(name: str, source: Path) -> Path:
    """元のファイルを退避先へ移し、移した先を返す。_retire_refusal が理由を返すときは移さない。"""
    refusal = _retire_refusal(name, source)
    if refusal:
        raise PermissionError(refusal)
    dest = _archive_root() / name / source.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(dest))
    return dest


def _put_file_back(archived: Path, source: Path) -> None:
    if source.exists():
        raise FileExistsError(f"元の場所 {source} に既にファイルがあります")
    if not archived.exists():
        raise FileNotFoundError(f"退避したファイル {archived} が見つかりません")
    source.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(archived), str(source))


# ---------------------------------------------------------------------------
# 引く・開く
# ---------------------------------------------------------------------------


def get_skill_cards(
    name: str | None = None,
    query: str | None = None,
    include_archived: bool = False,
) -> dict:
    """name で1枚を開く（本文つき。開いた回数を数える）か、query・一覧で探す（本文なし）。"""
    conn = get_connection()
    try:
        if name is not None:
            row = _fetch_card(conn, name)
            if row is None:
                return _reject("NOT_FOUND", f"カード {name!r} はありません")
            conn.execute(
                "UPDATE skill_cards SET opened_count = opened_count + 1, "
                "last_opened_at = CURRENT_TIMESTAMP WHERE id = ?",
                (row["id"],),
            )
            conn.commit()
            opened = _fetch_card(conn, name)
            if opened is None:  # 開いた直後に別のセッションが消した
                return _reject("NOT_FOUND", f"カード {name!r} はありません")
            return {"ok": True, "cards": [_card_to_dict(opened, with_body=True)]}

        sql = (
            "SELECT c.*, m.title AS title, m.content AS body, m.retracted_at AS material_retracted_at "
            "FROM skill_cards c JOIN materials m ON m.id = c.material_id WHERE 1=1"
        )
        params: list = []
        if not include_archived:
            sql += " AND c.status = 'active'"
        if query:
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{escaped}%"
            sql += (
                " AND (c.name LIKE ? ESCAPE '\\' OR m.title LIKE ? ESCAPE '\\'"
                " OR c.summary LIKE ? ESCAPE '\\' OR c.triggers_json LIKE ? ESCAPE '\\')"
            )
            params += [like, like, like, like]
        sql += " ORDER BY c.status, c.name"
        rows = conn.execute(sql, params).fetchall()
        return {"ok": True, "cards": [_card_to_dict(r, with_body=False) for r in rows]}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 書く
# ---------------------------------------------------------------------------


def write_skill_card(
    name: str,
    action: str,
    title: str | None = None,
    summary: str | None = None,
    body: str | None = None,
    kind: str | None = None,
    triggers=None,
    tags: list[str] | None = None,
    origin: str | None = None,
    path: str | None = None,
    retire_file: bool = False,
    restore_file: bool = False,
    reason: str | None = None,
) -> dict:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        return _reject("VALIDATION_ERROR", "name は英小文字・数字・ハイフンで64字以内にしてください")
    if action == "create":
        return _create(name, title, summary, body, kind, triggers, tags, origin)
    if action == "import_file":
        return _import_file(name, path, title, summary, triggers, tags, retire_file)
    if action == "update":
        return _update(name, title, summary, body, kind, triggers, tags)
    if action == "archive":
        return _archive(name, reason)
    if action == "restore":
        return _restore(name, restore_file)
    return _reject("VALIDATION_ERROR", f"action {action!r} は使えません")


def _insert_card(
    *,
    name: str,
    title: str,
    summary: str,
    body: str,
    kind: str,
    triggers: dict,
    tags: list[str],
    origin: str,
    source_path: str | None = None,
) -> dict:
    """資材とカードを1つのトランザクションで作る。"""
    title_err = validate_title(title)
    if title_err:
        return _reject("VALIDATION_ERROR", title_err["error"]["message"])
    if not body or not body.strip():
        return _reject("VALIDATION_ERROR", "body（手順の本文）は必須です")
    tags = _with_card_tag(tags)
    parsed = validate_and_parse_tags(tags, required=True)
    if isinstance(parsed, dict):
        return _reject("VALIDATION_ERROR", parsed["error"]["message"])
    if not any(ns == "domain" for ns, _ in parsed):
        return _reject("VALIDATION_ERROR", "tags に domain: のタグを1つ入れてください")

    conn = get_connection()
    try:
        if conn.execute("SELECT 1 FROM skill_cards WHERE name = ?", (name,)).fetchone():
            return _reject("DUPLICATE", f"カード {name!r} は既にあります")
        created = _add_material_with_conn(conn, title, body, tags, MATERIAL_SOURCE)
        if "error" in created:
            conn.rollback()
            return _reject("VALIDATION_ERROR", created["error"]["message"])
        material_id = created["material_id"]
        conn.execute(
            "INSERT INTO skill_cards (name, material_id, summary, kind, triggers_json, origin, source_path) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, material_id, summary, kind, json.dumps(triggers, ensure_ascii=False), origin, source_path),
        )
        subject_service.autolink_in_write_with_conn(conn, [("material", material_id)])
        conn.commit()
    except sqlite3.IntegrityError as e:
        conn.rollback()
        if "skill_cards.source_path" in str(e):
            return _reject("DUPLICATE", f"{source_path} は既に別のカードとして取り込まれています")
        return _reject("DUPLICATE" if "UNIQUE" in str(e) else "DATABASE_ERROR", str(e))
    except sqlite3.Error as e:
        conn.rollback()
        return _reject("DATABASE_ERROR", str(e))
    finally:
        conn.close()

    tag_text = " ".join(created["tag_strings"])
    generate_and_store_embedding(
        "material", material_id, build_embedding_text(created["title"], created["content"], tag_text)
    )
    return _get_one(name)


def _get_one(name: str) -> dict:
    conn = get_connection()
    try:
        row = _fetch_card(conn, name)
        if row is None:
            return _reject("NOT_FOUND", f"カード {name!r} はありません")
        return {"ok": True, "card": _card_to_dict(row, with_body=False)}
    finally:
        conn.close()


def _create(name, title, summary, body, kind, triggers, tags, origin) -> dict:
    if kind not in _VALID_KINDS:
        return _reject("VALIDATION_ERROR", f"kind は {list(_VALID_KINDS)} のどれかにしてください")
    origin = origin or "ai"
    if origin not in _VALID_ORIGINS:
        return _reject("VALIDATION_ERROR", "origin は 'ai'（自分で書いた）か 'human'（人が書いた・言った）です")
    summary_err = _validate_summary(summary)
    if summary_err:
        return _reject("VALIDATION_ERROR", summary_err)
    if title is None:
        return _reject("VALIDATION_ERROR", "title は必須です")
    if not tags:
        return _reject("VALIDATION_ERROR", "tags（domain: を含む）は必須です")
    try:
        parsed_triggers = _parse_triggers(triggers)
    except ValueError as e:
        return _reject("VALIDATION_ERROR", str(e))
    return _insert_card(
        name=name, title=title, summary=summary, body=body, kind=kind,
        triggers=parsed_triggers, tags=tags, origin=origin,
    )


def _import_file(name, path, title, summary, triggers, tags, retire_file) -> dict:
    if not path:
        return _reject("VALIDATION_ERROR", "import_file には path が必要です")
    try:
        source, kind = _resolve_source(path)
        text = _read_source_text(source)
    except (ValueError, OSError, UnicodeDecodeError) as e:
        return _reject("FILE_ERROR", str(e))
    front = _frontmatter(text)
    title = title or front.get("name") or source.stem
    summary = summary or (front.get("description") or "")[:SUMMARY_MAX_LEN]
    summary_err = _validate_summary(summary)
    if summary_err:
        return _reject("VALIDATION_ERROR", summary_err)
    if not tags:
        return _reject("VALIDATION_ERROR", "tags（domain: を含む）は必須です")
    try:
        parsed_triggers = _parse_triggers(triggers)
    except ValueError as e:
        return _reject("VALIDATION_ERROR", str(e))
    conn = get_connection()
    try:
        dup = conn.execute(
            "SELECT name FROM skill_cards WHERE source_path = ?", (str(source),)
        ).fetchone()
    finally:
        conn.close()
    if dup:
        return _reject("DUPLICATE", f"{source} は既にカード {dup['name']!r} として取り込まれています")

    if retire_file and kind == "skill":
        extra = sorted(f.name for f in source.iterdir() if f.name != "SKILL.md")
        if extra:
            return _reject(
                "VALIDATION_ERROR",
                f"{source} には SKILL.md 以外のファイル（{', '.join(extra[:5])}）があり、退避すると本文から"
                "参照できなくなります。retire_file なしで取り込むか、使い終わったなら archive してください",
            )
    result = _insert_card(
        name=name, title=title, summary=summary, body=text, kind=kind,
        triggers=parsed_triggers, tags=tags, origin="file", source_path=str(source),
    )
    if not result.get("ok") or not retire_file:
        return result
    retired = _retire_and_record(name, source, archive=False, reason=None)
    if retired.get("ok"):
        return retired
    # カードはできている。ファイルは元の場所に残ったので、その旨を添えて成功で返す
    result["warning"] = (
        "カードは作ったが、元のファイルは退避できず元の場所に残っている（"
        + retired["error"]["message"]
        + "）。退避先が埋まっているならそれを片付けてから archive する。git の作業ツリーの中ならファイルはリポジトリ側で片付ける"
    )
    return result


def _retire_and_record(name: str, source: Path, *, archive: bool, reason: str | None) -> dict:
    """元のファイルを退避し、カードに退避先（と、archive なら状態）を書く。DBに書けなければ戻す。"""
    try:
        dest = _retire_file(name, source)
    except OSError as e:
        return _reject("FILE_ERROR", f"元のファイルを移せませんでした: {e}")
    conn = get_connection()
    try:
        if archive:
            conn.execute(
                "UPDATE skill_cards SET status = 'archived', archived_at = CURRENT_TIMESTAMP, "
                "archived_reason = ?, archived_path = ?, updated_at = CURRENT_TIMESTAMP WHERE name = ?",
                (reason, str(dest), name),
            )
        else:
            conn.execute(
                "UPDATE skill_cards SET archived_path = ?, updated_at = CURRENT_TIMESTAMP WHERE name = ?",
                (str(dest), name),
            )
        conn.commit()
    except sqlite3.Error as e:
        conn.rollback()
        try:
            _put_file_back(dest, source)
        except OSError as back_err:
            return _reject(
                "DATABASE_ERROR",
                f"{e}。退避したファイルを元へ戻せず {dest} に残っている（{back_err}）。手で {source} へ戻すこと",
            )
        return _reject("DATABASE_ERROR", str(e))
    finally:
        conn.close()
    return _get_one(name)


def _update(name, title, summary, body, kind, triggers, tags) -> dict:
    if all(v is None for v in (title, summary, body, kind, triggers, tags)):
        return _reject("VALIDATION_ERROR", "変える項目を1つ以上渡してください")
    if kind is not None and kind not in _VALID_KINDS:
        return _reject("VALIDATION_ERROR", f"kind は {list(_VALID_KINDS)} のどれかにしてください")
    if summary is not None:
        summary_err = _validate_summary(summary)
        if summary_err:
            return _reject("VALIDATION_ERROR", summary_err)
    if body is not None and not body.strip():
        return _reject("VALIDATION_ERROR", "body を空にはできません")
    parsed_triggers = None
    if triggers is not None:
        try:
            parsed_triggers = _parse_triggers(triggers)
        except ValueError as e:
            return _reject("VALIDATION_ERROR", str(e))
    if tags is not None:
        tags = _with_card_tag(tags)
        parsed = validate_and_parse_tags(tags, required=True)
        if isinstance(parsed, dict):
            return _reject("VALIDATION_ERROR", parsed["error"]["message"])
        if not any(ns == "domain" for ns, _ in parsed):
            return _reject("VALIDATION_ERROR", "tags に domain: のタグを1つ入れてください")

    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT c.id, c.material_id, m.retracted_at FROM skill_cards c "
            "JOIN materials m ON m.id = c.material_id WHERE c.name = ?",
            (name,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return _reject("NOT_FOUND", f"カード {name!r} はありません")
    if row["retracted_at"] is not None:
        return _reject(
            "CONFLICT",
            f"カード {name!r} の本文（資材）は取り消されているので更新できない",
            fix="archive して別の name で作り直す（ファイル由来なら同じファイルからは取り込み直せない）",
        )

    material_changed = title is not None or body is not None or tags is not None
    if material_changed:
        updated = update_material(row["material_id"], content=body, title=title, tags=tags)
        if "error" in updated:
            return _reject("VALIDATION_ERROR", updated["error"]["message"])
    if not (summary is not None or kind is not None or parsed_triggers is not None):
        return _get_one(name)

    sets, params = [], []
    if summary is not None:
        sets.append("summary = ?")
        params.append(summary)
    if kind is not None:
        sets.append("kind = ?")
        params.append(kind)
    if parsed_triggers is not None:
        sets.append("triggers_json = ?")
        params.append(json.dumps(parsed_triggers, ensure_ascii=False))
    conn = get_connection()
    try:
        conn.execute(
            f"UPDATE skill_cards SET {', '.join([*sets, 'updated_at = CURRENT_TIMESTAMP'])} WHERE id = ?",
            (*params, row["id"]),
        )
        conn.commit()
    except sqlite3.Error as e:
        conn.rollback()
        if material_changed:
            # 資材（本文・題・タグ）は先に書けている。同じ引数でもう一度 update すれば揃う
            return _reject(
                "DATABASE_ERROR",
                f"{e}。本文・題・タグは更新済みだが、summary・kind・triggers は古いまま。"
                "同じ引数でもう一度 update すれば揃う",
            )
        return _reject("DATABASE_ERROR", str(e))
    finally:
        conn.close()
    return _get_one(name)


def _archive(name: str, reason: str | None) -> dict:
    if reason is not None and len(reason) > REASON_MAX_LEN:
        return _reject("VALIDATION_ERROR", f"reason は{REASON_MAX_LEN}字以内にしてください")
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT status, source_path, archived_path FROM skill_cards WHERE name = ?", (name,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return _reject("NOT_FOUND", f"カード {name!r} はありません")
    if row["status"] == "archived":
        return _reject("CONFLICT", f"カード {name!r} は既にアーカイブ済みです")

    # ファイル由来で、元のファイルがまだ読み込まれる場所にあるなら一緒に退避する。
    # 動かす前から退避しないと分かる（git の作業ツリーの中・退避先が埋まっている）ときは、
    # ファイルに触らずカードのアーカイブだけやり遂げて警告を添える。動かしている途中の失敗は
    # カードを active のまま FILE_ERROR で返す（ファイルがどこにあるか分からなくなるため）
    warning = None
    if row["source_path"] and not row["archived_path"]:
        source = Path(row["source_path"])
        if source.exists():
            refusal = _retire_refusal(name, source)
            if refusal is None:
                return _retire_and_record(name, source, archive=True, reason=reason)
            warning = (
                f"カードはアーカイブしたが、元のファイルは移さず元の場所に残していて、Claude Code はまだ読み込む（{refusal}）。"
                "読ませたくないならファイルを手で片付ける。このカードが元の場所を持ち続けるので、"
                "同じファイルは別のカードとして取り込み直せない（戻すなら restore）"
            )

    conn = get_connection()
    try:
        conn.execute(
            "UPDATE skill_cards SET status = 'archived', archived_at = CURRENT_TIMESTAMP, "
            "archived_reason = ?, updated_at = CURRENT_TIMESTAMP WHERE name = ?",
            (reason, name),
        )
        conn.commit()
    except sqlite3.Error as e:
        conn.rollback()
        return _reject("DATABASE_ERROR", str(e))
    finally:
        conn.close()
    result = _get_one(name)
    if warning and result.get("ok"):
        result["warning"] = warning
    return result


def _restore(name: str, restore_file: bool) -> dict:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT status, source_path, archived_path FROM skill_cards WHERE name = ?", (name,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return _reject("NOT_FOUND", f"カード {name!r} はありません")
    if row["status"] == "active" and not restore_file:
        return _reject("CONFLICT", f"カード {name!r} はアーカイブされていません")
    if restore_file and not row["archived_path"]:
        return _reject("CONFLICT", f"カード {name!r} には退避したファイルがありません")

    if restore_file:
        try:
            _put_file_back(Path(row["archived_path"]), Path(row["source_path"]))
        except OSError as e:
            return _reject("FILE_ERROR", f"ファイルを元の場所へ戻せませんでした: {e}")

    conn = get_connection()
    try:
        conn.execute(
            "UPDATE skill_cards SET status = 'active', archived_at = NULL, archived_reason = NULL, "
            + ("archived_path = NULL, " if restore_file else "")
            + "updated_at = CURRENT_TIMESTAMP WHERE name = ?",
            (name,),
        )
        conn.commit()
    except sqlite3.Error as e:
        conn.rollback()
        if restore_file:
            try:
                _retire_file(name, Path(row["source_path"]))
            except OSError as back_err:
                return _reject(
                    "DATABASE_ERROR",
                    f"{e}。ファイルは {row['source_path']} へ戻したが、カードの記録は更新できず、"
                    f"退避先へ移し直すこともできなかった（{back_err}）。カードの archived_path は古い",
                )
        return _reject("DATABASE_ERROR", str(e))
    finally:
        conn.close()
    return _get_one(name)
