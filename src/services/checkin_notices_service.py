"""check_in応答に添える情報（env.alerts / nearby_sessions / dashboard / notices）。

check_inの全体予算の計算とは別枠で、応答の組み立てと切り詰めが済んだ後に足す。
dashboard・noticesは同じ呼び出し元セッションの最初のcheck_inにだけ付け、
サブエージェントには付けない。呼び出し元を特定できないときは毎回付ける。
alertsはDB異常が続く間は毎回付ける。nearby_sessions（セッション台帳から引く、近くに
いる他のセッション）は毎回付け、サブエージェントには付けない。どの節の失敗も
check_inを失敗させない。
"""
import functools
import logging
import threading
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from src import beta, config
from src.db import get_connection, get_db_path
from src.infra import session_identity
from src.infra.plugin_install import resolve_installed_plugin_root
from src.services import (
    ask_handover_service,
    ask_service,
    auto_bundle_service,
    backup_service,
    dashboard_service,
    fix_check_service,
    habit_projection,
    oneoff_autoclose_service,
    session_roster_service,
    tidy_service,
)
from src.services.injection_compositor import Section, compose
from src.services.search_health_service import (
    check_search_health,
    record_search_index_check,
    search_index_check_due,
    search_index_check_state_path,
)
from src.services.signal_service import capture_signal_safe
from src.services.workflow_audit_service import is_arg_error

logger = logging.getLogger(__name__)

# 自分が動いているプラグインのルート（版識別子はディレクトリ名）
_PROJECT_ROOT = Path(__file__).resolve().parents[2]

# 一覧を出し済みの呼び出し元（256件のLRUで追い出す）
_shown_callers: dict[str, bool] = {}
_shown_callers_lock = threading.Lock()
_SHOWN_CALLERS_MAX = 256


def _build_signals_section(conn, session_id: str | None = None) -> str:
    """未トリアージ(status='new')のシグナル件数をkind内訳付きで1行表示する。

    ツール引数の渡し間違いは数えない。件数が多く、その場でエラーとして返っていて
    直す先も無いことがほとんどで、混ぜると故障の件数が埋もれる。傾向は
    audit_workflowのtool_misuseで見る。

    0件時はコンテキスト消費ゼロ（空文字を返す）。signal_events テーブルが
    存在しない場合は例外が呼び出し元のsection単位try/exceptで握られ、
    セクション非表示にフォールバックする。custom: で始まるkindは個別名を
    出さず「custom N」の1項目に畳む（予約budget_charsをcustomの増殖で
    越えて行末の誘導が切れるのを防ぐため）。
    """
    counts = Counter(
        "custom" if row["kind"].startswith("custom:") else row["kind"]
        for row in conn.execute("SELECT kind, source, summary FROM signal_events WHERE status = 'new'")
        if not (
            row["kind"] == "machine_error"
            and (row["source"] or "").startswith("tool:")
            and is_arg_error(row["summary"])
        )
    )
    if not counts:
        return ""

    total = counts.total()
    # customは末尾に置く
    breakdown = " / ".join(f"{kind} {counts[kind]}" for kind in sorted(counts, key=lambda k: (k == "custom", k)))
    return f"未トリアージのシグナル: {total}件 ({breakdown}) → get_signals で確認\n"


# open askの非メタの表示上限（件数）は、人に一度に見せる件数の設定（config.ASK_SHOW_LIMIT、
# CALM_ASK_SHOW_LIMIT、既定3）に揃える。並びは重要な順（ask_serviceのorder="importance"）。
# 受け手をオーケストレーターに固定した設定（CALM_ASK_RECEIVER=orchestrator）では、
# ここでは件数だけ出し、中身はオーケストレーターが人に出す。
_ORCHESTRATOR_RECEIVER_NOTE = "→ askはオーケストレーターが人に出す設定（CALM_ASK_RECEIVER=orchestrator）"


# 回答済み未捌き（トリアージ待ち）はClaude自身の仕事で人に見せるものではないので、
# 件数・受け手の設定は当てず、従来どおり最後に積まれた順で5件まで出す。
_PENDING_NON_META_DISPLAY_LIMIT = 5


def _open_non_meta_display_limit() -> int:
    return 0 if config.ASK_RECEIVER == "orchestrator" else config.ASK_SHOW_LIMIT

# ask_service.get_asks_with_connのlimit上限(_MAX_LIMIT)と揃えたページサイズ。
# metaaskは表示上限を持たず常時全件表示するため、_fetch_asks_with_guaranteed_meta
# はこの単位でoffsetをずらしながら全件になるまでページングする
# （1回のget_asks_with_conn呼び出しではlimitがこの値にクランプされ、
# 同一バケットのmetaaskがこの値を超えると取得漏れが起きるため）。
_ASK_SERVICE_MAX_LIMIT = 100


