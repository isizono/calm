"""CALMとcanon（チームの公式文書置き場）をつなぐ。

canonとのやりとりの形（記録の書き方・HTTPの道筋）はCALMの中には持たず、部品
``canon_protocol`` に任せる。ここでやるのは、CALMの記録を ``canon_protocol`` の
Document に直すことと、手元の一覧ファイル（載せていいもの）に従って上げ直すことだけ。

設定（環境変数）:

- ``CALM_CANON_URL``: canonサーバーのURL。未設定ならcanonまわりは一切動かない
- ``CALM_CANON_TOKEN``: canonで発行したトークン
- ``CALM_CANON_PUBLISH_LIST``: 一覧ファイルのパス（既定はDBと同じフォルダの ``canon-publish.txt``）
- ``CALM_CANON_SYNC_INTERVAL``: 自動の上げ直しの間隔（秒、既定300。0で止める）

最後に上げた版は、DBと同じフォルダの ``canon-state.json`` に持つ（DBの形は変えない）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

from canon_protocol import (
    DEFAULT_FILENAME,
    STATUS_MERGED,
    STATUS_REJECTED,
    Answer,
    CanonClient,
    CanonError,
    Conflict,
    Document,
    EditRequest,
    ProtocolError,
    Question,
    compute_version,
    parse_publish_list,
)
from canon_protocol.publish_list import Entry

from src.db import get_connection, get_db_path, row_to_dict
from src.env_compat import env_get
from src.services import citation_renderer
from src.services.citations_pure import check_target_exists, convert_raw_to_cite
from src.services.export_bundle_service import _mask_residual_raw_literals
from src.services.export_candidate_service import _fetch_rows_for_type_with_conn

logger = logging.getLogger(__name__)

STATE_FILENAME = "canon-state.json"
DEFAULT_SYNC_INTERVAL = 300
PULLED_TAGS = ["domain:canon"]

_lock = threading.Lock()


class CanonNotConfigured(RuntimeError):
    pass


def is_configured() -> bool:
    return bool(env_get("CALM_CANON_URL"))


def make_client() -> CanonClient:
    url = env_get("CALM_CANON_URL")
    if not url:
        raise CanonNotConfigured("CALM_CANON_URL が設定されていない")
    return CanonClient(url, env_get("CALM_CANON_TOKEN"))


def _data_dir() -> Path:
    return Path(get_db_path()).expanduser().resolve().parent


def publish_list_path() -> Path:
    configured = env_get("CALM_CANON_PUBLISH_LIST")
    return Path(configured).expanduser() if configured else _data_dir() / DEFAULT_FILENAME


def state_path() -> Path:
    return _data_dir() / STATE_FILENAME


def sync_interval() -> int:
    raw = env_get("CALM_CANON_SYNC_INTERVAL", str(DEFAULT_SYNC_INTERVAL))
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_SYNC_INTERVAL


# --- 状態ファイル ---


def _load_state() -> dict[str, dict]:
    path = state_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("canon-state.json を読めないので空として扱う", exc_info=True)
        return {}
    pushed = data.get("pushed") if isinstance(data, dict) else None
    return pushed if isinstance(pushed, dict) else {}


def _save_state(pushed: dict[str, dict]) -> None:
    path = state_path()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"pushed": pushed}, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


# --- CALMの記録 → Document ---

_TYPES = ("material", "decision", "topic", "log")


def _readable(conn, text: str | None) -> str:
    """本文の内部参照を、canonの読み手に通じる形（題名だけ）にする。"""
    if not text:
        return ""
    step1, _ = convert_raw_to_cite(text, target_validator=lambda t, i: check_target_exists(conn, t, i))
    step2 = citation_renderer.expand(step1, "readable", conn)
    step3, _ = _mask_residual_raw_literals(step2)
    return step3


def render_calm_record(conn, etype: str, entity_id: int) -> tuple[str, str] | None:
    """CALMの記録を (題, 本文) にする。無い・取り消し済みなら None。"""
    if etype not in _TYPES:
        raise ValueError(f"canonに載せられない種類: {etype}")
    rows = _fetch_rows_for_type_with_conn(conn, etype, [entity_id])
    if not rows:
        return None
    row = row_to_dict(rows[0])
    if row.get("retracted_at"):
        return None
    title = _readable(conn, row.get("resolved_title") or row.get("title") or "")
    if etype == "decision":
        body = (
            "## 決定\n\n" + _readable(conn, row.get("decision")).strip() + "\n\n"
            "## 理由\n\n" + _readable(conn, row.get("reason")).strip() + "\n"
        )
    else:
        field_name = "description" if etype == "topic" else "content"
        body = _readable(conn, row.get(field_name)).strip() + "\n"
    return title.strip(), body


_HEADING_RE = re.compile(r"^#\s+(.+?)\s*#*\s*$")


def render_file(path: Path) -> tuple[str, str]:
    """mdファイルを (題, 本文) にする。題は先頭の見出し、無ければファイル名。"""
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    for line in text.split("\n"):
        if not line.strip():
            continue
        m = _HEADING_RE.match(line)
        return (m.group(1) if m else path.stem), text
    return path.stem, text


def _resolve_file(list_dir: Path, ref: str) -> Path:
    target = (list_dir / ref).resolve()
    if not target.is_relative_to(list_dir.resolve()):
        raise ProtocolError(f"一覧のフォルダの外は載せられない: {ref}")
    return target


def render_entry(conn, entry: Entry, list_dir: Path) -> Document | None:
    """一覧の1行を、載せる Document にする。出どころが無くなっていれば None。"""
    if entry.scheme == "calm":
        etype, entity_id = entry.calm_ref()
        rendered = render_calm_record(conn, etype, entity_id)
    else:
        path = _resolve_file(list_dir, entry.ref)
        rendered = render_file(path) if path.is_file() else None
    if rendered is None:
        return None
    title, body = rendered
    return Document(space=entry.space, path=entry.path, title=title, body=body, source=entry.source)


# --- 上げ直し ---


@dataclass
class PublishReport:
    pushed: list[str] = field(default_factory=list)
    unchanged: int = 0
    removed: list[str] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    dry_run: bool = False

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v or k in ("unchanged", "dry_run")}


def publish(dry_run: bool = False, client: CanonClient | None = None) -> dict:
    """一覧に従って、変わったものを上げ、一覧から外れたものを下ろす。

    上げるときは、前回上げた版を Base-Version に付ける。canon側で先に変わっていれば
    409が返るので、上書きせず conflicts に積む（canonの今の版が上げようとした版と同じなら、
    前回の上げが届いていたとみなして済みにする）。canon側で担当が別の人に替わっていると
    403が返り、errors に積む。
    状態ファイルは1件上げるたび・下ろすたびに書き、途中で止まっても上げた分は覚えておく。
    """
    report = PublishReport(dry_run=dry_run)
    list_path = publish_list_path()
    if not list_path.exists():
        report.warnings.append(f"一覧ファイルが無い: {list_path}")
        return report.to_dict()
    try:
        plist = parse_publish_list(list_path.read_text(encoding="utf-8"))
    except (OSError, ProtocolError) as e:
        report.errors.append({"target": str(list_path), "message": str(e)})
        return report.to_dict()
    report.warnings.extend(plist.warnings)
    client = client or (None if dry_run else make_client())

    with _lock:
        state = _load_state()
        wanted: set[str] = set()
        conn = get_connection(load_vec=False)
        try:
            docs: list[tuple[Entry, Document | None]] = []
            for entry in plist.entries:
                try:
                    docs.append((entry, render_entry(conn, entry, list_path.parent)))
                except (OSError, ProtocolError, ValueError) as e:
                    report.errors.append({"target": entry.target, "message": str(e)})
                    wanted.add(entry.target)  # 読めないだけで外したわけではないので下ろさない
        finally:
            conn.close()

        for entry, doc in docs:
            wanted.add(entry.target)
            if doc is None:
                report.missing.append(entry.source)
                continue
            prev = state.get(entry.target)
            if prev and prev.get("version") == doc.version and prev.get("source") == doc.source:
                report.unchanged += 1
                continue
            if dry_run:
                report.pushed.append(entry.target)
                continue
            doc.base_version = prev.get("version") if prev else None
            try:
                client.put_document(doc)  # type: ignore[union-attr]
            except Conflict as e:
                if not _already_there(client, doc):
                    report.conflicts.append({"target": entry.target, "message": e.message})
                    continue
            except Exception as e:  # noqa: BLE001 — 1件の失敗で残りを止めない
                report.errors.append({"target": entry.target, "message": str(e)})
                continue
            state[entry.target] = {"version": doc.version, "source": doc.source}
            _save_state(state)
            report.pushed.append(entry.target)

        for target in sorted(set(state) - wanted):
            if dry_run:
                report.removed.append(target)
                continue
            space, path = target.split(":", 1)
            try:
                client.delete_document(space, path)  # type: ignore[union-attr]
            except CanonError as e:
                if e.status != 404:
                    report.errors.append({"target": target, "message": str(e)})
                    continue
            except Exception as e:  # noqa: BLE001
                report.errors.append({"target": target, "message": str(e)})
                continue
            del state[target]
            _save_state(state)
            report.removed.append(target)
    return report.to_dict()


def _already_there(client, doc: Document) -> bool:
    """409のとき、canonの今の版が上げようとした版と同じか（前回の上げが届いていたか）。"""
    try:
        return client.get_document(doc.space, doc.path).version == doc.version
    except Exception:  # noqa: BLE001
        return False


# --- 質問・取り寄せ・受け箱 ---


def _hit_dict(h) -> dict:
    return {"space": h.space, "path": h.path, "title": h.title, "heading": h.heading,
            "snippet": h.snippet, "version": h.version}


def ask(question: str, space: str, path: str = "", queue: str = "auto") -> dict:
    hits, queued = make_client().ask(Question(space=space, path=path, body=question), queue=queue)
    result: dict = {"hits": [_hit_dict(h) for h in hits]}
    if queued is not None:
        result["queued"] = {"id": queued.id, "status": queued.status}
    return result


def my_questions() -> list[dict]:
    out = []
    for q, a in make_client().my_questions():
        item = {"id": q.id, "space": q.space, "path": q.path, "question": q.body, "status": q.status}
        if a is not None:
            item["answer"] = a.body
            item["answered_by"] = a.answered_by
        out.append(item)
    return out


def pull(space: str, path: str) -> dict:
    """canonの文書を取り寄せ、そのときの写しをCALMの資材として残す（読むだけの写し）。

    出どころ（source）には、どの文書のどの版かを書く。canon側が後で変わっても、
    この写しは書き換えない（使ったときの中身を残すため）。
    """
    from src.services.material_service import add_material

    doc = make_client().get_document(space, path)
    source = f"canon:{doc.space}:{doc.path}@{doc.version}"
    title = (doc.title or doc.path)[:28]
    content = (
        f"canonの文書 {doc.space}:{doc.path} の写し（版 {doc.version}"
        + (f"、更新 {doc.updated}" if doc.updated else "")
        + "）。読むだけの写しで、直すときはcanonに修正依頼を出す。\n\n"
        + doc.body
    )
    result = add_material(title=f"[canon] {title}", content=content, tags=PULLED_TAGS, source=source)
    return {"material": result, "space": doc.space, "path": doc.path, "version": doc.version, "editor": doc.editor}


def inbox() -> dict:
    questions, edit_requests = make_client().inbox()
    return {
        "questions": [{"id": q.id, "space": q.space, "path": q.path, "question": q.body, "asker": q.asker}
                      for q in questions],
        "edit_requests": [{"id": r.id, "space": r.space, "path": r.path, "title": r.title,
                           "proposer": r.proposer, "base_version": r.base_version, "body": r.body}
                          for r in edit_requests],
    }


def answer(question_id: str, body: str) -> dict:
    q = make_client().answer(Answer(in_reply_to=question_id, body=body))
    return {"id": q.id, "status": q.status}


def request_edit(space: str, path: str, base_version: str, body: str, title: str = "") -> dict:
    r = make_client().request_edit(EditRequest(space=space, path=path, base_version=base_version,
                                               body=body, title=title))
    return {"id": r.id, "status": r.status}


def _source_of_target(target: str) -> str | None:
    list_path = publish_list_path()
    if list_path.exists():
        try:
            for entry in parse_publish_list(list_path.read_text(encoding="utf-8")).entries:
                if entry.target == target:
                    return entry.source
        except (OSError, ProtocolError):
            pass
    return _load_state().get(target, {}).get("source")


def merge_edit_request(request_id: str) -> dict:
    """修正依頼を手元に取り込み、canonでは取り込み済みにする。

    取り込めるのは、出どころがCALMの資材か一覧のフォルダのmdファイルのものだけ。
    決定・トピック・ログは書き換えない（決定は新しい決定で置き換えるもの）。
    手元の今の版が依頼の Base-Version と違えば、先に手元が変わっているので止める。
    取り込んだ中身は、次の上げ直しでcanonに載る。
    """
    client = make_client()
    req = client.get_edit_request(request_id)
    target = f"{req.space}:{req.path}"
    source = _source_of_target(target)
    if source is None:
        return {"error": {"code": "NOT_MINE", "message": f"{target} は手元の一覧に無い"}}

    if source.startswith("calm:material:"):
        material_id = int(source.rsplit(":", 1)[1])
        conn = get_connection(load_vec=False)
        try:
            current = render_calm_record(conn, "material", material_id)
        finally:
            conn.close()
        if current is None:
            return {"error": {"code": "NOT_FOUND", "message": f"出どころ {source} が無い"}}
        if compute_version(*current) != req.base_version:
            return {"error": {"code": "CONFLICT", "message": "手元が依頼のもとにした版から変わっている"}}
        if _has_internal_references(material_id):
            # canonには参照を題名だけにした形で載っている。依頼の本文で上書きすると参照が消える。
            return {"error": {"code": "HAS_REFERENCES",
                              "message": "この資材は他の記録への参照を含むので、依頼の中身を見て手で直す"}}
        from src.services.material_service import update_material

        result = update_material(material_id, content=req.body, title=(req.title or None))
        if "error" in result:
            return result
    elif source.startswith("file:"):
        list_dir = publish_list_path().parent
        path = _resolve_file(list_dir, source[len("file:"):])
        if not path.is_file():
            return {"error": {"code": "NOT_FOUND", "message": f"出どころ {source} が無い"}}
        if compute_version(*render_file(path)) != req.base_version:
            return {"error": {"code": "CONFLICT", "message": "手元が依頼のもとにした版から変わっている"}}
        path.write_text(req.body, encoding="utf-8")
    else:
        return {"error": {"code": "NOT_MERGEABLE",
                          "message": f"{source} は取り込みで書き換えない（決定・トピック・ログは新しく記録する）"}}

    closed = client.close_edit_request(request_id, STATUS_MERGED)
    return {"id": closed.id, "status": closed.status, "source": source}


def _has_internal_references(material_id: int) -> bool:
    conn = get_connection(load_vec=False)
    try:
        rows = _fetch_rows_for_type_with_conn(conn, "material", [material_id])
        if not rows:
            return False
        raw = (row_to_dict(rows[0]).get("content") or "").strip()
        return _readable(conn, raw).strip() != raw
    finally:
        conn.close()


def reject_edit_request(request_id: str, note: str = "") -> dict:
    closed = make_client().close_edit_request(request_id, STATUS_REJECTED, note)
    return {"id": closed.id, "status": closed.status}


# --- 自動の上げ直し ---

_sync_thread: threading.Thread | None = None


def _sync_loop(interval: int, stop: threading.Event) -> None:
    while not stop.wait(interval):
        try:
            report = publish()
            if report.get("pushed") or report.get("removed") or report.get("errors") or report.get("conflicts"):
                logger.info("canon sync: %s", report)
        except Exception:  # noqa: BLE001 — 見張りは落とさない
            logger.warning("canon sync failed", exc_info=True)


def start_sync_thread(stop: threading.Event | None = None) -> threading.Thread | None:
    """設定があり間隔が0でなければ、一定間隔で上げ直すdaemon threadを1本だけ立てる。"""
    global _sync_thread
    interval = sync_interval()
    if not is_configured() or interval == 0:
        return None
    if _sync_thread is not None and _sync_thread.is_alive():
        return _sync_thread
    _sync_thread = threading.Thread(target=_sync_loop, args=(interval, stop or threading.Event()),
                                    name="canon-sync", daemon=True)
    _sync_thread.start()
    return _sync_thread
