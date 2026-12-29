"""人の指示が効く範囲（この作業・このリポジトリ・どの作業でも）を決定に付け、読む窓と照らす。

範囲を選ぶのは、人の言葉を聞いて決定に書く窓である（add_decisions の ask.scope）。ここは中身から
範囲を推さない。範囲の無い決定（範囲を選ぶようになる前の決定など）は、印を付けずにこれまでどおり扱う。

読む窓の範囲の内か外かは、開いている作業（goalの親子でつながる上の作業も含む）と、窓の作業場所の
リポジトリで決める。どちらも分からない窓では内外を決めず、範囲だけを見せる。
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from src.infra.git_repo import resolve_main_repo_root

SCOPE_KEY = "scope"
REPO_RULES_MAX = 5
_RULES_SCAN = 200
_REPO_MAX = 200
_TITLE_CHARS = 40
_RULE_CHARS = 100
_GIT_TIMEOUT_SEC = 1.0
_WIDTH = {"activity": 0, "repo": 1, "all": 2}

HOW_TO_CHOOSE = (
    'scope は、この作業だけなら "activity"、このリポジトリだけなら "repo"、どの作業でもなら "all"'
    '（別の作業は "activity:<id>"、別のリポジトリは "repo:<owner/name>"）。'
    "「今日は」「今回は」のようなその場の指示は activity。迷ったら狭い方を選ぶ"
)
MISSING = f"ask.scope is required when decided_by is human: 人の指示がどこまで効くかを選んで書き直す。{HOW_TO_CHOOSE}"


@dataclass(frozen=True)
class Scope:
    """ask.scope に書かれた範囲。target は activity:<id> の番号か repo:<名前> の名前。"""

    kind: str
    target: int | str | None = None


def parse(value: object) -> Scope | None:
    if value is None:
        return None
    if isinstance(value, str):
        kind, sep, target = (p.strip() for p in value.partition(":"))
        if not sep and kind in _WIDTH:
            return Scope(kind)
        if kind == "activity" and target.isascii() and target.isdigit():
            return Scope(kind, int(target))
        if kind == "repo" and 0 < len(target) <= _REPO_MAX:
            return Scope(kind, target)
    raise ValueError(f"ask.scope is invalid: {value!r}。{HOW_TO_CHOOSE}")


# ---- 読む窓 ----


def repo_of(cwd: str | None) -> str | None:
    """作業場所の属するリポジトリの名前。リポジトリの中と分からなければNone。

    片付けられたworktreeで動いていた窓も数えるよう、残っている上のフォルダから引く。
    """
    if not cwd:
        return None
    # 遅延importにするのは、教訓の照合一式を読み込むのをリポジトリを見る時だけにするため
    from src.services.feedback_rules import read_origin_repo

    path = Path(cwd)
    top = next((p for p in (path, *path.parents) if (p / ".git").exists()), None)
    if top is None:
        return None
    # worktree からも本体と同じ origin が読める。サブモジュールは本体へ辿ると親のリポジトリになるので、先に中で読む
    if origin := read_origin_repo(str(top)):
        return origin
    root = top if (top / ".git").is_dir() else resolve_main_repo_root(top, timeout_sec=_GIT_TIMEOUT_SEC)
    return root.resolve().as_posix()


class Window:
    """範囲と照らす側の窓。リポジトリは、要るときに初めて引く。"""

    def __init__(self, conn: sqlite3.Connection, activity_id: int | None, cwd: str | None):
        self._conn = conn
        self.activity_id = activity_id
        self._cwd = cwd

    @classmethod
    def of(
        cls, conn: sqlite3.Connection, session_id: str | None,
        *, activity_id: int | None = None, cwd: str | None = None,
    ) -> Window:
        """台帳から窓を組む。activity_id・cwd を渡せば、台帳よりそれを使う。"""
        from src.infra.session_identity import resolve_cli_session
        from src.middleware import warning_middleware

        row = conn.execute(
            "SELECT last_checkin_activity_id, cwd FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone() if session_id else None
        if activity_id is None and row:
            activity_id = row[0]
        # 別の機械の窓の作業場所は、この機械のフォルダとして読めない
        if not warning_middleware.HOOKS_CARRY_STOPS:
            return cls(conn, activity_id, None)
        cwd = cwd or (row[1] if row else None)
        if cwd is None and session_id:
            cwd = (resolve_cli_session(session_id) or {}).get("cwd")
        return cls(conn, activity_id, cwd)

    @cached_property
    def repo(self) -> str | None:
        return repo_of(self._cwd)

    @cached_property
    def activity_line(self) -> frozenset[int]:
        """開いている作業と、goalの親子でつながる上の作業。上の作業への指示は、下の作業にも効く。"""
        if self.activity_id is None:
            return frozenset()
        from src.services.ask_handover_service import get_ancestor_levels

        above = get_ancestor_levels(self._conn, [self.activity_id])
        return frozenset({self.activity_id, *(i for level in above for i in level)})


def same_repo(a: str, b: str) -> bool | None:
    """同じリポジトリか。片方が名前だけ（ownerもフォルダも無い）なら、もう片方の最後の部分と比べる。

    フォルダと owner/name は比べられないのでNone（origin を足す前に残した決まりや、別のフォルダの写しで起きる）。
    """
    a, b = a.lower().rstrip("/"), b.lower().rstrip("/")
    if a == b:
        return True
    if ("/" in a) != ("/" in b):
        return a.rsplit("/", 1)[-1] == b.rsplit("/", 1)[-1]
    return None if _is_folder(a) != _is_folder(b) else False


def _is_folder(repo: str) -> bool:
    return repo.startswith("/") or repo[1:3] == ":/"


# ---- 書く ----


def _repo_name(text: str) -> str:
    """渡されたリポジトリの名前。URLで渡されたら、窓のoriginと比べられる owner/name にする。"""
    from src.services.feedback_rules import _normalize_repo_url

    return _normalize_repo_url(text) or text.removesuffix(".git")


def settle(conn: sqlite3.Connection, scope: Scope, window: Window) -> tuple[int | None, str | None]:
    """「この作業」「このリポジトリ」を書いた窓から決め、(作業, リポジトリ) を返す。決められなければValueError。"""
    activity_id = repo = None
    if scope.kind == "activity":
        activity_id = window.activity_id if scope.target is None else int(scope.target)
        if scope.target is not None and not conn.execute(
            "SELECT 1 FROM activities WHERE id = ?", (activity_id,)
        ).fetchone():
            raise ValueError(f"ask.scope: activity {activity_id} does not exist")
    elif scope.kind == "repo":
        named = None if scope.target is None else _repo_name(str(scope.target))
        # 名前だけを渡されても、いまの窓のリポジトリのことなら owner まで付けて残す
        repo = window.repo if named is None or (window.repo and same_repo(named, window.repo)) else named
        if repo is None:
            raise ValueError(
                "ask.scope: この窓の作業場所のリポジトリが分からない。"
                '"repo:<owner/name>" で名前を書くか、この作業だけなら "activity" にする'
            )
    return activity_id, repo


def save_with_conn(
    conn: sqlite3.Connection, decision_id: int, scope: Scope, session_id: str | None
) -> str:
    """決定に範囲を付け、書いた窓に返す範囲の文を返す（commit は呼び出し元）。決められなければValueError。"""
    window = Window.of(conn, session_id)
    activity_id, repo = settle(conn, scope, window)
    conn.execute(
        "INSERT INTO decision_scopes (decision_id, scope, activity_id, repo) VALUES (?, ?, ?, ?)",
        (decision_id, scope.kind, activity_id, repo),
    )
    text = label(conn, rows_of(conn, [decision_id])[decision_id], window)
    if scope.kind == "activity" and activity_id is None:
        text += '。作業を開いていないので、どの作業にも効かない。続く作業があるなら "activity:<id>" で書き直す'
    elif scope.kind == "activity" and scope.target is None and _is_completed(conn, activity_id):
        text += (
            f"。この窓が最後に開いた作業「{_cut(_title(conn, activity_id), _TITLE_CHARS)}」はもう閉じている。"
            'これから始める作業への指示なら "activity:<id>" で書き直す'
        )
    return text


def _is_completed(conn: sqlite3.Connection, activity_id: int | None) -> bool:
    return conn.execute(
        "SELECT 1 FROM activities WHERE id = ? AND status = 'completed'", (activity_id,)
    ).fetchone() is not None


def _title(conn: sqlite3.Connection, activity_id: int | None) -> str:
    return conn.execute("SELECT title FROM activities WHERE id = ?", (activity_id,)).fetchone()[0]


def missing_for_answered_asks(conn: sqlite3.Connection, ask_ids: Iterable[int]) -> str | None:
    """人が答えた受け箱の問いを、範囲を選ばずに決定にするのを断る文。人の答えが無ければNone。"""
    ids = list(ask_ids)
    if not ids or conn.execute(
        "SELECT 1 FROM asks WHERE status = 'answered' AND triage IS NULL AND decided_by = 'human' "
        f"AND id IN ({','.join('?' * len(ids))})", ids,
    ).fetchone() is None:
        return None
    return (
        "ask.scope is required to record a human's answer to an ask: 人が答えた問いを決定にするときは、"
        f'ask={{"decided_by": "human", "scope": ...}} を付けて書き直す。{HOW_TO_CHOOSE}'
    )


def check_supersede_with_conn(conn: sqlite3.Connection, new_id: int, old_id: int) -> None:
    """書いた決定の範囲の外にも効く決まりを、無効にするのを断る。"""
    if refused := supersede_refusal(conn, new_id, old_id):
        raise ValueError(refused)


def supersede_refusal(conn: sqlite3.Connection, new_id: int, old_id: int) -> str | None:
    """置き換えを断る文（狭い範囲から広い範囲へ・別のリポジトリや作業へ）。置き換えてよければNone。"""
    rows = rows_of(conn, [new_id, old_id])
    new, old = rows.get(new_id), rows.get(old_id)
    if new is None or old is None:
        return None
    other_repo = new["scope"] == old["scope"] == "repo" and same_repo(new["repo"], old["repo"]) is False
    if _WIDTH[new["scope"]] >= _WIDTH[old["scope"]] and not other_repo and not _drops_other_work(conn, new, old):
        return None
    return (
        f"decision {old_id} は、書いた決定の範囲の外にも効く（{label(conn, old, None)}）ので置き換えられない。"
        "置き換えると、範囲の外でもその決まりが消える。置き換えずに並べて残せば、その範囲の中では狭い方を使える。"
        "決まりそのものを変えるなら、書く決定の ask.scope を古い方に合わせる。"
        "古い方の範囲の付け間違いなら、retract してから書き直す"
    )


def _drops_other_work(conn: sqlite3.Connection, new: sqlite3.Row, old: sqlite3.Row) -> bool:
    """どちらも1つの作業に限った決定で、続いている別の作業の決まりが消えるか。上の作業への指示は下の作業にも効く。"""
    if not new["scope"] == old["scope"] == "activity" or old["activity_id"] is None:
        return False
    if new["activity_id"] in Window(conn, old["activity_id"], None).activity_line:
        return False
    return old["activity_title"] is not None and not _is_completed(conn, old["activity_id"])


def replaced_unscoped_note(conn: sqlite3.Connection, new_id: int, old_ids: Iterable[int]) -> str | None:
    """範囲を限った決定で、範囲の付いていない人の決定を置き換えたときの一言。

    古い方がどこまで効くものだったかは分からないので断らず、範囲の外でも消えたことを伝える。
    """
    ids = list(old_ids)
    rows = rows_of(conn, [new_id, *ids])
    if new_id not in rows or rows[new_id]["scope"] == "all":
        return None
    unscoped = [i for i in ids if i not in rows]
    titles = [r[0] for r in conn.execute(
        "SELECT COALESCE(d.title, d.decision) FROM decisions d "
        f"WHERE d.id IN ({','.join('?' * len(unscoped))}) "
        "AND EXISTS (SELECT 1 FROM asks k WHERE k.promoted_decision_id = d.id AND k.decided_by = 'human') ORDER BY d.id",
        unscoped,
    )] if unscoped else []
    if not titles:
        return None
    return (
        "範囲の付いていない人の決定" + "".join(f"「{_cut(t, _TITLE_CHARS)}」" for t in titles)
        + "を置き換えたので、書いた決定の範囲の外でも効かなくなった。外では今も効く決まりなら、"
        'remove_relation(relation_type="supersedes") で置き換えを外し、並べて残す'
    )


def refuse_propagation(scope: Scope, target: str) -> str | None:
    """範囲を限った指示を、範囲の外にも配られる置き場（振る舞い・タグの注記）へ写すのを断る文。"""
    if target == "habit" and scope.kind != "all":
        return '振る舞いはどの作業にも配られるので、ask.scope が "all" の指示だけを写せる'
    if target == "tag_note" and scope.kind == "activity":
        return "タグの注記は同じタグの作業すべてに配られるので、この作業だけの指示は写せない"
    return None


# ---- 読む ----


def rows_of(conn: sqlite3.Connection, decision_ids: Iterable[int]) -> dict[int, sqlite3.Row]:
    """範囲の付いた決定だけの {決定のid: 行}。"""
    ids = list(decision_ids)
    if not ids:
        return {}
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    return {
        r["decision_id"]: r for r in cursor.execute(
            "SELECT s.decision_id, s.scope, s.activity_id, s.repo, a.title AS activity_title "
            "FROM decision_scopes s LEFT JOIN activities a ON a.id = s.activity_id "
            f"WHERE s.decision_id IN ({','.join('?' * len(ids))})",
            ids,
        )
    }


def covers(row: sqlite3.Row | None, window: Window | None) -> bool | None:
    """窓が範囲の中ならTrue、外ならFalse、決められなければNone。範囲の無い決定はTrue。"""
    if row is None or row["scope"] == "all":
        return True
    if row["scope"] == "activity" and row["activity_id"] is None:
        return False
    if window is None:
        return None
    if row["scope"] == "activity":
        return None if window.activity_id is None else row["activity_id"] in window.activity_line
    return None if window.repo is None else same_repo(row["repo"], window.repo)


def _cut(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def label(conn: sqlite3.Connection, row: sqlite3.Row, window: Window | None) -> str:
    inside = covers(row, window)
    if row["scope"] == "all":
        return "範囲: どの作業でも"
    if row["scope"] == "repo":
        text = f"範囲: リポジトリ {row['repo']} だけ"
        return text + "（この窓は別のリポジトリ。参考まで）" if inside is False else text
    if window is not None and row["activity_id"] is not None and row["activity_id"] == window.activity_id:
        return "範囲: この作業だけ"
    title = row["activity_title"]
    if title is None:
        return "範囲: 言われたときの作業だけ（参考まで）"
    text = f"範囲: 作業「{_cut(title, _TITLE_CHARS)}」だけ"
    return text + "（この窓の作業ではない。参考まで）" if inside is False else text


def outside(conn: sqlite3.Connection, decision_ids: Iterable[int], window: Window | None) -> set[int]:
    """範囲の中と言えない決定（外と、決められないもの）。人の答えとして使わない側に倒す所で使う。"""
    return {i for i, row in rows_of(conn, decision_ids).items() if covers(row, window) is not True}


def attach(
    conn: sqlite3.Connection, decisions: list[dict], window: Window | None, *, id_key: str = "id_raw"
) -> None:
    """決定の行に、範囲の文を scope として足す（in-place）。範囲の無い決定には足さない。"""
    by_id: dict[int, list[dict]] = {}
    for d in decisions:
        did = d.get(id_key, d.get("id"))
        if isinstance(did, int):
            by_id.setdefault(did, []).append(d)
    for did, row in rows_of(conn, by_id).items():
        for d in by_id[did]:
            d[SCOPE_KEY] = label(conn, row, window)


def repo_rules(conn: sqlite3.Connection, window: Window, exclude: Iterable[int] = ()) -> dict | None:
    """窓の作業場所のリポジトリに限った、生きている人の指示。無いか、場所が分からなければNone。

    同じトピックの決定しか出ない作業の窓にも、そのリポジトリの決まりを渡すため。新しい順に
    REPO_RULES_MAX 件までで、残りは件数だけ。
    """
    rows = conn.execute(
        """
        SELECT d.id, COALESCE(d.title, d.decision) AS title, s.repo
          FROM decision_scopes s JOIN decisions d ON d.id = s.decision_id
         WHERE s.scope = 'repo' AND d.retracted_at IS NULL
           AND EXISTS (SELECT 1 FROM asks k WHERE k.promoted_decision_id = d.id AND k.decided_by = 'human')
         ORDER BY s.decision_id DESC LIMIT ?
        """,
        (_RULES_SCAN,),
    ).fetchall()
    if not rows or window.repo is None:
        return None
    from src.services.supersede_service import get_current_heads

    here = [r for r in rows if same_repo(r["repo"], window.repo)]
    replaced = get_current_heads(conn, [r["id"] for r in here])
    skip = {*replaced, *exclude}
    live = [{"id": r["id"], "title": _cut(r["title"], _RULE_CHARS)} for r in here if r["id"] not in skip]
    if not live:
        return None
    found: dict = {"repo": window.repo, "items": live[:REPO_RULES_MAX]}
    if len(live) > REPO_RULES_MAX:
        found["more"] = len(live) - REPO_RULES_MAX
    return found


def in_other_repo(conn: sqlite3.Connection, row: sqlite3.Row | None, activity_ids: Iterable[int]) -> set[int]:
    """row は決定の範囲。リポジトリに限った決定の届け先から外す作業。最後に入った窓が別のリポジトリにいた作業。"""
    if row is None or row["scope"] != "repo":
        return set()
    from src.middleware import warning_middleware

    if not warning_middleware.HOOKS_CARRY_STOPS:
        return set()
    repos: dict[str | None, str | None] = {}
    out = set()
    for aid in activity_ids:
        last = conn.execute(
            "SELECT cwd FROM sessions WHERE last_checkin_activity_id = ? ORDER BY last_checkin_at DESC LIMIT 1", (aid,)
        ).fetchone()
        cwd = last[0] if last else None
        if cwd not in repos:
            repos[cwd] = repo_of(cwd)
        if (there := repos[cwd]) is not None and same_repo(row["repo"], there) is False:
            out.add(aid)
    return out
