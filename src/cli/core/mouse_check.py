"""端末からマウスのクリックが届くかを確かめる。

TUIがクリックに反応しないとき、TUIの側ではなく端末やtmuxがマウスを渡していないことが多い。
TUIと同じやり方でマウスの報告を頼み、届いたかどうかと、届かないときの端末ごとの直し方を出す。
"""
from __future__ import annotations

import os
import re
import select
import shutil
import subprocess
import sys
import time
from typing import TextIO

# TUI（Textual）が頼むのと同じ: クリック・動き・SGR形式
ENABLE = "\x1b[?1000h\x1b[?1003h\x1b[?1006h"
DISABLE = "\x1b[?1000l\x1b[?1003l\x1b[?1006l"
SGR_PRESS = re.compile(rb"\x1b\[<(\d+);\d+;\d+M")
X10_PRESS = re.compile(rb"\x1b\[M")

TERMINAL_HINTS = {
    "Apple_Terminal": "Terminal: turn on View > Allow Mouse Reporting (Cmd+R toggles it)",
    "iTerm.app": "iTerm2: Settings > Profiles > Terminal > Enable mouse reporting",
    "WezTerm": "WezTerm: mouse reporting is on by default; check mouse_bindings in your config",
}


def environment(env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if env is None else env)
    info = {
        "TERM": env.get("TERM", ""),
        "TERM_PROGRAM": env.get("TERM_PROGRAM", ""),
        "in tmux": "yes" if env.get("TMUX") else "no",
        "in screen": "yes" if env.get("STY") else "no",
        "over ssh": "yes" if env.get("SSH_CONNECTION") or env.get("SSH_TTY") else "no",
    }
    if env.get("TMUX"):
        info["tmux mouse"] = tmux_mouse() or "unknown"
    return info


def tmux_mouse() -> str | None:
    tmux = shutil.which("tmux")
    if not tmux:
        return None
    try:
        out = subprocess.run([tmux, "show", "-gv", "mouse"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def is_press(data: bytes) -> bool:
    """押した瞬間のクリックがあるか。動きだけ（32以上の動きフラグ）は数えない。"""
    for m in SGR_PRESS.finditer(data):
        if not int(m.group(1)) & 32:
            return True
    return bool(X10_PRESS.search(data))


def hints(info: dict[str, str]) -> list[str]:
    out: list[str] = []
    if info.get("in tmux") == "yes" and info.get("tmux mouse") != "on":
        out.append("tmux: run `tmux set -g mouse on` (add `set -g mouse on` to ~/.tmux.conf to keep it)")
    if info.get("in screen") == "yes":
        out.append("GNU screen: add `mousetrack on` to ~/.screenrc, or run the TUI outside screen")
    hint = TERMINAL_HINTS.get(info.get("TERM_PROGRAM", ""))
    if hint:
        out.append(hint)
    if not out:
        out.append("Look for a mouse reporting setting in your terminal app and turn it on")
    return out


def wait_for_click(fd: int, seconds: float) -> tuple[bool, bytes]:
    """fdからseconds秒まで読み、クリックが届いたら早めに返す。Enterやqでも終わる。"""
    end = time.monotonic() + seconds
    data = b""
    while time.monotonic() < end:
        ready, _, _ = select.select([fd], [], [], 0.1)
        if not ready:
            continue
        chunk = os.read(fd, 1024)
        if not chunk:
            break
        data += chunk
        if is_press(data):
            return True, data
        stripped = re.sub(rb"\x1b\[[^A-Za-z]*[A-Za-z]", b"", data)
        if b"\r" in stripped or b"\n" in stripped or b"q" in stripped:
            break
    return False, data


def run(seconds: float = 15.0, out: TextIO | None = None) -> int:
    """クリックが届いたら0、届かなければ1。端末でなければ2。"""
    out = out or sys.stdout
    if not (sys.stdin.isatty() and out.isatty()):
        print("Run this in a terminal: stdin and stdout must both be the terminal", file=sys.stderr)
        return 2
    import termios
    import tty

    info = environment()
    for key, value in info.items():
        print(f"{key}: {value or '-'}", file=out)
    print(f"\nClick anywhere in this window within {int(seconds)} seconds (Enter or q stops)", file=out)
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        out.write(ENABLE)
        out.flush()
        got, _ = wait_for_click(fd, seconds)
    finally:
        out.write(DISABLE)
        out.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    if got:
        print("\nMouse clicks reach programs in this terminal, so the TUI should take clicks too", file=out)
        return 0
    print("\nNo mouse click arrived. The terminal is not passing clicks on:", file=out)
    for line in hints(info):
        print(f"  - {line}", file=out)
    return 1