def _fetch_asks_with_guaranteed_meta(
    conn, *, base_kwargs: dict, non_meta_limit: int, order: str = "recent"
) -> dict:
    """base_kwargs（statusまたはtriage_pending_only等）に合致するaskを取得し、
    kind="meta"のものは非メタの表示上限に関わらず必ず含める。

    非メタ側の取得はkind="ask"で明示的に絞るため、上位non_meta_limit件の中に
    metaaskが混ざることはない（VALID_KINDS = {"ask", "meta"}でkindは排他的な
    ため）。non_meta_total_countもkind="ask"で絞った後の母集団件数であり、
    _render_open_asks_sectionはそこから表示済みnon_meta件数だけを引いて
    残り件数を算出する。

    meta側はget_asks_with_connのlimitが_ASK_SERVICE_MAX_LIMIT
    （=ask_service._MAX_LIMIT）にクランプされるため、1回の呼び出しでは
    同一バケットに101件以上あると取得漏れが起きる。offsetを
    _ASK_SERVICE_MAX_LIMIT刻みでずらし、total_countに達するまでページングして
    全件を組み立てることでこれを避ける。

    Returns:
        {"meta": [...], "non_meta": [...], "non_meta_total_count": int}
        取得失敗時: ask_service.get_asks_with_connの{"error": {...}}をそのまま返す
    """
    # limit=0はget_asks_with_connで1に丸められるので、件数だけ欲しいときも1件取って捨てる
    non_meta_result = ask_service.get_asks_with_conn(
        conn, kind="ask", limit=max(non_meta_limit, 1), order=order, **base_kwargs
    )
    if "error" in non_meta_result:
        return non_meta_result

    meta_asks: list[dict] = []
    offset = 0
    while True:
        meta_page = ask_service.get_asks_with_conn(
            conn, kind="meta", limit=_ASK_SERVICE_MAX_LIMIT, offset=offset, **base_kwargs
        )
        if "error" in meta_page:
            return meta_page
        meta_asks.extend(meta_page["asks"])
        offset += _ASK_SERVICE_MAX_LIMIT
        if offset >= meta_page["total_count"]:
            break

    return {
        "meta": meta_asks,
        "non_meta": non_meta_result["asks"][:non_meta_limit],
        "non_meta_total_count": non_meta_result["total_count"],
    }


_OPEN_ASKS_META_CTA = "→ メタaskはrule-placement skillでの配置検討が必要"
_OPEN_ASKS_GLOBAL_CTA = "→ ask-answer skillまたはget_asksで確認"


def _section_text_len(lines: list[str]) -> int:
    """linesを"\n".join(lines) + "\n"で連結した場合の文字数。

    連結後の文字数はsum(len(line) for line in lines) + len(lines)と等しく、
    lines内の順序に依存しない（結合で増える改行の本数は行数分だけであり、
    どの位置に挿入されるかは総文字数を変えないため）。これにより、最終的な
    行の並び順を確定させる前に「この行集合を採用した場合の総文字数」を
    計算できる。
    """
    return sum(len(line) for line in lines) + len(lines)


_ORPHAN_MARK = " ［拾い手なし］"
_ORPHAN_CTA = (
    "→ ［拾い手なし］は質問した窓も、止めている作業とその上の統合の作業の窓も残っていない。"
    f"人とやり取りしている窓ならこの窓で引き取る: {ask_handover_service.ORPHAN_STEPS}。"
    "範囲の決まった仕事を任された窓は手を出さない"
)


def _ask_blocks_suffix(ask: dict) -> str:
    """askが止めている作業の題を行末に添える文字列（blocksが無ければ空）。

    題は最大2件まで並べ、超過分は件数で示す。拾い手のいないaskには目印を足す。
    """
    mark = _ORPHAN_MARK if ask.get("orphaned") else ""
    titles = [b["title"] for b in ask.get("blocks") or [] if b.get("title")]
    if not titles:
        return mark
    shown = "／".join(titles[:2])
    if len(titles) > 2:
        shown += f" 他{len(titles) - 2}件"
    return f" ［止めている作業: {shown}］{mark}"


