"""人の言葉の見分け方（名前・値・状態を言っているか、問いで終わっているか、秘密を伏せるか）。"""
import pytest

from src.services import human_words_service as words


@pytest.mark.parametrize("text", [
    "公開はしない",
    "経理が読むのは tasks.json です",
    "期限は3日です。あとで見て",
    "区切りはセミコロンだよ",
    "サーバーの引っ越しは終わった",
    "このリポジトリは「倉庫」と呼んでいる",
])
def test_words_that_state_something(text):
    assert words.has_fact(text)


@pytest.mark.parametrize("text", [
    "うん",
    "お願いします",
    "tasks.json を直して",
    "README はどこにある？",
    "3件目はどうするの",
    "```\nerror: 404 in main.py\n```\nこれを見て",
    "https://example.com/a/1 を読んでください",
])
def test_requests_questions_and_pasted_code_state_nothing(text):
    assert not words.has_fact(text)


def test_question_tail():
    assert words.question_tail("直しました。") is None
    assert words.question_tail(None) is None
    assert words.question_tail("調べました。\n公開しますか？") == "調べました。 公開しますか？"
    assert words.question_tail("長い話\n## 依頼\n決めてほしいこと: 公開するか\nA: する").startswith("決めてほしいこと: 公開するか")


@pytest.mark.parametrize(("text", "secret"), [
    ("鍵は sk-abcdefghij0123456789 です", "abcdefghij"),
    ("password: hunter2 で入る", "hunter2"),
    ("パスワードは himitsu、あとは任せる", "himitsu"),
    ("鍵はsk-abcdefghij0123456789です", "abcdefghij"),
    ('{"password": "hunter2"}', "hunter2"),
    ("Authorization: Bearer abcdefghij0123456789", "abcdefghij"),
    ("postgres://me:pw123@db/x を使う", "pw123"),
])
def test_secrets_are_not_kept(text, secret):
    kept = words.redact(text)
    assert secret not in kept and "（伏せた）" in kept


def test_a_secret_cut_at_the_start_of_the_question_is_still_hidden():
    text = "sk-" + "a1B2" * 80 + " を使いますか？"
    assert "a1B2" not in (words.question_tail(text) or "")


def test_ordinary_words_are_kept_as_said():
    text = "トークンの上限は 2000 にする。/etc/hosts は触らない"
    assert words.redact(text) == text
