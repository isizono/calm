"""セッションの目印を、生きている他のセッションの目印と突き合わせて一致の強さを決める。

強さ（grade）:

- strong: 同じエラーの指紋（ありふれたものを除く）/ 同じ外部リソース / 同じリポジトリの
  ファイルを2件以上、両方が変更中（よく触るファイルは数えない）/ 同じ作業にcheck_inしている
- medium: 同じブランチ / 同じトピックか1段relatedなトピックの作業 / ファイルの重なりが
  1件だけ（よく触るファイルだけの重なりを含む）/ ありふれたエラーの指紋
- weak（同じリポジトリだけ・同じドメインタグだけ）は何も返さない

よく触るファイル: リポジトリの中身はサーバーに無いので、直近30日に、そのリポジトリの目印を
持った別々のセッション（突き合わせている2つを除く）の2割以上で file の目印に出たファイルで
近似する（そのセッションが HOT_FILE_MIN_SESSIONS 未満なら近似しない）。終わったセッションの目印は
7日で消えるので、実際に数えられるのは直近7日と生きているセッションの分。
ありふれたエラー: 直近7日に3つ以上の作業（activity_id）で出た指紋。

orchとその子（work_boardのgoalの条件の束縛でつながる作業。名簿と同じ判定）・自分自身
（サブエージェントは親の行にまとまる）・リモートのつなぎ直しで残った自分の古い行
（どちらも接続IDの行で、同じ作業・ランタイム・機械）とは突き合わせない。相手は終わっておらず、
1時間以内に動いた（ツール呼び出しかcheck_in）セッションだけ。

ここは読むだけで書かない。積む・届けるのは session_notes_service。
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from src.services import session_roster_service
from src.services.session_ledger_service import live_condition_sql

STRONG = "strong"
MEDIUM = "medium"

HOT_FILE_WINDOW_DAYS = 30
HOT_FILE_RATIO = 0.2
HOT_FILE_MIN_SESSIONS = 5
COMMON_ERROR_WINDOW_DAYS = 7
COMMON_ERROR_MIN_ACTIVITIES = 3
# この分数より長く動いていない（ツール呼び出しもcheck_inも無い）相手とは突き合わせない
PEER_MOVED_WITHIN_MIN = 60

URGENT_TAG_NAMES = frozenset({"incident", "outage", "障害"})

# 突き合わせに使う目印の種類（repoは弱なので照合しない）
_MATCH_KINDS = ("branch", "file", "error", "resource")


@dataclass(frozen=True)
class Match:
    strength: str
    kind: str  # file / error / resource / activity / branch / topic
    fingerprint: str
    label: str


@dataclass
class Peer:
    session_id: str
    harness: str | None
    host: str | None
    id_kind: str | None
    activity_id: int | None
    activity_title: str | None
    moved_at: datetime | None
    matches: list[Match] = field(default_factory=list)

    @property
    def strong(self) -> list[Match]:
        return [m for m in self.matches if m.strength == STRONG]


def _repo_of(file_fp: str) -> str:
    return file_fp.split(":", 1)[0]


def _file_label(count: int, first: str) -> str:
    return f"{count}件（{first} ほか）" if count > 1 else first


def grade(
    self_marks: Iterable[tuple[str, str, str]],
    peer_marks: Iterable[tuple[str, str, str]],
    *,
    self_activity: int | None,
    peer_activity: int | None,
    peer_activity_title: str | None = None,
    near_topic: bool = False,
    hot_files: frozenset[str] | set[str] = frozenset(),
    common_errors: frozenset[str] | set[str] = frozenset(),
) -> list[Match]:
    """2つのセッションの目印 (kind, fingerprint, label) の並びから一致を返す（強い順）。"""
    mine: dict[tuple[str, str], str] = {(k, fp): label for k, fp, label in self_marks}
    theirs = {(k, fp) for k, fp, _ in peer_marks}
    shared = [(k, fp, mine[(k, fp)]) for (k, fp) in mine if (k, fp) in theirs]
    matches: list[Match] = []

    if self_activity is not None and self_activity == peer_activity:
        matches.append(Match(STRONG, "activity", str(self_activity), peer_activity_title or "同じ作業"))
    for kind, fp, label in sorted(shared):
        if kind == "resource":
            matches.append(Match(STRONG, "resource", fp, label))
        elif kind == "error":
            matches.append(Match(MEDIUM if fp in common_errors else STRONG, "error", fp, label))

    files_by_repo: dict[str, list[tuple[str, str]]] = {}
    for kind, fp, label in shared:
        if kind == "file":
            files_by_repo.setdefault(_repo_of(fp), []).append((fp, label))
    for repo, files in sorted(files_by_repo.items()):
        counted = sorted(label for fp, label in files if fp not in hot_files)
        if len(counted) >= 2:
            matches.append(Match(STRONG, "file", repo, _file_label(len(counted), counted[0])))
        else:
            labels = sorted(label for _, label in files)
            matches.append(Match(MEDIUM, "file", repo, _file_label(len(labels), labels[0])))

    for kind, fp, label in sorted(shared):
        if kind == "branch":
            matches.append(Match(MEDIUM, "branch", fp, label))
    if near_topic and not (self_activity is not None and self_activity == peer_activity):
        matches.append(Match(MEDIUM, "topic", "", peer_activity_title or "近いトピックの作業"))
    matches.sort(key=lambda m: 0 if m.strength == STRONG else 1)
    return matches


def reason_text(match: Match) -> str:
    """名簿（nearby_sessions）の reasons に出す短い文。内部の識別子は出さない。"""
    if match.kind == "activity":
        return "同じ作業にcheck_inしている"
    if match.kind == "file":
        return f"同じファイル{match.label}を変更中"
    if match.kind == "error":
        return f"同じエラー（{match.label[:60]}）"
    if match.kind == "resource":
        return f"同じ外部リソース（{match.label}）"
    if match.kind == "branch":
        return f"同じブランチ（{match.label}）"
    return "同じトピックか近いトピックの作業"


# --- DBから引く -----------------------------------------------------------


def _ids_sql(ids: Iterable[int]) -> str:
    return ",".join(str(int(i)) for i in ids)


def session_marks(conn: sqlite3.Connection, session_id: str) -> list[tuple[str, str, str]]:
    placeholders = ",".join("?" * len(_MATCH_KINDS))
    return [
        (r[0], r[1], r[2])
        for r in conn.execute(
            f"SELECT kind, fingerprint, label FROM session_marks "
            f"WHERE session_id = ? AND kind IN ({placeholders})",
            (session_id, *_MATCH_KINDS),
        )
    ]


def activity_marks(conn: sqlite3.Connection, activity_id: int) -> list[tuple[str, str, str, str]]:
    """その作業にcheck_inしていたセッションが書いた目印 (session_id, kind, fingerprint, label)。"""
    placeholders = ",".join("?" * len(_MATCH_KINDS))
    return [
        (r[0], r[1], r[2], r[3])
        for r in conn.execute(
            f"SELECT session_id, kind, fingerprint, label FROM session_marks "
            f"WHERE activity_id = ? AND kind IN ({placeholders})",
            (activity_id, *_MATCH_KINDS),
        )
    ]


def _live_peers(conn: sqlite3.Connection, exclude_session_id: str | None) -> list[Peer]:
    rows = conn.execute(
        f"""
        SELECT s.session_id, s.harness, s.host, s.id_kind, s.last_checkin_activity_id AS activity_id,
               a.title AS activity_title, s.last_tool_call_at, s.last_checkin_at
        FROM sessions s LEFT JOIN activities a ON a.id = s.last_checkin_activity_id
        WHERE {live_condition_sql('s')}
          AND MAX(COALESCE(s.last_tool_call_at, ''), COALESCE(s.last_checkin_at, ''))
              >= datetime('now', '-{PEER_MOVED_WITHIN_MIN} minutes')
        """
    ).fetchall()
    peers = []
    for row in rows:
        if row["session_id"] == exclude_session_id:
            continue
        peers.append(
            Peer(
                session_id=row["session_id"],
                harness=row["harness"],
                host=row["host"],
                id_kind=row["id_kind"],
                activity_id=row["activity_id"],
                activity_title=row["activity_title"],
                moved_at=session_roster_service._last_moved(row),
            )
        )
    return peers


def _peer_marks(
    conn: sqlite3.Connection, session_ids: list[str], keys: set[tuple[str, str]]
) -> dict[str, list[tuple[str, str, str]]]:
    """相手ごとの、keys（自分の目印）と重なる目印だけ。"""
    result: dict[str, list[tuple[str, str, str]]] = {}
    if not session_ids or not keys:
        return result
    sid_ph = ",".join("?" * len(session_ids))
    by_kind: dict[str, list[str]] = {}
    for kind, fp in keys:
        by_kind.setdefault(kind, []).append(fp)
    for kind, fps in by_kind.items():
        fp_ph = ",".join("?" * len(fps))
        for r in conn.execute(
            f"SELECT session_id, kind, fingerprint, label FROM session_marks "
            f"WHERE kind = ? AND fingerprint IN ({fp_ph}) AND session_id IN ({sid_ph})",
            (kind, *fps, *session_ids),
        ):
            result.setdefault(r[0], []).append((r[1], r[2], r[3]))
    return result


def hot_files(conn: sqlite3.Connection, file_fps: set[str], exclude_session_id: str | None = None) -> set[str]:
    """file_fpsのうち、よく触るファイル（上の近似）。

    突き合わせている2つのセッション自身は数えない（重なっているファイルは必ずその2つに
    出ているので、数えると小さなリポジトリでは重なりがすべて「よく触る」になる）。
    自分は exclude_session_id で除き、相手の分は1つ引く。
    """
    if not file_fps:
        return set()
    window = f"-{HOT_FILE_WINDOW_DAYS} days"
    me = exclude_session_id or ""
    repos = sorted({_repo_of(fp) for fp in file_fps})
    repo_ph = ",".join("?" * len(repos))
    repo_sessions = {
        r[0]: r[1] - 1
        for r in conn.execute(
            f"SELECT fingerprint, COUNT(DISTINCT session_id) FROM session_marks "
            f"WHERE kind = 'repo' AND fingerprint IN ({repo_ph}) AND updated_at >= datetime('now', ?) "
            f"AND session_id != ? GROUP BY fingerprint",
            (*repos, window, me),
        )
    }
    fps = sorted(file_fps)
    fp_ph = ",".join("?" * len(fps))
    hot = set()
    for fp, n in conn.execute(
        f"SELECT fingerprint, COUNT(DISTINCT session_id) FROM session_marks "
        f"WHERE kind = 'file' AND fingerprint IN ({fp_ph}) AND updated_at >= datetime('now', ?) "
        f"AND session_id != ? GROUP BY fingerprint",
        (*fps, window, me),
    ):
        total = repo_sessions.get(_repo_of(fp), 0)
        if total >= HOT_FILE_MIN_SESSIONS and n - 1 >= HOT_FILE_RATIO * total:
            hot.add(fp)
    return hot


def common_errors(conn: sqlite3.Connection, error_fps: set[str]) -> set[str]:
    """error_fpsのうち、直近7日に3つ以上の作業で出た指紋。"""
    if not error_fps:
        return set()
    fps = sorted(error_fps)
    ph = ",".join("?" * len(fps))
    return {
        r[0]
        for r in conn.execute(
            f"SELECT fingerprint FROM session_marks WHERE kind = 'error' AND fingerprint IN ({ph}) "
            f"AND activity_id IS NOT NULL AND updated_at >= datetime('now', ?) "
            f"GROUP BY fingerprint HAVING COUNT(DISTINCT activity_id) >= ?",
            (*fps, f"-{COMMON_ERROR_WINDOW_DAYS} days", COMMON_ERROR_MIN_ACTIVITIES),
        )
    }


def urgent_activities(conn: sqlite3.Connection, activity_ids: set[int]) -> set[int]:
    """incident・outage・障害のタグ（名前空間を問わない）が付いた作業。"""
    ids = {i for i in activity_ids if i is not None}
    if not ids:
        return set()
    names = sorted(URGENT_TAG_NAMES)
    ph = ",".join("?" * len(names))
    return {
        r[0]
        for r in conn.execute(
            f"SELECT DISTINCT at.activity_id FROM activity_tags at JOIN tags t ON t.id = at.tag_id "
            f"WHERE at.activity_id IN ({_ids_sql(ids)}) AND lower(t.name) IN ({ph})",
            names,
        )
    }


def is_urgent_tag(tag: str) -> bool:
    """ログのタグ文字列（素タグか namespace:name）が急ぎの印か。"""
    return tag.rsplit(":", 1)[-1].strip().lower() in URGENT_TAG_NAMES


def _near_topic_peers(
    conn: sqlite3.Connection, activity_id: int | None, peers: list[Peer]
) -> set[str]:
    if activity_id is None:
        return set()
    other_ids = {p.activity_id for p in peers if p.activity_id is not None}
    topics = session_roster_service._topics_of(conn, other_ids | {activity_id})
    near = session_roster_service._with_related_topics(conn, topics.get(activity_id, set()))
    return {
        p.session_id
        for p in peers
        if p.activity_id is not None and topics.get(p.activity_id, set()) & near
    }


def _drop_own_reconnects(
    conn: sqlite3.Connection, self_session_id: str | None, activity_id: int, peers: list[Peer]
) -> list[Peer]:
    """リモートのつなぎ直しで残った自分の古い行を相手から外す。

    接続IDのある（ephemeral の）行はつなぎ直すと別の行になり、古い行は1時間まで生きて
    見える。自分も相手も ephemeral で、同じ作業・同じランタイム・同じ機械なら、同じ
    セッションのつなぎ直しとみなす（launcherの行はつなぎ直しても識別子が変わらない）。
    """
    if self_session_id is None:
        return peers
    me = conn.execute(
        "SELECT id_kind, harness, host FROM sessions WHERE session_id = ?", (self_session_id,)
    ).fetchone()
    if me is None or me["id_kind"] != "ephemeral":
        return peers
    return [
        p for p in peers
        if not (
            p.id_kind == "ephemeral" and p.activity_id == activity_id
            and p.harness == me["harness"] and p.host == me["host"]
        )
    ]


def match_peers(
    conn: sqlite3.Connection,
    *,
    self_session_id: str | None,
    self_activity_id: int | None,
    self_marks: list[tuple[str, str, str]] | None = None,
    marks_by_peer: dict[str, list[tuple[str, str, str]]] | None = None,
) -> list[Peer]:
    """生きている他のセッションごとの一致（一致の無い相手は返さない）。

    self_marks を渡さなければ self_session_id の目印を引く。marks_by_peer を渡すと
    （接続IDの無いリモートのcheck_inで、作業の目印を相手ごとに分けたいとき）
    相手ごとに自分側の目印を差し替える。
    """
    peers = _live_peers(conn, self_session_id)
    if self_activity_id is not None:
        family = session_roster_service._orch_family(conn, self_activity_id)
        peers = [p for p in peers if p.activity_id not in family]
        peers = _drop_own_reconnects(conn, self_session_id, self_activity_id, peers)
    if not peers:
        return []
    if self_marks is None:
        self_marks = session_marks(conn, self_session_id) if self_session_id else []
    all_self = list(self_marks)
    for extra in (marks_by_peer or {}).values():
        all_self.extend(extra)
    keys = {(k, fp) for k, fp, _ in all_self}
    peer_marks = _peer_marks(conn, [p.session_id for p in peers], keys)
    shared_files = {fp for sid, ms in peer_marks.items() for k, fp, _ in ms if k == "file"}
    shared_errors = {fp for sid, ms in peer_marks.items() for k, fp, _ in ms if k == "error"}
    hot = frozenset(hot_files(conn, shared_files, self_session_id))
    common = frozenset(common_errors(conn, shared_errors))
    near = _near_topic_peers(conn, self_activity_id, peers)

    matched = []
    for peer in peers:
        mine = self_marks if marks_by_peer is None else marks_by_peer.get(peer.session_id, self_marks)
        peer.matches = grade(
            mine,
            peer_marks.get(peer.session_id, []),
            self_activity=self_activity_id,
            peer_activity=peer.activity_id,
            peer_activity_title=peer.activity_title,
            near_topic=peer.session_id in near,
            hot_files=hot,
            common_errors=common,
        )
        if peer.matches:
            matched.append(peer)
    return matched


def minutes_since(moved: datetime | None) -> int | None:
    if moved is None:
        return None
    return max(0, int((datetime.now(UTC) - moved).total_seconds() // 60))
