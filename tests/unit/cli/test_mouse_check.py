"""端末からクリックが届くかを確かめる --check-mouse のテスト。"""
import os
import pty
import sys
import time

import pytest

from src.cli.core import mouse_check


def test_press_is_told_from_motion():
    assert mouse_check.is_press(b"\x1b[<0;10;5M")
    assert not mouse_check.is_press(b"\x1b[<35;10;5M")  # 押さずに動かしただけ
    assert not mouse_check.is_press(b"\x1b[<0;10;5m")  # 離しただけ
    assert mouse_check.is_press(b"\x1b[M !!")  # 古い形式


def test_hints_name_the_place_to_fix():
    tmux_off = mouse_check.hints({"in tmux": "yes", "tmux mouse": "off", "TERM_PROGRAM": "tmux"})
    assert any("set -g mouse on" in h for h in tmux_off)
    apple = mouse_check.hints({"in tmux": "no", "TERM_PROGRAM": "Apple_Terminal"})
    assert any("Allow Mouse Reporting" in h for h in apple)
    assert mouse_check.hints({"in tmux": "no", "TERM_PROGRAM": ""})


@pytest.mark.skipif(sys.platform == "win32", reason="pty is POSIX only")
@pytest.mark.parametrize("click, code", [(True, 0), (False, 1)])
def test_check_mouse_in_a_real_terminal(click, code):
    pid, fd = pty.fork()
    if pid == 0:
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "STY", "SSH_CONNECTION")}
        env["TERM_PROGRAM"] = "Apple_Terminal"
        code_ = "import sys; from src.cli.core import mouse_check; sys.exit(mouse_check.run(seconds=5))"
        os.execve(sys.executable, [sys.executable, "-c", code_], env)
    out = b""
    deadline = time.time() + 10
    while b"\x1b[?1006h" not in out and time.time() < deadline:
        out += os.read(fd, 4096)
    os.write(fd, b"\x1b[<0;3;3M\x1b[<0;3;3m" if click else b"\r")
    while True:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        out += chunk
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == code
    text = out.decode("utf-8", "replace")
    if click:
        assert "Mouse clicks reach" in text
    else:
        assert "Allow Mouse Reporting" in text
