"""起動器の預かり: 置き場の権限、預かる・預からないの分かれ目、知らせの1行。"""
import logging
import os
import stat
import sys
import time

import pytest

from src.infra.held_writes import (
    NOTICE_HEADER,
    WRITE_ID_HEADER,
    HeldWriteStore,
    Outcome,
    WriteKeeper,
)

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIXの権限を前提とする")
SECRET = "人に見せない本文"
ARGS = {"title": "題", "content": SECRET, "tags": ["domain:shop"], "source": "s"}


@pytest.fixture
def directory(tmp_path):
    return tmp_path / "held-writes"


@pytest.fixture
def keeper(directory):
    def _make(session="w1", *, supported=True, target="here", record_only=False):
        return WriteKeeper(
            session, open_store=lambda: HeldWriteStore(directory, target), target=target,
            supported=lambda: supported, record_only=record_only,
        )
    return _make


def lose(k, request_id=1, tool="add_material", args=ARGS):
    headers = k.headers_for(request_id, {"name": tool, "arguments": args})
    return headers.get(WRITE_ID_HEADER), k.lost(request_id)


def notice(k, request_id=99):
    from urllib.parse import unquote
    return unquote(k.headers_for(request_id, {"name": "get_habits", "arguments": {}}).get(NOTICE_HEADER, ""))


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


# --- 置き場 ---


@posix_only
def test_file_and_directory_are_readable_only_by_the_owner(keeper, directory):
    old = os.umask(0)
    try:
        write_id, held = lose(keeper())
    finally:
        os.umask(old)
    assert held
    assert mode(directory) == 0o700
    assert mode(directory / f"{write_id}.json") == 0o600
    assert [p.name for p in directory.iterdir()] == [f"{write_id}.json"]


@posix_only
def test_a_looser_directory_is_closed_before_writing(keeper, directory):
    directory.mkdir()
    directory.chmod(0o755)
    assert lose(keeper())[1]
    assert mode(directory) == 0o700


