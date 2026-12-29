"""決定を書いた直後に、近い生きた決定との関係を書いた窓に選ばせる。

候補1件につき、警告の表（warnings）に書いた窓の欄を1行置く（near_decision_id がその決定）。
届ける・返事を待つ・返さなかった分を数える道は、食い違いの警告（warning_service）と同じものを通る。
「置き換える」と返ったら、その決定に置き換えの印を張る。候補は同じ話題か同じ領域（domain: タグ）の
近い決定で、意味の検索が使えないときは何も置かない。
"""
from __future__ import annotations

import sqlite3

from src import config
from src.services import instruction_scope_service, warning_service
from src.services.tag_service import get_effective_tags_batch_by_ids

# 返せる関係。off_target は、verdict の列には compatible で入り off_target の印で分かれる
RELATIONS = ("supersede", "compatible", "off_target")
RELATION_FORMAT = " | ".join(RELATIONS)
NEAR_LIMIT = 3
# 置き換え済みなどで落ちる分を見込んで、広めに引く件数
_FETCH = 30
_TITLE_LIMIT = 80
# 1回の応答の先頭に並べる欄の数（新しい方から）。残りは、返した分だけ続きが出る
SHOWN_LIMIT = 6
# 初めて見せてからこの時間を過ぎた欄は、もう求めない（ターンの終わりを知らせない窓で出し続けないため）
ASK_SECONDS = 3600

_HOW_TO_RELATE = (
    "返し方: supersede（置き換える。この決定で古い方はもう使わない。返すと置き換えの印が張られ、後の窓には新しい方だけが渡る）・"
    "compatible（並び立つ。両方とも有効のまま）・off_target（関係ない。別の話）。古い決定の一部だけを変えるなら、"
    "supersede にすると残りの部分まで無効になるので compatible で返し、変えた所を reason に書く。"
    "人が決めた古い決定と、だれが決めたかの印が無い古い決定は、書いた決定に人が決めた印が無ければ supersede にできない。"
    "人の言葉から決められないときだけ、人に1つ聞く"
)
# 候補の行に添える、古い方を選んだ側
_WHO = {"human": "人が決めた・", None: "だれが決めたか印なし・"}
_SHORT_WHO = {"human": "（人が決めた）", None: "（だれが決めたか印なし）"}
_HOW_SHORT = (
    f'返し方: reply_warning(warning_id=<番号>, verdict="{RELATION_FORMAT}", reason="<1文>")。'
    "順に 置き換える・並び立つ（一部だけ変えるときも）・関係ない"
)

LIVING_DECISION = """
    d.retracted_at IS NULL AND NOT EXISTS (
        SELECT 1 FROM decision_supersedes ds JOIN decisions n ON n.id = ds.source_id
        WHERE ds.target_id = d.id AND ds.kind = 'replaces' AND n.retracted_at IS NULL)
"""


def _domains(tags: list[str]) -> set[str]:
    return {t for t in tags if t.startswith("domain:")}


def _limit(conn: sqlite3.Connection) -> int:
    """並べる件数。直近の返事で「関係ない」が多ければ、いちばん近い1件に絞る。"""
    judged, off = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(off_target), 0) FROM warnings WHERE near_decision_id IS NOT NULL "
        f"AND replied_at IS NOT NULL AND created_at >= datetime('now', '-{warning_service.STATS_DAYS} days')"
    ).fetchone()
    narrowed = judged >= warning_service.NARROW_MIN_JUDGED and off / judged >= warning_service.NARROW_RATE
    return warning_service.NARROWED_LIMIT if narrowed else NEAR_LIMIT


