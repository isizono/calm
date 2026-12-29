"""人の言葉の控え。人の発言を原文のまま溜め、決定か対象の事実に引用で結ばれるまで残す。

控えるのは手元のhook（ベータ機能 human-words を有効にした窓だけ）。サーバーは控えの行があるかだけを
見て動くので、控えの無い接続（リモート・有効にしていない窓）では、引用を確かめられない扱いにする以外は
何も変わらない。結ぶのは記録に書かれた引用だけで、語が似ているだけの発言を機械が結ぶことはしない。
発言の一部だけが引用されても、その発言は結ばれたものとして扱う。
"""
from __future__ import annotations

import re
import sqlite3
import unicodedata

from src.handling_table import amount
from src.infra.session_identity import find_launcher_registration, resolve_cli_session

BETA_FEATURE = "human-words"
NOTICE_KEY = "human_words"

BODY_MAX = 4000
QUOTE_MAX = 2000
_ASKED_MAX = 300
# 結ばれなかった控えを残す日数と、結ばれた控えの本文を残す日数
KEEP_DAYS = amount("human_words_days")
_SETTLED_BODY_DAYS = 1
# これより短い引用（「はい」など）は、同じ会話の控えとだけ照らす
_SHORT_QUOTE = 6
# 次の窓に見せる件数・1件を見せる回数・台帳に無い窓を閉じたとみなす時間
OPENING_MAX = 3
SHOWN_MAX = amount("human_words_shows")
_GONE_HOURS = 24
COMPACT_MAX = 5
_MATCH_MAX = 3
_SCAN_MAX = 500

# ---- 原文の整え方と見分け方（純関数） ----

# 秘密らしい部分。控えにも引用にも残さない
_SECRETS = re.compile(
    # 日本語の文字は \b の単語の内側に数えられ、「鍵はsk-…」を見落とすので、英数字だけを前後の区切りに見る
    r"(?<![A-Za-z0-9])(?:sk-|[srp]k_(?:live|test)_|gh[pousr]_|github_pat_|xox[abprs]-|AKIA|AIza|glpat-|hf_|npm_)[A-Za-z0-9_-]{8,}"
    r"|(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
    r"|(?<=[Bb]earer )[A-Za-z0-9._~+/=-]{12,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|(?<=://)[^\s/:@]+:[^\s/@]+(?=@)"
)
_SECRET_VALUE = re.compile(
    r"((?:password|passwd|secret|token|api[_-]?key|パスワード|暗証番号|認証コード)[\"']?\s*(?:は|[:=：＝])\s*)[^\s、。]+",
    re.IGNORECASE,
)
_COMMAND = re.compile(r"^\s*(?:/[\w:-]+(?:\s|$)|<(?:command-|local-command|bash-))")
_FENCE = re.compile(r"```[\s\S]*?(?:```|\Z)|https?://\S+")
_SENTENCE = re.compile(r"[^。！!？?\n]+[。！!？?]?")
_QUESTION_END = re.compile(r"(?:[？?]|(?:か|かな|の|っけ))[。\s]*$")
_REQUEST_END = re.compile(
    r"(?:て|で|ください|下さい|お願い(?:します)?|頼む|ほしい|欲しい|よろしく|たい|くれ|おいて|といて|しよう|please)[ね。！!\s]*$",
    re.IGNORECASE,
)
_VALUE = re.compile(r"\d|[A-Za-z][A-Za-z0-9_.-]{2,}|[ァ-ヴー]{3,}|「[^」]+」")
_STATE = re.compile(
    r"しない|やめ|じゃな|ではな|でな[くい]|なくて|なし|ない[。よ\s]*$|なった|終わ|済|止ま|止め|"
    r"使[わうっい]|にする|ことにした|でいい|でいく|決[まめ]|変え|変わ"
)
_FACT_SCAN_MAX = 1000


def redact(text: str) -> str:
    return _SECRET_VALUE.sub(r"\1（伏せた）", _SECRETS.sub("（伏せた）", text))


def has_fact(text: str) -> bool:
    """名前・値・状態を言っている文があるか。問いと、作業の頼みだけの文は数えない。"""
    plain = _FENCE.sub(" ", text)[:_FACT_SCAN_MAX]
    for sentence in _SENTENCE.findall(plain):
        s = sentence.strip()
        if len(s) < 4 or _QUESTION_END.search(s) or _REQUEST_END.search(s):
            continue
        if _VALUE.search(s) or _STATE.search(s):
            return True
    return False