def _render_open_asks_section(
    open_result: dict,
    pending_result: dict,
    budget_chars: int,
    receiver_note: str | None = None,
    pending_cta: str | None = None,
) -> str:
    """open_result/pending_resultから、セクション全体のテキストを組み立てる。

    見出し（内容が1件以上あるバケットのみ）・meta行（バケットごとに全件、
    kind='meta'は常時表示するという不変条件を非メタの表示より優先する）・
    meta向けCTA（meta1件以上のバケットのみ）・末尾の全体CTAを「必須要素」
    とし、これらは budget_chars検査を一切行わずに必ず含める。必須要素
    全体の文字数を先に確定し、budget_charsとの差分を非メタ用の「残り予算」
    とする。

    非メタの行と残り件数行（「他N件」）は「調整可能要素」であり、この残り
    予算に収まる範囲でのみ1行ずつ追加する（budget_charsが小さい・meta件数が
    多い場合は非メタが0件になってもよい）。候補行の長さは可変であり、1行が
    残り予算に収まらなくても後続の候補（より短い残り件数行等）が収まる余地は
    残るため、収まらなかった候補があっても走査を打ち切らない（一方向ラッチは
    使わない）。残り件数行は、そのバケットの非メタ行を追加し終えて実際の
    表示件数が確定した後に組み立てて予算検査する。この際、残り件数行の
    最悪長（非メタが1件も入らなかった場合の「他{全件数}件」の長さ）を
    「全バケット分まとめて」非メタ走査の前に一括予約しておき、各バケットの
    非メタ走査が終わった時点でそのバケット自身の予約分だけを解放して実際の
    残り件数行の長さで判定し直す。予約をバケット単位（そのバケットに入って
    から予約する）にすると、先行バケットの非メタ走査は「自分より後のバケット
    が残り件数行を出すのに必要な予算」を知らずに残り予算を使い切れてしまい、
    後続バケットの入口でavailableが自分の予約コストにすら届かず、予約自体が
    成立しないまま見出しだけが残ることがある。全バケット分を先頭で確保して
    おけば、どのバケットの非メタ走査も他バケットの残り件数行の予算を侵食
    できない。

    必須要素だけでbudget_charsを超える場合（meta askの絶対量が非常に多い場合）
    は、非メタ・残り件数行は自然に0件となるが、それでも返り値がbudget_charsを
    超えることがある。この場合は呼び出し元（injection_compositor._hard_truncate
    経由のcompose()）のハード切り詰めに委ねる。必須要素はバケット順（見出し→
    meta行→meta向けCTA、これをバケット数分繰り返す）で連結し全体CTAを最後に
    置くため、末尾から切り詰められるのはまず全体CTA、次に最後のバケット
    （回答済み未捌き）の必須要素である。バケットが2つ以上あり後方のバケットに
    metaが含まれる場合、そのmeta本文は末尾に近い位置になり切り詰め対象になり
    うる（先頭バケット側のmetaより先に失われる）。全バケットのmetaを同時に
    守ることはbudget_chars自体を超える入力では原理的に不可能なため、これは
    受容する残余リスクであり、meta常時表示の不変条件を壊さない範囲での最善
    である。
    """
    buckets = [
        (label, bucket)
        for label, bucket in (("open ask", open_result), ("回答済み未捌き", pending_result))
        if bucket["meta"] or bucket["non_meta"] or bucket["non_meta_total_count"]
    ]
    if not buckets:
        return ""

    # 必須要素（見出し・meta行・meta向けCTA）をバケットごとに確定する。
    required_by_bucket: list[list[str]] = []
    for label, bucket in buckets:
        bucket_lines = [f"## {label}"]
        for a in bucket["meta"]:
            bucket_lines.append(f"- [meta] (#{a['id_raw']}) {a['question']}{_ask_blocks_suffix(a)}")
        if bucket["meta"]:
            bucket_lines.append(_OPEN_ASKS_META_CTA)
        required_by_bucket.append(bucket_lines)

    all_required_lines = [line for bucket_lines in required_by_bucket for line in bucket_lines]
    if receiver_note:
        all_required_lines.append(receiver_note)
    all_required_lines.append(_OPEN_ASKS_GLOBAL_CTA)
    available = budget_chars - _section_text_len(all_required_lines)

    # 残り件数行の最悪長（バケットごとの「他{total_count}件」の長さ）を
    # 全バケット分まとめて先頭で一括予約する。バケット単位の予約だと、
    # 先行バケットの非メタ走査がこの予約を知らずにavailableを使い切り、
    # 後続バケットの入口でその自分の予約すら成立しなくなる（後述の
    # ループ内で個別に解放する予約と役割が異なる）。
    reserved_by_bucket = [
        (len(f"他{bucket['non_meta_total_count']}件") + 1)
        if bucket["non_meta_total_count"] > 0
        else 0
        for _, bucket in buckets
    ]
    available -= sum(reserved_by_bucket)
    # 拾い手なしの手順の行は、目印の付いた行を1件でも出すときだけ回答済み未捌きの末尾に置く。
    # 非メタの走査前に予約し、出さないと決まったら解放する
    cta_cost = len(pending_cta) + 1 if pending_cta else 0
    available -= cta_cost

    # 非メタ行・残り件数行（調整可能要素）を、残り予算(available)の範囲内で
    # バケット順に1行ずつ追加する。
    optional_by_bucket: list[list[str]] = []
    for (_label, bucket), reserved in zip(buckets, reserved_by_bucket, strict=False):
        bucket_optional: list[str] = []
        non_meta = bucket["non_meta"]
        total_count = bucket["non_meta_total_count"]

        shown = 0
        for a in non_meta:
            candidate = f"- (#{a['id_raw']}) {a['question']}{_ask_blocks_suffix(a)}"
            cost = len(candidate) + 1
            if cost <= available:
                bucket_optional.append(candidate)
                available -= cost
                shown += 1
            # 収まらなくても走査は継続する（後続の非メタ行が短ければ収まりうる）

        available += reserved  # このバケット自身の予約だけを解放し、実際の残り件数行で判定し直す
        show_cta = False
        if cta_cost and bucket is pending_result:
            show_cta = any(a.get("orphaned") for a in bucket["meta"]) or any(
                _ORPHAN_MARK in line for line in bucket_optional
            )
            if not show_cta:
                available += cta_cost
        remainder = total_count - shown
        if remainder > 0:
            candidate = f"他{remainder}件" if shown else f"{remainder}件（中身は出さない）"
            cost = len(candidate) + 1
            if cost <= available:
                bucket_optional.append(candidate)
                available -= cost
        if show_cta and pending_cta:
            bucket_optional.append(pending_cta)

        optional_by_bucket.append(bucket_optional)

    lines: list[str] = []
    for bucket_required, bucket_optional in zip(required_by_bucket, optional_by_bucket, strict=False):
        lines.extend(bucket_required)
        lines.extend(bucket_optional)
    if receiver_note:
        lines.append(receiver_note)
    lines.append(_OPEN_ASKS_GLOBAL_CTA)

    return "\n".join(lines) + "\n"