def find_near(
    conn: sqlite3.Connection, decision_id: int, topic_id: int, embedding: list[float] | None, exclude_ids: list[int]
) -> list[int]:
    """decision_id に近い、同じ話題か同じ領域の生きた決定（近い順）。exclude_ids は一緒に書いた決定。"""
    if embedding is None:
        return []
    from src.services.search_service import find_related_records

    exclude = {("decision", i) for i in (decision_id, *exclude_ids)}
    distance: dict[int, float] = {}
    in_topic = find_related_records(embedding, ["decision"], exclude, topic_id=topic_id, limit=_FETCH)
    for r in (*in_topic, *find_related_records(embedding, ["decision"], exclude, limit=_FETCH)):
        if 1.0 - r["distance"] >= config.RELATED_RECORDS_SIMILARITY_THRESHOLD:
            distance.setdefault(r["id"], r["distance"])
    if not distance:
        return []
    ids = list(distance)
    living = {
        r[0] for r in conn.execute(
            f"SELECT d.id FROM decisions d WHERE d.id IN ({','.join('?' * len(ids))}) AND {LIVING_DECISION}", ids
        )
    }
    tags = get_effective_tags_batch_by_ids(conn, "decision", [decision_id, *ids])
    own_domains = _domains(tags.get(decision_id, []))
    same_topic = {r["id"] for r in in_topic}
    near = [i for i in ids if i in living and (i in same_topic or own_domains & _domains(tags.get(i, [])))]
    return sorted(near, key=lambda i: (distance[i], -i))[:_limit(conn)]


def open_choices(
    conn: sqlite3.Connection,
    decision_id: int,
    topic_id: int,
    *,
    embedding: list[float] | None,
    human_voice: bool,
    writer_session_id: str | None,
    exclude_ids: list[int],
    explain: bool = True,
) -> dict | None:
    """近い決定ごとに返事の欄を置き、書いた応答に載せる控えを返す（commit は呼び出し元）。候補が無ければ None。

    explain: 窓の識別が無い呼び出しに返す文に、返し方の説明まで入れるか（同じ応答の2件目からは要らない）。
    """
    near = find_near(conn, decision_id, topic_id, embedding, exclude_ids)
    if not near:
        return None
    # 識別の無い窓には次の呼び出しで届けられないので、見せた印と返事不明から始める（warning_service と同じ扱い）
    unknown = None if writer_session_id else "unknown_no_identity"
    conn.executemany(
        """
        INSERT INTO warnings (decision_id, near_decision_id, role, activity_id, session_id, human_voice, window_kind,
                              missed_cause, missed_at, delivered_at, last_shown_at)
        SELECT ?, ?, 'writer', ?, ?, ?, ?, c, t, t, t
        FROM (SELECT ? AS c, CASE WHEN ? IS NOT NULL THEN CURRENT_TIMESTAMP END AS t)
        """,
        [
            (
                decision_id, i, warning_service.activity_for_session(conn, writer_session_id), writer_session_id,
                int(human_voice), warning_service.window_kind(conn, writer_session_id), unknown, unknown,
            )
            for i in near
        ],
    )
    rows = conn.execute(
        "SELECT w.id, w.near_decision_id, COALESCE(d.title, d.decision) FROM warnings w "
        "JOIN decisions d ON d.id = w.decision_id WHERE w.decision_id = ? AND w.near_decision_id IS NOT NULL ORDER BY w.id",
        (decision_id,),
    ).fetchall()
    items = [
        {"warning_id": r[0], "decision_id": decision_id, "decision_title": r[2], "near": describe(conn, r[1])} for r in rows
    ]
    return {
        "candidates": [
            {"warning_id": i["warning_id"], "decision_id": i["near"]["decision_id"], "title": i["near"]["title"]} for i in items
        ],
        "note": render(items, explain=explain) if writer_session_id is None
        else f'1件ずつ reply_warning(warning_id=<番号>, verdict="{RELATION_FORMAT}", reason="<1文>") で関係を返す',
    }


def decided_by(conn: sqlite3.Connection, decision_id: int) -> str | None:
    """決定を選んだ側。"human" / "claude" / None（印が無く、分からない。Claude が決めたことではない）。"""
    marks = {r[0] for r in conn.execute("SELECT decided_by FROM asks WHERE promoted_decision_id = ?", (decision_id,))}
    return next((by for by in ("human", "claude") if by in marks), None)


def may_replace(conn: sqlite3.Connection, decision_id: int, old_id: int, *, human_voice: bool) -> bool:
    """「置き換える」の返事だけで、decision_id が古い決定 old_id を無効にしてよいか。

    人が決めた（かもしれない）決定を無効にできるのは、人が決めた決定だけ。
    """
    return human_voice or decided_by(conn, old_id) == "claude" or decided_by(conn, decision_id) == "human"


