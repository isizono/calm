"""askの回答で起こすセッションを1つに決める（hooksの共通部品）。

回答が来たaskで起こすのは、そのaskが止めている作業で最後にターンを終えた
セッションのうち、待機がまだ生きているもの1つ。そういうセッションが無ければ
質問したセッション（add_ask後の回答待ちhook・自動askのhook）が起きる。
それも居なければ、止めている作業の上の統合の作業（goalの条件で子・孫に結んだ作業）の
待機が、近い段から順に引き取る（同じセッションを使い回さないので、後続のセッションが
統合の作業から回答を拾えるように）。
回答からIDLE_GRACE_SECONDSたっても引き取りが無ければ、どの作業の窓でも、最後にターンを
終えた生きた待機が1つだけ引き取る。引き取った窓が振り分けないまま、または閉じたなら、一度だけ印を戻す。
起こさなかったセッションには、次の発話の一覧（ask_notify_section）で知らせる。

- 作業ごとの待機の名簿（ask_waiters/<作業id>.json）: Stopで張る待機
  （ask_waiter_hook.py）が、作業・セッション・世代・ターンを終えた時刻を書き、
  ポーリングのたびに生存の印（beat）を更新する。抜けるときに自分の行を消す
- askごとの引き取りの印（ask_claims/<ask id>）と、掲示板の投稿ごとの印
  （board_claims/<ログid>。番号がaskと重なるので分ける）、期限を過ぎた問いごとの印
  （board_due_claims/<問いのログid>）: 起こす側が排他作成で取る。
  取れた1つだけが起こすので、同じ回答・投稿で2つの窓が起きない
- 作業に関係なく引き取ったaskの控え（ask_idle/<ask id>、中身は「セッション\n時刻」）:
  片づくか印を戻すまで残す。印を戻す判定はこの控えだけを読む

どれもファイルとファイルロックだけで、DBには書かない。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import filelock

from hooks.hook_state import HookState
from src.handling_table import amount

# 待つ長さは、起こす・渡す・終える条件の表（src/handling_table.py）と同じ値を使う
POLL_INTERVAL_SECONDS = amount("wake_poll_seconds")
# Stopで張る待機が続く長さの上限（hooks.jsonのtimeoutより先に自分から終わる）
WAIT_LIMIT_SECONDS = amount("wait_limit_seconds")
# 回答・振り分けを見てから判定するまでの間。そのセッション自身がresolve_askで処理した
# なら、この間にPostToolUse（hooks/ask_self_action_hook.py）が知らせ済み・印を付ける
SELF_ACTION_GRACE_SECONDS = 5
# 生存の印がこれより古い待機は、落ちたとみなして名簿から外す
BEAT_STALE_SECONDS = POLL_INTERVAL_SECONDS * 4
# 質問したセッションが作業の待機に譲る上限。過ぎても誰も引き取らなければ自分が起きる
YIELD_LIMIT_SECONDS = amount("asker_yield_seconds")
# 統合の作業（止めている作業を子・孫に持つ作業）の待機が、止めている作業の待機と
# 質問したセッションに先を譲る時間（回答からの経過）。どちらも居なければその後に引き取る
LINE_GRACE_SECONDS = amount("parent_grace_seconds")
# 止めている作業の待機が生きていても、回答からこの間誰も引き取らなければ統合の作業の待機が引き取る
LINE_STUCK_SECONDS = amount("parent_stuck_seconds")
# どの窓も引き取らない回答を、作業に関係なく待っている窓が引き取るまでの時間（回答からの経過）
IDLE_GRACE_SECONDS = amount("any_window_seconds")
# 上で引き取った窓が振り分けないままこの時間たち、また待っていれば、印を戻して別の窓に回す
# （裏に任せた処理が終わる前に戻さないための余裕）
IDLE_RETURN_SECONDS = amount("give_back_seconds")
# 引き取りの印を残す期間（これより古い印は掃除する）
CLAIM_KEEP_SECONDS = 14 * 86400

RESOLVED_STATUSES = ("answered", "promoted", "dismissed")


def _db_key() -> str:
    """名簿・印をDBごとに分けるための短い鍵（開発用DB等と番号が重ならないように）。"""
    try:
        from src.db import get_db_path

        raw = str(Path(get_db_path()).resolve())
    except Exception:
        raw = "default"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _dir(name: str) -> Path:
    path = HookState.BASE_DIR / name / _db_key()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _registry_path(activity_id: int) -> Path:
    return _dir("ask_waiters") / f"{int(activity_id)}.json"


def _registry_lock(activity_id: int) -> filelock.BaseFileLock:
    return filelock.FileLock(str(_dir("ask_waiters") / f"{int(activity_id)}.lock"), timeout=10)


def _read_entries(activity_id: int) -> list[dict]:
    try:
        value = json.loads(_registry_path(activity_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [e for e in value if isinstance(e, dict)] if isinstance(value, list) else []


def _write_entries(activity_id: int, entries: list[dict]) -> None:
    path = _registry_path(activity_id)
    if not entries:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _is_me(entry: dict, session_id: str, gen: str) -> bool:
    return entry.get("session_id") == session_id and entry.get("gen") == gen


def register_waiter(activity_id: int, session_id: str, gen: str, now: float) -> None:
    """Stopで待機を張ったことを名簿に書く。同じセッションの古い行は置き換える。"""
    with _registry_lock(activity_id):
        entries = [
            e for e in _read_entries(activity_id)
            if e.get("session_id") != session_id and now - float(e.get("beat", 0)) < BEAT_STALE_SECONDS
        ]
        entries.append({"session_id": session_id, "gen": gen, "stopped_at": now, "beat": now})
        _write_entries(activity_id, entries)


def beat(activity_id: int, session_id: str, gen: str, now: float, stopped_at: float) -> bool:
    """生存の印を更新する。

    同じセッションの別の世代に置き換えられていたらFalse（新しい待機に任せて降りる）。
    自分の行が掃除で消されていただけ（スリープ明けに他の窓が古い行を掃いた等）なら
    行を足し直して続ける。名簿のロックが取れなかった周は、何もせず続ける。
    """
    try:
        with _registry_lock(activity_id):
            entries = _read_entries(activity_id)
            if any(e.get("session_id") == session_id and e.get("gen") != gen for e in entries):
                return False
            mine = [e for e in entries if _is_me(e, session_id, gen)]
            if mine:
                for e in mine:
                    e["beat"] = now
            else:
                entries.append({"session_id": session_id, "gen": gen, "stopped_at": stopped_at, "beat": now})
            _write_entries(activity_id, entries)
            return True
    except (filelock.Timeout, OSError):
        # Windowsでは、ほかの窓が名簿を読んでいる間の置き換えが失敗する
        return True


def unregister_waiter(activity_id: int, session_id: str, gen: str) -> None:
    """名簿から外す。失敗しても例外を出さない（呼び出し側の起こす・起こさないを変えない。
    外し損ねた待機は生存の印が古くなれば数えられなくなる）。"""
    try:
        with _registry_lock(activity_id):
            entries = _read_entries(activity_id)
            kept = [e for e in entries if not _is_me(e, session_id, gen)]
            if len(kept) != len(entries):
                _write_entries(activity_id, kept)
    except (filelock.Timeout, OSError):
        pass


def live_waiters(activity_ids: list[int], now: float) -> list[dict]:
    """生きている待機を、最後にターンを終えた順（新しい順）に返す。"""
    entries: list[dict] = []
    for activity_id in activity_ids:
        for e in _read_entries(activity_id):
            if now - float(e.get("beat", 0)) < BEAT_STALE_SECONDS:
                entries.append({**e, "activity_id": activity_id})
    entries.sort(key=lambda e: float(e.get("stopped_at", 0)), reverse=True)
    return entries


def _claim_path(ask_id: int, kind: str = "ask") -> Path:
    return _dir(f"{kind}_claims") / str(int(ask_id))


def is_claimed(ask_id: int, kind: str = "ask") -> bool:
    return _claim_path(ask_id, kind).exists()


def claimed_by(ask_id: int, kind: str = "ask") -> str | None:
    """引き取りの印の持ち主（会話のセッションid）。印が無ければNone。"""
    try:
        return _claim_path(ask_id, kind).read_text(encoding="utf-8")
    except OSError:
        return None


def claim(ask_id: int, session_id: str, kind: str = "ask", *, idle_at: float | None = None) -> bool:
    """このask（kind="board"なら掲示板の投稿）で起こす役を取る。既に誰かが取っていればFalse。"""
    try:
        fd = os.open(_claim_path(ask_id, kind), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(session_id)
        if idle_at is not None:
            (_dir("ask_idle") / str(int(ask_id))).write_text(f"{session_id}\n{idle_at}", encoding="utf-8")
    except OSError:
        # 印だけ残して誰も起きない状態にしない
        _claim_path(ask_id, kind).unlink(missing_ok=True)
        return False
    return True


def _returned_path(ask_id: int) -> Path:
    return _dir("ask_claims") / f"{int(ask_id)}.returned"


def _returned_by(ask_id: int) -> str | None:
    try:
        return _returned_path(ask_id).read_text(encoding="utf-8")
    except OSError:
        return None


def idle_claims_due(now: float) -> list[tuple[int, str]]:
    """作業に関係なく引き取られてからIDLE_RETURN_SECONDSたったaskの (id, 引き取ったセッション)。
    片づいたか・戻すかは呼び出し側がDBで確かめる。"""
    due = []
    try:
        files = list(_dir("ask_idle").iterdir())
    except OSError:
        return []
    for f in files:
        try:
            owner, claimed_at = f.read_text(encoding="utf-8").split("\n")
            if now - float(claimed_at) >= IDLE_RETURN_SECONDS:
                due.append((int(f.name), owner))
        except (OSError, ValueError):
            continue
    return sorted(due)


def forget_idle_claim(ask_id: int) -> None:
    """控えを消す（片づいた・もう戻さない）。"""
    try:
        (_dir("ask_idle") / str(int(ask_id))).unlink(missing_ok=True)
    except OSError:
        pass


def return_claim(ask_id: int, owner: str) -> None:
    """引き取ったが片づけなかったaskの印を戻し、別の窓が引き取れるようにする。
    戻すのはaskごとに1回だけ（どの窓でも扱えないaskで、窓を順に起こし続けないため）。"""
    if _returned_by(ask_id) is None:
        try:
            _returned_path(ask_id).write_text(owner, encoding="utf-8")
            _claim_path(ask_id).unlink(missing_ok=True)
        except OSError:
            # 印を外せなければ（Windowsでは、ほかの窓が読んでいる間は消せない）、次の周でやり直す
            try:
                _returned_path(ask_id).unlink(missing_ok=True)
            except OSError:
                pass
            return
    forget_idle_claim(ask_id)


def all_live_waiters(now: float) -> list[dict]:
    """作業を問わず、生きている待機を最後にターンを終えた順（新しい順）に返す。"""
    try:
        ids = [int(p.stem) for p in _dir("ask_waiters").glob("*.json") if p.stem.isdigit()]
    except OSError:
        return []
    return live_waiters(ids, now)


def decide_for_idle_waiter(ask_id: int, session_id: str, gen: str, now: float) -> bool:
    """誰も引き取らないaskを、この窓が引き取るならTrue（引き取りの印は取り済み）。

    生きている待機のうち最後にターンを終えた1つが引き取る。印を戻した窓と、このaskを
    知らせ済みの窓（自分で回答した窓など）は数えない。数えると、その窓は引き取らず、
    ほかの窓はその窓を待って、誰も起きない。
    """
    if is_claimed(ask_id):
        return False
    returned_by = _returned_by(ask_id)
    live = [
        e for e in all_live_waiters(now)
        if e.get("session_id") != returned_by
        and ask_id not in HookState(e.get("session_id") or "").get_delivered_ask_ids()
    ]
    if not live or not _is_me(live[0], session_id, gen):
        return False
    return claim(ask_id, session_id, idle_at=now)


def mark_read(post_id: int) -> None:
    """掲示板の投稿を、どれかの窓が会話で読んだと残す（起こすかどうかの判定には使わない）。"""
    try:
        (_dir("board_read") / str(int(post_id))).touch()
    except OSError:
        pass


def was_read(post_id: int) -> bool:
    return (_dir("board_read") / str(int(post_id))).exists()


def release(ask_id: int) -> None:
    """引き取りの印を外す。取り下げで取った印を、reopenでaskがopenに戻ったときに外し、次の回答で起こせるようにする。"""
    try:
        _claim_path(ask_id).unlink(missing_ok=True)
        _returned_path(ask_id).unlink(missing_ok=True)
    except OSError:
        pass
    forget_idle_claim(ask_id)


def mark_delivered_best_effort(state, ask_ids: list[int]) -> None:
    """引き取りの印を取ったあとの「知らせ済み」の記録。失敗しても起こすのを止めない。

    印を取ってから起きずに終わると、印だけが残ってほかの窓もこの回答で起きなくなる。
    知らせ済みの記録は二重に知らせないためのもので、落ちても重なるだけで済む。
    stderrには出さない（起こすときのstderrはそのまま起床文になる）。
    """
    try:
        state.mark_asks_delivered(ask_ids)
    except Exception:  # noqa: BLE001
        pass


def cleanup_claims(now: float | None = None) -> None:
    now = time.time() if now is None else now
    for name in ("ask_claims", "board_claims", "board_due_claims", "ask_idle", "board_read", "unattended_done"):
        try:
            for f in _dir(name).iterdir():
                try:
                    if now - f.stat().st_mtime > CLAIM_KEEP_SECONDS:
                        f.unlink()
                except OSError:
                    pass
        except OSError:
            pass


def decide_for_waiter(
    ask_id: int, blocks: list[int], session_id: str, gen: str, now: float
) -> str:
    """作業の待機から見た判定。"wake"（自分が起きる）/"wait"（他が起きるのを待つ）/"skip"。"""
    if is_claimed(ask_id):
        return "skip"
    live = live_waiters(blocks, now)
    if live and _is_me(live[0], session_id, gen):
        return "wake" if claim(ask_id, session_id) else "skip"
    return "wait"


def decide_for_asker(
    ask_id: int, blocks: list[int], session_id: str, now: float, yielding_since: float | None = None
) -> str:
    """質問したセッションの回答待ちから見た判定。生きた作業の待機があれば譲る。

    譲ってからYIELD_LIMIT_SECONDS経っても誰も引き取らなければ、自分が引き取る
    （譲り先の待機がこのaskを拾えない状態でも、誰も起きないままにしない）。
    """
    if is_claimed(ask_id):
        return "skip"
    if blocks and live_waiters(blocks, now):
        if yielding_since is None or now - yielding_since < YIELD_LIMIT_SECONDS:
            return "wait"
    return "wake" if claim(ask_id, session_id) else "skip"


def decide_for_line_waiter(
    ask_id: int,
    blocks: list[int],
    levels: list[list[int]],
    session_id: str,
    gen: str,
    now: float,
    answered_age: float,
    *,
    asker_alive: bool = False,
) -> str:
    """統合の作業（止めている作業の上の作業）の待機から見た判定。

    止めている作業の待機と質問したセッションに先を譲り、回答からLINE_GRACE_SECONDS
    たっても誰も引き取らなければ、止めている作業に近い段から順に生きた待機を探し、
    最初に見つかった段で最後にターンを終えた待機1つが引き取る。止めている作業の待機か
    質問したセッション（asker_alive: セッション台帳で生きている）がいる間は譲るが、
    LINE_STUCK_SECONDSたっても引き取られなければ引き取る。
    levelsは止めている作業から近い段順の、統合の作業のid一覧。
    """
    if is_claimed(ask_id):
        return "skip"
    if answered_age < LINE_GRACE_SECONDS:
        return "wait"
    someone_closer = asker_alive or bool(blocks and live_waiters(blocks, now))
    if someone_closer and answered_age < LINE_STUCK_SECONDS:
        return "wait"
    for level in levels:
        live = live_waiters(level, now)
        if live:
            if _is_me(live[0], session_id, gen):
                return "wake" if claim(ask_id, session_id) else "skip"
            return "wait"
    return "wait"


def pickup_since(now: float, kind: str = "") -> float:
    """回答済みのまま誰も拾っていないaskを拾い上げる起点。この仕組みを入れる前の回答で
    窓を起こさないよう、名簿を初めて使った時刻より前には遡らない。kindごとに別の起点を持つ
    （後から足した拾い方が、足す前の回答でまとめて窓を起こさないため）。"""
    name = f"since_{kind}_{_db_key()}" if kind else f"since_{_db_key()}"
    marker = _dir("ask_claims").parent / name
    try:
        return marker.stat().st_mtime
    except FileNotFoundError:
        try:
            marker.touch()
        except OSError:
            return now
        return now


def ask_blocks(conn, ask_id: int) -> list[int]:
    rows = conn.execute(
        "SELECT activity_id FROM ask_blocks WHERE ask_id = ? ORDER BY activity_id", (ask_id,)
    ).fetchall()
    return [r[0] for r in rows]