def _build_open_asks_section(conn, session_id: str | None = None) -> str:
    """open askと回答済み未捌き（status='answered' AND triage未了）askを
    kind別（メタ/非メタ）にタイトル表示する。

    メタaskはblocks先activityの状態や非メタの表示上限に関わらず常時全件表示する
    （ask_service.get_asks_with_connがblocksでフィルタしないため、blocks状態
    独立性は追加実装なしで自動的に満たされる）。非メタは
    open askは人に一度に見せる件数（config.ASK_SHOW_LIMIT、重要な順の先頭から。受け手が
    orchestratorなら0件で件数だけ）、回答済み未捌きは_PENDING_NON_META_DISPLAY_LIMIT件
    （最後に積まれた順）を上限としつつ、実際の表示件数は
    config.INJECTION_BUDGET_OPEN_ASKS_CHARSの範囲内に収まる件数まで縮退する
    （_render_open_asks_section参照。meta・見出し・CTAはこの予算検査より
    優先して確保される）。open・回答済み未捌きの両バケットとも0件時は
    コンテキスト消費ゼロ（空文字を返す）。取得失敗時（ask_service側が
    {"error": ...}を返す場合）も非表示にフォールバックする。
    """
    open_result = _fetch_asks_with_guaranteed_meta(
        conn,
        base_kwargs={"status": "open", "skip_conflicts": True},
        non_meta_limit=_open_non_meta_display_limit(),
        order="importance",
    )
    if "error" in open_result:
        return ""

    pending_result = _fetch_asks_with_guaranteed_meta(
        conn, base_kwargs={"triage_pending_only": True}, non_meta_limit=_PENDING_NON_META_DISPLAY_LIMIT
    )
    if "error" in pending_result:
        return ""

    if not any(
        bucket["meta"] or bucket["non_meta_total_count"] for bucket in (open_result, pending_result)
    ):
        return ""

    receiver_note = (
        _ORCHESTRATOR_RECEIVER_NOTE
        if config.ASK_RECEIVER == "orchestrator" and open_result["non_meta_total_count"]
        else None
    )
    pending_cta = _mark_orphaned(conn, pending_result)
    return _render_open_asks_section(
        open_result,
        pending_result,
        config.INJECTION_BUDGET_OPEN_ASKS_CHARS,
        receiver_note,
        pending_cta,
    )


def _mark_orphaned(conn, pending_result: dict) -> str | None:
    """回答済み未捌きのうち拾い手のいないaskに目印（orphaned）を付け、引き取る手順の1行を返す。

    手順は人とやり取りしている窓にだけ出す（サブエージェントや無人実行のheadlessには出さない。
    範囲の決まった仕事を持つ窓に別のaskを拾わせないため）。判定に失敗しても一覧そのものは出す。
    """
    asks = pending_result["meta"] + pending_result["non_meta"]
    if not asks:
        return None
    caller = session_identity.get_bridge_session_id()
    try:
        orphaned = ask_handover_service.get_orphaned_ask_ids(
            conn,
            config.ASK_ORPHAN_GRACE_SEC,
            ask_ids=[a["id_raw"] for a in asks],
            exclude_session_ids=[caller] if caller else None,
        )
    except Exception:
        logger.debug("orphaned ask check failed", exc_info=True)
        return None
    for a in asks:
        a["orphaned"] = a["id_raw"] in orphaned
    if not orphaned or not ask_handover_service.caller_takes_orphans(conn, caller):
        return None
    return _ORPHAN_CTA


