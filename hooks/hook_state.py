"""hook共通: 状態ファイル管理クラス HookState

hookが利用する状態ファイル（block_count, transcript_offset, current_turn,
checked_in_activity）とイベントファイル（events_{session_id}.jsonl）の
読み書きを一元管理する。標準ライブラリのみに依存。
"""
import contextlib
import json
import os
from pathlib import Path


def _pid_alive(pid: int) -> bool:
    """pidのプロセスが生きているか。判定できなければ生きているとみなす（消さない側に倒す）。

    Windowsのos.killはシグナル0でも相手を終了させるので使わず、常に生きているとみなす。
    """
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


class HookState:
    BASE_DIR = Path.home() / ".claude" / ".claude-code-memory" / "state"

    def __init__(self, session_id: str):
        self._session_id_safe = session_id.replace("/", "_")
        self.BASE_DIR.mkdir(parents=True, exist_ok=True)

    # --- private helpers ---

    def _path(self, prefix: str) -> Path:
        return self.BASE_DIR / f"{prefix}_{self._session_id_safe}"

    def _read_int(self, path: Path, default: int = 0) -> int:
        try:
            return int(path.read_text(encoding="utf-8").strip())
        except (FileNotFoundError, ValueError):
            return default

    def _read_str(self, path: Path) -> str | None:
        try:
            value = path.read_text(encoding="utf-8").strip()
            return value if value else None
        except FileNotFoundError:
            return None

    def _write(self, path: Path, value: str) -> None:
        # 裏で待つhook（ask_answer_rewake_hook）と表のhookが同じファイルを読み書きするので、
        # 読む側が書きかけの空ファイルを見ないよう、一時ファイルに書いて置き換える。
        # 置き換えに失敗したとき（Windowsで相手がファイルを開いている瞬間の共有違反。
        # POSIXでは同じディレクトリ内のos.replaceは失敗しない）だけ直接書く。直接書くと
        # 書きかけを読まれうるが、Windowsでの一瞬の競合に限られる。stderrには出さない
        # （裏で待つhookはstderrを起床文としてClaudeに渡すので、混ざると読ませてしまう）。
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(value, encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            path.write_text(value, encoding="utf-8")

    def _delete(self, path: Path) -> None:
        path.unlink(missing_ok=True)

    # --- deferred_context ---

    def get_deferred_context(self) -> str | None:
        """窓が最初にCALMの道具を呼ぶ直前に出す一言（user_prompt_submit_hookがしまう）。"""
        return self._read_str(self._path("deferred_context"))

    def set_deferred_context(self, text: str | None) -> None:
        if text:
            self._write(self._path("deferred_context"), text)
        else:
            self._delete(self._path("deferred_context"))

    def pop_deferred_context(self) -> str | None:
        text = self.get_deferred_context()
        if text:
            self._delete(self._path("deferred_context"))
        return text

    # --- block_count ---

    def get_block_count(self) -> int:
        """state/block_count_{session_id_safe} を読む。
        ファイルなし or 内容が不正 -> 0"""
        return self._read_int(self._path("block_count"), 0)

    def increment_block_count(self) -> int:
        """インクリメントして書き込み、新しい値を返す"""
        new_val = self.get_block_count() + 1
        self._write(self._path("block_count"), str(new_val))
        return new_val

    def reset_block_count(self) -> None:
        """ファイル削除（missing_ok=True）"""
        self._delete(self._path("block_count"))

    # --- transcript_offset ---

    def get_transcript_offset(self) -> int:
        """transcript差分読みのバイトオフセットを取得。未設定 -> 0"""
        return self._read_int(self._path("transcript_offset"), 0)

    def set_transcript_offset(self, offset: int) -> None:
        """transcript差分読みのバイトオフセットを保存"""
        self._write(self._path("transcript_offset"), str(offset))

    # --- sanitize_offset ---

    def get_sanitize_offset(self) -> int:
        """sanitize 用 transcript 差分読みバイトオフセットを取得。未設定 -> 0。

        stop_hook の transcript_offset とは別管理。SessionStart backfill hook が
        過去 transcript の差分 sanitize を冪等に行うために独立した offset を持つ。
        """
        return self._read_int(self._path("sanitize_offset"), 0)

    def set_sanitize_offset(self, offset: int) -> None:
        """sanitize 用 transcript 差分読みバイトオフセットを保存"""
        self._write(self._path("sanitize_offset"), str(offset))

    # --- sanitize_failure_count ---

    def get_sanitize_failure_count(self) -> int:
        """SessionStart backfill hook の連続失敗回数を取得。未設定 -> 0。

        書き戻し失敗 (harness_race / io_error / rename_failed) や scan/sanitize 例外で
        インクリメントされ、成功時にリセットされる。閾値 (hook 側で N=3) に達したら
        その session の backfill は以降スキップする (ループ防止)。
        """
        return self._read_int(self._path("sanitize_failure_count"), 0)

    def set_sanitize_failure_count(self, count: int) -> None:
        """SessionStart backfill hook の連続失敗回数を保存"""
        self._write(self._path("sanitize_failure_count"), str(count))

    # --- recording_obligation_fired ---
    #
    # 記録義務block(完了の合図があるのにcheck_in以降add_logsが無いときのblock)
    # の発火済みフラグ。block_count(2回連続blockしないための短期カウンタ、
    # approveのたびにリセットされる)とは独立させ、1セッションにつき1回きりの
    # 意味論をここで保証する。

    def get_recording_obligation_fired(self) -> bool:
        return self._path("recording_obligation_fired").exists()

    def set_recording_obligation_fired(self) -> None:
        self._write(self._path("recording_obligation_fired"), "1")

    # --- checkin_block_fired ---
    #
    # check-in強制block(猶予ターンを過ぎてもcheck_in/add_activityが無いときのblock)
    # の発火済みフラグ。猶予ターン「ちょうど」で判定すると、1回のStopの間に
    # 人の発話以外のuserエントリが入ってターン数が飛んだときや、resumeで
    # transcriptを先頭から読み直したときに一度も発火しない。「猶予ターン以降で
    # 未発火」で判定し、1セッション1回をこのフラグで保証する（compactをまたいで
    # 残す。resume・clear・startupでは消える）。

    def get_checkin_block_fired(self) -> bool:
        return self._path("checkin_block_fired").exists()

    def set_checkin_block_fired(self) -> None:
        self._write(self._path("checkin_block_fired"), "1")

    # --- current_turn ---

    def get_current_turn(self) -> int:
        """現在のturn番号を取得。未設定 -> 0"""
        return self._read_int(self._path("current_turn"), 0)

    def set_current_turn(self, turn: int) -> None:
        """現在のturn番号を保存"""
        self._write(self._path("current_turn"), str(turn))

    # --- checked_in_activity ---

    def get_checked_in_activity(self) -> int | None:
        """checked_in_activity_{session_id} を読む"""
        path = self._path("checked_in_activity")
        try:
            content = path.read_text(encoding="utf-8").strip()
            return int(content) if content else None
        except (FileNotFoundError, ValueError):
            return None

    def set_checked_in_activity(self, activity_id: int) -> None:
        """checked_in_activity_{session_id} に書く"""
        self._write(self._path("checked_in_activity"), str(activity_id))

    # --- checked_in_at（check_inした時刻。UTCの"YYYY-MM-DD HH:MM:SS"） ---
    #
    # DBのCURRENT_TIMESTAMP（asks.answered_at等）と文字列比較できる形式で持つ。
    # 「check_inの後に回答されたask」の判定基準に使う。

    def get_checked_in_at(self) -> str | None:
        return self._read_str(self._path("checked_in_at"))

    def set_checked_in_at(self, ts: str) -> None:
        self._write(self._path("checked_in_at"), ts)

    # --- absent_ask（返事待ちのまま人が戻らない依頼をaskにする仕組み。hooks/absent_ask_hook.py） ---
    #
    # absent_ask_gen: 待っているhookの世代。Stop・人の発話・clearで変わり、変わったら
    #   古い世代のhookは何もせず降りる
    # absent_ask_pending: askにする前の依頼（JSON。gen・request・message・cwd・minutes・
    #   since=待ち始めた時刻）。人以外のターンをはさんでも消さず、次のStopが引き継ぐ
    # absent_ask_returned: 人が戻ってきたときに取り消した世代
    # 作ったaskは状態に持たず、stop-escalationタグとfirst_seen_session_idでDBから引く

    def get_absent_ask_gen(self) -> str | None:
        return self._read_str(self._path("absent_ask_gen"))

    def set_absent_ask_gen(self, gen: str) -> None:
        self._write(self._path("absent_ask_gen"), gen)

    def clear_absent_ask_gen(self) -> None:
        self._delete(self._path("absent_ask_gen"))

    def get_absent_ask_returned(self) -> str | None:
        """人が戻ってきたときに取り消した世代（作成中のhookが作ったaskを取り下げる目印）。"""
        return self._read_str(self._path("absent_ask_returned"))

    def set_absent_ask_returned(self, gen: str) -> None:
        self._write(self._path("absent_ask_returned"), gen)

    def get_absent_ask_pending(self) -> dict | None:
        raw = self._read_str(self._path("absent_ask_pending"))
        if raw is None:
            return None
        try:
            value = json.loads(raw)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def set_absent_ask_pending(self, pending: dict) -> None:
        self._write(self._path("absent_ask_pending"), json.dumps(pending, ensure_ascii=False))

    def clear_absent_ask_pending(self) -> None:
        self._delete(self._path("absent_ask_pending"))

    # --- stop_notice_denied（hooks/stop_notice_hook.py） ---
    #
    # 止める指示で拒否した呼び出しの tool_use_id と、拒否した時点の transcript の長さ。
    # 同じ応答の残りの呼び出しも拒否するために、窓が次の応答を始めるまで持つ

    def get_stop_notice_denied(self) -> dict | None:
        raw = self._read_str(self._path("stop_notice_denied"))
        try:
            value = json.loads(raw) if raw else None
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def set_stop_notice_denied(self, denied: dict) -> None:
        self._write(self._path("stop_notice_denied"), json.dumps(denied, ensure_ascii=False))

    def clear_stop_notice_denied(self) -> None:
        self._delete(self._path("stop_notice_denied"))

    # premise_timeout: 読んだ決定の変化をサーバーに聞いて時間切れになった時刻（hooks/stop_notice_hook.py）

    def get_premise_timeout_at(self) -> int:
        return self._read_int(self._path("premise_timeout"))

    def set_premise_timeout_at(self, at: float) -> None:
        self._write(self._path("premise_timeout"), str(int(at)))

    # --- write_tally（最後の記録の後の書き換えの数。hooks/write_tally.py） ---
    #
    # DBへまだ写していない分だけを持つ: {activity_id, row_id, pending, files, copied_at}

    def get_write_tally(self) -> dict | None:
        raw = self._read_str(self._path("write_tally"))
        try:
            value = json.loads(raw) if raw else None
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def set_write_tally(self, tally: dict) -> None:
        self._write(self._path("write_tally"), json.dumps(tally, ensure_ascii=False))

    def write_tally_lock(self):
        """1つの応答に並んだ書き換えの hook は同時に走るので、数の読み直し→書き込みを重ねない。"""
        return self._lock("write_tally", timeout=2)

    # --- 手伝い役（サブエージェント）ごとの状態（hooks/stop_notice_hook.py） ---
    #
    # 手伝い役は親と同じ session_id で動くので、同じ名前の状態を手伝い役ごとに分けて持つ。ファイル名の
    # 末尾は親と同じなので、会話の終わりの掃除で一緒に消える

    def for_agent(self, agent_id: str) -> "HookState":
        return _AgentHookState(self, agent_id)

    def get_agent_seen(self) -> dict | None:
        """この手伝い役が動き始めた時刻（first、epoch秒）と、見せた止める指示（shown: 警告の番号 → 見せたときの一節）。"""
        raw = self._read_str(self._path("agent_seen"))
        try:
            value = json.loads(raw) if raw else None
        except ValueError:
            return None
        return value if isinstance(value, dict) and isinstance(value.get("first"), (int, float)) else None

    def set_agent_seen(self, seen: dict) -> None:
        self._write(self._path("agent_seen"), json.dumps(seen, ensure_ascii=False))

    def clear_agent_seen(self) -> None:
        self._delete(self._path("agent_seen"))

    def live_agents(self, since: float) -> int:
        """この会話で、since（epoch秒）より後に道具を使い、まだ終わっていない手伝い役の数。"""
        count = 0
        for path in self.BASE_DIR.iterdir():
            if path.name.startswith("agent_seen.") and path.name.endswith(f"_{self._session_id_safe}"):
                with contextlib.suppress(OSError):
                    count += path.stat().st_mtime > since
        return count

    # warning_checked_at: 道具の前で、作業宛ての警告を最後に確かめた時刻（epoch秒。hooks/stop_notice_hook.py）

    def get_warning_checked_at(self) -> int:
        return self._read_int(self._path("warning_checked_at"), 0)

    def set_warning_checked_at(self, at: float) -> None:
        self._write(self._path("warning_checked_at"), str(int(at)))

    # touched_folders: この会話がファイルを書き換えたgitの作業ツリー → 最後に書き換えた時刻（epoch秒）
    # （hooks/touched_folders.py が書き、launcherが読む）

    def get_touched_folders(self) -> dict[str, int]:
        raw = self._read_str(self._path("touched_folders"))
        try:
            value = json.loads(raw) if raw else {}
        except ValueError:
            return {}
        if not isinstance(value, dict):
            return {}
        return {k: v for k, v in value.items() if isinstance(v, int)}

    def set_touched_folders(self, folders: dict[str, int]) -> None:
        self._write(self._path("touched_folders"), json.dumps(folders, ensure_ascii=False))

    # last_request: 直前の応答で人に頼んだこと（依頼欄の本文）。Stopが書き、次の人の発話が
    # 「Bでいいよ」のように短いとき、何への返事かを知るのに使う

    def set_last_request(self, request: str | None) -> None:
        if request:
            self._write(self._path("last_request"), request)
        else:
            self._delete(self._path("last_request"))

    def get_last_request(self) -> str | None:
        return self._read_str(self._path("last_request"))

    # returned_asks: 人が戻ったので下げた自動askのidと、そのとき残したgoalの条件id。この番の
    # 終わりまでに答えに結ばれなければStopが受け箱に戻す（compact・resumeでも残す）

    def get_returned_asks(self) -> dict[int, list[int]]:
        try:
            value = json.loads(self._read_str(self._path("returned_asks")) or "{}")
            return {int(k): [int(c) for c in v] for k, v in value.items()}
        except (ValueError, TypeError, AttributeError):
            return {}

    def add_returned_asks(self, asks: dict[int, list[int]]) -> None:
        with self._ask_ids_lock():
            self._write(self._path("returned_asks"), json.dumps({**self.get_returned_asks(), **asks}))

    def remove_returned_asks(self, ask_ids: list[int]) -> None:
        with self._ask_ids_lock():
            left = {k: v for k, v in self.get_returned_asks().items() if k not in ask_ids}
            if left:
                self._write(self._path("returned_asks"), json.dumps(left))
            else:
                self._delete(self._path("returned_asks"))

    # absent_ask_kept_waits: 新しい依頼で置き換えた自動askを下げて残したgoalの条件id。次の人の発話で一度だけ知らせる
    # （知らせが出力されてから消す。compact・resumeでも残す）

    def add_absent_ask_kept_waits(self, condition_ids: list[int]) -> None:
        path = self._path("absent_ask_kept_waits")
        with self._ask_ids_lock():
            merged = sorted(set(self._read_kept_waits(path)) | set(condition_ids))
            self._write(path, "\n".join(str(c) for c in merged))

    def get_absent_ask_kept_waits(self) -> list[int]:
        return self._read_kept_waits(self._path("absent_ask_kept_waits"))

    def set_absent_ask_kept_shown(self, condition_ids: list[int]) -> None:
        """今回の知らせの行に含めた（件数表示も含む）条件id。出力できたら下で消す。"""
        path = self._path("absent_ask_kept_shown")
        if condition_ids:
            self._write(path, "\n".join(str(c) for c in condition_ids))
        else:
            self._delete(path)

    def consume_absent_ask_kept_shown(self) -> None:
        """知らせた条件idだけを消す。知らせを組んだ後に増えた分は次の発話に残る。"""
        shown_path = self._path("absent_ask_kept_shown")
        path = self._path("absent_ask_kept_waits")
        with self._ask_ids_lock():
            shown = set(self._read_kept_waits(shown_path))
            if not shown:
                return
            remaining = [c for c in self._read_kept_waits(path) if c not in shown]
            if remaining:
                self._write(path, "\n".join(str(c) for c in remaining))
            else:
                self._delete(path)
            self._delete(shown_path)

    def _read_kept_waits(self, path: Path) -> list[int]:
        return [int(x) for x in (self._read_str(path) or "").split() if x.isdigit()]

    # --- idle_sweep（人の発話が途絶えたらsync-memoryで掃かせる仕組み。hooks/idle_sweep_hook.py） ---
    #
    # idle_sweep_gen: 待っているhookの世代。Stop・発話・SessionStartで変わり、
    #   変わったら古い世代のhookは何もせず降りる。/clearでsession_idが変わっても
    #   古いhookを降ろせるよう、Claude Codeのプロセス（CLAUDE_PID）単位で持つ
    #   （idle_sweep_ownerで得た持ち主のHookStateに書く）
    # idle_sweep_fired: 最後に掃除を促した人の発話の識別子（session_id単位）。
    #   同じ発話で二度起こさない

    @staticmethod
    def idle_sweep_owner(session_id: str) -> str:
        pid = os.environ.get("CLAUDE_PID")
        return f"pid{pid}" if pid else session_id

    @classmethod
    def cancel_idle_sweep(cls, session_id: str) -> None:
        """放置時の掃除を待っているhookを降ろす（このプロセスとこのセッションの両方）。"""
        for owner in {cls.idle_sweep_owner(session_id), session_id}:
            if owner:
                cls(owner).clear_idle_sweep_gen()

    def get_idle_sweep_gen(self) -> str | None:
        return self._read_str(self._path("idle_sweep_gen"))

    def set_idle_sweep_gen(self, gen: str) -> None:
        self._write(self._path("idle_sweep_gen"), gen)

    def clear_idle_sweep_gen(self) -> None:
        self._delete(self._path("idle_sweep_gen"))

    def get_idle_sweep_fired(self) -> str | None:
        return self._read_str(self._path("idle_sweep_fired"))

    def set_idle_sweep_fired(self, key: str) -> None:
        self._write(self._path("idle_sweep_fired"), key)

    # --- ask_waiter_gen（Stopで張る回答待ちの世代。hooks/ask_waiter_hook.py） ---

    def get_ask_waiter_gen(self) -> str | None:
        return self._read_str(self._path("ask_waiter_gen"))

    def set_ask_waiter_gen(self, gen: str) -> None:
        self._write(self._path("ask_waiter_gen"), gen)

    # --- notified_ask_ids（check_in先と隣の作業のaskとして既に知らせたask_id一覧） ---

    def get_notified_ask_ids(self) -> set[int]:
        try:
            content = self._path("notified_ask_ids").read_text(encoding="utf-8")
        except FileNotFoundError:
            return set()
        ids: set[int] = set()
        for line in content.splitlines():
            try:
                ids.add(int(line.strip()))
            except ValueError:
                continue
        return ids

    def add_notified_ask_ids(self, ask_ids: list[int]) -> None:
        if not ask_ids:
            return
        with self._ask_ids_lock():
            merged = sorted(self.get_notified_ask_ids() | set(ask_ids))
            self._write(self._path("notified_ask_ids"), "\n".join(str(a) for a in merged))

    # --- reminded_open_ask_ids（人が戻ったときに「まだ開いている」と知らせたask_id一覧） ---
    #
    # このセッションが積んだaskがまだ開いたまま人がこのセッションに戻ってきたら、
    # 会話の中で片付いた可能性があるので一度だけ知らせる（hooks/ask_notify_section.py
    # build_open_ask_reminder_lines）。同じaskを発話のたびに出さないための印。compactでは残し、
    # resume（開き直し）では消す。翌日開き直して会話で答えた人のために、もう一度知らせる。

    # near_ask_ids: 人の発言に近い問いとして見せたask_id一覧。発言に近いときは、上の知らせを
    # 済ませた問いももう一度だけ見せるので、印を分ける

    def get_near_ask_ids(self) -> set[int]:
        return set(self._read_kept_waits(self._path("near_ask_ids")))

    def add_near_ask_ids(self, ask_ids: list[int]) -> None:
        if ask_ids:
            with self._ask_ids_lock():
                merged = sorted(self.get_near_ask_ids() | set(ask_ids))
                self._write(self._path("near_ask_ids"), "\n".join(str(a) for a in merged))

    # rechecked_ask_ids: 同じことを聞こうとしたときに、人の前の答えとして見せて止めたask_id一覧
    # （hooks/past_answer_recheck.py）。同じ答えで二度止めないため、compact・resumeでも残す

    def get_rechecked_ask_ids(self) -> set[int]:
        return set(self._read_kept_waits(self._path("rechecked_ask_ids")))

    def add_rechecked_ask_ids(self, ask_ids: list[int]) -> None:
        if ask_ids:
            with self._ask_ids_lock():
                merged = sorted(self.get_rechecked_ask_ids() | set(ask_ids))
                self._write(self._path("rechecked_ask_ids"), "\n".join(str(a) for a in merged))

    # rechecked_request: 人の前の答えがあるので直前のStopが止めた依頼の文。書き直した返事に依頼が無いとき、
    # absent_ask_hook が止めた依頼を引き継いで受け箱へ積まないために使う

    def get_rechecked_request(self) -> str | None:
        return self._read_str(self._path("rechecked_request"))

    def set_rechecked_request(self, request: str | None) -> None:
        if request and request.strip():
            self._write(self._path("rechecked_request"), request)
        else:
            self._delete(self._path("rechecked_request"))

    def get_reminded_open_ask_ids(self) -> set[int]:
        try:
            content = self._path("reminded_open_ask_ids").read_text(encoding="utf-8")
        except FileNotFoundError:
            return set()
        ids: set[int] = set()
        for line in content.splitlines():
            try:
                ids.add(int(line.strip()))
            except ValueError:
                continue
        return ids

    def add_reminded_open_ask_ids(self, ask_ids: list[int]) -> None:
        if not ask_ids:
            return
        with self._ask_ids_lock():
            merged = sorted(self.get_reminded_open_ask_ids() | set(ask_ids))
            self._write(self._path("reminded_open_ask_ids"), "\n".join(str(a) for a in merged))

    def _ask_ids_lock(self):
        """askのid一覧（追跡・知らせ済み）の読み直し→書き込みを、同じセッションの
        hook同士（Stop・発話・裏で待つhook）で重ねないためのロック。"""
        return self._lock("ask_ids", timeout=10)

    @contextlib.contextmanager
    def _lock(self, name: str, timeout: float):
        """同じセッションのhook同士で、状態ファイルの読み直し→書き込みを重ねないためのロック。

        timeout秒で取れなければロック無しで進める（状態ファイルの更新を止めない）。
        filelockが無い環境でもロック無しで動く（このモジュールは標準ライブラリだけで動く）。
        """
        try:
            import filelock
        except ImportError:
            yield
            return
        lock_dir = self.BASE_DIR / "locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock = filelock.FileLock(str(lock_dir / f"{name}_{self._session_id_safe}.lock"), timeout=timeout)
        try:
            lock.acquire()
        except filelock.Timeout:
            yield
            return
        try:
            yield
        finally:
            lock.release()

    # --- tracked_ask_ids（このセッションがadd_askし通知待ちで追跡中のask_id一覧） ---
    #
    # add_ask/resolve_ask(unsubscribe)の呼び出し検出（hooks/hook_transcript.py
    # extract_ask_registrations）はStop hookが行い、その結果をここに反映する。
    # UserPromptSubmit hookはここに記録されたask_id一覧を使って
    # get_asksへ直接問い合わせるだけで、identity解決（resolve_identity_by_
    # ancestry等）には一切触れない。

    def get_tracked_ask_ids(self) -> list[int]:
        """追跡中のask_id一覧を取得する。未設定（ファイルなし）-> 空リスト。

        壊れた行（int変換不可）は無視する（1行の破損で全体を失わない）。
        """
        path = self._path("tracked_ask_ids")
        try:
            content = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        ids: list[int] = []
        for line in content.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ids.append(int(line))
            except ValueError:
                continue
        return ids

    def add_tracked_ask_ids(self, ask_ids: list[int]) -> None:
        """追跡対象にask_idを追記する（重複は無視、出現順を維持）。"""
        if not ask_ids:
            return
        with self._ask_ids_lock():
            existing = self.get_tracked_ask_ids()
            seen = set(existing)
            merged = list(existing)
            for aid in ask_ids:
                if aid not in seen:
                    merged.append(aid)
                    seen.add(aid)
            self._write(self._path("tracked_ask_ids"), "\n".join(str(a) for a in merged))

    def remove_tracked_ask_ids(self, ask_ids: list[int]) -> None:
        """指定ask_idを追跡対象から外す（get_asksで消費済みになったもの、
        またはresolve_ask(action="unsubscribe")されたもの）。空になったらファイルごと削除する。
        """
        if not ask_ids:
            return
        with self._ask_ids_lock():
            self._remove_tracked_unlocked(ask_ids)

    def _remove_tracked_unlocked(self, ask_ids: list[int]) -> None:
        remove_set = set(ask_ids)
        remaining = [a for a in self.get_tracked_ask_ids() if a not in remove_set]
        if remaining:
            self._write(self._path("tracked_ask_ids"), "\n".join(str(a) for a in remaining))
        else:
            self._delete(self._path("tracked_ask_ids"))

    # --- delivered_ask_ids（このセッションに回答を知らせ終えたask_id一覧） ---
    #
    # 回答の知らせ方は二通りある。add_ask直後から待つhook（ask_answer_rewake_hook）
    # がセッションを起こす経路と、次の発話で一覧に出す経路
    # （ask_notify_section）。どちらかで知らせたらここに入れ、もう一方では
    # 出さない。Stopがtranscriptを読み直した（resume等）ときに、知らせ終えた
    # askを追跡に戻さないためにも使う。

    def get_delivered_ask_ids(self) -> set[int]:
        path = self._path("delivered_ask_ids")
        try:
            content = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return set()
        ids: set[int] = set()
        for line in content.splitlines():
            try:
                ids.add(int(line.strip()))
            except ValueError:
                continue
        return ids

    def mark_asks_delivered(self, ask_ids: list[int]) -> None:
        """回答を知らせ終えたaskを記録し、追跡対象から外す。"""
        if not ask_ids:
            return
        with self._ask_ids_lock():
            merged = sorted(self.get_delivered_ask_ids() | set(ask_ids))
            self._write(self._path("delivered_ask_ids"), "\n".join(str(a) for a in merged))
            self._remove_tracked_unlocked(ask_ids)

    def unmark_asks_delivered(self, ask_ids: list[int]) -> None:
        """知らせ済みの印を外す（取り下げたaskをreopenでopenに戻したとき、次の回答を知らせ直すため）。"""
        if not ask_ids:
            return
        remove_set = set(ask_ids)
        with self._ask_ids_lock():
            remaining = sorted(self.get_delivered_ask_ids() - remove_set)
            if remaining:
                self._write(self._path("delivered_ask_ids"), "\n".join(str(a) for a in remaining))
            else:
                self._delete(self._path("delivered_ask_ids"))

    # --- events.jsonl ---

    @property
    def events_path(self) -> Path:
        """events_{session_id_safe}.jsonl のパスを返す"""
        return self.BASE_DIR / f"events_{self._session_id_safe}.jsonl"

    def append_events(self, events: list[dict]) -> None:
        """events.jsonl にイベントを追記する"""
        if not events:
            return
        with open(self.events_path, "a", encoding="utf-8") as f:
            for event in events:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")

    def read_events(self) -> list[dict]:
        """events.jsonl から全イベントを読み込む。ファイルなし -> 空リスト"""
        if not self.events_path.exists():
            return []
        events = []
        try:
            with open(self.events_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        events.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except FileNotFoundError:
            return []
        return events

    # --- clear_session ---

    # compact時にクリア対象から除外するprefix。tracked_ask_ids（このセッションが
    # add_askし通知待ちで追跡中のask_id一覧）はcompactをまたいで生存すべき情報
    # のため保持する（resumeでも保持する。下のRESUME_PRESERVE参照）。
    # notified_ask_ids（check_in先と隣の作業のaskとして既に知らせたask_id一覧）も
    # 保持する。compactで消すと、直後のStopがtranscriptを先頭から読み直して
    # check_in先とcheck_in時刻を元の値で復元し、知らせ済みのaskをもう一度知らせてしまう。
    # sanitize_offset / sanitize_failure_count も同様にセッション単位の進行状態
    # であり、compactで消すとsanitize_backfill_hookの冪等な再開とループ防止
    # ガードがcompactごとにリセットされてしまうため保持する。
    # checkin_block_fired（check-in強制blockの発火済み）も保持する。compactで消すと、
    # 直後のStopがtranscriptを先頭から読み直してターン数がすぐ猶予を越え、
    # check_inしないと決めたセッションをcompactのたびにもう一度blockしてしまう。
    # idle_sweep_fired（放置時の掃除を促した人の発話）も保持する。消すとcompact後に
    # 同じ発話でもう一度起こしてしまう。
    # ask_waiter_gen（Stopで張ったaskの回答待ちの世代）も保持する。消すと、ターンの
    # 途中で自動compactが起きたときに、そのターンの残りの間は待機が抜けてしまう。
    # checked_in_activity / checked_in_at は、compact直後のSessionStart hookが立ち位置を
    # 出すのに読む。SessionStartのhookは並列に走るため、消してからStopに復元させる順序には
    # 頼れない。
    # agent_seen（手伝い役が動き始めた時刻と見せた止める指示）も保持する。消すと、動いている手伝い役が
    # compactの後に始まったことになり、その前に人が止めた指示が届かない。
    COMPACT_PRESERVE = frozenset({
        "checked_in_activity", "checked_in_at",
        "tracked_ask_ids", "notified_ask_ids", "delivered_ask_ids", "sanitize_offset",
        "sanitize_failure_count", "checkin_block_fired", "idle_sweep_fired",
        "ask_waiter_gen", "reminded_open_ask_ids", "near_ask_ids", "absent_ask_kept_waits",
        "returned_asks", "last_request", "rechecked_ask_ids", "touched_folders", "agent_seen", "write_tally",
    })

    # resume（同じセッションを開き直す）でも、このセッションが積んだaskの追跡と
    # 知らせ済みの一覧は残す。消すと、開き直した後に届いた回答が知らされず
    # （待っていたhookはセッション終了と一緒に止まっている）、逆にStopが
    # transcriptを先頭から読み直して古い回答をもう一度知らせてしまう。
    # recording_obligation_fired（記録義務の注意は1セッションに1回）も残す。消すと
    # resumeのたびに同じ注意がもう一度出る。
    RESUME_PRESERVE = frozenset({
        "tracked_ask_ids", "notified_ask_ids", "delivered_ask_ids", "recording_obligation_fired",
        "absent_ask_kept_waits", "returned_asks", "last_request", "rechecked_ask_ids", "touched_folders", "write_tally",
    })

    @classmethod
    def clear_session(cls, session_id: str, *, preserve: set[str] | None = None) -> None:
        """BASE_DIR内の全状態ファイルとeventsファイルを削除する。

        preserveにprefix名（例: "tracked_ask_ids"）を指定すると、そのファイルは
        削除対象から除外する。compact（セッションを継続したまま発火するイベント）
        で消えるべきでない情報を残すために使う。
        """
        session_id_safe = session_id.replace("/", "_")
        if not cls.BASE_DIR.exists():
            return
        preserve = preserve or set()
        suffix = f"_{session_id_safe}"
        for f in cls.BASE_DIR.glob(f"*{suffix}"):
            prefix = f.name[: -len(suffix)]
            # 手伝い役ごとの状態は「<種類>.<手伝い役>」
            if prefix.split(".", 1)[0] in preserve:
                continue
            # 他プロセスが開いている瞬間と重なるとOSErrorになりうる
            # （Windowsの共有違反）。1ファイルの失敗で残りの削除を止めない。
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
        # _write の一時ファイル（.{name}.{pid}.tmp）は、置き換える前に書いたプロセスが
        # 止められると残る。書いたプロセスがもう居ないものだけ消す（書いている最中の
        # 相手の一時ファイルは消さない）。
        for f in cls.BASE_DIR.glob(f".*{suffix}.*.tmp"):
            pid_part = f.name[: -len(".tmp")].rsplit(".", 1)[-1]
            if not pid_part.isdigit() or _pid_alive(int(pid_part)):
                continue
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
        # events.jsonl は命名規則が異なるので個別削除
        if "events" not in preserve:
            events_file = cls.BASE_DIR / f"events_{session_id_safe}.jsonl"
            try:
                events_file.unlink(missing_ok=True)
            except OSError:
                pass

    @classmethod
    def clear_for_source(cls, session_id: str, source: str | None) -> None:
        """SessionStartのsourceに応じてセッションの状態を消す（hook_state.py clear の本体）。

        - compact: COMPACT_PRESERVE のファイルを残して消す
        - resume: RESUME_PRESERVE のファイルを残して消したうえで、まだ配達していない
          nudgeイベントだけを書き戻す。前のターンのStopが積んだnudgeは次の
          UserPromptSubmitで配達されるが、codex exec resume はターンごとに起動し直して
          SessionStart(resume) が走るため、ここで消すと配達前に失われる。tool等の
          ほかのイベントは、transcript_offset が消えるので次のStopがtranscriptの先頭から
          作り直す（残すと二重になる）
        - それ以外（startup・clear等）: 全部消す
        """
        preserve: set[str] | None = None
        pending: list[dict] = []
        if source == "compact":
            preserve = set(cls.COMPACT_PRESERVE)
        elif source == "resume":
            preserve = set(cls.RESUME_PRESERVE)
            pending = [
                e for e in cls(session_id).read_events() if e.get("e") == "nudge" and not e.get("consumed")
            ]
        cls.clear_session(session_id, preserve=preserve)
        if pending:
            cls(session_id).append_events(pending)


class _AgentHookState(HookState):
    """手伝い役1つ分の状態。ファイル名は「<種類>.<手伝い役>_<親の会話>」。"""

    def __init__(self, parent: HookState, agent_id: str):
        super().__init__(parent._session_id_safe)
        self._agent = "".join(c if c.isalnum() or c in "-_" else "_" for c in agent_id)[:128]

    def _path(self, prefix: str) -> Path:
        return super()._path(f"{prefix}.{self._agent}")


if __name__ == "__main__":
    import json
    import os
    import sys

    # このモジュール自体は標準ライブラリのみに依存する設計のため、
    # harnessの読み取り共通化はCLIエントリポイント内に閉じ込める
    # （他ファイルからの `from hooks.hook_state import HookState` では発生させない）。
    _project_root = Path(__file__).resolve().parents[1]
    if str(_project_root) not in sys.path:
        sys.path.insert(0, str(_project_root))
    from src.harness.claude_code import read_stdin_text

    if os.environ.get("HOOK_STATE_DIR"):
        HookState.BASE_DIR = Path(os.environ["HOOK_STATE_DIR"])

    if len(sys.argv) >= 2 and sys.argv[1] == "clear":
        # 他のhookと同じく、空・JSONでない入力では何もせず抜ける
        raw = read_stdin_text()
        if not raw.strip():
            sys.exit(0)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            sys.exit(0)
        if not isinstance(data, dict):
            sys.exit(0)
        session_id = data.get("session_id", "")
        source = data.get("source")
        if session_id:
            HookState.clear_for_source(session_id, source)
            # /clear・resumeでsession_idが変わっても、同じプロセスで待っている
            # 放置時の掃除のhookを降ろす（hooks/idle_sweep_hook.py）
            HookState.cancel_idle_sweep(session_id)
