"""登録済みの別名で、検索と答え探しの語が広がるかのテスト。"""
import pytest

from src.db import get_connection
from src.services import wait_evidence_service as we
from src.services.activity_service import add_activity
from src.services.alias_words import AliasWords
from src.services.search_service import search
from src.services.subject_service import set_subject
from src.services.tag_service import update_tag


@pytest.fixture(autouse=True)
def _no_embedding(disable_embedding):
    """語の一致だけを見る。"""


def _activity(title: str, tags=("domain:test",)) -> int:
    return add_activity(title=title, description="d", tags=list(tags), check_in=False)["activity_id"]


def _machine():
    set_subject("linux-desktop", kind="machine", name="Linuxデスクトップ", aliases=["Linux機", "母艦"])


def _ids(result) -> set[int]:
    return {r.get("id_raw", r.get("id")) for r in result.get("results", [])}


@pytest.mark.parametrize("keyword", ["Linux機", "母艦", ["母艦", "電源設定"]])
def test_search_finds_records_written_with_another_name(temp_db, keyword):
    target = _activity("linux-desktopの電源設定")
    other = _activity("プリンターの電源設定")
    assert target not in _ids(search(keyword))
    _machine()
    found = _ids(search(keyword))
    assert target in found and other not in found


def test_search_without_alias_is_unchanged(temp_db):
    target = _activity("プリンターの電源設定")
    before = search("電源設定")
    _machine()
    assert search("電源設定") == before
    assert target in _ids(before)


def test_tag_alias_widens_search(temp_db):
    target = _activity("ダッシュボードの色")
    _activity("x", tags=["domain:test", "ダッシュボード", "計器盤"])
    assert target not in _ids(search("計器盤"))
    assert "error" not in update_tag("計器盤", canonical="ダッシュボード")
    assert target in _ids(search("計器盤"))


@pytest.mark.parametrize("question", ["Linux機の電源設定は？", "母艦の電源設定は？"])
def test_find_answers_reads_records_written_with_another_name(temp_db, question):
    target = _activity("リナックス箱の電源設定をそろえた")
    set_subject("lnx", kind="machine", name="リナックス箱", aliases=["Linux機", "母艦"])
    conn = get_connection()
    try:
        [record] = we.find_answers(conn, question)["records"]
    finally:
        conn.close()
    assert record["id_raw"] == target


def test_unify_respects_word_boundaries(temp_db):
    _machine()
    conn = get_connection()
    try:
        words = AliasWords.load(conn)
    finally:
        conn.close()
    assert words.unify("Linux機を止める") == words.unify("LINUXデスクトップを止める")
    assert words.unify("Linux機能を止める") == "Linux機能を止める"