def _build_search_health_section(conn, session_id: str | None = None) -> str:
    """search_telemetryの直近記録から検索の縮退・クエリ拡張停止を、全文索引から不整合を検知する。

    閾値超過時のみ1行の注意を返し、signal_eventsにmachine_errorとして記録する
    （summaryは数値を含まない固定文のため、同じ異常が続く間はfingerprint dedupで
    1行に集約される。閾値を下回った後に再発したときは新規行になる）。

    全文索引の照合は全件走査なので、search_index_check_due が真の回だけ行い、結果を状態
    ファイルに残す（スナップショットと同じ間隔。前回不整合があった間は毎回）。
    """
    state_path = search_index_check_state_path(get_db_path())
    check_index = search_index_check_due(state_path)
    result = check_search_health(conn, check_index=check_index)
    if result.index_checked:
        record_search_index_check(state_path, result.fts_orphan_count, result.retracted_indexed_count)
    if result.is_healthy:
        return ""

    parts = [w.lstrip("- ") for w in result.warnings]
    hints = []
    if result.degraded_unhealthy or result.qe_unhealthy:
        hints.append("search_telemetryのdiagnostics_jsonを集計して確認してください。")
    if result.fts_orphan_count or result.retracted_indexed_count:
        refs = ""
        if result.retracted_indexed_count:
            more = "ほか" if result.retracted_indexed_count > len(result.retracted_indexed_refs) else ""
            refs = f"（取り下げ済み: {'、'.join(result.retracted_indexed_refs)}{more}）"
        hints.append(f"scripts/rebuild_search_index_fts.pyで作り直すと消えます{refs}。")
    # 3種が同時に出ても予算（INJECTION_BUDGET_SEARCH_HEALTH_CHARS）に収まる長さに保つ
    line = "⚠️ 検索品質の劣化を検知: " + "、".join(parts) + "。" + "".join(hints)

    if result.degraded_unhealthy:
        capture_signal_safe(
            kind="machine_error",
            summary="検索がキーワード検索のみへ縮退している割合が閾値を超えている",
            source="hook:search_health",
            detail=(
                f"degraded_ratio={result.degraded_ratio:.3f} "
                f"({result.degraded_count}/{result.degraded_sample_count})"
            ),
        )
    if result.qe_unhealthy:
        capture_signal_safe(
            kind="machine_error",
            summary="クエリ拡張が発火していない状態が続いている",
            source="hook:search_health",
            detail=(
                f"qe_fired_ratio={result.qe_fired_ratio:.3f} "
                f"({result.qe_fired_count}/{result.qe_sample_count})"
            ),
        )
    if result.index_unhealthy:
        capture_signal_safe(
            kind="machine_error",
            summary="全文索引にsearch_indexと合わない行がある",
            source="hook:search_health",
            detail=(
                f"fts_orphan={result.fts_orphan_count} "
                f"retracted_indexed={result.retracted_indexed_count}"
            ),
        )

    return line + "\n"


def _build_version_check_section(conn, session_id: str | None = None) -> str:
    """稼働中のこのサーバーが、入っている版より古い場合に、まだ動いていない直しの件数つきで1行の注意を出す。

    インストール版が解決できない（gitチェックアウトからの直接実行等）場合は、起動した後に
    同じ場所へ直しが入ったときだけ出す。自動では再起動しない（自動再起動はセッションの接続を切る）。
    """
    installed_root = resolve_installed_plugin_root(_PROJECT_ROOT)
    if installed_root is None:
        waiting = fix_check_service.not_running_count(_PROJECT_ROOT) if server_version is not None else 0
        if not waiting:
            return ""
        return f"⚠ CALMサーバーの起動後に入った直し{waiting}件がまだ動いていない。/restart で切り替えられる\n"
    if installed_root.name == _PROJECT_ROOT.name:
        return ""
    waiting = fix_check_service.not_running_count(installed_root)
    detail = f"（まだ動いていない直し{waiting}件）" if waiting else ""
    return f"⚠ CALMサーバーが古い版で動いている{detail}。/restart で最新版に切り替えられる\n"


def _build_fix_checks_section(conn, session_id: str | None = None) -> str:
    """版に入った直しのうち、動いたか確かめる番の来ているものの件数を1行で出す。"""
    return fix_check_service.claim_notice(conn, session_identity.get_caller_session_id())


_AUTOCLOSE_NOTE = "動きが無かった一回きりの相談・調査を閉じた。check_inで再開できる"
_AUTOCLOSE_NOTE_WITH_STALE = "動きが無かったアクティビティを閉じた。check_inで再開できる"


def _close_safely(conn, closer, summary: str, source: str) -> list[dict]:
    """閉じる処理を1つ走らせる。落ちても他の処理とcheck_inを止めない。"""
    try:
        return closer()
    except Exception as e:
        conn.rollback()
        capture_signal_safe(
            "machine_error", summary, source=source, detail=f"{type(e).__name__}: {e}"
        )
        return []