@posix_only
def test_a_linked_directory_is_not_used(keeper, directory, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    directory.symlink_to(elsewhere)
    assert not lose(keeper())[1]
    assert list(elsewhere.iterdir()) == []


@posix_only
def test_a_directory_of_someone_else_is_not_used(keeper, directory, monkeypatch):
    directory.mkdir()
    monkeypatch.setattr(os, "getuid", lambda: os.stat(directory).st_uid + 1)
    assert not lose(keeper())[1]
    assert list(directory.iterdir()) == []


@posix_only
def test_what_could_not_be_written_stays_private(keeper, directory):
    k = keeper()
    write_id, _ = lose(k)
    k.settle(k.to_send()[0], Outcome("rejected", message="タグが無い"))
    assert mode(directory / "rejected") == 0o700
    assert mode(directory / "rejected" / f"{write_id}.json") == 0o600


def test_contents_never_reach_the_log(keeper, directory, caplog):
    caplog.set_level(logging.DEBUG)
    directory.write_text("ディレクトリでない")
    assert not lose(keeper())[1]
    directory.unlink()
    k = keeper()
    lose(k)
    k.settle(k.to_send()[0], Outcome("rejected", message="だめ"))
    assert SECRET not in caplog.text


# --- 預かる・預からない ---


@pytest.mark.parametrize("tool", ["update_activity", "retract", "get_logs", "check_in", "import_bundle"])
def test_only_tools_that_add_records_are_held(keeper, directory, tool):
    assert lose(keeper(), tool=tool) == (None, False)
    assert not directory.exists()


def test_a_server_without_receipts_is_never_held_for(keeper, directory):
    assert lose(keeper(supported=False)) == (None, False)
    assert not directory.exists()


def test_answered_and_cancelled_writes_are_not_held(keeper):
    k = keeper()
    k.headers_for(1, {"name": "add_material", "arguments": ARGS})
    k.answered(1, {"structuredContent": {}})
    k.headers_for(2, {"name": "add_material", "arguments": ARGS})
    k.cancelled(2)
    k.lose_all()
    assert not k.has_held


def test_retry_of_a_lost_write_keeps_its_number_and_a_later_write_gets_a_new_one(keeper, directory):
    k = keeper()
    write_id, _ = lose(k)
    assert k.headers_for(2, {"name": "add_material", "arguments": dict(ARGS)})[WRITE_ID_HEADER] == write_id
    # やり直している最中は、送り直しの側からは送らない
    assert k.to_send() == []
    k.answered(2, {"structuredContent": {"material_id": 1}})
    assert not k.has_held
    assert list(directory.glob("*.json")) == []

    other = {**ARGS, "content": "別の本文"}
    assert k.headers_for(3, {"name": "add_material", "arguments": other})[WRITE_ID_HEADER] != write_id


def test_an_answered_write_can_be_repeated_on_purpose(keeper):
    """切れていない書き込みを2回したときは、別の書き込みとして扱う。"""
    k = keeper()
    first = k.headers_for(1, {"name": "add_material", "arguments": ARGS})[WRITE_ID_HEADER]
    k.answered(1, {"structuredContent": {}})
    assert k.headers_for(2, {"name": "add_material", "arguments": ARGS})[WRITE_ID_HEADER] != first


# --- 次の窓への引き継ぎ ---


def test_next_window_takes_only_writes_of_dead_windows_for_the_same_server(keeper, directory, monkeypatch):
    lose(keeper("old", record_only=True))
    lose(keeper("old", target="別のDB"), args={**ARGS, "title": "別のDB"})
    second = keeper("new")
    assert second.find_orphans() == []  # 書いた窓（この試験のプロセス）がまだ動いている

    monkeypatch.setattr("src.infra.held_writes.process_start_signature", lambda _pid: None)
    second.adopt(second.find_orphans())
    (held,) = second.to_send()
    assert (held.session_id, held.record_only, held.arguments) == ("old", True, ARGS)


def test_unreadable_and_foreign_files_are_skipped(keeper, directory):
    lose(keeper())
    (path,) = directory.glob("*.json")
    (directory / "broken.json").write_text("{")
    (directory / "../outside.json").resolve().write_text(path.read_text())
    (directory / "renamed.json").write_text(path.read_text())
    assert [h.write_id for h in HeldWriteStore(directory, "here").load()] == [path.stem]


def test_writes_are_sent_in_the_order_they_were_made(keeper):
    k = keeper()
    ids = [lose(k, n, args={**ARGS, "title": str(n)})[0] for n in range(5)]
    assert [h.write_id for h in k.to_send()] == ids


# --- 送り直しの結果と知らせ ---


def test_temporary_errors_are_retried_then_put_aside(keeper, directory):
    k = keeper()
    write_id, _ = lose(k)
    (held,) = k.to_send()
    for _ in range(4):
        assert not k.settle(held, Outcome("retry", message="locked"))
    assert not k.settle(held, Outcome("unreachable"))
    assert k.has_held
    assert k.settle(held, Outcome("retry", message="locked"))
    assert not k.has_held
    assert (directory / "rejected" / f"{write_id}.json").exists()
    assert str(directory / "rejected") in notice(k)


def test_notice_is_told_once_and_repeated_until_it_arrives(keeper):
    k = keeper()
    lose(k)
    assert "1件を手元に預かっている" in notice(k, 10)
    k.answered(10, {"structuredContent": {}})  # 応答に入りきらず、載らなかった
    assert "1件を手元に預かっている" in (line := notice(k, 11))
    k.answered(11, {"structuredContent": {"resent_writes": line}})
    assert notice(k, 12) == ""

    k.settle(k.to_send()[0], Outcome("already", [{"type": "material", "id": 3}]))
    line = notice(k, 13)
    assert "1件を送り直した" in line
    assert "1件は既に入っていた" in line
    assert "material 3" in line
    k.answered(13, {"content": [{"type": "text", "text": line}]})
    assert notice(k, 14) == ""


def test_window_is_not_told_that_an_older_window_had_already_written(keeper, monkeypatch):
    lose(keeper("old"))
    monkeypatch.setattr("src.infra.held_writes.process_start_signature", lambda _pid: None)
    k = keeper("new")
    k.adopt(k.find_orphans())
    k.settle(k.to_send()[0], Outcome("already", [{"type": "material", "id": 3}]))
    assert notice(k) == ""


def test_old_rejected_files_are_dropped(keeper, directory):
    k = keeper()
    for n in (1, 2):
        lose(k, n, args={**ARGS, "title": str(n)})
        k.settle(k.to_send()[0], Outcome("rejected", message="x"))
    old, new = (directory / "rejected").glob("*.json")
    os.utime(old, (time.time() - 31 * 86400,) * 2)
    k.find_orphans()
    assert list((directory / "rejected").glob("*.json")) == [new]