def describe(conn: sqlite3.Connection, decision_id: int) -> dict:
    """by は決定を選んだ側（decided_by）。"""
    title, created_at = conn.execute(
        "SELECT COALESCE(title, decision), created_at FROM decisions WHERE id = ?", (decision_id,)
    ).fetchone()
    found = {
        "decision_id": decision_id, "created_at": created_at,
        "by": decided_by(conn, decision_id),
        "title": _short(title),
    }
    instruction_scope_service.attach(conn, [found], None, id_key="decision_id")
    return found


def _short(title: str) -> str:
    title = " ".join(title.split())
    return title if len(title) <= _TITLE_LIMIT else title[: _TITLE_LIMIT - 1] + "…"


def to_show(items: list[dict]) -> list[dict]:
    """返事待ちのうち、この応答で見せる分。近い決定の欄は、もう求めない分と SHOWN_LIMIT を超える古い分を落とす。"""
    shown = [i for i in items if i.get("near") and not i["near"].get("quiet")][-SHOWN_LIMIT:]
    return [i for i in items if not i.get("near") or i in shown]


def render(items: list[dict], *, explain: bool = True) -> str:
    """近い決定との関係を求める文。items の near は describe の形。

    全部がもう見せた欄なら、読み方と返し方の説明を省いた短い形にする。
    """
    if all(it.get("delivered") for it in items):
        return "\n".join([
            f"⚠️ [近い決定との関係] まだ関係を返していない決定が{len(items)}件あります。",
            *(f'  警告{it["warning_id"]}: 書いた「{_short(it["decision_title"])}」と'
              f'「{it["near"]["title"]}」{_SHORT_WHO.get(it["near"]["by"], "")}（id {it["near"]["decision_id"]}）' for it in items),
            _HOW_SHORT,
        ])
    lines = [
        f"⚠️ [近い決定との関係] あなたが書いた決定に近く、まだ有効な決定が{len(items)}件あります。"
        "読んで、1件ずつ reply_warning で関係を返してください。"
    ]
    last = None
    for it in items:
        near = it["near"]
        if it["decision_id"] != last:
            last = it["decision_id"]
            lines.append(f'- 書いた決定「{_short(it["decision_title"])}」')
        who = _WHO.get(near["by"], "")
        lines.append(
            f'  警告{it["warning_id"]}: 「{near["title"]}」{warning_service._scope_note(near)}（{who}{warning_service._local_time(near["created_at"])}。'
            f'読む: get_by_ids(items=[{{"type": "decision", "id": {near["decision_id"]}}}])）'
            f' → reply_warning(warning_id={it["warning_id"]}, verdict="{RELATION_FORMAT}", reason="<1文>")'
        )
    if explain:
        lines.append(f"{_HOW_TO_RELATE}。reply_warning が読み込まれていなければ ToolSearch で読み込みます。")
    return "\n".join(lines)


def check_reply(conn: sqlite3.Connection, warning_id: int, verdict: str, session_id: str | None) -> None:
    """欄に返せる返事か。「置き換える」は古い決定を無効にするので、番号の取り違えと、人が決めたかもしれない決定をここで断る。

    古い方に印が無いのは「分からない」で、Claude が決めたことではない（印を付ける前の決定には人の決定が混じる）。
    """
    decision_id, near_id, writer, human_voice = conn.execute(
        "SELECT decision_id, near_decision_id, session_id, human_voice FROM warnings WHERE id = ?", (warning_id,)
    ).fetchone()
    if verdict not in RELATIONS:
        raise ValueError(f"近い決定との関係は {', '.join(RELATIONS)} のどれかで返す")
    if session_id is None and writer is not None:
        raise ValueError("この欄に返せるのは決定を書いた窓だけ")
    if verdict != "supersede" or may_replace(conn, decision_id, near_id, human_voice=bool(human_voice)):
        return
    rewrite = (
        'ask={"decided_by": "human", "scope": "<効く範囲>", ...} を付けて決定を書き直し、'
        f"supersedes=[{decision_id}, {near_id}] を入れる"
    )
    if decided_by(conn, near_id) == "human":
        raise ValueError(
            "古い方は人が決めた決定で、書いた決定には人が決めた印が無いので、置き換えられない。"
            f"人が変えると言ったのなら、{rewrite}。言っていないなら compatible で返すか、人に聞く"
        )
    raise ValueError(
        "古い方はだれが決めたかの印が無く、人が決めたものかもしれないので、この返事では置き換えられない。"
        f"get_by_ids で理由を読む。人が変えると言ったのなら、{rewrite}。"
        "理由を読んで Claude が決めたものと分かったら、"
        f'add_relation("decision", {decision_id}, [{{"type": "decision", "ids": [{near_id}]}}], '
        'relation_type="supersedes") で置き換える。分からなければ compatible で返すか、人に聞く'
    )