def _build_oneoff_autoclose_section(
    conn, session_id: str | None = None, *, exclude_id: int | None = None
) -> str:
    """動きの無いアクティビティを閉じ、閉じたものの題名と閉じ方を返す。

    一回きりの相談・調査、止まった作業（CALM_STALE_AUTOCLOSE_DAYS）、開発の作業
    （CALM_PROJECT_STALE_DAYS）の順に閉じる。日数が0の種類は閉じない。アクティビティ
    一覧より前に動かす（閉じたものを一覧に出さないため）。exclude_id（いまcheck_inして
    いるアクティビティ）は閉じない。閉じたものは次回以降の判定に掛からないので、表示は
    閉じた回の1回だけになる。宣言予算に収まらない分は件数だけを出す。
    """
    now = datetime.now(UTC)
    closed = oneoff_autoclose_service.close_stale_oneoffs_with_conn(
        conn, now, config.ONEOFF_AUTOCLOSE_DAYS, exclude_id=exclude_id
    )
    # 止まった作業・開発の作業の判定が落ちても、閉じ終えた一回きりの分は出す
    if config.STALE_AUTOCLOSE_DAYS > 0:
        closed += _close_safely(
            conn,
            lambda: oneoff_autoclose_service.close_stale_work_with_conn(
                conn, now, config.STALE_AUTOCLOSE_DAYS, exclude_id=exclude_id
            ),
            "止まった作業の自動クローズの判定に失敗",
            "hook:stale_autoclose",
        )
    if config.PROJECT_STALE_DAYS > 0:
        closed += _close_safely(
            conn,
            lambda: oneoff_autoclose_service.close_project_stale_work_with_conn(
                conn, now, config.PROJECT_STALE_DAYS, exclude_id=exclude_id
            ),
            "開発の作業の自動クローズの判定に失敗",
            "hook:project_stale_autoclose",
        )
    if not closed:
        return ""

    only_oneoffs = all(c.get("kind", "oneoff") == "oneoff" for c in closed)
    lines = [
        "# 自動で閉じたアクティビティ",
        _AUTOCLOSE_NOTE if only_oneoffs else _AUTOCLOSE_NOTE_WITH_STALE,
    ]
    budget = config.INJECTION_BUDGET_ONEOFF_AUTOCLOSE_CHARS - len(f"他{len(closed)}件") - 1
    for i, c in enumerate(closed):
        line = f"- {dashboard_service.format_readable_id(c['id'], c['title'])}（{c['status']}）"
        if _section_text_len([*lines, line]) > budget:
            lines.append(f"他{len(closed) - i}件")
            break
        lines.append(line)
    return "\n".join(lines) + "\n"


_AUTO_BUNDLE_NOTE = (
    "同じ記録を使う・依存でつながる作業を[統合]に束ねた。理由は各条件のnoteにある。"
    "違う子はgoalの条件をwaivedに、束ごと要らなければ束を棚上げにする"
)
_REASON_MAX_LEN = 40
_STATUS_LABEL = {"completed": "完了", "shelved": "棚上げ"}


def _short(reason: str) -> str:
    return reason if len(reason) <= _REASON_MAX_LEN else reason[: _REASON_MAX_LEN - 1] + "…"


def _build_auto_bundle_section(
    conn, session_id: str | None = None, *, exclude_id: int | None = None
) -> str:
    """子が閉じた自動の束を片付け、つながった作業を束ね、したことを返す。

    片付けを先にする（子が全部閉じた束を閉じてから、残りを束ねる）。どちらかが落ちても
    もう片方とcheck_inは止めない。CALM_AUTO_BUNDLE=0なら何もしない。
    """
    if not config.AUTO_BUNDLE:
        return ""
    now = datetime.now(UTC)
    settled = _close_safely(
        conn,
        lambda: auto_bundle_service.settle_with_conn(conn, now, exclude_id=exclude_id),
        "自動の束の片付けに失敗",
        "hook:auto_bundle",
    )
    bundled = _close_safely(
        conn,
        lambda: auto_bundle_service.bundle_with_conn(conn, now),
        "作業の自動の束ねに失敗",
        "hook:auto_bundle",
    )
    if not settled and not bundled:
        return ""

    lines = ["# 自動で束ねた作業"]
    if bundled:
        lines.append(_AUTO_BUNDLE_NOTE)
    entries = [
        f"- {dashboard_service.format_readable_id(b['id'], b['title'])}"
        f"（{'作った' if b['created'] else '足した'}: {len(b['children'])}件。{_short(b['reason'])}）"
        for b in bundled
    ] + [
        f"- {dashboard_service.format_readable_id(s['id'], s['title'])}"
        f"（子が全部閉じたので{_STATUS_LABEL.get(s['status'], s['status'])}にした）"
        for s in settled
    ]
    budget = config.INJECTION_BUDGET_AUTO_BUNDLE_CHARS - len(f"他{len(entries)}件") - 1
    for i, line in enumerate(entries):
        if _section_text_len([*lines, line]) > budget:
            lines.append(f"他{len(entries) - i}件")
            break
        lines.append(line)
    return "\n".join(lines) + "\n"