def question_tail(text: str | None) -> str | None:
    """Claudeの返事が問いで終わっていれば、その問いのところ。問いでなければNone。"""
    if not text:
        return None
    # 切り出すと鍵の頭が落ちて見分けられなくなるので、先に伏せる
    text = redact(text)
    at = text.rfind("決めてほしいこと")
    tail = text[at:][:_ASKED_MAX] if at >= 0 else text.strip()[-_ASKED_MAX:]
    if at < 0 and not re.search(r"[？?]", tail):
        return None
    return " ".join(tail.split()) or None


class _Kept(dict[int, int | None]):
    """照合に残す文字の表。初めて見た文字だけ種類を調べる（控え全部を1件ずつ整えるので速さが要る）。"""

    def __missing__(self, code: int) -> int | None:
        self[code] = code if unicodedata.category(chr(code))[0] in "LNS" else None
        return self[code]


_KEPT = _Kept()


def _norm(text: str) -> str:
    """引用の照合に使う形。全角半角・大文字小文字・空白・句読点の違いを消す。"""
    return unicodedata.normalize("NFKC", text).casefold().translate(_KEPT)


def excerpt(text: str, limit: int = 80) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


# ---- 控える ----


def record(
    conn: sqlite3.Connection, cli_session_id: str, body: str, *,
    cwd: str | None = None, activity_id: int | None = None, asked: str | None = None,
) -> int | None:
    """人の発言を1件控える（commitは呼び出し元）。空・コマンドは控えずNone。人の発言かは呼び出し元が見る。"""
    if not body.strip() or _COMMAND.match(body):
        return None
    ledger = conn.execute(
        "SELECT last_checkin_activity_id FROM sessions WHERE cli_session_id = ? "
        "ORDER BY (ended_at IS NULL) DESC, rowid DESC LIMIT 1",
        (cli_session_id,),
    ).fetchone()
    kept = redact(body)[:BODY_MAX]
    prune(conn)
    return conn.execute(
        "INSERT INTO human_words (cli_session_id, activity_id, cwd, body, asked, has_fact) VALUES (?, ?, ?, ?, ?, ?)",
        (
            cli_session_id, activity_id or (ledger[0] if ledger else None), cwd, kept,
            redact(asked)[:_ASKED_MAX] if asked else None, int(has_fact(kept)),
        ),
    ).lastrowid


def prune(conn: sqlite3.Connection) -> None:
    """古い控えを消す。結ばれた控えは本文だけ先に消し、引用は結びの行に残る。"""
    conn.execute("UPDATE human_word_links SET word_id = NULL WHERE word_id IN "
                 "(SELECT id FROM human_words WHERE said_at < datetime('now', ?))", (f"-{KEEP_DAYS} days",))
    conn.execute("DELETE FROM human_words WHERE said_at < datetime('now', ?)", (f"-{KEEP_DAYS} days",))
    conn.execute(
        "UPDATE human_words SET body = '', asked = NULL WHERE body != '' AND settled_at < datetime('now', ?)",
        (f"-{_SETTLED_BODY_DAYS} days",),
    )


# ---- 結ぶ ----


def is_kept(conn: sqlite3.Connection) -> bool:
    """控えが1件でもあるか。無ければ、控えに関わる処理をすべて飛ばす。"""
    return conn.execute("SELECT 1 FROM human_words LIMIT 1").fetchone() is not None


def is_local_window(session_id: str | None) -> bool:
    """この機械で起動器を通して開いた窓か。言葉は、別の機械からの接続やコネクタには渡さない。"""
    return session_id is not None and find_launcher_registration(session_id) is not None