def apply_reply(
    conn: sqlite3.Connection, decision_id: int, near_decision_id: int, verdict: str, previous: str | None
) -> dict:
    """返った関係を置き換えの印に反映し、応答に足すキーを返す（commit は呼び出し元）。

    「置き換える」から書き直したときは、張った印を外す（印と一緒に移ったピンは戻らない）。
    """
    from src.services import relation_service

    if verdict == "supersede":
        _, pins = relation_service.supersede_decisions_with_conn(conn, decision_id, [near_decision_id])
        note = instruction_scope_service.replaced_unscoped_note(conn, decision_id, [near_decision_id])
        return {
            "supersedes": [near_decision_id],
            **({"pins_transferred": pins} if pins else {}), **({"supersedes_note": note} if note else {}),
        }
    if previous == "supersede" and relation_service.unsupersede_decisions_with_conn(conn, decision_id, [near_decision_id]):
        return {"supersedes_removed": [near_decision_id]}
    return {}


def refresh_obsolete(conn: sqlite3.Connection, decision_ids: list[int]) -> None:
    """どちらかの決定が取り下げ・置き換えになった欄を用済みにし、戻れば元に戻す（commit は呼び出し元）。

    add_relation などで先に置き換えの印が張られた欄も、もう関係を返す必要が無いのでここで済む。
    """
    marks = ",".join("?" * len(decision_ids))
    rows = conn.execute(
        "SELECT id, decision_id, near_decision_id, missed_at IS NOT NULL, replied_at IS NOT NULL FROM warnings "
        f"WHERE near_decision_id IS NOT NULL AND (decision_id IN ({marks}) OR near_decision_id IN ({marks}))",
        (*decision_ids, *decision_ids),
    ).fetchall()
    for wid, did, near, missed, replied in rows:
        if replied:
            continue
        cause = warning_service.gone_cause(conn, did) or warning_service.gone_cause(conn, near)
        conn.execute(
            "UPDATE warnings SET obsolete_at = CASE WHEN ? IS NOT NULL THEN COALESCE(obsolete_at, CURRENT_TIMESTAMP) END, "
            "obsolete_cause = ? WHERE id = ? AND obsolete_cause IS NOT ?",
            (cause, cause, wid, cause),
        )
        if missed:
            warning_service._sync_signal(conn, wid, cause)


def stats(conn: sqlite3.Connection) -> dict | None:
    """直近に置いた欄の結末。1件も無ければ None。"""
    rows = conn.execute(
        f"""
        SELECT outcome, verdict, COUNT(*) FROM (
            SELECT w.verdict, {warning_service._OUTCOME_SQL} AS outcome FROM warnings w
            WHERE w.near_decision_id IS NOT NULL AND w.created_at >= datetime('now', '-{warning_service.STATS_DAYS} days'))
        GROUP BY 1, 2
        """
    ).fetchall()
    if not rows:
        return None
    counts: dict[str, int] = {}
    for outcome, verdict, n in rows:
        key = verdict if outcome == "replied" else outcome
        counts[key] = counts.get(key, 0) + n
    return {"opened": sum(counts.values()), "outcomes": counts, "limit": _limit(conn)}