_TIDY_HEADER = (
    "# 溜まった片付けを1件\n"
    "CALMが選んだこの1件だけを、いまの作業の区切りで片付ける（ほかは探さない）。\n"
)


def _build_tidy_section(conn, session_id: str | None = None, *, exclude_id: int | None = None) -> str:
    """溜まった片付けを1件だけ渡す。範囲の決まった仕事を任された窓には渡さない。"""
    caller = session_identity.get_caller_session_id()
    if (
        not config.TIDY
        or session_identity.is_record_only_caller()
        or not ask_handover_service.caller_takes_orphans(conn, caller)
    ):
        return ""
    try:
        item = tidy_service.take_with_conn(conn, datetime.now(UTC), caller, exclude_id=exclude_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return f"{_TIDY_HEADER}{item.text}\n" if item else ""


IMPROVEMENT_NOTES_BETA_FEATURE = "improvement-notes"

_IMPROVEMENT_NOTES_TEXT = (
    "CALMを使っていて「ここはこう動いてほしい」「この道具は使いにくい」と感じたら、"
    "作業を止めずにその場で report_signal(kind=\"friction\") に残す。"
    "summaryに気づいたこと、detailに起きたこと、context.suggestion にどう変えるとよいかを書く。"
    "残した案は定期の改善スキャンが拾って直す。\n"
)


def _build_improvement_notes_section(conn, session_id: str | None = None) -> str:
    """ベータ improvement-notes が有効なときだけ、改善案をfrictionに残す案内を返す。DBは読まない。"""
    return _IMPROVEMENT_NOTES_TEXT if beta.is_enabled(IMPROVEMENT_NOTES_BETA_FEATURE) else ""


_NOTICE_SECTIONS: list[Section] = [
    Section("version_check", _build_version_check_section, config.INJECTION_BUDGET_VERSION_CHECK_CHARS, priority=5),
    Section("fix_checks", _build_fix_checks_section, config.INJECTION_BUDGET_FIX_CHECKS_CHARS, priority=6),
    Section("search_health", _build_search_health_section, config.INJECTION_BUDGET_SEARCH_HEALTH_CHARS, priority=5),
    Section("signals", _build_signals_section, config.INJECTION_BUDGET_SIGNALS_CHARS, priority=40),
    Section("open_asks", _build_open_asks_section, config.INJECTION_BUDGET_OPEN_ASKS_CHARS, priority=41),
    Section("improvement_notes", _build_improvement_notes_section, config.INJECTION_BUDGET_IMPROVEMENT_NOTES_CHARS, priority=50),
]


def _notice_sections(activity_id: int | None) -> list[Section]:
    """noticesの節。自動クローズ・自動の束ね・片付けの1件は、check_in中のアクティビティを外すためにここで足す。"""
    autoclose = Section(
        "oneoff_autoclose",
        functools.partial(_build_oneoff_autoclose_section, exclude_id=activity_id),
        config.INJECTION_BUDGET_ONEOFF_AUTOCLOSE_CHARS,
        priority=7,
    )
    # 自動クローズの後に動かす（閉じた子の条件を、同じcheck_inのうちに片付けるため）
    auto_bundle = Section(
        "auto_bundle",
        functools.partial(_build_auto_bundle_section, exclude_id=activity_id),
        config.INJECTION_BUDGET_AUTO_BUNDLE_CHARS,
        priority=8,
    )
    # 閉じた・束ねた後に残ったものから選ぶ
    tidy = Section(
        "tidy",
        functools.partial(_build_tidy_section, exclude_id=activity_id),
        config.INJECTION_BUDGET_TIDY_CHARS,
        priority=9,
    )
    return [autoclose, auto_bundle, tidy, *_NOTICE_SECTIONS]

_DASHBOARD_SECTIONS: list[Section] = [
    Section("activities", dashboard_service._build_activities_section, config.INJECTION_BUDGET_ACTIVITIES_CHARS, priority=10),
]


def _cli_session_id(caller_id: str | None) -> str | None:
    """打刻（last_heartbeat_session_id）と照合する、呼び出し元CLIのセッション識別子。"""
    if caller_id is None:
        return None
    resolved = session_identity.resolve_cli_session(caller_id)
    return resolved.get("cli_session_id") if resolved else None


def _shown_key(caller_id: str | None, cli_session_id: str | None) -> str | None:
    """出し済みの管理キー。ブリッジと、解決できたCLIのセッションの組。

    /clearはCLIのセッションだけが替わり、resumeは同じCLIのセッションのまま
    ブリッジ（launcher）が替わるので、どちらでも出し直す。呼び出し元を特定
    できないときはNone（毎回出す）。
    """
    if caller_id is None:
        return None
    return f"{caller_id}|{cli_session_id}"


def _already_shown(key: str | None) -> bool:
    if key is None:
        return False
    with _shown_callers_lock:
        return key in _shown_callers


def _mark_shown(key: str | None) -> None:
    if key is None:
        return
    with _shown_callers_lock:
        if key not in _shown_callers:
            session_identity.evict_for_new_key(_shown_callers, _SHOWN_CALLERS_MAX)
        _shown_callers[key] = True


# habitsの投影ファイルをcheck_inで直すか。起動器のヘッダはリモートサーバーへも届くため、
# 呼び出し元の特定とは別に、手元のサーバーの起動処理だけが真にする
heal_habit_projection = False

# 動いているサーバーの版。起動の処理が入れる（起動しない呼び出しではNoneのまま、応答に出さない）
server_version: str | None = None


def _heal_habit_projection(conn) -> None:
    try:
        healed = habit_projection.verify_and_heal(conn)
        if healed["status"].startswith("failed"):
            raise OSError(healed["message"])
    except Exception as e:
        logger.warning("habits projection verify_and_heal failed", exc_info=True)
        capture_signal_safe(
            kind="machine_error", summary=f"habits projection heal failed: {e}"[:200], source="checkin:habits"
        )


def _build_overview(activity_id: int | None) -> dict[str, str]:
    """このセッションで最初のcheck_inなら一覧と通知を組んで返す。

    出し済みの登録は組み立てが済んでからにする。組み立てが例外になる、または
    節が失敗して何も出せなかったときは登録せず、次のcheck_inでもう一度試す
    （並行する2つのcheck_inで二重に出ることは許容する）。
    """
    caller_id = session_identity.get_bridge_session_id()
    session_id = _cli_session_id(caller_id)
    key = _shown_key(caller_id, session_id)
    if _already_shown(key):
        return {}
    failures: list[str] = []
    conn = get_connection()
    try:
        if key is not None and heal_habit_projection:
            _heal_habit_projection(conn)
        # noticesを先に組む（自動で閉じたものを一覧に出さない）
        built = {
            "notices": compose(conn, session_id, _notice_sections(activity_id), failures),
            "dashboard": compose(conn, session_id, _DASHBOARD_SECTIONS, failures),
        }
    finally:
        conn.close()
    shown = {key_: text for key_, text in built.items() if text}
    if shown or not failures:
        _mark_shown(key)
    return shown


def _health_warning() -> str | None:
    """DBの異常減少の警告文を返す。調べる必要が無いcheck_inではNone。

    ヘルスチェックはDBが大きいほど遅いため、次のどれかのときだけ走らせる:
    呼び出し元を特定できるセッションの最初のcheck_in、前回の結果が
    異常（直るまで警告を出し続ける）、定期スナップショットの取得間隔を過ぎた
    （取得の前には必ず調べる）。
    """
    db_path = get_db_path()
    caller_id = session_identity.get_bridge_session_id()
    key = _shown_key(caller_id, _cli_session_id(caller_id))
    if not (
        (key is not None and not _already_shown(key))
        or backup_service.last_check_was_abnormal()
        or backup_service.should_take_snapshot(db_path=db_path)
    ):
        return None
    return backup_service.check_health_and_snapshot(db_path)


def _build_nearby_sessions(activity_id: int | None) -> list[dict]:
    """セッション台帳から、このcheck_inの近くにいる他のセッション（最大5件）。"""
    if not isinstance(activity_id, int):
        return []
    conn = get_connection(load_vec=False)
    try:
        return session_roster_service.nearby_sessions(
            conn, activity_id, session_identity.get_caller_session_id(),
            alias_entries=session_roster_service.read_alias_entries(),
        )
    finally:
        conn.close()


def attach_checkin_extras(result: dict) -> None:
    """check_inの成功応答のenvに server_version・alerts・nearby_sessions・dashboard・notices を足す（in-place）。"""
    env = result.setdefault("env", {})
    if server_version is not None:
        env["server_version"] = server_version
    try:
        warning = _health_warning()
        if warning:
            env["alerts"] = warning
    except Exception as e:
        logger.warning("DB health check / snapshot failed", exc_info=True)
        capture_signal_safe(kind="machine_error", summary=f"health check failed: {e}"[:200], source="checkin:alerts")

    if session_identity.current_agent_id() is not None:
        return
    try:
        nearby = _build_nearby_sessions(result.get("anchor", {}).get("activity", {}).get("id_raw"))
        if nearby:
            env["nearby_sessions"] = nearby
    except Exception as e:
        logger.warning("check_in nearby sessions failed", exc_info=True)
        capture_signal_safe(kind="machine_error", summary=f"nearby sessions failed: {e}"[:200], source="checkin:nearby")
    try:
        env.update(_build_overview(result.get("anchor", {}).get("activity", {}).get("id_raw")))
    except Exception as e:
        logger.warning("check_in overview failed", exc_info=True)
        capture_signal_safe(kind="machine_error", summary=f"overview failed: {e}"[:200], source="checkin:overview")