def caller_conversation(conn: sqlite3.Connection, session_id: str | None) -> str | None:
    """呼び出し元の窓の会話の識別子。Codexと、起動器を通らない接続では分からないのでNone。"""
    if not session_id or not is_kept(conn):
        return None
    cli = (resolve_cli_session(session_id) or {}).get("cli_session_id")
    if cli:
        return cli
    row = conn.execute("SELECT cli_session_id FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    return row[0] if row else None


def parse_quote(value: object, what: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _norm(value):
        raise ValueError(f"{what} must be the human's own words (a non-empty string)")
    if len(value) > QUOTE_MAX:
        raise ValueError(f"{what} must not exceed {QUOTE_MAX} characters")
    return redact(value.strip())


def missing_quote(conn: sqlite3.Connection, conversation: str | None) -> str | None:
    """人が決めた印に引用が無いときの断り。この会話の控えが無ければ、求めないのでNone。"""
    if conversation is None:
        return None
    rows = conn.execute(
        "SELECT body FROM human_words WHERE cli_session_id = ? AND body != '' ORDER BY id DESC LIMIT 2", (conversation,)
    ).fetchall()
    if not rows:
        return None
    said = "".join(f"「{excerpt(r[0], 60)}」" for r in rows)
    return (
        "ask.answer is required when decided_by is human: 人が決めた印には、元の言葉をそのまま（一部でよい）"
        f"ask.answer に入れて書き直す。この会話の直近の発言: {said}。人の言葉が無ければ decided_by は claude"
    )


def _find(conn: sqlite3.Connection, conversation: str | None, quote: str) -> int | None:
    """引用を含む控えのid。同じ会話を先に、全文が一致するもの・新しいものを先に選ぶ。"""
    wanted = _norm(quote)
    where = "cli_session_id IS NOT NULL"
    params: tuple[str, ...] = ()
    if len(wanted) < _SHORT_QUOTE:
        if conversation is None:
            return None
        where, params = "cli_session_id = ?", (conversation,)
    rows = conn.execute(
        f"SELECT id, body, cli_session_id FROM human_words WHERE {where} AND body != '' ORDER BY id DESC", params
    ).fetchall()
    hits = [(r[2] == conversation, body == wanted, r[0]) for r in rows if wanted in (body := _norm(r[1]))]
    return max(hits)[2] if hits else None


def _said_on_a_board(conn: sqlite3.Connection, quote: str) -> bool:
    """人が受け箱か作業ボードに自分で書いた答えの中にあるか。Claudeが書き写した答えは証拠にしない。"""
    from src.services.ask_service import DASHBOARD_SESSION_ID

    wanted = _norm(quote)
    if len(wanted) < _SHORT_QUOTE:
        return False
    rows = conn.execute(
        "SELECT answer_body FROM asks WHERE answer_body IS NOT NULL AND (answered_session_id = ? "
        "OR (origin = 'inline' AND status = 'dismissed' AND decided_by = 'human')) ORDER BY id DESC LIMIT ?",
        (DASHBOARD_SESSION_ID, _SCAN_MAX),
    )
    return any(wanted in _norm(r[0]) for r in rows)


def _keeps_words(conn: sqlite3.Connection, conversation: str | None) -> bool:
    """この会話の発言が、照らし合わせられる形で控えられているか。

    長くて切った発言や、結ばれて本文を消した発言があれば、無いとは言えない。
    """
    row = conn.execute(
        "SELECT COUNT(*), MAX(LENGTH(body)), MIN(LENGTH(body)) FROM human_words WHERE cli_session_id = ?", (conversation,)
    ).fetchone()
    return bool(row[0]) and row[1] < BODY_MAX and row[2] > 0


def bind(conn: sqlite3.Connection, conversation: str | None, owner_type: str, owner_id: int, quote: str) -> dict | None:
    """記録に引用を付け、控えにあればその発言を結ばれたものにする（commitは呼び出し元）。

    控えに無い引用も断らずに残す。応答で知らせ、後で読む窓にも照らせていないと分かるようにする。
    控えが1件も無い（ベータ機能を使っていない）ときは、何も残さずNone。
    """
    if not is_kept(conn) or not _norm(quote):
        return None
    quote = redact(quote.strip())[:QUOTE_MAX]
    word_id = _find(conn, conversation, quote)
    if word_id is not None or _said_on_a_board(conn, quote):
        state = "verified"
    else:
        state = "not_found" if _keeps_words(conn, conversation) else "unverified"
    conn.execute(
        "INSERT INTO human_word_links (word_id, owner_type, owner_id, quote, state) VALUES (?, ?, ?, ?, ?)",
        (word_id, owner_type, owner_id, quote, state),
    )
    result: dict = {"state": state}
    if word_id is not None:
        conn.execute("UPDATE human_words SET settled_at = COALESCE(settled_at, CURRENT_TIMESTAMP) WHERE id = ?", (word_id,))
        if owner_type == "decision" and _mark_bulk(conn, word_id, quote):
            result["bulk"] = True
    if state == "not_found":
        result["note"] = (
            "この言葉はこの会話の控えに無い。人が言ったとおりの言葉か確かめ、言い換えていたらask.answer に原文を入れて書き直す"
            "（supersedes にこの記録）。人が言っていないなら decided_by は claude"
        )
    return result


def _mark_bulk(conn: sqlite3.Connection, word_id: int, quote: str) -> bool:
    """同じ発言の同じところで、ほかの決定にも答えていれば、両方に「まとめて了承」の印を付ける。

    1つの発言の別々のところを引用した決定は、それぞれに答えているので印を付けない。
    """
    wanted = _norm(quote)
    rows = conn.execute(
        "SELECT id, owner_id, quote FROM human_word_links WHERE word_id = ? AND owner_type = 'decision'", (word_id,)
    ).fetchall()
    same = [r for r in rows if wanted in (other := _norm(r[2])) or other in wanted]
    if len({r[1] for r in same}) < 2:
        return False
    conn.executemany("UPDATE human_word_links SET bulk = 1 WHERE id = ?", [(r[0],) for r in same])
    return True


def quotes_of(conn: sqlite3.Connection, decision_ids: list[int]) -> dict[int, str]:
    """決定ごとの、元の言葉の見せ方。"""
    if not decision_ids:
        return {}
    marks = ",".join("?" * len(decision_ids))
    notes = {"not_found": "控えに無い言葉", "unverified": "控えが無く確かめていない"}
    shown = {}
    for r in conn.execute(
        f"SELECT owner_id, quote, state, bulk FROM human_word_links WHERE owner_type = 'decision' "
        f"AND owner_id IN ({marks}) ORDER BY id",
        tuple(decision_ids),
    ):
        extra = [n for n in (notes.get(r[2]), "まとめて了承" if r[3] else None) if n]
        shown[r[0]] = f"元の言葉「{excerpt(r[1])}」" + (f"（{'・'.join(extra)}）" if extra else "")
    return shown


# ---- 結ばれていない控えを出す ----


def _open_rows(conn: sqlite3.Connection, where: str, params: tuple, order: str = "id DESC") -> list:
    """結ばれていない控え。受け箱の問いへの答えとして既に残っている発言は除く。"""
    rows = conn.execute(
        "SELECT id, cli_session_id, activity_id, cwd, said_at, body, asked, has_fact FROM human_words "
        f"WHERE settled_at IS NULL AND {where} ORDER BY {order} LIMIT {_SCAN_MAX}",
        params,
    ).fetchall()
    if not rows:
        return []
    answers = [
        (r[0], _norm(r[1])) for r in conn.execute(
            "SELECT answered_at, answer_body FROM asks WHERE answer_body IS NOT NULL AND origin = 'inbox' "
            "AND answered_at >= ? ORDER BY id DESC LIMIT ?",
            (min(r[4] for r in rows), _SCAN_MAX),
        )
    ]

    def answered(row) -> bool:
        said = _norm(row[5])
        return any(
            at >= row[4] and (a == said or (len(a) >= _SHORT_QUOTE and a in said) or (len(said) >= _SHORT_QUOTE and said in a))
            for at, a in answers if a
        )

    return [r for r in rows if not answered(r)]


_HOW_TO_KEEP = "add_decisions の ask.answer（機械やリポジトリの事実なら set_subject の facts の quote）に元の言葉を入れて残す"


def take_nudge(conn: sqlite3.Connection, conversation: str) -> str | None:
    """名前・値・状態を含むのに結ばれていない発言の、1行の確かめ。1つの発言につき1回だけ（commitは呼び出し元）。"""
    rows = _open_rows(conn, "cli_session_id = ? AND has_fact = 1 AND nudged_at IS NULL", (conversation,))
    if not rows:
        return None
    ids = [r[0] for r in rows]
    conn.execute(
        f"UPDATE human_words SET nudged_at = CURRENT_TIMESTAMP WHERE id IN ({','.join('?' * len(ids))})", ids
    )
    more = f"（ほか{len(rows) - 1}件）" if len(rows) > 1 else ""
    return (
        f"まだ記録に結ばれていない人の言葉がある: 「{excerpt(rows[0][5])}」{more}。"
        f"この先も使う決まりや事実なら、{_HOW_TO_KEEP}。この場だけの話なら何もしなくてよい"
    )


def _line(conn: sqlite3.Connection, row) -> str:
    at = conn.execute("SELECT strftime('%m/%d %H:%M', ?, 'localtime')", (row[4],)).fetchone()[0]
    asked = f"（聞かれていたこと: {excerpt(row[6])}）" if row[6] else ""
    return f"- {at}「{excerpt(row[5], 120)}」{asked}"


def take_for_opening(
    conn: sqlite3.Connection, conversation: str | None, activity_id: int, cwd: str | None
) -> str | None:
    """作業を開いた窓に渡す、もう閉じた別の窓で結ばれずに残った言葉（commitは呼び出し元）。

    同じ作業で言われたものと、作業の分からないものは同じ場所で言われたものを出す。
    """
    from src.services.session_ledger_service import is_cli_session_gone

    rows = _open_rows(
        conn, "cli_session_id IS NOT ? AND (has_fact = 1 OR asked IS NOT NULL) AND shown_count < ?",
        (conversation, SHOWN_MAX),
    )
    seen: dict[str, tuple[bool, int | None]] = {}
    picked = []
    for r in rows:
        if r[1] not in seen:
            ledger = conn.execute(
                "SELECT last_checkin_activity_id FROM sessions WHERE cli_session_id = ? "
                "ORDER BY (last_checkin_activity_id IS NULL), last_checkin_at DESC LIMIT 1", (r[1],)
            ).fetchone()
            if ledger is not None:
                gone = is_cli_session_gone(conn, r[1])
            else:
                gone = not conn.execute(
                    "SELECT 1 FROM human_words WHERE cli_session_id = ? AND said_at >= datetime('now', ?)",
                    (r[1], f"-{_GONE_HOURS} hours"),
                ).fetchone()
            seen[r[1]] = (gone, ledger[0] if ledger else None)
        gone, last_activity = seen[r[1]]
        work = r[2] or last_activity
        if gone and (work == activity_id if work else bool(cwd) and r[3] == cwd):
            picked.append(r)
            if len(picked) == OPENING_MAX:
                break
    if not picked:
        return None
    conn.executemany("UPDATE human_words SET shown_count = shown_count + 1 WHERE id = ?", [(r[0],) for r in picked])
    lines = "\n".join(_line(conn, r) for r in reversed(picked))
    return (
        f"前の窓で人が言って、記録に結ばれないまま窓が閉じた言葉:\n{lines}\n"
        f"同じことを人に聞き直さない。この先も使う決まりや事実なら、{_HOW_TO_KEEP}"
    )


def after_compact(conn: sqlite3.Connection, conversation: str) -> list[str]:
    """圧縮の直後に出す、この会話でまだ結ばれていない言葉。"""
    rows = _open_rows(
        conn, "cli_session_id = ? AND (has_fact = 1 OR asked IS NOT NULL)", (conversation,), "has_fact DESC, id DESC"
    )[:COMPACT_MAX]
    if not rows:
        return []
    return [
        "圧縮の前に人が言って、まだ記録に結ばれていない言葉:",
        *(_line(conn, r) for r in sorted(rows, key=lambda r: r[0])),
        f"この先も使う決まりや事実なら、{_HOW_TO_KEEP}",
    ]


WORDS_HINT = (
    "unrecorded_wordsは、人が言ったのに記録に結ばれていない言葉のうち、同じ語を含むもの。"
    "読んで答えになっていれば、聞かずにその答えで進め、その言葉を ask.answer に入れて決定に残す。"
    "語が重なっただけで、別の話や、貼り付けた他人の文のこともある"
)


def matching(conn: sqlite3.Connection, forms: dict[str, tuple[str, ...]], rare: set[str], needed: int) -> list[dict]:
    """質問の語（語 → 同じ意味の書き方）を needed 個以上含む、結ばれていない言葉を新しい順に返す。"""
    if not forms or not is_kept(conn):
        return []
    found = []
    for r in _open_rows(conn, "(has_fact = 1 OR asked IS NOT NULL)", ()):
        text = f"{r[5]}\n{r[6] or ''}".lower()
        matched = [w for w, fs in forms.items() if any(f.lower() in text for f in fs)]
        if len(matched) >= needed and (not rare or rare.intersection(matched)):
            entry = {"said_at": r[4], "words": excerpt(r[5], 200), "matched": matched}
            if r[6]:
                entry["asked"] = excerpt(r[6], 160)
            found.append(entry)
            if len(found) == _MATCH_MAX:
                break
    return found
