"""接続が切れて返事を受け取れなかった記録の書き込みを、起動器がファイルに預かる。

起動器（src/launcher.py）は記録を書く道具の呼び出しに番号（WRITE_ID_HEADER）を付けて送る。返事が
来ないまま接続が切れたら、中身をその番号でファイルに残し、つながり直したら同じ番号で送り直す。
入っていたかはサーバーが番号の控え（write_receipts）で確かめるので、送り直しでは二重に書かない。

ファイルには記録の中身がそのまま入る。置き場は本人だけが開けるディレクトリ（0700）とファイル
（0600）にし、本人のものでないディレクトリには書かない。中身や題はログに出さない。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import stat
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from src.handling_table import amount
from src.infra.file_ops import replace_retrying
from src.infra.process_signature import process_start_signature
from src.infra.session_identity import AGENT_ID_ARG

logger = logging.getLogger(__name__)

# 書き込み1回ごとの番号。同じ番号の書き込みは、サーバーが1回しか受け付けない。
WRITE_ID_HEADER = "x-calm-write-id"
# 預かっている件数と送り直した件数の1行（URLエンコード）。サーバーが応答の先頭に置く。
NOTICE_HEADER = "x-calm-held-writes"
NOTICE_KEY = "resent_writes"
_NOTICE_HEAD = "接続が切れて返事の無かった記録: "

# 預かる道具。新しい記録を足す物だけにする。書き換える道具（update_*等）は、送り直すまでに
# 入った新しい変更を古い中身で上書きしかねないので預からない。
HOLDABLE_TOOLS = frozenset({
    "add_logs", "add_decisions", "add_material", "add_topic", "add_activity", "add_ask",
    "add_habit", "add_feedback_note",
})

# 失敗した書き込みと同じ中身をClaudeがやり直したとき、同じ番号を使い続ける秒数。
# これを過ぎた同じ中身は、あらためて書いた物として扱う。
_SAME_WRITE_SEC = amount("resend_same_minutes") * 60.0
# サーバーが一時的なエラーを返したとき、入らなかったとみなすまでの回数
_MAX_ATTEMPTS = 5
_REJECTED_KEEP_SEC = amount("resend_keep_days") * 86400
_NOTICE_MAX_CHARS = 1200

HELD_ERROR = (
    "CALM server connection lost. この記録が入ったかは確かめられていない。中身を手元に預かったので、"
    "つながり直したら自動で送り直す（入っていれば二重には書かない）。書き直さずに先へ進んでよい。"
    "作った記録の番号がすぐ要るときだけ、同じ中身でもう一度呼ぶ（番号が返り、二重にはならない）。結果は後のCALMの応答の先頭に出る"
)


@dataclass
class HeldWrite:
    write_id: str
    tool: str
    arguments: dict[str, Any]
    session_id: str
    target: str
    record_only: bool
    sent_at: float
    owner_pid: int = 0
    owner_start: str | None = None

    @property
    def digest(self) -> str:
        args = {k: v for k, v in self.arguments.items() if k != AGENT_ID_ARG}
        body = json.dumps([self.tool, args], sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(body.encode("utf-8", "surrogatepass")).hexdigest()

    @property
    def owner_alive(self) -> bool:
        return self.owner_start is not None and process_start_signature(self.owner_pid) == self.owner_start


@dataclass
class Outcome:
    """送り直し1件の結果。statusは recorded / already / rejected / retry（一時的） / unreachable。"""

    status: str
    records: list[dict] = field(default_factory=list)
    message: str = ""


def _open_private_dir(path: Path) -> bool:
    """本人だけが開けるディレクトリを用意する。本人のものでない・リンクなら使わない。"""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        return False
    if os.name == "posix":
        if info.st_uid != os.getuid():
            return False
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.chmod(path, 0o700)
    return True


class HeldWriteStore:
    """預かりファイルの読み書き。1件1ファイルで、名前は番号だけにする。"""

    def __init__(self, directory: Path, target: str) -> None:
        self._dir = directory
        self._target = target

    @property
    def rejected_dir(self) -> Path:
        return self._dir / "rejected"

    def save(self, held: HeldWrite) -> bool:
        try:
            if not _open_private_dir(self._dir):
                logger.warning("Not holding a write: %s is not a private directory", self._dir)
                return False
            # mkstempは0600で作るので、置き換えた後も本人だけが読める
            fd, tmp = tempfile.mkstemp(dir=self._dir, prefix=".held-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", errors="surrogatepass") as f:
                    json.dump(asdict(held), f, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                replace_retrying(tmp, self._path(held.write_id))
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
            return True
        except (OSError, TypeError, ValueError) as e:
            logger.warning("Failed to hold a write: %s", type(e).__name__)
            return False

    def remove(self, write_id: str) -> None:
        with contextlib.suppress(OSError):
            self._path(write_id).unlink(missing_ok=True)

    def reject(self, write_id: str) -> Path | None:
        """入らなかった中身を、もう送らない置き場へ移す。"""
        target = self.rejected_dir / f"{write_id}.json"
        try:
            if not _open_private_dir(self.rejected_dir):
                return None
            replace_retrying(self._path(write_id), target)
            os.utime(target)
        except OSError:
            return None
        return target

    def load(self) -> list[HeldWrite]:
        """同じ接続先へ送る物を、書いた順に返す。読めないファイルは触らずに飛ばす。"""
        found = []
        try:
            if not self._dir.exists() or not _open_private_dir(self._dir):
                return []
            paths = list(self._dir.glob("*.json"))
        except OSError:
            return []
        for path in paths:
            try:
                held = HeldWrite(**json.loads(path.read_text(encoding="utf-8", errors="surrogatepass")))
                uuid.UUID(held.write_id)
                if (
                    held.write_id != path.stem or held.target != self._target
                    or held.tool not in HOLDABLE_TOOLS or not isinstance(held.arguments, dict)
                    or not isinstance(held.session_id, str)
                    or not isinstance(held.owner_pid, int) or held.owner_pid < 0
                ):
                    continue
                held.sent_at = float(held.sent_at)
            except (OSError, ValueError, TypeError, AttributeError):
                continue
            found.append(held)
        return sorted(found, key=lambda h: h.sent_at)

    def drop_old_rejected(self) -> None:
        with contextlib.suppress(OSError):
            for path in self.rejected_dir.glob("*.json"):
                if time.time() - path.stat().st_mtime > _REJECTED_KEEP_SEC:
                    path.unlink(missing_ok=True)

    def _path(self, write_id: str) -> Path:
        return self._dir / f"{write_id}.json"


def _label(tool: str, arguments: dict[str, Any]) -> str:
    item = arguments
    items = arguments.get("items")
    if isinstance(items, list) and items and isinstance(items[0], dict):
        item = items[0]
    for key in ("title", "question", "name", "decision", "content"):
        text = item.get(key)
        if isinstance(text, str) and text.strip():
            return f"{tool}「{text.strip().splitlines()[0][:35]}」"
    return tool


class WriteKeeper:
    """1つの起動器の、返事待ちの書き込みと預かりの状態。

    supportedは、つないでいるサーバーが番号の控えを残すか。残さないサーバーへ送った書き込みは、
    入っていたかを確かめられず二重になりうるので預からない。
    """

    def __init__(
        self, session_id: str, *, open_store: Callable[[], HeldWriteStore], target: str,
        supported: Callable[[], bool], record_only: bool = False,
    ) -> None:
        self._session_id = session_id
        self._open_store = open_store
        self._store: HeldWriteStore | None = None
        self._target = target
        self._supported = supported
        self._record_only = record_only
        self._waiting: dict[int | str, HeldWrite] = {}
        self._held: dict[str, HeldWrite] = {}
        self._write_ids: dict[str, tuple[str, float]] = {}
        self._attempts: dict[str, int] = {}
        self._told: set[str] = set()
        self._resent: list[Outcome] = []
        self._failed: list[tuple[str, str]] = []  # (書き込みの番号, 文)
        self._notice_calls: dict[int | str, tuple[set[str], list[Outcome], list[tuple[str, str]]]] = {}

    @property
    def store(self) -> HeldWriteStore:
        if self._store is None:
            self._store = self._open_store()
        return self._store

    @property
    def has_held(self) -> bool:
        return bool(self._held)

    # --- 送るとき・返事が来たとき ---

    def headers_for(self, request_id: int | str, params: dict[str, Any] | None) -> dict[str, str]:
        """tools/callに付けるヘッダ。預かる道具の呼び出しなら、返事が来るまで中身を覚える。"""
        params = params or {}
        tool, arguments = params.get("name"), params.get("arguments")
        arguments = arguments if isinstance(arguments, dict) else {}
        headers: dict[str, str] = {}
        if isinstance(tool, str) and tool in HOLDABLE_TOOLS and self._supported():
            write = HeldWrite(
                write_id=str(uuid.uuid4()), tool=tool, arguments=arguments, session_id=self._session_id,
                target=self._target, record_only=self._record_only, sent_at=time.time(),
                owner_pid=os.getpid(), owner_start=process_start_signature(os.getpid()),
            )
            known = self._write_ids.get(write.digest)
            if known is not None and (known[0] in self._held or time.monotonic() - known[1] < _SAME_WRITE_SEC):
                write.write_id = known[0]
            self._waiting[request_id] = write
            headers[WRITE_ID_HEADER] = write.write_id
        if AGENT_ID_ARG not in arguments and (notice := self._notice()):
            headers[NOTICE_HEADER] = quote(notice, safe="")
            self._notice_calls[request_id] = (self._resting(), list(self._resent), list(self._failed))
        return headers

    def answered(self, request_id: int | str, result: dict[str, Any] | None) -> bool:
        """サーバーから返事が来た。resultはツールの応答（エラーならNone）。

        預かっている物のやり直しが失敗したら、預かりを残してTrueを返す（また送り直す）。
        """
        if (carried := self._notice_calls.pop(request_id, None)) and _carries_notice(result):
            told, resent, failed = carried
            self._told |= told & set(self._held)
            # 並んだ呼び出しが同じ知らせを運ぶので、数ではなく載せた物そのもので消す
            self._resent = [o for o in self._resent if not any(o is r for r in resent)]
            self._failed = [f for f in self._failed if f not in failed]
        write = self._waiting.pop(request_id, None)
        if write is None or write.write_id not in self._held:
            return False
        if _did_not_finish(result):
            return True
        # Claudeが自分でやり直した。結果はその応答で見えているので、預かりは要らない
        self._forget(write.write_id)
        self.store.remove(write.write_id)
        return False

    def cancelled(self, request_id: int | str) -> bool:
        """呼び出しが取り消された。預かっている物のやり直しだったらTrue（預かりは残り、また送り直す）。"""
        write = self._waiting.pop(request_id, None)
        self._notice_calls.pop(request_id, None)
        return write is not None and write.write_id in self._held

    def lost(self, request_id: int | str) -> bool:
        """返事を受け取れないまま接続が切れた。預かれたらTrue。"""
        self._notice_calls.pop(request_id, None)
        write = self._waiting.pop(request_id, None)
        if write is None or not self.store.save(write):
            return False
        self._held[write.write_id] = write
        self._write_ids[write.digest] = (write.write_id, time.monotonic())
        return True

    def lose_all(self) -> None:
        for request_id in list(self._waiting):
            self.lost(request_id)

    # --- 送り直し ---

    def find_orphans(self) -> list[HeldWrite]:
        """書いた窓がもう無い預かりを読む。状態は変えないので、別のスレッドで呼んでよい。"""
        self.store.drop_old_rejected()
        return [held for held in self.store.load() if not held.owner_alive]

    def adopt(self, orphans: list[HeldWrite]) -> None:
        """前の窓の預かりを引き取る。"""
        for held in orphans:
            if held.write_id not in self._held:
                self._held[held.write_id] = held
                self._write_ids[held.digest] = (held.write_id, time.monotonic())

    def to_send(self) -> list[HeldWrite]:
        """送り直す物を書いた順に返す。Claudeがやり直している最中の物は除く。"""
        resting = self._resting()
        return sorted((h for h in self._held.values() if h.write_id in resting), key=lambda h: h.sent_at)

    def _resting(self) -> set[str]:
        """預かっている物のうち、Claudeがやり直している最中でない物。"""
        return set(self._held) - {w.write_id for w in self._waiting.values()}

    def settle(self, held: HeldWrite, outcome: Outcome) -> bool:
        """送り直しの結果を片づける。続けて次を送ってよければTrue。"""
        if held.write_id not in self._held:
            return True
        if outcome.status == "unreachable":
            return False
        if outcome.status == "retry":
            self._attempts[held.write_id] = self._attempts.get(held.write_id, 0) + 1
            if self._attempts[held.write_id] < _MAX_ATTEMPTS:
                return False
        self._forget(held.write_id)
        if outcome.status in ("recorded", "already"):
            # 前の窓が受け取り損ねただけで入っていた物は、この窓には関わりが無い
            if outcome.status == "recorded" or held.session_id == self._session_id:
                self._resent.append(outcome)
        if outcome.status in ("rejected", "retry") or outcome.message:
            path = self.store.reject(held.write_id)
            where = f"。中身は {path}" if path else ""
            reason = " ".join(outcome.message.split())[:200]
            self._failed.append((held.write_id, f"{_label(held.tool, held.arguments)}: {reason}{where}"))
        else:
            self.store.remove(held.write_id)
        return True

    def _forget(self, write_id: str) -> None:
        self._held.pop(write_id, None)
        self._attempts.pop(write_id, None)
        self._told.discard(write_id)

    # --- 知らせ ---

    def _notice(self) -> str:
        """まだ伝えていないことの1行。無ければ空。"""
        parts = []
        if self._resent:
            already = sum(1 for o in self._resent if o.status == "already")
            records = [f"{r['type']} {r['id']}" for o in self._resent for r in o.records]
            shown = "、".join(records[:10]) + (" ほか" if len(records) > 10 else "")
            notes = [f"うち{already}件は既に入っていたので書いていない"] if already else []
            notes += [shown] if shown else []
            if any(r["type"] == "activity" for o in self._resent for r in o.records):
                notes.append("作った作業には入っていないので、続けるならcheck_inする")
            parts.append(f"{len(self._resent)}件を送り直した" + (f"（{'。'.join(notes)}）" if notes else ""))
        if (resting := self._resting()) - self._told:
            parts.append(f"{len(resting)}件を手元に預かっている（自動で送り直すので書き直さない）")
        if self._failed:
            parts.append(f"{len(self._failed)}件は一部か全部が入らなかった（{'／'.join(text for _, text in self._failed[:3])}）")
        return (_NOTICE_HEAD + "。".join(parts))[:_NOTICE_MAX_CHARS] if parts else ""


def _did_not_finish(result: dict[str, Any] | None) -> bool:
    """書けたか・中身が悪くて断られたかが決まらないまま終わった応答か。"""
    if not isinstance(result, dict) or result.get("isError"):
        return True
    structured = result.get("structuredContent")
    error = structured.get("error") if isinstance(structured, dict) else None
    return isinstance(error, dict) and error.get("code") == "DATABASE_ERROR"


def _carries_notice(result: dict[str, Any] | None) -> bool:
    if not isinstance(result, dict):
        return False
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return NOTICE_KEY in structured
    content = result.get("content")
    first = content[0] if isinstance(content, list) and content else None
    return isinstance(first, dict) and str(first.get("text", "")).startswith(_NOTICE_HEAD)
