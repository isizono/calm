"""SessionStart hook: /clear・resumeで用済みになった古い記録役を止める。

記録役は長い作業を引き継ぐときだけ、明示的に `scripts/recorder.py start` で
付ける（ベータ機能 recorder）。このhookは記録役を起動しない。起動済みの記録役の
うち、今のセッションと食い違うものだけを止める。

main_pid（$CLAUDE_PID。hookプロセスから見て、hookを起動したclaude自身の
pidが入ることを実機確認済み）とsession_id（hook入力のsession_id）の組を
`HookState.BASE_DIR/recorder_runs/*/run.json`（既存の記録役run.json、
hooks.recorder_watch.run_dir_forが書く）に照らし、次のどちらかに当たる
記録役を止める。

- 同じmain_pidで別のsession_id（/clear。実機確認: main_pidは同一プロセスの
  まま、session_idだけ新しいuuidに変わる）。古いtranscriptはもう伸びないので、
  放っておくとmain_pidが死ぬまで何も記録しない記録役が残る
- 同じsession_idで別のmain_pid（resume。実機確認: session_idは維持され、
  main_pidだけ新しいプロセスのものに変わる）。見張りが旧main_pidの死亡を
  確定するまで（約30秒）の間に、古い記録役が残らないようにする

compact（main_pid・session_idともに不変。実機確認済み）はどちらにも当たらず
何もしない。止めたあと付け直すかは、引き継ぎをする側が決める（自動では付けない）。

停止は`scripts/recorder.py stop`を切り離したプロセスとして呼ぶ（stop側が
tmux kill-sessionの完了を同期的に待つと、その分だけSessionStart自体を
ブロックしてしまうため）。hook入力のcwdが`HookState.BASE_DIR/recorder_runs/`の
下にあるとき（記録役自身のセッション）は何もしない。

何が起きてもexit 0にし、stdoutには何も出さない（session_start_hook.pyの
additionalContextを汚さないため。本hookはhooks.jsonでsession_start_hook.py
の後に登録する）。この方針は依存モジュールのimport自体にも及ぶ
（下のtry/except）。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

try:
    from hooks.hook_state import HookState
    from hooks.recorder_watch import _read_int_env, _spawn_detached_stop, run_dir_for
    from src.harness import select_harness
    from src.infra.process_signature import process_start_signature
except Exception:
    # 記録役を使っていない大多数のセッションのSessionStartを壊さない。
    # importしてテストする側（main()を直接呼ぶユニットテスト）には
    # 例外をそのまま見せる。
    if __name__ == "__main__":
        sys.exit(0)
    raise


def _find_stale_sids(current_pid: int, current_sid: str) -> list[str]:
    """current_pid・current_sidの組と食い違う既存run.jsonのsession_idを返す。

    (別sid・同pid)は/clear、(同sid・別pid)はresumeに対応する（モジュール
    docstring参照）。同pid一致（/clear側）は、OSのpid再利用による誤判定を
    避けるため`process_start_signature`（起動時刻）も一致することを確認する
    （`hooks.recorder_marker.is_recorder_attached`・`recorder_watch._watch`と
    同じ照合方式）。同sid一致（resume側）はsession_id自体が実質衝突しない
    識別子のためこの照合を要さない。
    recorder_runs直下を毎回iterdirで総なめする単純な実装（専用の索引は持た
    ない）。
    # ponytail: recorder_runs配下はstop後も削除されずGCが無いため、運用が
    # 長期化するほどこの走査対象は増え続ける。実運用でコストが無視できなく
    # なったら索引化やGCを検討する。
    """
    base = HookState.BASE_DIR / "recorder_runs"
    if not base.is_dir():
        return []
    current_started_at = process_start_signature(current_pid)
    stale: list[str] = []
    for entry in base.iterdir():
        run_json = entry / "run.json"
        try:
            data = json.loads(run_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        sid = data.get("main_sid")
        pid = data.get("main_pid")
        started_at = data.get("main_pid_started_at")
        if not isinstance(sid, str) or not isinstance(pid, int):
            continue
        if sid != current_sid and pid == current_pid:
            if current_started_at is not None and started_at == current_started_at:
                stale.append(sid)
        elif sid == current_sid and pid != current_pid:
            stale.append(sid)
    return stale


def main() -> int:
    if sys.platform == "win32":
        # 記録役はtmux前提でWindowsには未対応。
        return 0
    try:
        if os.environ.get("HOOK_STATE_DIR"):
            HookState.BASE_DIR = Path(os.environ["HOOK_STATE_DIR"])
        if not (HookState.BASE_DIR / "recorder_runs").is_dir():
            # 記録役を一度も付けていない環境では何も読まずに抜ける。
            return 0

        payload = select_harness(hook_event_name="SessionStart").read_hook_input()
        _stop_stale_for(payload)
        return 0
    except Exception:
        return 0


def _stop_stale_for(payload: dict) -> None:
    session_id = payload.get("session_id")
    cwd = payload.get("cwd")
    if not isinstance(session_id, str) or not session_id:
        return

    recorder_runs_dir = (HookState.BASE_DIR / "recorder_runs").resolve()
    if isinstance(cwd, str) and Path(cwd).resolve().is_relative_to(recorder_runs_dir):
        return

    main_pid = _read_int_env("CLAUDE_PID")
    if main_pid is None:
        return

    for old_sid in _find_stale_sids(main_pid, session_id):
        try:
            _spawn_detached_stop(_project_root, run_dir_for(old_sid), old_sid)
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
