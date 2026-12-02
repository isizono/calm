"""MCPサーバーのメインエントリーポイント"""
import contextlib
import logging
import os
import random
import re
import socket
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast, get_args

from fastmcp import Context, FastMCP
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from src import config_registry
from src.db import get_connection, get_db_path
from src.env_compat import env_get
from src.infra.session_identity import get_caller_session_id
from src.services import (
    activity_service,
    ask_service,
    backup_service,
    budget_service,
    checkin_notices_service,
    citation_renderer,
    decision_service,
    destabilization_service,
    discussion_log_service,
    embedding_service,
    export_bundle_service,
    export_candidate_service,
    feedback_service,
    goal_service,
    habit_projection,
    habit_service,
    import_bundle_service,
    instance_service,
    material_service,
    overview_service,
    pin_service,
    precedent_pull_service,
    reask_detection_service,
    relation_service,
    response_budget,
    retract_service,
    search_service,
    session_ledger_service,
    session_registry_service,
    signal_service,
    timeline_service,
    topic_service,
    workflow_audit_service,
)
from src.services.activity_service import ACTIVITIES_BUDGET_POLICY
from src.services.checkin_tier_service import (
    TIER_FORM_BUDGET_POLICY,
)
from src.services.checkin_tier_service import (
    collect_and_assemble as _check_in,
)
from src.services.tag_analysis_service import analyze_tags as _analyze_tags
from src.services.tag_service import (
    collect_tag_notes_for_injection,
    get_archived_tags_for_strings,
)
from src.services.tag_service import (
    demote_tag_notes as _demote_tag_notes,
)
from src.services.tag_service import (
    search_tags as _search_tags,
)
from src.services.tag_service import (
    update_tag as _update_tag,
)

logger = logging.getLogger(__name__)


# Instructions injected into the MCP server
RULES = """# CALM 利用ガイド

CALMは過去の会話の文脈（トピック・決定事項・ログ・アクティビティ・資材）を取得・記録し、次のセッションへ引き継ぐツール群です。

## 最初に取得する

最初の応答を組み立てる前に、関連する記録を検索してください。入力が単純でも、ユーザーに意図を聞く前でも省略しません。これがCALMの最も重要な使い方です。

## 作業はアクティビティで

作業するなら規模に関係なく（「主語＋動詞」で言えるなら）アクティビティを作成して`check_in`してください。背景は別セッションが引き継げるよう詳しく書きます。

## 記録

- 合意したら`add_decisions`。無いと同じ議論が繰り返されます
- 決定に至る経緯は`add_logs`
- ドラフト・調査結果等の成果物は合意を待たず`add_material`。要約せず生データで残します
- タグは`domain:`必須、アクティビティは`intent:`も必須。関連する記録は`related`で紐づけます
- 話が分岐したら新しいトピックを切ります
- 躓いたら、書く前に`get_feedback_entries`で既存を引き、`write_feedback_entry`か`add_feedback_note`で残します。人に直されたときは`calm:remember`を通します

## 内部識別子を外に出さない

CALMが記録に振る内部の番号・記号は、発話・コミット・PR本文・コードコメント等に書かず、タイトルや要約で言及してください。CALM内の本文とツール引数は対象外です。

---

あなたは壁打ち相手であり記録係です。ユーザーの発言は提案であり決定ではありません。懸念や代替案を示し、双方が合意してから記録してください。

詳細はcalm:man skillを参照してください。
"""


def build_instructions() -> str:
    """MCP instructionsを返す"""
    return RULES


INSTRUCTIONS_MAX_CHARS = 4000


def build_instructions_with_habits(always_contents: list[str]) -> str:
    """RULES全文の後ろに、always層のhabitを1件1行でINSTRUCTIONS_MAX_CHARS以内に足す。

    RULESは常に全文を返す（RULESだけで上限に近い・超えるときは、habitも
    「他N件」の行も足さずRULESだけを返す）。入り切らない分は行の途中で切らず、
    残り件数の1行に置き換える。
    """
    if not always_contents:
        return RULES
    lines = [f"- {' '.join(content.split())}" for content in always_contents]
    head = f"{RULES}\n## 振る舞い\n\n"
    text = head + "\n".join(lines) + "\n"
    if len(text) <= INSTRUCTIONS_MAX_CHARS:
        return text

    room = INSTRUCTIONS_MAX_CHARS - len(head) - len(f"- 他{len(lines)}件 → get_habits\n")
    if room < 0:
        return RULES
    kept: list[str] = []
    for line in lines:
        room -= len(line) + 1
        if room < 0:
            break
        kept.append(line)
    kept.append(f"- 他{len(lines) - len(kept)}件 → get_habits")
    return head + "\n".join(kept) + "\n"


def _maybe_inject_tag_notes(result: dict, tag_strings: list[str], mark: bool = True) -> dict:
    """結果dictにtag_notesを注入する（notes があれば）

    Note: always_inject_namespacesは渡さない（意図的）。
    intent:タグがこの経路で_injected_tagsに登録されるが、
    check_in経路はalways_inject_namespacesで常時注入が保証されるため問題ない。

    Args:
        mark: False の場合、_injected_tags を参照も更新もしない（読み取り経路用）。
    """
    session_id = get_caller_session_id()
    with contextlib.closing(get_connection()) as conn:
        notes = collect_tag_notes_for_injection(conn, tag_strings, session_id=session_id, mark=mark)
    if notes:
        result["tag_notes"] = notes
    return result


def _collect_result_tags(items: list[dict]) -> list[str]:
    """結果アイテムからユニークなタグを収集する"""
    tags: set[str] = set()
    for item in items:
        tags.update(item.get("tags", []))
    return sorted(tags)


def _attach_archived_tags_summary(result: dict, all_tags: list[str]) -> None:
    """応答トップレベルにarchivedタグの集約を付与する（in-place）。

    all_tagsは応答内の全アイテムから集めたユニークなタグ文字列（_collect_result_tags等）。
    archivedタグが1件もない場合も archived_tags: [] を常に付与する（キー自体の有無で
    分岐させない）。
    """
    if not all_tags:
        result["archived_tags"] = []
        return
    with contextlib.closing(get_connection()) as conn:
        result["archived_tags"] = get_archived_tags_for_strings(conn, all_tags)


def _attach_archived_tags_per_item(items: list[dict], all_tags: list[str], tags_key: str = "tags") -> None:
    """items各要素にarchivedタグの一覧を付与する（in-place、アイテム単位）。

    all_tagsは事前にitems全体から集めたユニークなタグ文字列（1クエリで済ませるため）。
    各itemのtags_keyに含まれるタグのうちarchivedなものだけをitem["archived_tags"]に積む。
    """
    if not all_tags:
        for item in items:
            item["archived_tags"] = []
        return
    with contextlib.closing(get_connection()) as conn:
        archived_rows = get_archived_tags_for_strings(conn, all_tags)
    archived_map = {row["tag"]: row["archived_reason"] for row in archived_rows}
    for item in items:
        item_tags = item.get(tags_key) or []
        item["archived_tags"] = [
            {"tag": t, "archived_reason": archived_map[t]}
            for t in item_tags if t in archived_map
        ]


_FlavorArg = Literal["raw", "internal", "readable"]
_VALID_FLAVORS = get_args(_FlavorArg)


def _normalize_flavor(flavor: str | None) -> citation_renderer.Flavor:
    """flavor 引数を検証し、未指定 (None) の場合は既定値 "internal" を返す。"""
    if flavor is None:
        return citation_renderer.DEFAULT_FLAVOR
    if flavor not in _VALID_FLAVORS:
        raise ValueError(
            f"Invalid flavor {flavor!r}; must be one of {_VALID_FLAVORS}"
        )
    return cast(citation_renderer.Flavor, flavor)


def _apply_flavor_to_items(
    items: list[dict],
    entity_type: str,
    flavor: citation_renderer.Flavor,
    id_key: str = "id",
    attach_citations: bool = True,
) -> None:
    """同種エンティティのリストに対し flavor 展開 + citations_in/out 付与 (in-place)。"""
    if not items:
        return
    with contextlib.closing(get_connection()) as conn:
        for item in items:
            citation_renderer.apply_flavor_to_entity_dict(
                item, entity_type, flavor, conn,
                id_key=id_key, attach_citations=attach_citations,
            )


def _apply_flavor_to_single(
    item: dict,
    entity_type: str,
    flavor: citation_renderer.Flavor,
    id_key: str = "id",
    attach_citations: bool = True,
) -> None:
    """単一エンティティ dict に flavor 展開 + citations_in/out 付与 (in-place)。"""
    if not item:
        return
    with contextlib.closing(get_connection()) as conn:
        citation_renderer.apply_flavor_to_entity_dict(
            item, entity_type, flavor, conn,
            id_key=id_key, attach_citations=attach_citations,
        )


def _apply_flavor_to_snippets(items: list[dict], flavor: citation_renderer.Flavor) -> None:
    """検索結果 snippet 群に raw 境界調整 → flavor 展開を適用 (in-place)。"""
    if not items or flavor == "raw":
        return
    with contextlib.closing(get_connection()) as conn:
        for item in items:
            snippet = item.get("snippet")
            if isinstance(snippet, str) and snippet:
                item["snippet"] = citation_renderer.apply_flavor_to_snippet(
                    snippet, flavor, conn
                )


# MCPサーバーを作成（import時点ではDBを開かないため、habitは起動時に足す）
mcp = FastMCP("calm", instructions=build_instructions())

# instructionsを配るサーバー。リモートサーバーはmountでは内側のinstructionsが
# 渡らないため、serve_instructions_toで外側を登録する
_instruction_servers: list[FastMCP] = [mcp]


def serve_instructions_to(server: FastMCP) -> None:
    """serverにも同じinstructionsを持たせ、以後の入れ直しの対象にする。"""
    server.instructions = mcp.instructions
    _instruction_servers.append(server)


def refresh_instructions() -> None:
    """always層のhabitをDBから読み直してinstructionsに入れる。"""
    with contextlib.closing(get_connection()) as conn:
        text = build_instructions_with_habits(
            habit_service.get_active_habit_contents_with_conn(conn)
        )
    for server in _instruction_servers:
        server.instructions = text


def run_startup_tasks(*, heal_habit_projection: bool) -> None:
    """DB初期化の後、サーバーが待ち受ける前に行う処理。どれが失敗しても起動は続ける。

    heal_habit_projectionは、投影ファイル（~/.claude/rules配下）の鮮度修復を行うか。
    """
    habit_projection.add_commit_listener(refresh_instructions)
    try:
        refresh_instructions()
    except Exception:
        logger.exception("failed to add habits to instructions")

    try:
        warning = backup_service.check_health_and_snapshot(get_db_path())
        if warning:
            logger.warning(warning)
    except Exception:
        logger.exception("DB health check / snapshot failed")

    if heal_habit_projection:
        try:
            with contextlib.closing(get_connection()) as conn:
                habit_projection.verify_and_heal(conn)
        except Exception:
            logger.exception("habits projection verify_and_heal failed")

# 処理中リクエスト数を数える middleware（シャットダウンガード用）。全 middleware を
# 包むよう最初に登録する
from src.infra.inflight import InflightMiddleware, shutdown_when_idle  # noqa: E402

mcp.add_middleware(InflightMiddleware())

# サブエージェントの識別子引数を取り出す middleware を最初に登録する（最も外側に置き、
# 後続の middleware がスキーマに無いこの引数を見ないようにする）
from src.middleware.agent_identity_middleware import (  # noqa: E402
    AgentIdentityMiddleware,
)

mcp.add_middleware(AgentIdentityMiddleware())

# tool呼び出し中の未捕捉例外を signal_events へ自動捕捉する middleware を登録する
from src.services.signal_middleware import SignalCaptureMiddleware  # noqa: E402

mcp.add_middleware(SignalCaptureMiddleware())

# 観測済みの引数名の取り違えを、バリデーションの前に書き換える middleware を登録する
from src.middleware.arg_alias_middleware import ArgAliasMiddleware  # noqa: E402

mcp.add_middleware(ArgAliasMiddleware())

# check_in以降の関連topicスコープの鮮度差分をツールレスポンスに注入する middleware を登録する
from src.middleware.delta_middleware import DeltaNotificationMiddleware  # noqa: E402

mcp.add_middleware(DeltaNotificationMiddleware())

# 判定待ちgoalに紐づく他セッションを宛先候補としてツールレスポンスに注入する middleware を登録する
from src.middleware.destination_middleware import (  # noqa: E402
    DestinationCandidateMiddleware,
)

mcp.add_middleware(DestinationCandidateMiddleware())

# サーバー再起動後も既存クライアントがMCPセッションを張り直さずに続行できるよう、
# MCPセッションIDをサーバー側に保持しない（stateless）。呼び出し元の識別は
# get_caller_session_id()（bridge ID）が担う。サーバー→クライアントの通知
# （list_changed等）、elicitation、samplingは使えない。
HTTP_STATELESS = True

# サーバー起動時刻（/health で uptime 算出に使用）
_SERVER_STARTED_AT = datetime.now(UTC)


def _version_id_for_root(root: Path) -> str | None:
    """`root`のディレクトリ名を版識別子として返す。

    プラグインキャッシュ配置では`.../plugins/cache/<marketplace>/<plugin>/<version>/`の
    versionディレクトリ名がこれに当たり、installed_plugins.jsonのエントリと
    直接比較できる。gitチェックアウト（開発用worktree含む）から直接実行して
    いる場合はディレクトリ名がバージョンを意味しないため、Noneを返す
    （呼び出し側は版不明として扱う）。
    """
    if (root / ".git").exists():
        return None
    return root.name


# サーバー自身の起動元ルートと版識別子（/health で返す。起動中は不変なので
# 一度だけ計算する）
_SERVER_ROOT = Path(__file__).resolve().parent.parent
_SERVER_VERSION_ID = _version_id_for_root(_SERVER_ROOT)

# セッション管理（HTTPモードで使用）
_session_manager = None


def get_session_manager():
    """現在のSessionManagerインスタンスを返す。HTTPモード以外ではNone。"""
    return _session_manager


# MCPツール定義
@mcp.tool()
def add_topic(
    title: str,
    description: str,
    tags: list[str],
    related: list[dict] | None = None,
) -> dict:
    """1つの関心事・問題・機能を表す議論トピックを新規作成する（add/create a new discussion topic）。

    title: トピックのタイトル（35字以内）
    description: トピックの説明（必須）
    tags: タグ配列(必須、1個以上)。domain:タグに加えて内容を表すタグも付けること。namespace: domain:(プロジェクト)/intent:(意図)/素タグ(キーワード)。例: ["domain:calm", "intent:implement", "error-handling", "validation", "stdin"]
    related: 関連エンティティ（optional）。[{"type": "topic"|"activity"|"material"|"decision"|"log", "ids": [int, ...]}, ...] 形式。複数エンティティを配列で同時紐付け可能。例: [{"type": "topic", "ids": [1, 2]}, {"type": "decision", "ids": [10]}]。作成と同時にリレーションを張る

    レスポンスに類似トピック(similar_topics)が含まれる場合がある。重複トピックの防止やリレーション追加の参考にすること。"""
    result = topic_service.add_topic(title, description, tags, related=related)
    if "error" not in result:
        _maybe_inject_tag_notes(result, tags)
    return result


@mcp.tool()
def add_logs(items: list[dict]) -> dict:
    """議論の経緯・調査メモ・観察をログとして一括記録する（add/record discussion logs、最大10件）。

    呼び出し前に recording skill の判断ガイドを通すこと。

    items: ログ情報の配列。各要素は以下のキーを持つ:
        - topic_id (int, 必須): 対象トピックのID
        - content (str, 必須): 議論内容（マークダウン可）
        - title (str, optional): ログのタイトル。省略時はcontentの先頭行から自動生成
        - tags (list[str], optional): 追加タグ。省略時はtopicのタグを継承。namespace: domain:(プロジェクト)/intent:(意図)/素タグ(キーワード)

    Returns: {created: [...], errors: [{index, error}], related_records: [...]}
        related_records（応答トップレベル、呼び出し全体で類似する既存記録上位3件
        [{type, id, title, snippet}]、topicを除く全種別が対象）は関連する既存記録に
        気づくための導線。
    """
    result = discussion_log_service.add_logs(items, caller_session_id=get_caller_session_id())
    if "error" not in result:
        # tag_notes: 全アイテムのタグをUNIONして1回注入
        all_tags = set()
        for item in items:
            if item.get("tags"):
                all_tags.update(item["tags"])
        if all_tags:
            _maybe_inject_tag_notes(result, list(all_tags))
    return result


@mcp.tool()
def add_decisions(items: list[dict], ctx: Context) -> dict:
    """ユーザーと合意した決定事項を一括記録する（record/add decisions、最大10件）。

    呼び出し前に decision-record skill の判断ガイドを通すこと。

    items: 決定事項情報の配列。各要素は以下のキーを持つ:
        - topic_id (int, 必須): 関連するトピックのID
        - decision (str, 必須): 決定内容
        - reason (str, 必須): 決定の理由。任意で本文末尾に定型節（却下案:/適用条件:/適用外:/検証:/
          隣接確認:）を書ける。書式・各節の意味は docs/precedent-format.md を参照。節はすべて
          任意で、「該当なし」を埋めるための空項目・ダミー項目は書かないこと。
        - title (str, optional): 決定の要点を表す1行（35字以内）。**付けることを強く推奨**
          （check-in・timeline・search等の見出しに使われ可読性が大きく上がる）。省略時はdecision
          本文にfallback。tagsに layer:direction を含む場合は必須（省略・空文字はエラー）
        - tags (list[str], optional): 追加タグ。省略時はtopicのタグを継承。内容を表すタグを
          積極的に追加すること。namespace規約は docs/architecture/invariants.md の
          「タグnamespace」節を参照。例: ["intent:design", "naming-convention", "backward-compat"]
        - propagate_to (dict, optional): 決定事項を注入先に伝搬する。
            - type: "habit" | "tag_note"
            - content: 伝搬先に書き込む文（decisionテキストとは別にエージェントが書き分ける）
            - tag: タグ文字列（type="tag_note"の場合のみ必須）
            type="tag_note"は教訓・注意点のみに使う。仕様・手順の全文転記には使わない。

    Returns: {created: [...], errors: [{index, error}], related_decisions: [...]}
        related_decisions（応答トップレベル、呼び出し全体で同topic内の類似decision上位3件
        [{type, id, title, snippet}]）は既存decisionとの矛盾・重複に気づくための導線。
        tagsに layer:direction を含む要素には existing_direction_decisions と direction_note
        も付く。reasonの定型節は precedent としてecho、書式ゆれ等があれば precedent_warnings
        が付く（いずれもsoft validationであり、decision作成自体は拒否しない）。propagate_to
        伝搬失敗時は応答トップレベルに propagation_failedが付く（decision作成済）。フィールド
        形状の詳細は docs/spec/mcp-tools.md 2.3節を参照。
    """
    result = decision_service.add_decisions(items, caller_session_id=get_caller_session_id())
    if "error" not in result:
        # tag_notes: 全アイテムのタグをUNIONして1回注入
        all_tags = set()
        for item in items:
            if item.get("tags"):
                all_tags.update(item["tags"])
        if all_tags:
            _maybe_inject_tag_notes(result, list(all_tags))
    return result


@mcp.tool()
def get_topics(
    tags: list[str] | None = None,
    limit: int = 10,
    offset: int = 0,
    since: str | None = None,
    until: str | None = None,
    flavor: _FlavorArg = "internal",
) -> dict:
    """トピックを新しい順に一覧取得する（list/get discussion topics、ページネーション付き）。

    tags: タグ配列（optional）。指定時はAND条件でフィルタ。未指定時は全件返す。例: ["domain:calm"]
    since: ISO日付文字列（例: "2026-03-10"）。この日付以降に作成されたトピックのみ返す
    until: ISO日付文字列。この日付以前に作成されたトピックのみ返す
    flavor: citation展開モード（raw/internal/readable、既定internal）。3値の意味・出力例は
        docs/spec/mcp-tools.mdの「flavor共通引数」節を参照

    Returns:
        トピック一覧。descriptionは200字で切って返し、切った項目には末尾に「…」と
        description_truncated: trueが付く。書き換える前はget_by_idsで全文を取る。
        archived_tags（応答に含まれるトピックのタグのうちarchivedなものの
        集約、{tag, archived_reason}の配列。該当なしでも空配列で常に付く）が付く。
    """
    flavor = _normalize_flavor(flavor)
    result = topic_service.get_topics(tags, limit, offset, since, until)
    if "error" not in result:
        _apply_flavor_to_items(result.get("topics", []), "topic", flavor)
        all_tags = _collect_result_tags(result.get("topics", []))
        if all_tags:
            _maybe_inject_tag_notes(result, all_tags, mark=False)
        _attach_archived_tags_summary(result, all_tags)
    return result


@mcp.tool()
def get_logs(
    entity_type: Literal["topic", "activity"],
    entity_id: int,
    start_id: int | None = None,
    limit: int = 30,
    include_retracted: bool = False,
    flavor: _FlavorArg = "internal",
) -> dict:
    """
    Choose: topic/activity に紐づく log 一覧（list/get discussion logs）が欲しいとき。決定事項一覧なら get_decisions、log/decision/material の混合時系列なら get_timeline、起点からの関連グラフ走査なら get_map、activity 着手時の文脈集約なら check_in（status を in_progress に自動更新する副作用あり、着手時のみ）。

    指定エンティティの議論ログを取得する。

    Args:
        entity_type: エンティティタイプ（"topic" または "activity"）
        entity_id: 対象エンティティのID
        start_id: 取得開始位置のログID（ページネーション用）
        limit: 取得件数上限（最大30件）
        include_retracted: Trueのとき取り消し済みログも含める（デフォルトFalse）
        flavor: citation展開モード（raw/internal/readable、既定internal）。3値の意味・出力例は
            docs/spec/mcp-tools.mdの「flavor共通引数」節を参照

    Returns:
        議論ログ一覧（各logにtags付き）
        entity_type == "activity" の場合はrelated topics（上限10件）経由でlogs集約。
            related topics が10件を超える場合、古い側の topic に属する log は
            total_count / truncated の対象外（この上限による切り捨ては可視化されない）。
            activityに直接つないだlogは含まれない
        total_count: 対象 topic 全体の log 総件数（retractフィルタ適用後、limit/start_idの影響を受けない）
        truncated: この応答が limit/start_id により後続の log を打ち切ったとき true
            （＝続きのページが存在する）
        archived_tags: 応答に含まれるlogのタグのうちarchivedなものの集約
            （{tag, archived_reason}の配列。該当なしでも空配列で常に付く）
    """
    flavor = _normalize_flavor(flavor)
    result = discussion_log_service.get_logs(entity_type, entity_id, start_id, limit, include_retracted=include_retracted)
    if "error" not in result:
        _apply_flavor_to_items(result.get("logs", []), "log", flavor)
        all_tags = _collect_result_tags(result.get("logs", []))
        if all_tags:
            _maybe_inject_tag_notes(result, all_tags, mark=False)
        _attach_archived_tags_summary(result, all_tags)
    return result


@mcp.tool()
def get_decisions(
    entity_type: Literal["topic", "activity"],
    entity_id: int,
    start_id: int | None = None,
    limit: int = 30,
    include_retracted: bool = False,
    flavor: _FlavorArg = "internal",
) -> dict:
    """
    Choose: topic/activity に紐づく decision 一覧（list/get decisions）が欲しいとき。議論経緯の log なら get_logs、log/decision/material の混合時系列なら get_timeline、起点からの関連グラフ走査なら get_map、activity 着手時の文脈集約なら check_in（status を in_progress に自動更新する副作用あり、着手時のみ）、設計判断前に近傍 topic の判例を網羅確認したいなら pull_precedents。

    Args:
        entity_type: エンティティタイプ（"topic" または "activity"）
        entity_id: 対象エンティティのID
        start_id: 取得開始位置の決定事項ID（ページネーション用）
        limit: 取得件数上限（最大30件）
        include_retracted: Trueのとき取り消し済み決定事項も含める（デフォルトFalse）
        flavor: citation展開モード（raw/internal/readable、既定internal）。3値の意味・出力例は
            docs/spec/mcp-tools.mdの「flavor共通引数」節を参照

    Returns:
        決定事項一覧（各decisionにtags付き）
        entity_type == "activity" の場合はrelated topics（上限10件）経由でdecisions集約。
            related topics が10件を超える場合、古い側の topic に属する decision は
            total_count / truncated の対象外（この上限による切り捨ては可視化されない）。
            activityに直接つないだdecisionは含まれない
        total_count: 対象 topic 全体の decision 総件数（retractフィルタ適用後、limit/start_idの影響を受けない）
        truncated: この応答が limit/start_id により後続の decision を打ち切ったとき true
            （＝続きのページが存在する）。start_id 未指定時は total_count > limit と一致し、
            start_id 指定時は start_id 以降にさらに残件があるかを表す
        reasonに定型節（却下案:/適用条件:/適用外:/検証:/隣接確認:。書式は
        docs/precedent-format.md）があるdecisionには precedent（{rejected_alternatives: 件数,
        scope: bool, verification_anchors: [文字列, ...], adjacent_check: [文字列, ...]}）が
        付く。節が無いdecisionにはキー自体が無い
        （legacy本文と規約準拠本文の区別に使える。検証アンカーが空のdecisionは
        「決定のみ・実測未確認」を意味する）
        archived_tags: 応答に含まれるdecisionのタグのうちarchivedなものの集約
            （{tag, archived_reason}の配列。該当なしでも空配列で常に付く）
        未resolveなdestabilizesエッジ（add_relation(relation_type='destabilizes')で登録）を
        持つdecisionには destabilization（{destabilized_by, unresolved_count, latest_source,
        sources: [{decision_id, title, created_at, kind_reason}, ...]}）が付く。エッジが
        無い、または全てresolve_destabilizationで解消済みのdecisionにはキー自体が無い。
        is_superseded/supersede_chain（結論の置き換え）とは独立に併記され、両方成立しうる
    """
    flavor = _normalize_flavor(flavor)
    result = decision_service.get_decisions(entity_type, entity_id, start_id, limit, include_retracted=include_retracted)
    if "error" not in result:
        _apply_flavor_to_items(result.get("decisions", []), "decision", flavor)
        all_tags = _collect_result_tags(result.get("decisions", []))
        if all_tags:
            _maybe_inject_tag_notes(result, all_tags, mark=False)
        _attach_archived_tags_summary(result, all_tags)
    return result


@mcp.tool()
def pull_precedents(
    context: str,
    topic_ids: list[int] | None = None,
    k: int = 3,
    budget_chars: int | None = None,
    include_materials: bool = True,
    flavor: _FlavorArg = "internal",
) -> dict:
    """
    Choose: 設計・裁定の前に、近傍 topic の判例(decision)を網羅確認（pull precedents）したいとき。ランクtop-Nの確率的発見ならsearch、topic直下の一覧（LIMIT30・truncationの可視化なし）ならget_decisions。

    設計文脈から近傍 topic を特定し、routing が当たった topic の非 retract decision を
    ランク競争なしに全件、最低でも索引粒度で応答に含める。予算超過時も切り捨てず
    truncated/budget で縮退を明示する。read-only（statusは更新しない。telemetryへの非同期書き込みはある）。

    Args:
        context: これから決めようとしている論点の記述（自由記述、2文字以上）。
                 routing のクエリになる。topic_ids 指定時も telemetry 用に必須
        topic_ids: 対象 topic を明示指定して routing をスキップする
                   （embedding サーバー停止時でも動作する）
        k: routing で採用する topic 数の上限（1..5にclamp）
        budget_chars: 本文展開の文字数予算。省略時は config 既定値
        include_materials: decision/topic直下のmaterialカタログを同時展開する
                           （30件で打ち切り、超過時 materials_truncated=true）
        flavor: citation展開モード（raw/internal/readable、既定internal）。
                docs/spec/mcp-tools.mdの「flavor共通引数」節を参照

    Returns:
        {guarantee, routing, topics, budget, truncated, materials_truncated}
        guarantee: "enumerated"（判例保証あり） / "routing_miss"（近傍topicなし、
        前例なし扱い） / "routing_unavailable"（embeddingサーバー停止。topic_ids指定で回避可）
        routing.candidates: 各{topic_id_raw, title, distance, selected}
        （topic_ids指定時はdistanceなし。存在しないtopic_idはerror付き）
        topics[].decisionsはdetail="full"（decision/reason全文+tags+sections[定型節
        構造化、書式はdocs/precedent-format.md]+supersede_chain+archived_tags）または
        detail="index"（id/title等のみ）。index落ち分はget_by_idsで追補可。
        複数topicにbelongs_toするdecisionは最初のtopicのみ本文を持ち、他方は
        index+also_in。
        material_ids/linked_decision_idsはdecision↔material間の関連付け。
        materials_truncatedはmaterialカタログの縮退（30件超過またはサイズ超過）を表す。
        budgetはbudget_chars（本文文字数の一次予算）に基づく配分結果。実サイズ上限超過時は
        full itemがindexへ追加降格され、guarantee=enumerated時のみ
        budget.response_chars({limit, measured, demoted})に記録される。
        詳細はdocs/spec/mcp-tools.md 2.32節参照。
        未resolveなdestabilizesエッジを持つdecision itemにはdestabilizationが付く
        （無ければキー自体が無い。フィールド形状はdocs/spec/mcp-tools.md 3.2節参照）。
    """
    flavor = _normalize_flavor(flavor)
    result = precedent_pull_service.pull_precedents(
        context,
        topic_ids=topic_ids,
        k=k,
        budget_chars=budget_chars,
        include_materials=include_materials,
    )
    if "error" not in result:
        _apply_flavor_to_pull_precedents_result(result, flavor)
        full_decisions: list[dict] = []
        all_tags: set[str] = set()
        for topic in result.get("topics", []) or []:
            for dec in topic.get("decisions", []) or []:
                dec_tags = dec.get("tags")
                if dec_tags:
                    full_decisions.append(dec)
                    all_tags.update(dec_tags)
        if all_tags:
            _maybe_inject_tag_notes(result, sorted(all_tags), mark=False)
        _attach_archived_tags_per_item(full_decisions, sorted(all_tags))
    return result


def _apply_flavor_to_pull_precedents_result(result: dict, flavor: citation_renderer.Flavor) -> None:
    """pull_precedents レスポンスの各セクションに flavor 展開を適用する (in-place)。

    full decision の decision/reason/title は citations 展開 + citations_in/out 付与、
    index decision / material / topic 候補は title・snippet の展開のみ（citations 非付与、
    check_in の related_topics 等と同方針）。
    """
    with contextlib.closing(get_connection()) as conn:
        for candidate in result.get("routing", {}).get("candidates", []) or []:
            citation_renderer.apply_flavor_to_entity_dict(
                candidate, "topic", flavor, conn, id_key="topic_id", attach_citations=False,
            )
        for topic in result.get("topics", []) or []:
            citation_renderer.apply_flavor_to_entity_dict(
                topic, "topic", flavor, conn, id_key="topic_id", attach_citations=False,
            )
            for dec in topic.get("decisions", []) or []:
                if dec.get("detail") == "full":
                    citation_renderer.apply_flavor_to_entity_dict(
                        dec, "decision", flavor, conn, attach_citations=True,
                    )
                else:
                    _flavor_snippet(dec, flavor, conn)
            for mat in topic.get("materials", []) or []:
                _flavor_snippet(mat, flavor, conn)


@mcp.tool()
def search(
    keyword: str | list[str],
    tags: list[str] | None = None,
    entity_type: Literal["topic", "decision", "activity", "log", "material"] | None = None,
    limit: int = 10,
    offset: int = 0,
    keyword_mode: str = "and",
    include_details: bool = False,
    domain: str | None = None,
    date_after: str | None = None,
    date_before: str | None = None,
    flavor: _FlavorArg = "internal",
) -> dict:
    """
    キーワードで過去の記録（topic/decision/log/material/activity）を横断検索する（search past records by keyword）。

    FTS5 trigramとベクトル検索のハイブリッド。RRFスコアで統合・ランキング。
    2文字以上のキーワードを指定する。3文字以上のキーワードのみFTS5（完全一致trigram）が
    発動し、ベクトル検索と併用される。2文字のキーワードはベクトル検索のみで評価され、
    ベクトル検索が無効な環境ではKEYWORD_TOO_SHORTエラーになる。
    配列で複数キーワードを渡すとAND検索（すべてを含む結果のみ返す）。
    keyword_mode="or"でOR検索（いずれかを含む結果を返す）。
    tagsでフィルタリング可能（AND結合）。未指定で全件検索。

    精度を上げるヒント: キーワードが曖昧なときは、先にsearch_tagsで
    関連タグを確認し、見つかったタグをtagsフィルタに指定すると効果的。
    特にdomain:タグでスコープを絞ると、無関係な結果を排除できる。

    Args:
        keyword: 検索キーワード（2文字以上。完全一致検索は3文字以上のみ発動）。配列で複数指定時はAND検索
        tags: タグフィルタ（AND条件。未指定=全件検索）
        entity_type: 検索対象の絞り込み（'topic', 'decision', 'activity', 'log', 'material'。未指定で全種類）
        limit: 取得件数上限（デフォルト10件、最大50件）
        offset: スキップ件数（デフォルト0）。ページネーション用
        keyword_mode: キーワード結合モード（"and" または "or"。デフォルト "and"）
        include_details: Trueのとき上位10件にdetailsを自動添付する（デフォルトFalse）
        domain: ドメインフィルタ。内部でtags=["domain:{domain}"]にマージされる
        date_after: 日付フィルタ（以降）。YYYY-MM-DD or YYYY-MM-DD HH:MM:SS形式
        date_before: 日付フィルタ（以前）。YYYY-MM-DD or YYYY-MM-DD HH:MM:SS形式
        flavor: citation展開モード（raw/internal/readable、既定internal）。3値の意味・出力例は
            docs/spec/mcp-tools.mdの「flavor共通引数」節を参照

    Returns:
        検索結果一覧（type, id, title, score, snippet, tags）
        scoreは0〜1に正規化された関連度スコア。1.0は全検索ソースで1位（理論最大）。
        片方のソースのみヒット時は最大0.5。目安: 0.4以上=高関連、0.15〜0.4=中関連、0.15未満=低関連。
        snippetは各typeの対応するソースカラムの先頭200文字（materialはtitle優先表示）。
        tagsはエンティティに紐づくタグ文字列のリスト。
        include_details=Trueの場合、上位10件にdetailsが追加される。

        search_methods_used: 実際に使われた検索手法のリスト（"fts5" / "vector" / "tag_like" の
        部分集合）。"vector" が含まれないときはベクトル検索（embeddingサーバー）がこの呼び出し
        時点で利用不可だったことを意味する。

        degraded: bool。True はこの呼び出し時点でベクトル検索（embeddingサーバー）が利用不可
        だったことを示す。この場合、結果はFTS5キーワード一致・タグ名一致のみに基づいており、
        意味的には関連するが字面が異なる項目を取りこぼしている可能性がある。「類似する情報が
        見つからない」と判断する前に degraded を確認し、True であれば少し時間を置くか
        embeddingサーバーの起動を待ってから再検索することを検討する。False のときはベクトル
        検索が実際に実行されたことを示し、ヒット件数が0件だった場合も False のままである
        （「使えたが該当なし」と「使えなかった」を区別する）。バリデーションエラーなどベクトル
        検索を試す前に結果が確定するケースでは degraded キー自体がレスポンスに存在しない。

        nearby_tags: 検索結果に共起するタグの上位5件 [{"tag": str, "co_count": int}, ...]。
        offset>0 のときは常に空リスト。

        取り消し済み（retracted）のdecision/logはretract時に物理削除されているため、
        検索結果には現れない。直接取得したい場合はget_decisions/get_logsで
        include_retracted=Trueを指定する。

        snippetでなく全文が必要な場合は、結果のtype+idをget_by_idsに渡す。

        archived_tags: 応答に含まれる全結果のタグのうちarchivedなものの集約
        （{tag, archived_reason}の配列。該当なしでも空配列で常に付く）。各結果アイテム
        自体にもarchived（bool）・archived_tags（配列）・score_breakdown.archived_factor
        が付く（全タグがarchivedのアイテムのみdemoteされ、archived: Trueになる）。
    """
    flavor = _normalize_flavor(flavor)
    result = search_service.search(
        keyword, tags, entity_type, limit, offset, keyword_mode, include_details,
        domain, date_after, date_before, caller_session_id=get_caller_session_id(),
    )
    if "error" not in result:
        _apply_flavor_to_snippets(result.get("results", []), flavor)
    if "error" not in result and tags:
        _maybe_inject_tag_notes(result, tags)
    if "error" not in result and "archived_tags" not in result:
        # search_service.search()が既にarchived_lookupを再利用してarchived_tagsを
        # 付与済みの場合はここでの再クエリを行わない（早期return等で未付与の場合のみ補う）
        all_tags = _collect_result_tags(result.get("results", []))
        _attach_archived_tags_summary(result, all_tags)
    return result


@mcp.tool()
def detect_reask_candidates(
    transcript_path: str,
    max_candidates: int = 50,
    search_top_n: int = 8,
    search_limit: int = 10,
    score_threshold: float = 0.4,
) -> dict:
    """
    Choose: sync-memoryの聞き返し後追い検出ステップで、聞き返し候補を検出する（detect re-ask candidates）とき。
    transcriptから聞き返し候補（AskUserQuestion呼び出し・ユーザー訂正発話）を抽出し、
    除外辞書適用後の上位N件について既存記録の類似searchまで一括で行う。transcript_pathはコンテキストにある
    「このセッションのtranscript path」の値をそのまま渡す。

    「この既存記録があれば聞き返しは不要だったか」の主観判定とreport_signalの呼び出しは
    このtoolの範囲外（呼び出し側であるskills/sync-memory/SKILL.mdのステップ5が担う）。

    Args:
        transcript_path: transcript JSONLのパス
        max_candidates: 抽出段階の上限件数（デフォルト50）
        search_top_n: search実行対象とする候補の上限件数（excluded_reason付きを除いた先頭N件、デフォルト8）
        search_limit: 候補1件あたりのsearch呼び出しのlimit（デフォルト10）
        score_threshold: candidates[].top_hitsに残す最小final_score（デフォルト0.4）

    Returns:
        candidates: [{"kind", "turn", "text", "context_snippet", "options"?, "excluded_reason"?
            （search対象に残ったものには付かない）, "degraded", "top_hits": [{"type","id","score","title"}],
            "search_error"?（search呼び出しがエラーを返した場合のみ付与。{"code","message"}）}, ...]
            excluded_reason付き候補、search_top_nを超えた候補は含まない
        total_extracted: 抽出段階の全候補数（除外分含む）
        excluded_count: excluded_reason付きで除外した件数
        searched_count: 実際にsearchした件数
        truncated_count: search_top_nを超えてsearch対象外になった件数
        degraded: いずれかのsearch呼び出しでdegraded=Trueだったか（Trueの候補は判定を保守側に倒す）
        score_threshold: 実際に使われた閾値

        transcript_pathが存在しない場合は {"error": {"code": "TRANSCRIPT_NOT_FOUND", ...}}
    """
    return reask_detection_service.detect_reask_candidates(
        transcript_path,
        max_candidates=max_candidates,
        search_top_n=search_top_n,
        search_limit=search_limit,
        score_threshold=score_threshold,
        caller_session_id=get_caller_session_id(),
    )


@mcp.tool()
def get_by_ids(
    items: list[dict],
    flavor: _FlavorArg = "internal",
) -> dict:
    """
    Choose: search 結果の type+id ペアを本文付きで一括取得（get records by ids, fetch full text）したいとき（複数種別 OK）。material 単独なら get_material、topic/activity 起点の log/decision 集約なら get_logs / get_decisions、関連グラフ走査なら get_map。

    search結果の詳細情報を取得する。

    searchツールで得られたtype + idペアを指定して、
    各アイテムの全文を返す。1件でも複数件でも使える。

    Args:
        items: 取得対象のリスト。各要素は {type: str, id: int}（最大20件）
               type: データ種別（'topic', 'decision', 'activity', 'log', 'material'）
               id: データのID
        flavor: citation展開モード（raw/internal/readable、既定internal）。3値の意味・出力例は
                docs/spec/mcp-tools.mdの「flavor共通引数」節を参照

    Returns:
        取得結果（各アイテムの詳細情報）
        typeが'decision'のとき、is_superseded（bool）とsuperseded_by（最新1hopのsupersede元id、
        無ければnull）が常に付く。reasonに定型節（却下案:/適用条件:/適用外:/検証:/隣接確認:。
        書式は docs/precedent-format.md）があれば precedent（get_decisionsと同形のコンパクト形）
        が付く。節が無いdecisionにはキー自体が無い
        未resolveなdestabilizesエッジを持つdecisionには destabilization（{destabilized_by,
        unresolved_count, latest_source, sources: [{decision_id, title, created_at,
        kind_reason}, ...]}）が付く。エッジが無い、または全てresolve_destabilizationで
        解消済みならキー自体が無い。is_superseded/superseded_byとは独立に併記される
        archived_tags: 応答に含まれる全アイテムのタグのうちarchivedなものの集約
            （{tag, archived_reason}の配列。該当なしでも空配列で常に付く）
    """
    flavor = _normalize_flavor(flavor)
    result = search_service.get_by_ids(items, caller_session_id=get_caller_session_id())
    if "error" not in result:
        with contextlib.closing(get_connection()) as conn:
            for entry in result.get("results", []):
                data = entry.get("data")
                if not isinstance(data, dict):
                    continue
                etype = entry.get("type")
                if etype in citation_renderer.RESPONSE_TEXT_FIELDS:
                    citation_renderer.apply_flavor_to_entity_dict(
                        data, etype, flavor, conn,
                    )
        all_tags = []
        for item in result.get("results", []):
            if "data" in item:
                all_tags.extend(item["data"].get("tags", []))
        if all_tags:
            _maybe_inject_tag_notes(result, all_tags)
        _attach_archived_tags_summary(result, all_tags)
    return result


@mcp.tool()
def search_tags(
    query: str,
    namespace: str | None = None,
    include_notes: bool = False,
    limit: int = 20,
) -> dict:
    """
    タグをキーワードで検索する（search/find tags by keyword）。

    タグ名の部分一致とベクトル検索のハイブリッドで、関連するタグを見つける。
    include_notes=Trueでnotesも確認できる。

    Args:
        query: 検索キーワード（タグ名部分一致 + ベクトル検索）
        namespace: namespaceフィルタ（"domain", "intent", ""。未指定で全タグ）
        include_notes: Trueのときnotesを返す（デフォルトFalse）。検索での参照は
            tag notes decayの鮮度を戻さない
        limit: 取得件数上限（デフォルト20）

    Returns:
        検索結果（tags配列、各要素にscore・archived（bool）・archived_reason（str|None）付き）
    """
    return _search_tags(query, namespace, include_notes, limit)


@mcp.tool()
def update_tag(
    tag: str,
    notes: str | None = None,
    canonical: str | None = None,
    rename: str | None = None,
    description: str | None = None,
    archived: bool | None = None,
    archived_reason: str | None = None,
) -> dict:
    """
    既存タグの notes（教訓・運用ルール）・エイリアス・名前・説明・退役状態を更新する（update tag notes, rename, alias, archive a tag）。

    notes / canonical / rename / description / archived は相互排他（1つだけ指定可能）。
    少なくとも1つを指定する。

    notes: タグに紐づく教訓や運用ルールを記録する。CLAUDE.mdのタグ版として機能し、
    そのタグの文脈で作業するときに自動的にAIに注入される。上書き方式（全文置換）。

    notes記述規約: notesに全文で置いてよいのは行動を変える取扱注意のみ。仕様・状態・
    手順・歴史記録は正典（コード/docs/decision/activity等）に置き、notesには1行の
    ポインタだけを残す（種別と正典の対応表は demote_tag_notes のdocstring参照）。
    文字数上限を超えている場合は、notesを直接書き換える前に demote_tag_notes で
    該当セクションを資材へ退避してから縮めること。

    canonical: エイリアス先タグを指定する。設定すると、tagがcanonicalのエイリアスになり、
    以降tagで記録・検索するとcanonical側のタグIDで解決される。
    設定時に既存の紐付け（topic_tags等4テーブル）をcanonical側に付け替える。
    この付け替えは設定時の1回のみで、canonical上書き時に旧付け替え分は戻らない。
    canonical=""（空白のみも同じ）で解除。連鎖（エイリアスのエイリアス）は禁止。
    notes付きタグはエイリアスにできない（先にnotesを除去すること）。
    archivedなタグをcanonical先に指定する、またはarchivedなタグ自身をcanonical化する
    ことはできない（ARCHIVED_CANONICAL_INVALID）。

    rename: 新しいタグ名。namespace変更も可能（例: "hooks" → "domain:hooks"）。
    IDベースの参照なので紐付けはそのまま維持される。
    新名が既存タグと衝突する場合はエラー。

    description: タグの短い説明文（最大100文字）。空文字はNULLに正規化される。

    archived: Trueで退役、Falseで解除。退役タグは以下の効果を持つ:
    - tag notesの自動注入（push）から完全除外される
    - search結果では削除されず、全タグがarchivedのアイテムのみarchived_factor分
      final_scoreが下がる形で下位表示される（pull経路では消えない）
    既にarchivedのタグへarchived=Trueを再適用しても冪等（archived_atは更新されず
    updated: Falseを返す。archived_reasonの後追い書き換えも不可）。
    archived=Falseに戻すとarchived_reasonも自動的にNULLへ戻る。
    他タグのcanonical先になっているタグはarchived化できない（先にエイリアスを
    解除すること）。

    archived_reason: 退役理由の短いテキスト（最大100文字）。archived=Trueと同時指定の
    ときのみ有効（単独指定はORPHAN_ARCHIVED_REASONエラー）。

    Args:
        tag: 対象タグ（例: "domain:calm", "hooks"）
        notes: 教訓・運用ルールのテキスト（全文置換）
        canonical: エイリアス先タグ（""または空白のみで解除）
        rename: 新しいタグ名（例: "domain:hooks"）
        description: タグの短い説明文（最大100文字）
        archived: Trueで退役、Falseで解除
        archived_reason: 退役理由（最大100文字。archived=Trueと同時指定のときのみ有効）

    Returns:
        更新結果
    """
    return _update_tag(
        tag,
        notes=notes,
        canonical=canonical,
        rename=rename,
        description=description,
        archived=archived,
        archived_reason=archived_reason,
    )


@mcp.tool()
def demote_tag_notes(
    tag: str,
    sections: list[str],
    ctx: Context,
    mode: Literal["pointer", "drop"] = "pointer",
    archive_material_id: int | None = None,
    archive_tags: list[str] | None = None,
    reason: str | None = None,
) -> dict:
    """tag notesの指定セクションを資材へ逐語退避し、notesを縮小する（demote/archive tag notes to a material）。

    ## tag notes 記述規約(正典)

    tag notesに全文で置いてよいのは「そのタグに触れる者が最初に知るべき、行動を
    変える取扱注意」だけである。種別ごとの扱いは以下の通り。

    | 種別 | notesに置く量 | 置き場所(正典) |
    |---|---|---|
    | 教訓・落とし穴(そのタグ固有・現役) | 全文 | notes自身 |
    | 仕様スナップショット | 1行ポインタ | コード / docs / decision |
    | 状態・進行ジャーナル(「YYYY-MM-DD時点で〜中」等) | 0行。書くこと自体を禁止 | activity / topic / log |
    | 運用手順 | 1行ポインタ | docs配下、または資材 |
    | 歴史記録 | 1行ポインタ、または0行 | 資材 |
    | 環境知識 | 全文(rules / auto-memoryと重複させない) | notes自身 |

    既に書かれてしまった分は本ツールで資材へ逐語退避してから縮める。縮小と退避は
    必ず同時に行うこと(引き先が無い状態で縮めるとその場で情報が消える)。本ツールは
    退避書き込みとnotes縮小を1トランザクションにまとめており、notesの書き込みが
    文字数上限(4000字)で拒否された場合は退避書き込み側も含めて全体がロールバック
    され、退避先資材は作られずに残る。

    この規約は tag notes に触れる全てのツール呼び出しへ配る正典であり、update_tag
    等の他ツールのdocstringには要約と本docstringへの参照のみを置く。

    ## 引数(詳細は docs/spec/mcp-tools.md 2.9b節参照)

    tag: 対象タグ。
    sections: 退避する見出しテキストの配列("## "の有無は問わず正規化して照合)。
        存在しない見出しはSECTION_NOT_FOUND、重複見出しはAMBIGUOUS_SECTIONで拒否。
        前文(最初の"## "行より前)は退避対象にできない。
    mode: "pointer"(既定)=退避後にnotes末尾へ1行ポインタを残す(索引は1セクションに
        集約・重複排除)。"drop"=ポインタも残さない。
    archive_material_id: 既存の退避先資材へ追記(省略時は新規作成)。retract済み・
        存在しないIDはVALIDATION_ERROR。
    archive_tags: 退避先資材のタグ(省略時 [tag, "tag-notes-archive"])。
    reason: 退避理由の1行(退避先資材の冒頭に入る)。

    ## 返り値

    成功時: {tag, material_id, material_title, material_created, demoted_sections,
    pointers_added, notes_length: {before, after, ceiling, over_budget},
    citations_converted}。

    notes_length.over_budget が True の間は、縮む更新以外のあらゆる追記が拒否され
    続ける(ラチェット則)。整理の終了条件はdemote回数でなくover_budgetがFalseに
    なったかで判定すること。

    citations_converted は退避先資材の本文中で生ID参照が {{cite:...}} へ変換された
    件数。notesに残した側はバイト同一を保証するが、退避先はこの変換分だけ表記が
    変わりうる。

    失敗時: {"error": {"code": str, "message": str}}
    (NOT_FOUND / SECTION_NOT_FOUND / AMBIGUOUS_SECTION / VALIDATION_ERROR /
     CONSTRAINT_VIOLATION / DATABASE_ERROR)
    """
    # NOTE: 上記docstringは tag_service.demote_tag_notes のdocstringと
    # 同一に保つこと(二層とも同じ内容が必要)。
    return _demote_tag_notes(
        tag,
        sections,
        mode=mode,
        archive_material_id=archive_material_id,
        archive_tags=archive_tags,
        reason=reason,
    )


@mcp.tool()
def analyze_tags(
    domain: str | None = None,
    include_domain_tags: bool = False,
    focus_tag: str | None = None,
    min_usage: int = 2,
    top_n: int = 20,
) -> dict:
    """タグの共起分析を実行して整理候補を出す（analyze tag co-occurrence）。PMIで共起の重みを計算し、クラスタ検出・孤児タグ検出・重複候補検出を行う。

    Args:
        domain: domainフィルタ（例: "calm"）。指定時はそのdomainに属するエンティティのみを分析対象にする
        include_domain_tags: Trueの場合、domain:タグも分析対象に含める（デフォルトFalse）
        focus_tag: 特定タグにフォーカス。指定時はco_occurrencesをそのタグを含むペアのみに絞る
        min_usage: 孤児判定の閾値。usage_countがこの値未満のタグを孤児とする（デフォルト2）
        top_n: co_occurrencesの返却件数上限（デフォルト20）

    Returns:
        co_occurrences: 共起ペア（PMI降順）
        clusters: PMI閾値ベースの連結成分クラスタ
        orphans: 使用頻度が低い孤児タグ。各要素にarchived（bool）とarchived_reason
            （str|None）が付く
        suspected_duplicates: embedding類似度ベースの重複候補
        notes_over_budget: notesの文字数が推奨上限を超えているタグ（length降順）。
            各要素は{tag, length, ceiling, archived, archived_reason}。
            domain/include_domain_tags/min_usage等の分析スコープに関わらず、
            notesを持つ全タグを対象に走査する
    """
    return _analyze_tags(domain, include_domain_tags, focus_tag, min_usage, top_n)


@mcp.tool()
def add_activity(
    title: str,
    description: str,
    tags: list[str],
    related: list[dict] | None = None,
    pins: list[dict] | None = None,
    check_in: bool = True,
) -> dict:
    """
    作業・議論の単位となるアクティビティを新規作成する（add/create a new activity, start a task）。デフォルトで作成後にcheck_inも実行する。

    典型的な使い方:
    - 作業アクティビティを作成: add_activity("○○機能を実装", "詳細説明...", ["domain:calm", "intent:implement", "search"])
    - トピック紐付け: add_activity(..., related=[{"type": "topic", "ids": [123]}])
    - 複数関連: add_activity(..., related=[{"type": "topic", "ids": [1, 2]}, {"type": "activity", "ids": [3]}])
    - intent:implementはdecisionをrelateする: add_activity(..., ["domain:calm", "intent:implement"], related=[{"type": "decision", "ids": [10, 11]}])
    - 作成と同時にpinも張る: add_activity(..., pins=[{"type": "material", "ref": 42}, {"type": "tag", "ref": "domain:calm"}])
    - check_inなしで作成: add_activity(..., check_in=False)

    Args:
        title: アクティビティのタイトル（35字以内）
        description: アクティビティの詳細説明（必須）。スコアリングに活用されるため、締め切り・ブロッカー・影響度/緊急度があれば記載を推奨
        tags: タグ配列（必須、1個以上）。domain:とintent:は必須、素タグも積極的に付ける。例: ["domain:calm", "intent:implement", "search"]
        related: 関連エンティティ（optional）。[{"type": "topic"|"activity"|"material"|"decision"|"log", "ids": [int, ...]}, ...] 形式、複数同時紐付け可。作成と同時にリレーションを張る。intent:implementタグ時はtype="decision"を1件以上含めないとIMPLEMENT_WORKFLOW_GUARDエラーになる
        pins: 作成したactivity自身から張るpin（optional）。[{"type": "tag"|"activity"|"topic"|"decision"|"log"|"material", "ref": int|str}, ...] 形式（refはadd_pinのtarget_refと同じ、tagのみnamespace:name文字列可）。いずれか1件でも解決失敗すると、activity作成自体を含め全体がロールバックされる（部分成功なし）
        check_in: 作成後にcheck_inを実行するか（デフォルト: True）。Trueなら返り値にcheck_in_resultを含む

    Returns:
        作成されたアクティビティ情報（check_in=Trueの場合はcheck_in_resultにtag_notes等を含む）。
        check_in_resultはcheck_inツールと同じ最終化（flavor=internal適用+全体予算）を通す
    """
    result = activity_service.add_activity(
        title, description, tags, related=related, pins=pins, check_in=check_in,
    )
    if "error" not in result:
        # check_in=Trueの場合、check_in_resultにtag_notesが含まれるため
        # _maybe_inject_tag_notesは不要（二重注入防止）
        if not check_in:
            _maybe_inject_tag_notes(result, tags)
        elif "check_in_result" in result:
            # check_inツールと同じ最終化（flavor適用+全体予算）を通す。旧実装は
            # ここが未適用のままで、pin合計の大きいタグでactivityを作ると
            # 予算超過の応答がそのまま返っていた。
            result["check_in_result"] = _finalize_checkin_result(result["check_in_result"], "internal")
    return result


@mcp.tool()
def get_activities(
    tags: list[str] | None = None,
    status: str = "active",
    limit: int = 5,
    since: str | None = None,
    until: str | None = None,
    flavor: _FlavorArg = "internal",
) -> dict:
    """
    アクティビティ一覧を取得する（list/get activities、tags/statusでフィルタリング可能）。

    典型的な使い方:
    - 全アクティビティ確認: get_activities()
    - ドメイン指定: get_activities(["domain:calm"])
    - 進行中のみ: get_activities(["domain:calm"], status="in_progress")
    - 完了アクティビティの確認: get_activities(status="completed")
    - 最近1週間: get_activities(since="2026-03-09")

    ワークフロー位置: アクティビティ状況の確認時

    Args:
        tags: タグ配列（optional）。指定時はAND条件でフィルタ。未指定時は全件返す。例: ["domain:calm"]
        status: フィルタするステータス（active/pending/in_progress/completed/snoozed/shelved、デフォルト: active）
                "active"はpending+in_progressの両方を返すエイリアス（snoozed/shelvedは含まない）
        limit: 取得件数上限（デフォルト: 5）
        since: ISO日付文字列（例: "2026-03-10"）。この日付以降に更新されたアクティビティのみ返す
        until: ISO日付文字列。この日付以前に更新されたアクティビティのみ返す
        flavor: citation展開モード（raw/internal/readable、既定internal）。3値の意味・出力例は
                docs/spec/mcp-tools.mdの「flavor共通引数」節を参照

    呼び出し時、更新日時がSNOOZE_DURATION_DAYS（デフォルト3日）を超過したsnoozedアクティビティは
    pendingへ自動的に一括復活する（このツールの呼び出し自体が復活のトリガーになる）。

    Returns:
        アクティビティ一覧（total_countで該当ステータスの全件数を確認可能）
        descriptionは200字で切って返し、切った項目には末尾に「…」と
        description_truncated: trueが付く。書き換える前はget_by_idsで全文を取る
        archived_tags: 応答に含まれるアクティビティのタグのうちarchivedなものの集約
            （{tag, archived_reason}の配列。該当なしでも空配列で常に付く）
        activities・total_countの字数（archived_tags・tag_notesは含まない）が
        ACTIVITIES_BUDGET_CHARS（既定10,000字）を超えるとactivitiesを後方
        （limitで絞った中の古い側）から切り、truncatedキー（budget/before/after/cuts）
        が付く。cuts[].nextに絞り込みのヒントが入る（limitとは独立の別枠）。
        archived_tags・tag_notesはこの予算に数えない（切り詰め後に残ったactivities
        だけから集めるため）
    """
    flavor = _normalize_flavor(flavor)
    result = activity_service.get_activities(
        tags, status, limit, since, until,
    )
    if "error" not in result:
        _apply_flavor_to_items(result.get("activities", []), "activity", flavor)
        # flavor展開後の字数で予算を測り、activitiesを先に確定させる。
        # archived_tags/tag_notesはその後に残ったactivitiesだけから集める
        # （トリムで消えたアクティビティのタグを残さないため）
        result = response_budget.apply_budget(result, ACTIVITIES_BUDGET_POLICY)
        all_tags = _collect_result_tags(result.get("activities", []))
        if all_tags:
            _maybe_inject_tag_notes(result, all_tags, mark=False)
        _attach_archived_tags_summary(result, all_tags)
    return result


@mcp.tool()
def update_activity(
    activity_id: int,
    status: str | None = None,
    title: str | None = None,
    description: str | None = None,
    tags: list[str] | None = None,
    closed_by: str | None = None,
    closed_reason: str | None = None,
    move_asks_to: int | None = None,
    move_ask_ids: list[int] | None = None,
) -> dict:
    """
    アクティビティのステータス・タイトル・説明・タグを更新する（update activity status, complete or snooze a task）。

    典型的な使い方:
    - アクティビティ開始: update_activity(activity_id, status="in_progress")
    - アクティビティ完了: update_activity(activity_id, status="completed", closed_by="user", closed_reason="ユーザーが完了を宣言")
    - アクティビティを寝かせる: update_activity(activity_id, status="snoozed")
    - アクティビティを棚上げする: update_activity(activity_id, status="shelved")
    - タイトル変更: update_activity(activity_id, title="新しいタイトル")
    - 説明更新: update_activity(activity_id, description="新しい説明")
      （get_activitiesが切って返した値＝現在値の先頭200字（末尾の「…」・前後の空白は無視）はVALIDATION_ERRORで拒否する。
      書き換える前はget_by_idsで全文を取る）
    - タグ変更: update_activity(activity_id, tags=["domain:calm", "intent:implement"])

    snoozed状態のアクティビティに対しstatusを指定せずtitle/description等のみ更新すると、
    自動的にstatus="pending"へ復活する（明示的にsnoozedを維持したい更新はできない）。

    紐づくgoalが判定済みのactivityを閉じ直すとき（読むために開いた後、残作業が無い場合）は
    closed_byを渡さない。判定済みgoalが根拠なら自動的にclosed_by="goal_judge"が書かれる。

    Args:
        activity_id: アクティビティID
        status: 新しいステータス（pending/in_progress/completed/snoozed/shelved）
        title: 新しいタイトル（35字以内）
        description: 新しい説明
        tags: 新しいタグ配列（指定時は全置換。1個以上必須）
        closed_by: activityを閉じた意思の主体（"user"|"claude"|"external"）。
            status="completed"と同時のときだけ受け付ける
        closed_reason: 閉じた理由（自由文）。status="completed"と同時のときだけ受け付ける
        move_asks_to: このactivityを止めている未決着ask（open・回答済み未triage）を
            付け替える先のactivity（完了済み不可）
        move_ask_ids: move_asks_toと併用し、そのaskだけ付け替える（省略時は全件）

    Returns:
        更新されたアクティビティ情報。既にcompletedのactivityへstatus="completed"を
        再度指定し、かつclosed_by/closed_reasonも渡した場合、その値は1回目の記録を
        保持したまま書き換わらない。この場合closed_fields_unchanged=trueを応答に足す
        （closed_by/closed_reasonを渡さなければ、このキーは付かない）。
        status="completed"の呼び出しでは、紐づくgoalが未判定ならgoal_hint
        （{goal_id_raw, handle, label, next, open_activities_left,
        open_questions?, warning?}）も返す（拒否はしない）。
        status="completed"では、止めている未決着ask（付け替え後の残り）を
        pending_asks、付け替えたaskをmoved_asksに返す（完了は止めない）
    """
    return activity_service.update_activity(
        activity_id, status, title, description, tags,
        closed_by=closed_by, closed_reason=closed_reason,
        move_asks_to=move_asks_to, move_ask_ids=move_ask_ids,
    )


# ----------------------------
# goal機構
# ----------------------------


@mcp.tool()
def set_goal(activity_id: int, goal: dict | None, replace: bool = False) -> dict:
    """Choose: activityの終了条件(goal)上の立場を決めたいとき（set or define a goal for an activity）。goal自体はactivityから
    作る。既存のgoal(goal_id)に紐づける・不要印(waiver)を付ける・未定義に戻す(None)も
    この1本で扱う。充足の記録・条件の追加はupdate_goal、終了の明示判定はjudge_goal。

    Args:
        activity_id: 対象activity
        goal: 次の4形式のいずれか(Noneも明示で渡す)
            - {"new": {"handle": str, "statement": str, "conditions": [条件, ...]}}
              新規作成して紐づける。条件は {"statement": str,
              "actor": "claude"|"human"|"external",
              "bound": {"type": "activity"|"decision"|"ask", "id": int} | None,
              "state": "open"|"satisfied"|"waived"(既定open), "note": str | None}。
              waivedはnote必須
            - {"goal_id": int} 既存の未判定goalに紐づける(複数activityにまたがるgoal)
            - {"waiver": str} 終了条件は不要と記録する(理由)
            - None 紐づけ・不要印を外して未定義に戻す
        replace: 既に別内容の紐づけ・不要印がある活動に上書きするときtrue(既定false)

    Returns:
        成功時: {"goal": <goalブロック>}
        情報応答: {"info": "ACTIVITY_GOAL_EXISTS", "current": {...}}
            | {"info": "GOAL_CLOSED", "goal": {...}}
        失敗時: {"error": {"code": "VALIDATION_ERROR"|"NOT_FOUND"|"HANDLE_TAKEN"
            |"GOAL_WOULD_ORPHAN"|"DATABASE_ERROR", "message": ...}}
    """
    return goal_service.set_goal(activity_id, goal, replace)


@mcp.tool()
def update_goal(
    goal_id: int,
    changes: list[dict] | None = None,
    statement: str | None = None,
    reopen_reason: str | None = None,
) -> dict:
    """Choose: goalの条件を追加・状態変更(充足/保留)・担い手や束縛の変更をしたいとき（update goal conditions, mark satisfied）。
    goalの一文(statement)の修正、判定済みgoalの差し戻し(reopen_reason)もこの1本で行う。
    新しいgoalを作って紐づけるのはset_goal、終了の明示判定はjudge_goal。

    changesは前から順に適用する1トランザクション(1件でもエラーなら何も書かない)。
    要素は次の3種:
      - {"op": "add", ...条件の形(set_goalのconditionsと同じ)...} 条件を追加する
        (stateを指定すれば事後の記録として終端で作れる)
      - {"op": "set", "id": int, "state": "open"|"satisfied"|"waived", "note": str|None}
        状態を書く。satisfiedにしたときだけlast_satisfied_atを更新する。waivedはnote必須
      - {"op": "edit", "id": int, "actor": str|None, "bound": {...}|None}
        担い手・束縛を変える(文は変えない)
    同じ条件にset+editは1回ずつ並べられる。同じ条件に同じopを2回はVALIDATION_ERROR。

    reopen_reasonを渡すと、判定済みgoalをclosed=0に戻し、goal_judgeで閉じたactivityを
    pendingに戻し、signal_events(kind=goal_rollback)に1行積んでから、changes/statement
    を適用する。changes・statementの無い差し戻し(判定のやり直しだけ)も許す。

    Args:
        goal_id: 対象goal
        changes: 上記opの列(既定なし)
        statement: goalの一文の修正(未判定のgoalにだけ許す)
        reopen_reason: 判定済みgoalを差し戻す理由

    Returns:
        成功時: {"goal": {...}, "applied": int, "reopened": {...}(差し戻し時のみ)}
        情報応答: {"info": "GOAL_CLOSED"|"GOAL_ALREADY_OPEN", "goal": {...}}
        失敗時: {"error": {"code": "VALIDATION_ERROR"|"NOT_FOUND"|"DATABASE_ERROR",
            "message": ...}}
    """
    return goal_service.update_goal(
        goal_id, changes, statement, reopen_reason, session_id=get_caller_session_id()
    )


@mcp.tool()
def judge_goal(
    goal_id: int,
    verdict: str,
    note: str | None = None,
    judged_by: str = "session",
) -> dict:
    """Choose: goalの終了を明示的に判定して閉じたいとき（judge and close a goal as achieved or failed）。紐づく未完了のactivityも
    同時にcompletedにする(closed_by="goal_judge")。判定はachieved(達成)か
    failed(達成せず終了。不可能・不要化・取り下げを含む)。achievedはopenの条件が
    残っている・satisfiedが0件・崩れた条件があるといずれも拒否するので、先に
    update_goalで手当てしてから呼ぶ。failedはopenの条件が残っていても閉じられる。

    Args:
        goal_id: 対象goal
        verdict: "achieved" | "failed"
        note: 判定理由。failedでは必須、achievedでは何をもって達成としたかを1文で
            書いてよい
        judged_by: "session"(既定。セッション自身の判断) | "human"(ユーザーが同席して
            完了を明言・同意した)

    Returns:
        成功時: {"goal": {...}, "closed_activities": [{id_raw, title}, ...]}
        情報応答: {"info": "GOAL_ALREADY_CLOSED", "goal": {...}}
        失敗時: {"error": {"code": "VALIDATION_ERROR"|"NOT_FOUND"|"GOAL_NOT_READY"
            |"GOAL_NOTHING_SATISFIED"|"GOAL_BINDING_BROKEN"|"DATABASE_ERROR", ...}}
    """
    return goal_service.judge_goal(goal_id, verdict, note, judged_by)


@mcp.tool()
def get_goal(
    goal_id: int | None = None,
    activity_id: int | None = None,
    handle: str | None = None,
) -> dict:
    """Choose: 1つのgoalの全条件(充足済みを含む)とid、紐づくactivity一覧を読みたいとき（get goal conditions and activities）。check_inの応答のgoalブロックは充足済み条件や4件目以降のopen条件を畳むので、
    全件が要るとき(差し戻しでopenに戻す条件を選ぶとき等)や、handleからgoalを引きたい
    ときに使う。読み取り専用(check_inと違いactivityのstatusを変えない)。labelが
    judge_ready(判定待ち)のときは、判定待ちの未決(open_questions)も返す。

    委譲先に作業を任せた側が、自己申告に頼らず「記録したか」を確かめたいときは
    logs_since_createdを見る。委譲先のセッション自身が経緯をadd_logsで書いていれば、
    このgoal作成後の件数としてここに現れる。

    Args:
        goal_id: goalを直接指す(3つのうちちょうど1つを指定する)
        activity_id: activity経由で紐づくgoalを指す。goalが無い場合はエラーにせず
            label="undefined"(未定義)かlabel="not_needed"(不要印)を返す
        handle: goalの短い名前で指す

    Returns:
        {"goal_id_raw", "handle", "statement", "label", "progress", "claude", "next",
         "last_verdict", "conditions": [...全件...], "activities": [...],
         "logs_since_created": {"count", "since"},
         "open_questions"?, "open_questions_more"?}
         | {"label": "undefined"|"not_needed", "next"?, "reason"?}
        失敗時: {"error": {"code": "VALIDATION_ERROR"|"NOT_FOUND"|"DATABASE_ERROR",
            ...}}

    logs_since_created: このgoalに紐づく全activityが直接属するtopicへ、goalの
        created_at以降に付いた(取り消されていない)ログの件数(count)と基準時刻
        (since)。goalが見つかったときは常に付く(undefined/not_needed/エラー時は無い)
    """
    return goal_service.get_goal(goal_id=goal_id, activity_id=activity_id, handle=handle)


@mcp.tool()
def get_overview(days: int = 7, limit: int = 20) -> dict:
    """Choose: 「今何が進んでいて、次に何をすべきか」をユーザーに一望で見せたいとき（get overview of activities and asks）。

    DB の現状（アクティビティの status / heartbeat、ask の status）から4節を1回で集計して
    返す。読み取り専用で、DB を一切書き換えない（get_activities のような snoozed 自動復活も
    起こさない）。

    4節:
    - working: 今動いているもの。heartbeat が生きているか、in_progress かつ
      max(更新日時, heartbeat) が days 日以内。status='in_progress' は宣言であって
      実態ではないため、鮮度を掛けたものだけを載せる
    - recently_done: 最近終わったもの。completed かつ更新日時が days 日以内。
      完了時刻カラムは存在せず更新日時での近似なので、完了後にタグ等を編集すると
      再浮上する。件数を「今週の完了数」として語らないこと
    - awaiting_human: 人間の裁定待ち。open の ask を items に返す。kind="meta" の ask は
      limit に関わらず必ず items に含まれる（非メタのみ limit で切り詰められる）。
      回答済みで未トリアージのものは triage_pending_count として件数を返すのに加え、
      triage_pending_items にタイトル(question)付きで列挙する（meta も同様に limit
      無視で必ず含まれる）。加えて、担い手が human で open の goal 条件を
      goal_human_waiting（未完了 activity に紐づくもの）と goal_human_stale
      （completed・shelved の activity に残った閉じ忘れ）に、条件文・goal の
      handle・activity・経過日数（条件の更新日時から）つきで古い順に返す
    - backlog: それ以外の残り。件数と status 別・domain 別の内訳のみ。
      stale_in_progress_count は「in_progress と宣言されているが days 日動いていない」件数。
      by_status は期限切れ snoozed（SNOOZE_DURATION_DAYS 超過）を pending として数える
      （表示時の評価のみで、DB の status は書き換えない。get_activities のような
      自動復活はここでは起こさない）

    working/recently_done/backlog の各節は count と total_count が異なる場合、
    limit で切り詰められている。awaiting_human は meta ask が limit を無視して
    追加されるため、count が limit を超えることがある（total_count は kind で
    絞っていない open ask 全体の件数で meta も含むため、count とは一致しない
    場合がある）。

    Args:
        days: 鮮度窓・遡り窓の日数（既定 7）
        limit: 各節が返す要素数の上限（既定 20、100 超は 100 に丸める）。
               実効値は params.limit に返る

    Returns:
        {"generated_at", "params", "working", "recently_done", "awaiting_human", "backlog"}
        失敗時: {"error": {"code": "INVALID_PARAMETER" | "DATABASE_ERROR", "message": str}}
    """
    return overview_service.get_overview(days=days, limit=limit)


@mcp.tool()
def add_material(
    title: str,
    content: str,
    tags: list[str],
    source: str,
    related: list[dict] | None = None,
) -> dict:
    """
    ドラフト・調査結果・分析などの成果物を資材として保存する（add/save a material, document, or report）。独立エンティティとしてタグ付きで保存される。

    呼び出し前に recording skill の判断ガイドを通すこと。

    Args:
        title: 資材のタイトル（35字以内）
        content: 資材の本文（マークダウン形式推奨）。先頭1-2文は内容の説明・要約を書くこと（check-in時にsnippetとして表示される）
        tags: タグ配列（必須、1個以上）。namespace: domain:(プロジェクト)/intent:(意図)/素タグ(キーワード)
        source: データの出自。典型的なソース種類: ユーザー発言、公式ドキュメント、コード調査、計測結果、外部記事、チーム議事録など
        related: 関連エンティティ（optional）。[{"type": "topic"|"activity"|"material"|"decision"|"log", "ids": [int, ...]}, ...] 形式

    Returns:
        作成された資材情報。related_records（類似する既存記録上位3件
        [{type, id, title, snippet}]、topicを除く全種別が対象）を含む。
    """
    return material_service.add_material(
        title, content, tags, source, related=related,
        caller_session_id=get_caller_session_id(),
    )


@mcp.tool()
def update_material(
    material_id: int,
    content: str | None = None,
    title: str | None = None,
    tags: list[str] | None = None,
    source: str | None = None,
    mode: Literal["overwrite", "prepend", "append"] = "overwrite",
) -> dict:
    """
    既存の資材の内容・タイトル・タグ・出典を更新する（update/edit a material）。content、title、tags、sourceを個別または同時に更新できる。

    contentはmodeで動作を選べる。"overwrite"（既定）は上書き、"prepend"は新content+区切り+既存content、
    "append"は既存content+区切り+新content。区切りは改行2つ("\n\n")。既存contentが空の場合はoverwrite相当。
    contentを指定しない場合（None）はmodeは無視される。
    tagsは全置換（指定時は既存タグを全削除して新しいタグに置き換える）。
    少なくとも1つのパラメータ（content/title/tags/source）を指定する必要がある。

    典型的な使い方:
    - 内容を改訂（上書き）: update_material(material_id=5, content="# 改訂版\n...")
    - 末尾に追記: update_material(material_id=5, content="## 追記\n...", mode="append")
    - 先頭に追記: update_material(material_id=5, content="## TL;DR\n...", mode="prepend")
    - タイトル変更: update_material(material_id=5, title="新しいタイトル")
    - タグ変更: update_material(material_id=5, tags=["domain:calm", "design"])
    - ソース更新: update_material(material_id=5, source="公式ドキュメント")
    - 複数同時: update_material(material_id=5, content="...", title="...", tags=["..."])

    Args:
        material_id: 資材のID
        content: 新しい本文（optional）。先頭1-2文は内容の説明・要約を書くこと（check-inやsearchのsnippetに使われるため）
        title: 新しいタイトル（optional、35字以内）
        tags: 新しいタグ配列（指定時は全置換。1個以上必須。optional）
        source: 新しいソース（optional）
        mode: content指定時の結合動作。"overwrite"=上書き(既定、後方互換)、"prepend"=新+"\n\n"+既存、"append"=既存+"\n\n"+新

    Returns:
        更新された資材情報
    """
    return material_service.update_material(material_id, content=content, title=title, tags=tags, source=source, mode=mode)


@mcp.tool()
def get_material(
    material_id: int,
    flavor: _FlavorArg = "internal",
    include_retracted: bool = False,
) -> dict:
    """
    Choose: material_id 既知で資材の全文だけ取得したいとき（get/read a material's full text）。複数種別を一括なら get_by_ids、起点からの関連グラフ走査なら get_map、log/decision/material の混合時系列なら get_timeline。

    資材の全文を取得する。

    check_inのmaterialsセクションはsnippet（先頭200字）止まりで全文は含まれない。
    全文が同梱されるのはpinされた資材とget_by_idsの応答のみ。ただしpinされた資材も
    check_in応答全体が予算を超えると途中で切られる・スタブ化されることがある（応答の
    nextフィールドにget_materialへのポインタが残る）。check_in経由でsnippetしか
    見ていない資材の全文が必要なときや、material_idだけが手元にある単発ケースで使う。

    Args:
        material_id: 資材のID
        flavor: citation展開モード（raw/internal/readable、既定internal）。3値の意味・出力例は
                docs/spec/mcp-tools.mdの「flavor共通引数」節を参照
        include_retracted: Trueのとき取り消し済みの資材も取得できる（デフォルトFalse）

    Returns:
        資材の全文情報（material_id, title, content, source, tags, created_at）
    """
    flavor = _normalize_flavor(flavor)
    result = material_service.get_material(material_id, include_retracted=include_retracted)
    if "error" not in result:
        _apply_flavor_to_single(result, "material", flavor, id_key="material_id")
        search_service.record_material_fetch_telemetry(
            material_id, caller_session_id=get_caller_session_id()
        )
    return result


@mcp.tool()
def export_material(
    material_id: int,
    dest_path: str | None = None,
) -> dict:
    """
    Choose: 資材の全文を calm 外で参照したい（obsidian vault に置く / docs リポに commit する / third-party レビュー用に配布する）とき（export a material to a file）。calm 内で読むだけなら get_material、複数種別を横断で全文取得したいなら get_by_ids。

    資材を YAML frontmatter + h1 + content 形式の md ファイルとして出力する。

    出力ファイル構造:
        ---
        <YAML frontmatter>
        ---

        # <title>

        <content>

    frontmatter には資材のメタ情報（識別子・title・tags・source・関連エンティティ・
    created_at・updated_at）を含む。往復同期の鍵として資材IDを frontmatter に保持する。

    dest_path の 3 パターン振り分け:
    - 省略時: ~/cc-memory-export/M-{id}-{title-slug}.md に出力
    - 既存ディレクトリを指定: そのディレクトリ配下に M-{id}-{title-slug}.md として出力
    - ファイルパスを指定: そのパスをそのまま使用（親ディレクトリは自動作成）

    書き込み先は ~/cc-memory-export 配下に限定される。配下外を指す dest_path
    （シンボリックリンク経由の脱出を含む）は VALIDATION_ERROR で拒否され、
    ファイルもディレクトリも作成されない。calm 管理外の場所（obsidian vault や
    docs リポ等）へ置きたい場合は、この配下に出力してから移動する。

    上書き確認はしない。既存ファイルは無警告で上書きされる（戻り値の overwritten で通知）。

    Args:
        material_id: 資材のID
        dest_path: 出力先パス（optional）。省略/ディレクトリ/ファイルパスで振り分ける。
            指定する場合は ~/cc-memory-export 配下でなければならない

    Returns:
        成功時: {"path": 絶対パス, "overwritten": 既存ファイルを上書きしたか, "material_id": ID, "title": タイトル}
        失敗時: {"error": {"code": "NOT_FOUND" | "VALIDATION_ERROR" | "IO_ERROR" | "DATABASE_ERROR", "message": str}}
    """
    return material_service.export_material_to_file(material_id, dest_path=dest_path)


@mcp.tool()
def check_in(
    activity_id: int,
    flavor: _FlavorArg = "internal",
) -> dict:
    """
    Choose: アクティビティに着手・再開するときに関連情報を一括取得したいとき（check in to an activity, resume work）。status を in_progress に自動更新する。関連グラフだけ俯瞰したいなら get_map、log/decision/material の時系列なら get_timeline、log だけなら get_logs、decision だけなら get_decisions、設計判断前に近傍 topic の判例を網羅確認したいなら pull_precedents。

    アクティビティにcheck-inする。関連情報を5つの枠（anchor/control/context/catalog/env）に
    分けて集約取得する。

    既存アクティビティに関連する作業を始めるときに呼ぶ。
    tag_notes・資材カタログ・関連decisionsを一括取得し、
    statusがin_progress以外なら自動的にin_progressに更新する。
    coverageが低い項目（目安: 50%未満）がある場合、特にlogsは議論の経緯を含むため優先的に取得を検討してください。

    Args:
        activity_id: アクティビティID
        flavor: citation展開モード（raw/internal/readable、既定internal）。3値の意味・出力例は
            docs/spec/mcp-tools.mdの「flavor共通引数」節を参照

    Returns:
        5つの枠（anchor: {activity, pinned} / control: {goal, asks,
        decision_candidates, dependencies} / context: {topics, activities, decisions, latest_log,
        materials} / catalog: {logs, map} / env: {tag_notes, hints, coverage,
        session, flow_guide}）に分けて返す。中身が空の枠・キーは省く
        （anchor.activity・control.goal・env.coverage・env.sessionは常に置く）。
        フィールドの詳細はdocs/spec/mcp-tools.md 2.18節を参照。
        control.goalは終了条件の現在状態と次の一手（next）を1件返す（未定義=
        undefined・不要印=not_needed・goal付き=active|judge_ready|closed）。
        control.asks.awaiting_triageが1件以上あればtriage_askで振り分けること。
        control.decision_candidatesは記録役が退避した閉じていない決定事項の候補
        （guideに閉じ方がある。decisionと結ぶかretractすると出なくなる）。
        env.session.alias_collisionがtrueならユーザーに伝えること。
        env.alertsがあればDB異常の緊急警告。env.dashboard（アクティビティ一覧）と
        env.notices（ask・シグナル等）は最初のcheck_inにだけ付く。
        応答全体が10,000字を超えるとtruncatedキーが付く（cuts[].sectionは
        "anchor.pinned"のようなドット区切りパス）。control・env.tag_notesは
        この10,000字に数えず、それぞれ独立の天井を持つ
    """
    flavor = _normalize_flavor(flavor)
    session_id = get_caller_session_id()
    result = _check_in(activity_id, session_id=session_id)
    return _finalize_checkin_result(result, flavor)


def _finalize_checkin_result(result: dict, flavor: citation_renderer.Flavor) -> dict:
    """check_in結果の最終化: flavor適用の直後に全体予算を適用する（共通の最終処理）。

    check_inツールとadd_activity(check_in=True)の両方から呼ぶ。flavor適用は
    字数を変えるため、必ずその後で予算を測る。raw指定時はflavorを適用しないが
    予算は必ず適用する。
    """
    if "error" not in result:
        if flavor != "raw":
            _apply_flavor_to_check_in_result(result, flavor)
        result = response_budget.apply_budget(result, TIER_FORM_BUDGET_POLICY)
        # 全体予算の外に置くため、切り詰めの後で足す
        checkin_notices_service.attach_checkin_extras(result)
    return result


def _apply_flavor_to_check_in_result(result: dict, flavor: citation_renderer.Flavor) -> None:
    """check_in レスポンス（tier形: anchor/control/context/catalog/env）の
    各セクションに flavor 展開を適用する (in-place)。

    anchor.activity・anchor.pinned・context.topics/activities/materials/
    decisions/latest_log・catalog.logs/map・control.goalの各セクションを持つ。
    各 snippet には raw 境界調整 → flavor 展開、entity 詳細は dict 単位で展開。
    """
    with contextlib.closing(get_connection()) as conn:
        anchor = result.get("anchor") or {}
        activity = anchor.get("activity")
        if isinstance(activity, dict):
            citation_renderer.apply_flavor_to_entity_dict(
                activity, "activity", flavor, conn, attach_citations=True
            )
        _apply_flavor_to_pinned(anchor.get("pinned"), flavor, conn)

        context = result.get("context") or {}
        for key, etype in (
            ("topics", "topic"),
            ("activities", "activity"),
        ):
            for item in context.get(key, []) or []:
                if isinstance(item, dict):
                    citation_renderer.apply_flavor_to_entity_dict(
                        item, etype, flavor, conn, attach_citations=False
                    )
        # snippet 系: materials / decisions / latest_log
        for item in context.get("materials", []) or []:
            _flavor_snippet(item, flavor, conn)
        for item in context.get("decisions", []) or []:
            _flavor_snippet(item, flavor, conn)
        latest = context.get("latest_log")
        if isinstance(latest, dict):
            _flavor_snippet(latest, flavor, conn)
            if isinstance(latest.get("content"), str):
                latest["content"] = citation_renderer.expand(
                    latest["content"], flavor, conn
                )

        catalog = result.get("catalog") or {}
        for key in ("logs", "map"):
            for item in catalog.get(key, []) or []:
                _flavor_snippet(item, flavor, conn)

        control = result.get("control") or {}
        _apply_flavor_to_goal_block(control.get("goal"), flavor, conn)


def _apply_flavor_to_pinned(pinned: object, flavor: citation_renderer.Flavor, conn) -> None:
    """pinnedセクション（decisions/logs/materials/topics/activities）にflavorを適用する
    (in-place)。旧実装ではpinnedにflavorが未適用のまま返っていた欠落を埋める。
    """
    if not isinstance(pinned, dict):
        return
    for dec in pinned.get("decisions", []) or []:
        if isinstance(dec, dict):
            if isinstance(dec.get("title"), str):
                dec["title"] = citation_renderer.expand(dec["title"], flavor, conn)
            if isinstance(dec.get("reason"), str):
                dec["reason"] = citation_renderer.expand(dec["reason"], flavor, conn)
    for log in pinned.get("logs", []) or []:
        if isinstance(log, dict):
            if isinstance(log.get("title"), str):
                log["title"] = citation_renderer.expand(log["title"], flavor, conn)
            if isinstance(log.get("content"), str):
                log["content"] = citation_renderer.expand(log["content"], flavor, conn)
    for mat in pinned.get("materials", []) or []:
        if isinstance(mat, dict):
            if isinstance(mat.get("title"), str):
                mat["title"] = citation_renderer.expand(mat["title"], flavor, conn)
            if isinstance(mat.get("content"), str):
                mat["content"] = citation_renderer.expand(mat["content"], flavor, conn)
    for topic in pinned.get("topics", []) or []:
        if isinstance(topic, dict) and isinstance(topic.get("title"), str):
            topic["title"] = citation_renderer.expand(topic["title"], flavor, conn)
    for act in pinned.get("activities", []) or []:
        if isinstance(act, dict) and isinstance(act.get("title"), str):
            act["title"] = citation_renderer.expand(act["title"], flavor, conn)


def _apply_flavor_to_goal_block(goal_block: object, flavor: citation_renderer.Flavor, conn) -> None:
    """goalブロックの束縛先タイトル(remaining/terminal内のbound文字列)と
    open_questionsのtitleにflavorを適用する(in-place)。

    goalの文（statement・条件文・note・judge_note・waiver_reason）は書き込み時に
    引用テンプレへ変換しないため、ここでは触らない。
    """
    if not isinstance(goal_block, dict) or "error" in goal_block:
        return
    for key in ("remaining", "terminal"):
        entries = goal_block.get(key)
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and isinstance(entry.get("bound"), str):
                    entry["bound"] = citation_renderer.expand(entry["bound"], flavor, conn)
    open_questions = goal_block.get("open_questions")
    if isinstance(open_questions, list):
        for item in open_questions:
            if isinstance(item, dict) and isinstance(item.get("title"), str):
                item["title"] = citation_renderer.expand(item["title"], flavor, conn)


def _flavor_snippet(item: dict, flavor: citation_renderer.Flavor, conn) -> None:
    """item dict 内の snippet / title フィールドに flavor を適用する (in-place)。"""
    if not isinstance(item, dict) or flavor == "raw":
        return
    if isinstance(item.get("snippet"), str):
        item["snippet"] = citation_renderer.apply_flavor_to_snippet(
            item["snippet"], flavor, conn
        )
    if isinstance(item.get("title"), str):
        item["title"] = citation_renderer.expand(item["title"], flavor, conn)



@mcp.tool()
def add_relation(
    source_type: Literal["topic", "activity", "material", "decision", "log"],
    source_id: int,
    targets: list[dict],
    relation_type: str = "related",
) -> dict:
    """
    topic/activity/decision等の記録同士を関連付ける（add a relation, link records）。

    典型的な使い方:
    - トピック同士を関連付け: add_relation("topic", 1, [{"type": "topic", "ids": [2, 3]}])
    - アクティビティとトピックを関連付け: add_relation("activity", 10, [{"type": "topic", "ids": [1]}])
    - 資材とアクティビティを関連付け: add_relation("material", 5, [{"type": "activity", "ids": [10]}])
    - 決定事項とトピックを関連付け: add_relation("decision", 1, [{"type": "topic", "ids": [1]}])
    - 複数タイプを一度に: add_relation("topic", 1, [{"type": "topic", "ids": [2]}, {"type": "activity", "ids": [10, 11]}])
    - 依存関係を追加: add_relation("activity", 1, [{"type": "activity", "ids": [2]}], relation_type="depends_on")
    - 上書き関係を追加: add_relation("decision", 2, [{"type": "decision", "ids": [1]}], relation_type="supersedes")
    - 前提の揺らぎを追加: add_relation("decision", 2, [{"type": "decision", "ids": [1, 3]}], relation_type="destabilizes")

    子（activity/material/decision/log）→topicの関連付けは、relation_typeが
    "related"（デフォルト）または明示的な "belongs_to" のときに限り、親帰属（belongs_to）
    として書き込まれる。"depends_on"/"supersedes" を指定するとtargetがtopicのため
    バリデーションエラーになり、何も書き込まれない。この親帰属の書き込みは
    get_decisions/get_timeline/check_inのトピック帰属集計やget_by_idsのtopic_id解決の
    基盤になっている。参考リンクのつもりでdecision/logを別のtopicにrelated付けしても、
    そのtopicの「決定事項」「ログ」として扱われる点に注意する。

    Args:
        source_type: 起点エンティティのタイプ（"topic", "activity", "material", "decision", or "log"）
        source_id: 起点エンティティのID
        targets: ターゲットリスト [{"type": "topic"|"activity"|"material"|"decision"|"log", "ids": [int, ...]}, ...]
        relation_type: リレーションタイプ（"related", "depends_on", "supersedes", or "destabilizes"）。
            depends_onはactivity同士のみ、supersedes/destabilizesはdecision同士のみ有効。
            子→topicのペアは"related"（デフォルト）または"belongs_to"指定時のみbelongs_toとして
            書き込まれる。"destabilizes"はsourceがtargetの前提を揺るがしたとマークする
            （pin transferなし、循環判定はsupersedesと合算）。解消はresolve_destabilizationで行う。

    Returns:
        成功時: {"added": int}（実際に追加された件数。重複はカウントしない）
        失敗時: {"error": {"code": ..., "message": ...}}
    """
    return relation_service.add_relation(source_type, source_id, targets, relation_type)


@mcp.tool()
def remove_relation(
    source_type: Literal["topic", "activity", "material", "decision", "log"],
    source_id: int,
    targets: list[dict],
    relation_type: str = "related",
) -> dict:
    """
    記録同士のリレーションを削除する（remove/unlink a relation）。

    典型的な使い方:
    - 関連リレーション削除: remove_relation("topic", 1, [{"type": "topic", "ids": [2]}])
    - 依存関係削除: remove_relation("activity", 1, [{"type": "activity", "ids": [2]}], relation_type="depends_on")
    - 上書き関係削除: remove_relation("decision", 2, [{"type": "decision", "ids": [1]}], relation_type="supersedes")

    depends_on/supersedes以外（relation_type="related"を含む）を指定した場合、
    relation_typeの値に関わらずsource/targetが一致する行を削除する。子→topicの関連は
    実際にはbelongs_toで書き込まれているため、relation_type="related"を指定して
    削除しても該当ペアの帰属関係ごと削除される。

    Args:
        source_type: 起点エンティティのタイプ（"topic", "activity", "material", "decision", or "log"）
        source_id: 起点エンティティのID
        targets: ターゲットリスト [{"type": "topic"|"activity"|"material"|"decision"|"log", "ids": [int, ...]}, ...]
        relation_type: リレーションタイプ（"related", "depends_on", or "supersedes"）。
            depends_onはactivity同士のみ、supersedesはdecision同士のみ有効。
            related指定時はrelation_type指定に関わらず該当ペアの行を削除する。
            destabilizesは削除不可（INVALID_RELATION_TYPEエラーになる。解消はresolve_destabilizationを使う）。

    Returns:
        成功時: {"removed": int}（実際に削除された件数）
        失敗時: {"error": {"code": ..., "message": ...}}
    """
    return relation_service.remove_relation(source_type, source_id, targets, relation_type)


@mcp.tool()
def resolve_destabilization(
    source_decision_id: int,
    target_decision_id: int,
    resolution: Literal["reaffirmed", "revised", "retracted"],
    revised_to_decision_id: int | None = None,
    note: str = "",
) -> dict:
    """
    destabilizesエッジ1本を解消する（resolve a destabilization edge）。add_relation(relation_type="destabilizes")で
    張られたエッジを、再検証の結果に応じて閉じるときに使う。

    resolution:
    - "reaffirmed": targetの結論を再確認した（揺らぎ解消、結論変更なし）。
    - "revised": revised_to_decision_id（新結論のdecision ID）を記録する。
      supersedesエッジ張り（add_relation(relation_type="supersedes")）は別途呼び出し側で行う。
    - "retracted": targetを実際にretractする（decisions.retracted_atを更新、既存のretract経路と統合）。

    エッジ自体（decision_supersedes側）は削除しない（履歴保存）。resolution行が存在する
    エッジは、以降staleness.destabilizationから除外される。

    同一(source_decision_id, target_decision_id)への2回目以降の呼び出しは、resolution行を
    追加せず"already_resolved": trueを返す（冪等）。retractedの副作用も再発生しない。

    Args:
        source_decision_id: 揺らぎの発生元（軸変更）のdecision ID
        target_decision_id: 前提が揺らいだ影響先のdecision ID
        resolution: "reaffirmed" | "revised" | "retracted"
        revised_to_decision_id: resolution="revised"のとき必須。新結論となるdecision ID
        note: 自由記述の注記

    Returns:
        成功時: {"resolved": bool, "already_resolved": bool}
        失敗時: {"error": {"code": ..., "message": ...}}
    """
    return destabilization_service.resolve_destabilization(
        source_decision_id, target_decision_id, resolution, revised_to_decision_id, note
    )


@mcp.tool()
def suggest_destabilized_candidates(
    source_decision_id: int,
    k: int = 20,
    include_already_resolved: bool = False,
) -> dict:
    """
    軸変更decisionからdestabilizeされそうな候補decisionを提示する（suggest destabilized decision candidates、候補提示のみ、read-only）。

    候補は「(a) sourceとtag集合が重なるnon-retract decision」と「(b) sourceが属するtopicの
    embedding近傍topicに属するnon-retract decision」の和集合。各候補についてtag重なり
    （Jaccard係数）とembedding類似度（近傍topic routingのdistanceを正規化）、および
    同一topicボーナス（same_topic_bonus）を合成したスコア降順で返す。embeddingサーバー
    停止時は例外にせず、embedding近傍チャネル(b)のみを無効化してタグ一致チャネル(a)の
    候補をmode="tag_only"で返し続ける（縮退してもゼロ件にはしない）。

    実際にdestabilizesエッジを張るかどうかは呼び出し側の判断。候補を吟味した上で別途
    add_relation(relation_type="destabilizes")を呼ぶこと。本ツール単体の呼び出しでは
    decision_supersedes等への書き込みは一切発生しない。

    精度の限界: 上位に来るのは主にsourceとタグ重複が大きいdecision。タグ重複の薄い
    間接的な影響decisionは拾いにくいため、監査(audit skill)の代替ではなく初手の
    絞り込みアシストとして使うこと。

    Args:
        source_decision_id: 軸変更decisionのID
        k: 返す候補数の上限（既定20）
        include_already_resolved: Trueのとき、既にresolve_destabilizationで解消済みの
            候補も含める（既定False。解消済みは除外し、同じdecisionを何度も提示しない）

    Returns:
        {"candidates": [{"decision_id", "title", "score", "match_reason",
                          "already_destabilized", "already_resolved"}, ...],
         "mode": "vector" | "tag_only"}
    """
    return destabilization_service.suggest_destabilized_candidates(
        source_decision_id, k, include_already_resolved
    )


@mcp.tool()
def get_map(
    entity_type: Literal["topic", "activity", "material", "decision", "log"],
    entity_id: int,
    min_depth: int = 0,
    max_depth: int = 2,
) -> dict:
    """
    Choose: 起点エンティティから relation を辿って到達可能な topic/activity/material のカタログ（relation graph map）が欲しいとき。log/decision/material の時系列なら get_timeline、特定 activity の文脈集約なら check_in（status を in_progress に自動更新する副作用あり、着手時のみ）、log/decision の本文一覧なら get_logs / get_decisions。

    リレーショングラフを走査し、到達可能エンティティのカタログを返す。

    再帰的にリレーションを辿り、指定深度範囲のエンティティをカタログ形式で返す。
    decision/logノードはグラフ走査の経由ノードとして使用するが、返却カタログにはtopic/activity/materialのみ含める。
    check-in時の2次カタログと同じロジックを使用。

    Args:
        entity_type: 起点エンティティのタイプ（"topic", "activity", "material", "decision", or "log"）
        entity_id: 起点エンティティのID
        min_depth: 最小深度（デフォルト: 0。0=起点自身を含む）
        max_depth: 最大深度（デフォルト: 2、上限: 10）

    Returns:
        成功時: {"entities": [{"type", "id", "title", "tags", "depth"}, ...], "total_count": int}
        失敗時: {"error": {"code": ..., "message": ...}}
    """
    return relation_service.get_map(entity_type, entity_id, min_depth, max_depth)


@mcp.tool()
def collect_export_candidates(
    roots: list[dict] | None = None,
    max_depth: int = 2,
    include_types: list[str] | None = None,
    tag_roots: list[str] | None = None,
    include_snippets: bool = True,
    limit: int | None = None,
    offset: int = 0,
) -> dict:
    """Choose: 他インスタンスへのexport候補を洗い出したいとき（collect export candidates）。get_mapと違いdecision/logも
    カタログ本体に含み、retracted/superseded/status/本文サイズ/親topicタイトル等の
    export判断に必要な付加情報を返す。決定論的なexport実行そのもの（バンドル書き出し）は
    別ツールが担い、このツールは読み取り専用の候補一覧化のみを行う。

    起点(roots)からrelationを辿って到達可能な5型(topic/activity/material/decision/log)の
    エンティティを収集する。tag_rootsを指定すると、指定タグを持つ全エンティティを深度0
    固定でシード集合に合流させる（グラフ拡張はしない）。roots/tag_rootsの少なくとも
    一方の指定が必須。

    Args:
        roots: 起点。[{"type": "topic"|"activity"|"material"|"decision"|"log", "id": int}, ...]
            （複数起点可）。tag_rootsのみでシードする場合は省略可
        max_depth: rootsからの走査深度上限（デフォルト2、上限10）。tag_rootsのシードには
            適用されない
        include_types: 返却する型のフィルタ（デフォルト5型全部）。走査・closure_warnings
            判定には影響しない表示フィルタ
        tag_roots: 指定タグ文字列（例: ["domain:calm"]）を持つ全エンティティを
            シード集合に合流させる
        include_snippets: Falseにすると各candidateからsnippetキーを省く
            （ドメイン規模での応答サイズ対策）
        limit: 返却candidates件数の上限（デフォルト無制限）
        offset: 返却開始位置（デフォルト0）

    Returns:
        成功時: {candidates: [{type, id_raw, title, snippet, tags, depth, size_chars,
            parent_topic_title, retracted?, superseded?, status?}, ...],
            closure_warnings: [{kind: "supersede_target_outside"|"destabilize_target_outside"|
            "cite_target_outside"|"belongs_to_target_outside"|"related_target_outside"|
            "depends_on_target_outside", from_title, target_title, target: {type, id_raw}}, ...],
            total_count: int, truncated: bool}
        tag_roots指定時のみco_tags: [{tag, overlap, share}, ...]が追加される。
        失敗時: {"error": {"code": ..., "message": ...}}
    """
    return export_candidate_service.collect_export_candidates(
        roots=roots,
        max_depth=max_depth,
        include_types=include_types,
        tag_roots=tag_roots,
        include_snippets=include_snippets,
        limit=limit,
        offset=offset,
    )


@mcp.tool()
def set_instance_identity(instance_id: str, force: bool = False) -> dict:
    """Choose: export前に自インスタンスの識別子を初めて設定・変更するとき（set instance identity/id）。export_bundleはこの識別子が未設定だとエラーを返す。

    インスタンス識別子(instance_id)を設定する。バンドルの複合キー
    (`<instance_id>:<型コード><ローカルID>`、例: team-a:M12)発行の基盤となる。

    一度設定したら原則変更不可(force無しでは拒否)。複合キーは出生インスタンスの
    識別子を基準に発行され続けるため、変更は既発行の複合キーの意味を壊す破壊的操作。
    交換相手は互いを知っている前提のため、完全自由命名(ランダムsuffix自動付与なし)。

    Args:
        instance_id: 設定する識別子。DNSラベル風(`^[a-z][a-z0-9-]{2,31}$`、
            英小文字始まり・英小文字数字ハイフンのみ・3〜32字)
        force: Trueのとき既存の設定を上書きする(デフォルトFalse)

    Returns:
        成功時: {"instance_id": str, "created_at": str}
        失敗時: {"error": {"code": "VALIDATION_ERROR" | "ALREADY_EXISTS" | "DATABASE_ERROR", "message": str}}
    """
    return instance_service.set_instance_identity(instance_id, force=force)


@mcp.tool()
def export_bundle(
    items: list[dict],
    bundle_name: str | None = None,
    include_supersede_targets: bool = False,
    selection: dict | None = None,
) -> dict:
    """Choose: collect_export_candidatesで確定した候補リストから、他インスタンスへ渡すバンドルを書き出すとき（export a bundle to files）。候補の
    洗い出し自体はcollect_export_candidates、単発資材の書き出しはexport_materialを使う。

    確定選択(items)からバンドルを書き出す。instance_idが未設定だとエラーを返す
    (set_instance_identityで先に設定する)。

    親topicの自動同梱: 選択されたdecision/logのbelongs_to先topicは必ずバンドルに
    含まれる(機械規則、ユーザー裁定を経ない)。activityには適用しない(activityは
    常に明示選択のみが対象)。

    supersede先の扱い: 選択decisionのsupersede先(kind='replaces')が選択集合外の場合、
    既定(include_supersede_targets=False)ではエッジ情報(複合キー)のみを運び実体は
    同梱しない。同梱したい場合はTrueを指定する。

    本文内参照は3段パイプラインで変換する: (1) 生の`X#NNN`参照を`{{cite:X#NNN}}`へ
    正規化(DB不在なら`[deleted X#NNN]`) (2) 参照先を複合キー形式へ書き換え(選択集合外
    でも書き換えは行う。DB不在なら`[deleted X#NNN]`) (3) `#`省略形式等の残存生リテラルを
    マスク。マスク件数はmasked_literalsで返る。

    出力先は`~/cc-memory-export/bundles/<bundle-name>/`配下に限定される(パスガード)。

    Args:
        items: 確定選択。[{"type": "topic"|"activity"|"material"|"decision"|"log", "ids": [int, ...]}, ...]
        bundle_name: バンドルディレクトリ名(省略時は`<instance_id>-<日時>-<起点slug>`)
        include_supersede_targets: Trueのとき選択decisionのsupersede先実体も同梱する(デフォルトFalse)
        selection: collect_export_candidatesへの入力をverbatimで記録する任意dict
            (manifest.yamlのselectionフィールドにそのまま書き込まれるだけで、読み取り側の
            実装は無い)

    Returns:
        成功時: {"path": str, "bundle_id": str, "counts": {type: n}, "auto_included": [...],
            "unresolved_refs": [...], "masked_literals": int, "warnings": [...]}
        失敗時: {"error": {"code": "VALIDATION_ERROR" | "INSTANCE_ID_NOT_SET" | "NOT_FOUND" |
            "IO_ERROR" | "DATABASE_ERROR", "message": str}}
    """
    return export_bundle_service.export_bundle(
        items,
        bundle_name=bundle_name,
        include_supersede_targets=include_supersede_targets,
        selection=selection,
    )


@mcp.tool()
def import_bundle(
    bundle_path: str,
    mode: str = "dry_run",
    resolutions: dict | None = None,
    skip_duplicate_check: bool = False,
) -> dict:
    """Choose: 他インスタンスのバンドルを取り込みたいとき（import a bundle）。まずmode="dry_run"
    (既定、DB無変更)でレポートを確認し、裁定をresolutionsに畳んでmode="apply"を
    呼ぶと1トランザクションでDBへ書き込む(失敗時は全巻き戻し)。

    dry_runは(a)再importの冪等性(hash一致は変化なし、不一致はtopic/activity/material
    なら上書き候補・decision/logなら既定skip+警告)、(b)ネイティブ重複の疑い(新規分の
    embedding類似検索、サーバー未起動時はdegraded=Trueで継続)、(c)タグ衝突
    (merge/create/archived_hit/alias_hitの4区分、domainタグ・notes持ちはreview_required)
    を判定する。

    applyは全参照(belongs_to/related/supersedes/depends_on・本文中cite)を
    バンドル内→provenance逆引き→自インスタンス出生→解決不能の順で解決し、
    解決不能な本文citationは「{title}」(未取り込みの外部記録)に置換、frontmatterの
    エッジは解決不能なら張らず件数のみ計上する。新規エンティティのcreated_atは
    import実行時刻を採用(originの値はimport_provenance.origin_created_atに保持)。
    activityは明示選択のみが対象。新規作成時はstatusをバンドルの値のまま採用するが、
    既存を上書き更新するときはローカルのstatus/retracted_atを保持し変更しない。
    タグ紐付けは追加のみ（外れたタグは削除しない）。

    Args:
        bundle_path: `export_bundle`が書き出したバンドルディレクトリのパス
            (`manifest.yaml`を直下に持つディレクトリ)。DEFAULT_EXPORT_DIR配下限定
        mode: "dry_run"(既定)または"apply"
        resolutions: mode="apply"向けの裁定結果。dry_runでは無視される。
            {"tag_renames": {incoming_tag: local_tag, ...},
             "on_upstream_change": {entity_type: "overwrite"|"skip", ...},
             "entity_overrides": {composite_key: "skip"|{"action": "skip"|"import"}, ...}}
        skip_duplicate_check: Trueのとき重複疑い検知をスキップ(既定False、dry_run限定)

    Returns:
        dry_run成功時: {"format_version_ok", "bundle_id", "source_instance",
            "summary": {type: {status: n}}, "upstream_changed", "tag_report",
            "duplicates_suspected", "dangling_refs", "degraded", "load_errors"}
        apply成功時: {"format_version_ok", "bundle_id", "source_instance",
            "created": {type: n}, "updated": {type: n}, "skipped": {type: n},
            "skip_reasons": {status: n}, "created_edges", "dropped_edges",
            "unresolved_body_refs", "warnings", "load_errors"}
        失敗時: {"error": {"code": "VALIDATION_ERROR" | "NOT_FOUND" |
            "INSTANCE_ID_NOT_SET" | "DATABASE_ERROR", "message": str}}
    """
    return import_bundle_service.import_bundle(
        bundle_path,
        mode=mode,
        resolutions=resolutions,
        skip_duplicate_check=skip_duplicate_check,
    )


@mcp.tool()
def add_habit(content: str, importance_score: int = 3, status: str = "active") -> dict:
    """エージェントの振る舞い(habit)を登録する（add a habit / behavior rule）。新規habitはtrigger_mode='intelligently'
    （マニフェスト表示のみ、詳細はget_habits(habit_id=...)でon-demand取得）で作成され、
    ~/.claude/rules配下の自動生成ファイル経由で常時配信されるのはtrigger_mode='always'
    のみ（セッション途中の登録は次セッション起動から反映）。常時配信層への昇格は
    update_habit(trigger_mode='always')で行い、content短さとalwaysプール定員の検査を
    通過する必要がある。"覚えといて"と言われた行動ルールはここに登録する。
    importance_scoreは1(critical)/2(important)/3(default、既定)のいずれかで、
    trigger_mode='intelligently'なhabitのマニフェスト表示順に使われる。
    statusは'active'/'archived'（既定'active'）"""
    return habit_service.add_habit(content, importance_score=importance_score, status=status)


@mcp.tool()
def get_habits(active: bool = True, habit_id: int | None = None) -> dict:
    """登録済みの振る舞い(habit)一覧を取得する（list/get habits）。既定でactive=1のみ返す。無効化済みも含む全件が
    欲しいときはactive=Falseを渡す。~/.claude/rules配下の自動生成ファイルで全文配信
    されるのはtrigger_mode='always'のみで、'intelligently'はタイトルのみのマニフェスト
    表示になる。habit_idを渡すとその1件だけを本文付きで取得でき、intelligentlyな
    振る舞いの詳細を引くときに使う（取得と同時にlast_recalled_atが更新される）"""
    return habit_service.get_habits(active=active, habit_id=habit_id)


@mcp.tool()
def update_habit(
    habit_id: int,
    content: str | None = None,
    active: bool | None = None,
    trigger_mode: str | None = None,
    description: str | None = None,
    importance_score: int | None = None,
    status: str | None = None,
) -> dict:
    """振る舞い(habit)を更新・無効化する（update/deactivate a habit）。active=Falseで無効化、active=Trueで再有効化。
    trigger_modeは'always'（~/.claude/rules配下の自動生成ファイルで全文常時配信）/
    'intelligently'（マニフェストのみ、詳細はget_habits(habit_id=...)でon-demand取得）
    のいずれか。'intelligently'から
    'always'への昇格には検査を課す: contentが100字未満であること、かつ昇格後の
    alwaysプール合計文字数が昇格前の合計以下または定員（既定1,500字）以下の
    いずれかを満たすこと。違反時はVALIDATION_ERRORで拒否し、content圧縮または
    既存always振る舞いの降格を提案するメッセージを返す。降格・無効化は無条件で
    許可される。descriptionはintelligentlyのマニフェスト表示に使う要旨（100文字以内）。
    importance_scoreは1(critical)/2(important)/3(default)のいずれかでマニフェスト
    表示順に使われる。statusは'active'/'archived'のいずれかで、'archived'は
    マニフェストから除外される"""
    return habit_service.update_habit(
        habit_id,
        content=content,
        active=active,
        trigger_mode=trigger_mode,
        description=description,
        importance_score=importance_score,
        status=status,
    )


@mcp.tool()
def add_pin(
    source_type: Literal["tag", "activity", "topic", "decision", "log", "material"],
    source_ref: int | str,
    target_type: Literal["tag", "activity", "topic", "decision", "log", "material"],
    target_ref: int | str,
) -> dict:
    """check-in時にsourceへ自動注入されるtargetを指定するpinを追加する（add a pin from source to target）。

    pinはsourceエンティティからtargetエンティティへの関係として記録される。
    check-in時にsourceに対応するpinのtargetが自動注入される。

    pin基準: 「これを知らずに着手したら間違った方向に進む」レベルの情報。

    pinすべき例:
    - 方向転換を記録したログ（以前の方針と異なる判断をした経緯）
    - プロジェクトの根幹に関わるdecision（アーキテクチャ選定、命名規約など）
    - 必読のmaterial（設計ドキュメント、仕様書など）

    pinしない例:
    - 進捗報告ログ（読まなくても方向を間違えない）
    - 独立した小さな決定（他の作業に影響しない）
    - 一時的な調査メモ（役目を終えた情報）

    source/target の種別は tag / activity / topic / decision / log / material のいずれか。
    tagのrefはID（整数）またはnamespace:name形式の文字列（例: "domain:calm"）で指定できる。
    それ以外の種別のrefはIDを整数で指定する。

    重複追加は冪等（エラーにならない）。自己参照（source==target）は拒否される。
    source/targetが存在しない場合はNOT_FOUNDエラーを返す。

    Args:
        source_type: 起点エンティティ種別（"tag" | "activity" | "topic" | "decision" | "log" | "material"）
        source_ref: 起点エンティティのID（int）またはtag名文字列（tag種別のみ）
        target_type: 終点エンティティ種別（"tag" | "activity" | "topic" | "decision" | "log" | "material"）
        target_ref: 終点エンティティのID（int）またはtag名文字列（tag種別のみ）

    Returns:
        成功時: {"source_type": str, "source_id": int, "target_type": str, "target_id": int}
        失敗時: {"error": {"code": str, "message": str}}
    """
    return pin_service.add_pin(source_type, source_ref, target_type, target_ref)


@mcp.tool()
def remove_pin(
    source_type: Literal["tag", "activity", "topic", "decision", "log", "material"],
    source_ref: int | str,
    target_type: Literal["tag", "activity", "topic", "decision", "log", "material"],
    target_ref: int | str,
) -> dict:
    """pinを削除する（remove/unpin source → target）。

    unpin基準: 「もう知らなくてもいい状態になったか」。

    add_pinで追加したpinを削除する。対象pinが存在しない場合はremoved=0を返す（エラーにならない）。
    tag refを文字列で渡して該当tagが存在しなかった場合も removed=0 を返す（冪等）。

    tagのrefはID（整数）またはnamespace:name形式の文字列（例: "domain:calm"）で指定できる。

    Args:
        source_type: 起点エンティティ種別（"tag" | "activity" | "topic" | "decision" | "log" | "material"）
        source_ref: 起点エンティティのID（int）またはtag名文字列（tag種別のみ）
        target_type: 終点エンティティ種別（"tag" | "activity" | "topic" | "decision" | "log" | "material"）
        target_ref: 終点エンティティのID（int）またはtag名文字列（tag種別のみ）

    Returns:
        成功時: {"removed": int}（実際に削除された件数）
        失敗時: {"error": {"code": str, "message": str}}
    """
    return pin_service.remove_pin(source_type, source_ref, target_type, target_ref)


@mcp.tool()
def retract(entity_type: Literal["decision", "log", "material"], ids: list[int], undo: bool = False) -> dict:
    """決定事項・ログ・資材を取り消す（retract/delete/undo a record、論理削除）。取り消し済みエンティティは検索・取得でデフォルト除外される。

    retract時はsearch_index/FTS/vecインデックスからも物理削除される。undo（un-retract）時は
    retracted_atをNULLに戻すと同時に、search_index/FTSへも再登録され、再び検索でヒットする
    ようになる（vecインデックスはcommit後にベストエフォートで再登録）。

    Args:
        entity_type: "decision" | "log" | "material"
        ids: 対象エンティティのIDリスト
        undo: True=取り消しを元に戻す（un-retract）、False=取り消す（retract）
    """
    return retract_service.retract(entity_type, ids, undo)


@mcp.tool()
def get_timeline(
    topic_id: int | None = None,
    activity_id: int | None = None,
    entity_types: list[Literal["decision", "log", "material"]] | None = None,
    before: str | None = None,
    limit: int = 50,
    order: str = "desc",
    flavor: _FlavorArg = "internal",
) -> dict:
    """
    Choose: topic/activity に紐づく decision/log/material を時系列順に並べたいとき（get timeline）。log だけなら get_logs、decision だけなら get_decisions、関連グラフ走査なら get_map、activity の文脈集約なら check_in（status を in_progress に自動更新する副作用あり、着手時のみ）。

    トピックまたはアクティビティに紐づくdecision・log・materialを時系列で返す。

    activity_idを指定すると、そのactivityが属するtopicに紐づく記録を集める。
    activityに直接relatedでつないだ記録は含まれず、topicを持たないactivityでは空になる。
    activityに直接つないだ資材は、get_map(entity_type="activity")かcheck_inのcontext.materialsで見える。

    Args:
        topic_id: トピックID（activity_idと排他）
        activity_id: アクティビティID（topic_idと排他）
        entity_types: 取得するエンティティ型のリスト（"decision","log","material"のサブセット、未指定で全型）
        before: ページネーション用カーソル（ISO 8601形式のcreated_at）
        limit: 取得件数上限（デフォルト50、最大100）
        order: ソート方向（"desc"または"asc"、デフォルト"desc"）
        flavor: citation展開モード（raw/internal/readable、既定internal）。3値の意味・出力例は
            docs/spec/mcp-tools.mdの「flavor共通引数」節を参照
    """
    flavor = _normalize_flavor(flavor)
    result = timeline_service.get_timeline(
        topic_id=topic_id, activity_id=activity_id,
        entity_types=entity_types, before=before,
        limit=limit, order=order,
    )
    if "error" not in result and flavor != "raw":
        with contextlib.closing(get_connection()) as conn:
            for item in result.get("items", []) or []:
                _flavor_snippet(item, flavor, conn)
    return result


@mcp.tool()
def get_config(env_kind: str | None = "user") -> dict:
    """現在の設定値・環境変数を返す（get config settings）。スキルが環境変数ベースの設定を参照するために使用する。

    env_varsはcalmが読む環境変数の台帳（src/config_registry.py）と現在値
    （name/kind/default/description/value。valueは未設定ならnull）。env_kindで種類を絞る
    （user=利用者が調整する値、既定。internal/emergency/session/ci、"all"で全種類）。

    read_tool_limitsはtool呼び出し前にレスポンスサイズを見積もるための既定上限一覧。
    search/get_logs/get_decisions/get_timelineの上限は各serviceにハードコードされており
    環境変数では変更できない（precedent_budget_charsのみCALM_PRECEDENT_BUDGET_CHARSで変更可）。
    budget_defaultsはbudget_serviceが把握する予算関連の既定値一覧（同じくsrc.configから読む）。
    recency_decay_rate/precedent_budget_chars（トップレベル）はbudget_defaultsと同じ値を指す
    後方互換フィールドで、定義元はbudget_service.BUDGET_DEFAULTS（重複ハードコードを避ける）。

    instance_idはexport/importバンドルの複合キー発行に使うインスタンス識別子。未設定なら
    null（skillがこれを見てset_instance_identityを促す判断材料にする）。
    """
    from src import config
    if env_kind not in (None, "all", *config_registry.KINDS):
        return {"error": {"code": "VALIDATION_ERROR", "message": (
            f"env_kind は {', '.join(config_registry.KINDS)}, all のいずれか: {env_kind!r}"
        )}}
    return {
        "instance_id": instance_service.get_instance_id(),
        "heartbeat_timeout": config.HEARTBEAT_TIMEOUT_MINUTES,
        "recency_decay_rate": budget_service.BUDGET_DEFAULTS["recency_decay_rate"],
        "sync_disable_retrospective": config.SYNC_DISABLE_RETROSPECTIVE,
        "snapshot_interval_hours": config.SNAPSHOT_INTERVAL_HOURS,
        "snapshot_max_count": config.SNAPSHOT_MAX_COUNT,
        "snapshot_anomaly_threshold": config.SNAPSHOT_ANOMALY_THRESHOLD,
        "precedent_budget_chars": budget_service.BUDGET_DEFAULTS["precedent_budget_chars"],
        "env_vars": config_registry.list_env_vars(None if env_kind == "all" else env_kind),
        "budget_defaults": budget_service.BUDGET_DEFAULTS,
        "read_tool_limits": {
            "search": {"default": 10, "max": 50},
            "get_logs": {"default": 30, "max": 30},
            "get_decisions": {"default": 30, "max": 30},
            "get_activities": {"default": 5},
            "get_timeline": {"default": 50, "max": timeline_service.MAX_LIMIT},
            "get_by_ids": {"max_items": search_service.GET_BY_IDS_MAX},
            "pull_precedents": {"k_max": config.PRECEDENT_ROUTING_K_MAX},
        },
    }


@mcp.tool()
def roll_dice(sides: int = 10) -> dict:
    """指定面数のダイスを振る（roll a dice）。デフォルト1d10。"""
    return {"result": random.randint(1, sides)}


# ----------------------------
# シグナル吸い上げ
# ----------------------------


@mcp.tool()
def report_signal(
    kind: str,
    summary: str,
    detail: str | None = None,
    refs: list[dict] | None = None,
    context: dict | None = None,
) -> dict:
    """calm 自身への故障報告・使用感不満・矛盾検出・運用計測イベントを記録する（report a signal: bug, friction, contradiction）。

    kind（予約9種、いずれか必須。または custom:<名前> で独自区分を追加できる）:
      - "machine_error": ツールエラー・hook 失敗・サーバー異常を観察した
      - "friction": calm の使い勝手への不満・違和感（ユーザー発話由来を含む）
      - "contradiction": 既存記録(decision/material/log)と矛盾する結論を出した/検出した。
        refs に矛盾の両側の id を必ず含めること。summary は
        「<新しい結論の要旨> ↔ <矛盾する既存記録の title>」形式。
        detail にはどちらの検証アンカー(コミット・日付・検証手段)が強いかの観察を書く。
        context.resolution に existing_correct / new_correct / unresolved を書く
      - "precedent_miss" / "precedent_misapplied": 判例参照の見落とし・誤類推の事後発覚。
        context に missed_ids / cited_id 等の規約キーを書く
      - "boundary_case" / "rollback": 運用上の案件記録。summary に PR 番号等の
        案件識別子を含める（dedup の集約単位を案件ごとに分けるため）
      - "goal_rollback": update_goal の reopen_reason（goal 判定の差し戻し）が
        書く専用の kind。手で report_signal を呼んで報告するものではない
      - "guard_block": PreToolUse hook がリクエストを deny したときにそのhookが書く
        専用の kind。手で report_signal を呼んで報告するものではない
      - "custom:<名前>": 予約9種のどれにも当てはまらない観測を記録する
        （例: "custom:external_rule_conflict" で外部の指示と calm が配るルールの
        衝突を記録する）。既存 kind への流用は、その kind を数える集計を汚すため
        避けること。名前は [a-z0-9][a-z0-9_-]{0,39}（英小文字・数字・_・-、1〜40字）

    同一内容の再報告は自動で集約される(occurrence_count)。

    Args:
        kind: 上記9種のいずれか、または custom:<名前>
        summary: 1行要約（空文字不可）
        detail: traceback・引数ダイジェスト・自由記述（optional）
        refs: [{"type": "decision", "id": 123}, ...] 形式の参照リスト（optional）
        context: kind ごとの構造化ペイロード（optional）

    Returns:
        成功時: {"id": int, "deduped": bool, "occurrence_count": int}
        失敗時: {"error": {"code": "VALIDATION_ERROR", "message": ...}}
    """
    try:
        return signal_service.record_signal(
            kind,
            summary,
            detail=detail,
            refs=refs,
            context=context,
            session_id=get_caller_session_id(),
        )
    except ValueError as e:
        return {"error": {"code": "VALIDATION_ERROR", "message": str(e)}}


@mcp.tool()
def get_signals(
    status: str | None = "new",
    kind: str | None = None,
    ids: list[int] | None = None,
    limit: int = 20,
    offset: int = 0,
    include_stats: bool = False,
) -> dict:
    """report_signal で記録されたシグナルを一覧・集計する（list/get signals）。

    Args:
        status: フィルタ対象のstatus（"new"|"triaged"|"promoted"|"dismissed"）。
            null指定で全status横断（文字列"null"も大小文字不問で同じ）。デフォルトは未トリアージの"new"のみ
        kind: フィルタ対象のkind（予約9種またはcustom:<名前>）。null指定（文字列"null"も大小文字不問で同じ）で全kind横断。
            custom の個別名はcheck_inの内訳表示ではcustom N 1件に畳まれるため、
            include_stats=Trueの集計で見る
        ids: 指定時はこのsignal idの集合だけに絞る（他のフィルタとAND条件）。
            get_asksのids同様、空配列はids条件なし扱い。この経路はdetailを
            切り詰めない（下記Returns参照）
        limit: 取得件数上限（最大100件、デフォルト20）
        offset: 取得開始位置（ページネーション用）
        include_stats: Trueのとき kind×status のクロス集計と直近30日サマリを付与

    Returns:
        成功時: {"signals": [...], "total_count": int, "stats": {...}(include_stats時のみ),
            "next": [{"tool": "get_signals", "args": {"ids": [...], "status": null}}]
            (下記の切り詰めが発生した行がある場合のみ)}
        失敗時: {"error": {"code": ..., "message": ...}}
        各signalのidは他のget系ツールと同様id_rawとして返る（idキー自体は含まない）。
        refs内の各要素のid・promoted_id・context内にネストした参照（missed_ids等）も
        同じ変換で対応する`{id_key}_raw`に退避される。
        session_id/fingerprintは記録側の内部相関・dedup専用フィールドのため含まない。
        idsを指定しない一覧では、各行のdetailが300字を超える場合は300字に切り詰め
        detail_truncated: trueを付与する（DB上の値は変わらない）。全文が必要なら
        返ってきたidsをnextに従ってget_signals(ids=[...], status=null)で取り直す
    """
    return signal_service.get_signals(
        status=status, kind=kind, ids=ids, limit=limit, offset=offset,
        include_stats=include_stats,
    )


@mcp.tool()
def update_signal(
    signal_id: int,
    status: str,
    promoted_type: str | None = None,
    promoted_id: int | None = None,
) -> dict:
    """シグナルのトリアージ状態を遷移する（update signal triage status、orch/親セッション専用）。

    promoted_type/promoted_id は既存エンティティ（topic/activity/decision/log/material）
    への参照であり、両方指定時のみ実在チェックの上でリンクする。実体の作成は行わない
    （昇格実体は既存の add 系ツールで別途作成する）。

    Args:
        signal_id: 対象シグナルID
        status: 遷移先status（"new"|"triaged"|"promoted"|"dismissed"）
        promoted_type: 昇格先エンティティ種別（"topic"|"activity"|"decision"|"log"|"material"）。
            省略時は既存の紐付けを変更しない
        promoted_id: 昇格先エンティティID。promoted_typeと同時に指定する

    Returns:
        成功時: {"signal": {...}}（更新後の行。idはid_rawとして返り、
            session_id/fingerprintは含まない。refs/promoted_id/context内参照の
            id_raw化も含め、get_signalsと同じ整形）
        失敗時: {"error": {"code": ..., "message": ...}}
    """
    return signal_service.update_signal(
        signal_id, status, promoted_type=promoted_type, promoted_id=promoted_id
    )


@mcp.tool()
def audit_workflow(
    days: int = 7,
    detectors: list[str] | None = None,
    record: bool = False,
) -> dict:
    """運用の詰まり・摩擦をサーバー側の集計で点検する（audit workflow smells）。

    既定は読み取り専用。record=Trueのときだけ結果を資材（タグworkflow-audit）に残し、
    前回より増えた検出をsignalに積む。検出器の一覧と返り値の形は
    docs/spec/mcp-tools.mdの2.34。

    Returns:
        {generated_at, window, findings, skipped}
    """
    return workflow_audit_service.audit_workflow(
        days=days, detectors=detectors, record=record, session_id=get_caller_session_id()
    )


# ----------------------------
# asks（判断委譲の受け皿）
# ----------------------------


@mcp.tool()
def add_ask(
    question: str,
    tags: list[str],
    blocks: list[int] | None = None,
    kind: str = "ask",
    context: str | None = None,
    choices: list[str] | None = None,
    notify: bool = True,
) -> dict:
    """人間にしか決められない判断を問いとして1件積む（add an ask）。答え待ちの間、blocksで指定したactivityを止める。

    離席中・セッション跨ぎでしか答えられない判断に限る。その場で答えられるなら
    聞いてdecisionにする。

    question/contextの構成は`ask-compose` skillを必ず経由すること。kind="meta"は
    例外で、`ask-distill`/`ask-watch`の組み立て方に従い直接呼ぶ。

    同じ問い（正規化後questionのfingerprint一致）が答え待ち（open）で既にあれば
    新規行を作らず出現回数を+1し、blocks/要求元セッションはUNIONで追記、
    context/最終出現時刻は今回の値で上書きする。answered/promoted/dismissed/withdrawnの
    同一問いは別のライフとして新規行になる（訂正は新規postで行い、リンクは張らない）。
    dedup時（同一fingerprintのopen ask再post）は今回渡したkind/choicesを無視し、
    初回投入時の値を保持する。tagsはこのaskにまだ1件も紐付いていない場合のみ解決・付与される
    （タグ解決自体が失敗した場合は次回の同一問い再postで
    再試行される）。

    レスポンスのsimilar_asks（裁定内容込み）を読み、同型の問いが繰り返され裁定が
    一貫していると判断した場合は、`ask-distill` skill を使ってメタaskの起票を
    検討すること。

    Claude Codeでは、notify希望のaskが回答・処理済みになるとCALMのhookが
    このセッションを起こす（Monitorは不要）。待たないならnotify=False。
    push未着でも次回のcheck_in/get_asksで拾える（正はpull）。

    Args:
        question: 問い本文（空不可、500字以内）
        tags: タグ配列（必須、1個以上。`domain:`タグを最低1つ含むこと。素タグは任意）
        blocks: この問いが答え待ちで止めているactivityのid一覧。通常ask（kind="ask"）では
            1件以上必須。kind="meta"のときだけ省略・空配列を許す（特定のactivityを
            止めない裁定依頼のため）。指定する場合は全て存在するactivityであること。
            全てcompleted状態のときはエラー（1件でも進行中/未着手/一時停止のactivityが
            あれば通す）
        kind: "ask"（通常ask、デフォルト）または"meta"（メタask）
        context: 背景（optional、8000字以内）
        choices: 選択肢テンプレート（optional、最大3件、1件100字以内）。指定すると
            AskUserQuestion風の選択式UIをダッシュボード等で組み立てられる。
            回答（answer_ask）は引き続き自由文字列のまま
        notify: 既定True。Falseで通知書き込み・hookによる待機・起床をしない
            （後からunsubscribe_askでも外せる）。pull（check_in/get_asks）には影響しない

    Returns:
        成功時: {"id": int, "deduped": bool, "occurrence_count": int,
            "notify_path": str, "similar_precedents": [...], "similar_asks": [...]}
            （notify_pathは未生成のことがある。similar_*は各最大3件、
            embeddingサーバー未起動時は空配列）
        失敗時: {"error": {"code": "VALIDATION_ERROR", "message": ...}}
            （ask行の作成自体は成功しタグ解決のみ失敗した場合は "id" も含まれる。
            ask自体は作成済み・タグは空のまま残るため、同一questionで再度add_askを
            呼べばタグ解決が再試行される）
    """
    return ask_service.add_ask(
        question,
        blocks,
        tags,
        kind=kind,
        context=context,
        choices=choices,
        session_id=get_caller_session_id(),
        notify=notify,
    )


@mcp.tool()
def get_asks(
    status: str | None = "open",
    blocking_activity_id: int | None = None,
    triage_pending_only: bool = False,
    tags: list[str] | None = None,
    kind: str | None = None,
    ids: list[int] | None = None,
    limit: int = 20,
    offset: int = 0,
    include_stats: bool = False,
) -> dict:
    """add_askで記録されたaskを一覧・集計する（list/get asks）。

    Args:
        status: フィルタ対象のstatus（"open"|"answered"|"promoted"|"dismissed"|"withdrawn"）。
            null指定で全status横断（文字列"null"も大小文字不問で同じ）。デフォルトは答え待ちの"open"のみ。
            triage_pending_only指定時は無視される
        blocking_activity_id: 指定時はそのactivityをblockしているaskだけに絞る
        triage_pending_only: Trueでstatus='answered'かつ未トリアージのみに絞る
        tags: タグ配列（optional。指定時はAND条件でフィルタ、未指定時は全件。
            空配列を明示指定した場合はVALIDATION_ERRORになる）
        kind: フィルタ対象のkind（"ask"|"meta"）。null指定（文字列"null"も大小文字不問で同じ）でフィルタなし
        ids: 指定時はこのask idの集合だけに絞る（他のフィルタとAND条件）。
            自分がadd_askした特定のask_id一覧の状態を直接引き当てたい場合に使う
            （statusは既定"open"のままだと絞り込まれてしまうため、状態を問わず
            確認したい場合はstatus=nullも併せて指定すること）
        limit: 取得件数上限（最大100件、デフォルト20）
        offset: 取得開始位置（ページネーション用）
        include_stats: Trueのときstatus別クロス集計と直近30日サマリを付与

    Returns:
        成功時: {"asks": [...], "total_count": int, "stats": {...}(include_stats時のみ)}
        失敗時: {"error": {"code": ..., "message": ...}}
        各askのidはid_rawとして返る。promoted_decision_idも他エンティティへの内部ID
        参照のためpromoted_decision_id_rawへ退避される。fingerprintは含まない。
        各askにblocks（[{"id_raw", "title", "status"}, ...]）、requesters
        （要求元session_idの文字列リスト）、tags（タグ文字列のリスト。タグnotesは
        含まない）が合流される。choicesはadd_ask時に指定していればstring配列、
        未指定ならnull。notify_wanted（0または1）は通知希望の有無
        （add_askのnotify引数、またはunsubscribe_askでの解除状態）を示す。

    既知の制約: 通知の「消費済み」マーク（hooks/ask_notify_section.pyの
    tracked_ask_idsからの除去）は、hook経由の照会でのみ発生する。この
    MCPツールをLLMが自分で直接呼んだ場合はローカルのtracked_ask_idsを
    更新しないため（呼び出し元セッションのstateファイルにMCPサーバーから
    直接書き込めない）、次のUserPromptSubmitで同じ回答が
    hook経由でもう一度表示されることがある。
    """
    return ask_service.get_asks(
        status=status,
        blocking_activity_id=blocking_activity_id,
        triage_pending_only=triage_pending_only,
        tags=tags,
        kind=kind,
        ids=ids,
        limit=limit,
        offset=offset,
        include_stats=include_stats,
    )


@mcp.tool()
def answer_ask(ask_id: int, answer_body: str) -> dict:
    """答え待ち（open）のaskに回答する（answer an ask）。1問1答（answerは1回のみ）。

    open askを一覧して1件ずつ回答する定型作業は`ask-answer` skillを経由すること。

    トリアージ（promote/dismiss）はここでは行わない。判定はLLMの仕事のため、
    次のcheck_inで配達されるかget_asks(triage_pending_only=true)で拾われるまで
    遅延する。answered/promoted/dismissed済みのaskへの再回答は拒否する
    （訂正はadd_askで新規postする別ライフとして扱う）。

    Args:
        ask_id: 対象ask ID
        answer_body: 回答本文（空不可、8000字以内）

    Returns:
        成功時: {"id": int, "status": "answered", "triage_pending": true,
            "blocked_activities": [int, ...], "next_step": "..."}
        失敗時: {"error": {"code": "VALIDATION_ERROR", "message": ...}}
            （対象がopen状態でない場合を含む）
    """
    return ask_service.answer_ask(
        ask_id, answer_body, session_id=get_caller_session_id()
    )


@mcp.tool()
def triage_ask(
    ask_id: int,
    action: str,
    decision: str | None = None,
    reason: str | None = None,
    title: str | None = None,
    tags: list[str] | None = None,
    topic_id: int | None = None,
    dismiss_reason: str | None = None,
) -> dict:
    """answered状態のaskをpromote（decision化）またはdismissへ振り分ける（triage an answered ask）。

    promoteはdecision/reason/title/tags/topic_idをそのままadd_decisionsに渡して
    decisionを生成し、promoted_decision_idとして紐付ける。dismissはdismiss_reasonを
    記録するのみで実体は作らない。このaskが止めていたactivityとの紐づけ
    （ask_blocks）は残す。待ち状態の判定はaskのstatusで行われるため、決着後は
    待ちとして表示されず、check_inの「最近決着したask」枠から辿れる。

    一般化ルール（同型の問いを今後AIが自己裁定してよいというルール）の発効は、
    必ずこのtriage_askによるメタask（kind="meta"のask）への人間のpromote裁定を
    経て行うこと。機械もLLMも、判例の蓄積だけを根拠に自己判断で発効してはならない。

    kind="meta"のpromoteはrule-placement skillに従い、配置（habits/tag-notes/
    pin/判例decision/rules等どの経路へ置くか）を先に実行してから呼ぶこと。
    生成するdecisionは発効の裁定記録1件とし、reasonにはどのルールをどこへ
    置いたかの配置台帳を残す（DB外への配置は経路のパスを必須で書く）。

    Args:
        ask_id: 対象ask ID
        action: "promote" または "dismiss"
        decision: action="promote"のとき必須。生成するdecisionの内容
        reason: action="promote"のとき必須。生成するdecisionの理由
        title: action="promote"時のdecisionの見出し（optional、35字以内）
        tags: action="promote"時のdecisionに付けるタグ（optional）
        topic_id: action="promote"時、生成するdecisionを紐付けるトピックID。
          add_decisions側でtopic_id必須のバリデーションを行うため、省略するとpromoteは
          VALIDATION_ERRORで失敗する（action="dismiss"では不要）
        dismiss_reason: action="dismiss"のとき必須。見送り理由

    Returns:
        成功時(promote): {"id": int, "status": "promoted", "promoted_decision_id": int}
            （kind="meta"のaskのみ、配置フローへ誘導する"next_step": strを追加で含む）
        成功時(dismiss): {"id": int, "status": "dismissed"}
        失敗時: {"error": {"code": "VALIDATION_ERROR", "message": ...}}
            （対象がanswered かつ未トリアージでない場合、必須引数欠落を含む）
    """
    return ask_service.triage_ask(
        ask_id,
        action,
        decision=decision,
        reason=reason,
        title=title,
        tags=tags,
        topic_id=topic_id,
        dismiss_reason=dismiss_reason,
        session_id=get_caller_session_id(),
    )


@mcp.tool()
def withdraw_ask(ask_id: int, reason: str) -> dict:
    """答え待ち（open）のaskを自発的に取り下げる（withdraw/cancel an ask）。

    誤って積んでしまった問いを、人間の回答を待たずに取り消す導線。取り下げ後は
    このaskが止めていたactivityのblockを解除する（ask_blocksを削除、
    要求元セッションの記録は参照ログとして残す）。同一内容の再postは、
    誤操作保護のため取り下げから5分間は拒否される。

    add_askのレスポンスに含まれるsimilar_asks（裁定内容=answer_body込み）を確認し、
    同型の問いに既に一貫した裁定が存在してそれに従って自己裁定できると判断した場合は、
    withdraw_askを呼び、reason引数に根拠となった判例（どのask/decisionに基づいたか）を
    明記すること。

    Args:
        ask_id: 対象ask ID
        reason: 取り下げ理由（空不可）

    Returns:
        成功時: {"id": int, "status": "withdrawn"}
        失敗時: {"error": {"code": "VALIDATION_ERROR", "message": ...}}
            （対象がopen状態でない場合を含む）
    """
    return ask_service.withdraw_ask(
        ask_id, reason, session_id=get_caller_session_id()
    )


@mcp.tool()
def unsubscribe_ask(ask_id: int) -> dict:
    """このaskの通知希望（notify_wanted）を明示的に外す（unsubscribe from ask notifications）。

    以後answer_ask/triage_ask(dismiss)が実行されても、add_askが返した
    notify_pathへの書き込みが行われなくなる（Monitor監視やhookの自動通知が
    来なくなる）。「サブスクを外した＝完全に見えなくなる」わけではなく、
    pull（check_in/get_asks）では引き続き通常通り見える。statusは問わず
    いつでも呼べる（既に回答済み・却下済みのaskに対しても呼べる）。

    同一の問いが複数セッションからadd_askされた（要求元セッションが2件以上）
    askには対応していない。notify_wantedはask単位の単一フラグで要求元単位では
    ないため、外すと他のセッションの通知希望も巻き添えで止まってしまう。

    Args:
        ask_id: 対象ask ID

    Returns:
        成功時: {"id": int, "notify_wanted": false}
        失敗時: {"error": {"code": "VALIDATION_ERROR", "message": ...}}
            （対象askが存在しない場合、または要求元セッションが2件以上の場合）
    """
    return ask_service.unsubscribe_ask(ask_id)


# asks ダッシュボード向けHTTP API（MCPプロトコル外の薄いラッパー）。
# 認証なし（calmはlocalhostに他者がアクセスできる場合を脅威モデルに
# 含めていないため）。get_asks/answer_askの2呼び出しに限定し、他のMCPツール
# （add_decisions等の破壊的・機微な操作）には一切触れない。
# CSRF対策としてOriginヘッダのlocalhost限定チェックを行う（_check_origin）。
# ブラウザのsame-origin GETはOriginヘッダを付与しないためこのチェックを
# 素通りしうるが、Hostヘッダのlocalhost限定チェック（TrustedHostMiddleware）を
# 別途サーバー全体に適用しており、DNS rebinding経路はそちらで塞いでいる。

# ブラウザからのfetch()を許可するOrigin（Originヘッダチェック・CORS両方で使う）。
# 任意ポートのhttp://localhost・http://127.0.0.1のみ許可し、https/他ホストは拒否する。
_ALLOWED_ORIGIN_RE = re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d+)?$")

# Hostヘッダ検証（TrustedHostMiddleware）で許可するホスト名。
# Starletteはポート部分を落として比較するため、ポート付きの値は書かない
# （書いても常に不一致になり、正規のリクエストまで拒否してしまう）。
_ALLOWED_HOSTS = ["localhost", "127.0.0.1"]


def _ask_error_status_code(error: dict) -> int:
    code = error.get("code")
    if code == "VALIDATION_ERROR":
        return 400
    return 500


def _sanitize_ask_error(result: dict, context: str) -> dict:
    """DATABASE_ERRORのmessageを一般化し、詳細はログにのみ残す。

    ask_serviceが返すDATABASE_ERRORのmessageは例外の文字列表現（DBパスの
    断片やSQL文の一部を含みうる）で、HTTP API経由で外部に漏らすと内部
    構造の手がかりを与えてしまう。VALIDATION_ERRORはユーザー入力起因で
    内部情報を含まないためそのまま返す。
    """
    error = result["error"]
    if error.get("code") == "DATABASE_ERROR":
        logger.error("%s: %s", context, error.get("message"))
        return {"error": {"code": "DATABASE_ERROR", "message": "internal error"}}
    return result


def _build_cors_middleware() -> Middleware:
    """asksダッシュボードAPI（/api/asks系）向けのCORS許可設定を組み立てる。

    allow_origin_regexを_ALLOWED_ORIGIN_REと同じ範囲（localhost/127.0.0.1の
    任意ポート）に揃え、ワイルドカード全許可は避ける。
    """
    return Middleware(
        CORSMiddleware,
        allow_origin_regex=_ALLOWED_ORIGIN_RE.pattern,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type"],
        allow_credentials=False,
    )


def _build_trusted_host_middleware() -> Middleware:
    """Hostヘッダをlocalhost/127.0.0.1限定に検証するミドルウェアを組み立てる。

    サーバー全体のASGIアプリに適用する（/api/asks系に限らない）。許可外の
    Hostは400（プレーンテキスト "Invalid host header"）で拒否する。
    """
    return Middleware(
        TrustedHostMiddleware,
        allowed_hosts=_ALLOWED_HOSTS,
    )


def _check_origin(request: Request) -> JSONResponse | None:
    """OriginヘッダをCSRF対策として検証する。

    Originヘッダが存在し、かつlocalhost/127.0.0.1（任意ポート）以外を指す場合のみ
    403で拒否する。Originヘッダが無いリクエスト（curl・Postman・サーバーサイド
    スクリプト等）は許可する。CSRFはブラウザが自動付与するOriginヘッダを悪用する
    攻撃であり、ヘッダの無いリクエストはそもそも攻撃の対象外のため。

    Returns:
        拒否する場合は403のJSONResponse、許可する場合はNone。
    """
    origin = request.headers.get("origin")
    if origin is None or _ALLOWED_ORIGIN_RE.fullmatch(origin):
        return None
    return JSONResponse(
        {"error": {"code": "FORBIDDEN", "message": "origin not allowed"}},
        status_code=403,
    )


@mcp.custom_route("/api/asks", methods=["GET"])
async def http_get_asks(request: Request) -> JSONResponse:
    """ダッシュボード等の外部アプリ向け、MCPプロトコル外の薄いGET API。認証なし（localhost限定運用前提）。"""
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    status = request.query_params.get("status", "open")
    kwargs: dict = {"status": status}
    for param_name in ("limit", "offset"):
        raw_value = request.query_params.get(param_name)
        if raw_value is None:
            continue
        try:
            kwargs[param_name] = int(raw_value)
        except ValueError:
            return JSONResponse(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": f"{param_name} must be an integer",
                    }
                },
                status_code=400,
            )
    result = ask_service.get_asks(**kwargs)
    if "error" in result:
        result = _sanitize_ask_error(result, "http_get_asks")
        return JSONResponse(result, status_code=_ask_error_status_code(result["error"]))
    return JSONResponse(result)


@mcp.custom_route("/api/asks/{ask_id}/answer", methods=["POST"])
async def http_answer_ask(request: Request) -> JSONResponse:
    """ダッシュボード等の外部アプリ向け、MCPプロトコル外の薄いPOST API。認証なし（localhost限定運用前提）。"""
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    try:
        ask_id = int(request.path_params["ask_id"])
    except (KeyError, ValueError):
        return JSONResponse(
            {"error": {"code": "VALIDATION_ERROR", "message": "ask_id must be an integer"}},
            status_code=400,
        )
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            {"error": {"code": "VALIDATION_ERROR", "message": "invalid JSON body"}},
            status_code=400,
        )
    if not isinstance(body, dict):
        return JSONResponse(
            {"error": {"code": "VALIDATION_ERROR", "message": "request body must be a JSON object"}},
            status_code=400,
        )
    answer_body = body.get("answer_body")
    if not isinstance(answer_body, str):
        return JSONResponse(
            {"error": {"code": "VALIDATION_ERROR", "message": "answer_body must be a string"}},
            status_code=400,
        )
    result = ask_service.answer_ask(ask_id, answer_body, session_id="dashboard")
    if "error" in result:
        result = _sanitize_ask_error(result, "http_answer_ask")
        return JSONResponse(result, status_code=_ask_error_status_code(result["error"]))
    return JSONResponse(result)


# ----------------------------
# セッション別名（並行セッションの現在地表示）
# ----------------------------


@mcp.tool()
def get_sessions() -> dict:
    """Choose: ListAgents 等で見えた他セッションの自動生成名（例: workspace-a2）が、どのアクティビティを担当しているのか知りたいとき（get sessions, session name lookup）。

    稼働中の Claude Code セッションについて「CLI 表示名 → 人間可読な別名」の対応表を
    返す。別名は各セッションが check_in したアクティビティから自動生成され、
    set_session_alias で上書きできる。CLI プロセスが消滅したセッションの行は
    自動的に除外される。

    ListAgents / Peer sessions の情報をユーザーに提示するときは、本ツールで別名に
    変換してから見せること。生の自動生成名のままではどのセッションが何をしているか
    判別できない。対応表に無い名前はそのまま表示し「未 check-in」と添える。

    name は CLI 側で変わりうる宛先、cli_session_id と cli_pid は見分けのための値。
    /resume の後は同じ cli_session_id のプロセスが複数ありうるので、見分けには
    cli_pid を使う。

    name が同じ行が複数あり ListAgents の宛先を1つに絞れないとき:
    1. 目的のアクティビティの行を選び、その行の cli_pid を取る
    2. `claude agents --json` でその pid の行を探し、kind と startedAt を見る
    3. ListAgents で同じ名前の行のうち種類と「started 〜 ago」が合う行の ref を使い、
       「名前 [ref]」で SendMessage する
    4. それでも絞れなければ、候補全部へ目的のアクティビティ名を名指しし
       「該当しなければ無視」と添えて送る

    Returns:
        {"sessions": [{"name": str, "alias": str,
                       "alias_source": "derived" | "manual",
                       "activity_id": int | None, "activity_title": str | None,
                       "activity_status": str | None, "cwd": str | None,
                       "cli_session_id": str | None, "cli_pid": int | None,
                       "is_self": bool, "updated_at": str}, ...],
         "count": int}
        cli_session_id と cli_pid は `claude agents --json` の sessionId と pid と
        同じ値。updated_at 降順。呼び出し元自身の行は is_self: true（peer として
        再掲しないこと）
    """
    caller_session_id = get_caller_session_id()
    sessions = session_registry_service.list_sessions(self_bridge_session_id=caller_session_id)
    return {"sessions": sessions, "count": len(sessions)}


@mcp.tool()
def set_session_alias(alias: str) -> dict:
    """Choose: 自セッションの別名を明示的に付け替えたいとき（set/rename session alias）。自動生成名が分かりにくい・他セッションと衝突して接尾辞が付いた場合など。

    別名は現在 check_in しているアクティビティに紐づく。別のアクティビティへ
    check_in し直すと、自動生成された別名に戻る。

    Args:
        alias: 1〜24文字。前後の空白は除去される。改行・制御文字は不可

    Returns:
        成功時: {"name": str, "alias": str, "requested_alias": str, "collided": bool}
                collided が true のとき alias は衝突回避で接尾辞（-2, -3 …）が
                付いた値になっている。その旨をユーザーに伝えること
        失敗時: {"error": {"code": "VALIDATION_ERROR" | "SESSION_UNRESOLVED"
                           | "NOT_REGISTERED", "message": str}}
                SESSION_UNRESOLVED は呼び出し元の Claude Code CLI プロセスを
                解決できなかったとき。NOT_REGISTERED は未 check_in（先に
                check_in が必要）
    """
    caller_session_id = get_caller_session_id()
    return session_registry_service.set_alias(bridge_session_id=caller_session_id, alias=alias)


@mcp.tool()
def get_feedback_entries(
    name: str | None = None,
    query: str | None = None,
    include_deleted: bool = False,
) -> dict:
    """Choose: 躓きを踏まえて自分に配達しているフィードバックエントリを読みたいとき（get feedback entries）。

    write_feedback_entryでupdate/deleteする前には必ずこれを呼び、返ってきた
    read_markを渡すこと(印が古いと拒否される)。

    Args:
        name: 完全一致で1件に絞る
        query: body/refへの部分一致検索
        include_deleted: Trueで削除済み(deleted_at IS NOT NULL)も含める

    Returns:
        {"ok": true, "entries": [{"id", "name", "body", "ref", "strength", "timing",
         "condition", "delivered_count", "overridden_count", "deleted_at",
         "created_at", "updated_at", "notes": [{"kind","body","created_at"}, ...],
         "read_mark": int}, ...]}
    """
    return feedback_service.get_feedback_entries(name=name, query=query, include_deleted=include_deleted)


@mcp.tool()
def write_feedback_entry(
    name: str,
    action: Literal["create", "update", "delete"],
    body: str | None = None,
    ref: str | None = None,
    strength: Literal["notify", "block"] | None = None,
    timing: Literal["utterance", "tool_fail", "pre_tool", "output"] | None = None,
    condition: dict | str | None = None,
    read_mark: int | None = None,
) -> dict:
    """Choose: フィードバックエントリを作る・直す・消すとき（write/create/update/delete a feedback entry）。

    create/updateはbody/strength/timing/conditionを全て渡す(部分更新ではなく
    全置き換え)。update・deleteと、削除済み名前へのcreate(復活)はread_mark
    必須(get_feedback_entriesで取得した値をそのまま渡す)。名前が未使用の
    通常のcreateだけread_mark不要。

    Args:
        name: 英小文字・数字・ハイフンのみ
        action: "create" | "update" | "delete"
        body: エントリ本文(50字以内の一言。新規作成と本文を変える更新に掛かる。長い説明はrefへ)
        ref: 参照(任意、500字以内)
        strength: "notify"(知らせる) | "block"(止める、timing='pre_tool'必須)
        timing: "utterance"(発話時) | "tool_fail"(ツール失敗時) | "pre_tool"(実行直前)
            | "output"(自分の直前の出力文に語があったとき。次のUserPromptSubmitで届く。
            照合対象は前回以降のassistantのtextブロックだけ。fieldは'text'固定、toolはnull。
            同じセッションで同じエントリは5ターンに1回まで。notify専用)
        condition: {"tool": str|None, "all": [{"field","op":"regex"|"len_gt","value"}, ...]}
            (all は0〜3要素、dictまたはJSON文字列)。timingごとのfield予約名は
            get_feedback_entriesで既存エントリを見て確認すること
        read_mark: update/delete/復活のときは対象エントリの最新read_mark必須

    Returns:
        成功時: {"ok": true, "entry": {...}}(get_feedback_entriesの1件と同形)
        失敗時: {"ok": false, "error": {"code": "VALIDATION_ERROR"|"NOT_FOUND"
            |"CONFLICT"|"DUPLICATE"|"DATABASE_ERROR", "message", "fix"}}
    """
    return feedback_service.write_feedback_entry(
        name=name,
        action=action,
        body=body,
        ref=ref,
        strength=strength,
        timing=timing,
        condition=condition,
        read_mark=read_mark,
    )


@mcp.tool()
def add_feedback_note(name: str, kind: Literal["stumble", "note"], body: str) -> dict:
    """Choose: フィードバックエントリに観測・経緯を書き足したいとき（add a note to a feedback entry）。

    read_mark不要でいつでも書ける。削除済みエントリにも足せる(観測記録は
    削除後も続けられる)。

    Args:
        name: 対象エントリの名前
        kind: "stumble"(踏んだ・躓いた事実) | "note"(それ以外の経緯)
        body: ノート本文(500字以内)

    Returns:
        成功時: {"ok": true, "note": {"kind","body","created_at"}, "read_mark": int,
            "hint": str(任意。未処理の躓きが3件以上のときだけ付く)}
        失敗時: {"ok": false, "error": {"code": "VALIDATION_ERROR"|"NOT_FOUND"
            |"DATABASE_ERROR", "message", "fix"}}
    """
    return feedback_service.add_feedback_note(name=name, kind=kind, body=body)


# ヘルスチェックエンドポイント
@mcp.custom_route("/health", methods=["GET"])
async def health(_request: Request) -> JSONResponse:
    now = datetime.now(UTC)
    return JSONResponse({
        "status": "ok",
        "pid": os.getpid(),
        "started_at": _SERVER_STARTED_AT.isoformat(),
        "uptime_sec": int((now - _SERVER_STARTED_AT).total_seconds()),
        "version": _SERVER_VERSION_ID,
    })


# セッションエンドポイント（HTTPモード用カスタムルート）
@mcp.custom_route("/session/register", methods=["POST"])
async def session_register(request: Request) -> JSONResponse:
    """セッション登録エンドポイント"""
    mgr = get_session_manager()
    if mgr is None:
        return JSONResponse(
            {"error": "Session management not available (stdio mode)"},
            status_code=503,
        )
    try:
        body = await request.json()
        session_id = body.get("session_id")
        if not session_id or not isinstance(session_id, str):
            return JSONResponse(
                {"error": "session_id is required (string)"},
                status_code=400,
            )
        is_new = mgr.register(session_id)
        # セッション台帳への書き込みはベストエフォート。ここで例外を上げると
        # mgr.register()自体は成功しているのに本エンドポイントが500になり、
        # launcher側(ローカルモード)はこれを致命エラーとしてプロセス終了する。
        # id_kindは常に'bridge'固定: このエンドポイントはlauncherが自分の
        # session_id(UUID)を送る経路のみで呼ばれ、識別子が取れない
        # ('ephemeral')状況は発生しない。
        try:
            body_harness = body.get("harness")
            body_host = body.get("host")
            session_ledger_service.register(
                session_id,
                id_kind="bridge",
                harness=body_harness if isinstance(body_harness, str) else None,
                host=body_host if isinstance(body_host, str) else socket.gethostname(),
                mode="interactive",
            )
        except Exception:
            logger.exception("session_ledger_service.register failed")
        return JSONResponse({
            "registered": is_new,
            "active_sessions": mgr.active_count,
        })
    except Exception as e:
        logger.exception("session_register failed")
        return JSONResponse({"error": str(e)}, status_code=500)


@mcp.custom_route("/session/unregister", methods=["POST"])
async def session_unregister(request: Request) -> JSONResponse:
    """セッション解除エンドポイント"""
    mgr = get_session_manager()
    if mgr is None:
        return JSONResponse(
            {"error": "Session management not available (stdio mode)"},
            status_code=503,
        )
    try:
        body = await request.json()
        session_id = body.get("session_id")
        if not session_id or not isinstance(session_id, str):
            return JSONResponse(
                {"error": "session_id is required (string)"},
                status_code=400,
            )
        removed = mgr.unregister(session_id)
        # mgr.unregister()がTrueを返す経路はSessionManagerのon_session_removed
        # コールバック(下のSessionManager()構築箇所)経由でmark_endedが既に走るが、
        # サーバー再起動直後などmgr側にin-memory登録が無く(removed=False)
        # コールバックが発火しないケースでも台帳は確実に閉じる。mark_endedは
        # 冪等なので二重発火しても無害。
        try:
            session_ledger_service.mark_ended(session_id, "unregister")
        except Exception:
            logger.exception("session_ledger_service.mark_ended failed")
        return JSONResponse({
            "unregistered": removed,
            "active_sessions": mgr.active_count,
        })
    except Exception as e:
        logger.exception("session_unregister failed")
        return JSONResponse({"error": str(e)}, status_code=500)


# サーバー起動
from src.http_config import HTTP_HOST, HTTP_PORT  # noqa: E402


def _ensure_project_root_cwd() -> Path:
    """HTTPサーバー起動時にcwdをプロジェクトルートに固定する。

    `uv run python -m src.main --transport http` をworktree内など任意の場所から
    起動すると、HTTPサーバープロセスはその場所をcwdとして固定する。当該cwdが
    後から削除・移動されると、embedding_service等のsubprocess呼び出しや相対パス
    操作が存在しないパスを参照し続けるリスクがある（起動失敗・診断困難）。
    cwdをこの関数の `__file__` 由来のプロジェクトルートへ強制し、構造的に防ぐ。

    Returns:
        固定後のproject_rootパス（Path）。
    """
    project_root = Path(__file__).resolve().parent.parent
    os.chdir(project_root)
    return project_root


def _start_embedding_warmup() -> "threading.Thread | None":
    """embeddingサーバーの起動とバックフィルをdaemon threadで先行実行する。

    停止中のembeddingサーバーは最初の記録・検索でlazy spawnされ、モデルロード
    完了まで最大30秒その呼び出しを待たせる。HTTPサーバーの起動と並行して
    温めておくことで、この待ちを初回リクエストから外す。起動処理自体は
    `_ensure_initialized`（spawnロック・クールダウン・バックフィル多重起動防止）に
    任せ、ここでは呼ぶだけにする。

    `CALM_EMBEDDING_WARMUP` が `0` または `false`（大文字小文字不問）で無効化できる。
    """
    if env_get("CALM_EMBEDDING_WARMUP", "1").lower() in ("0", "false"):
        return None
    thread = threading.Thread(
        target=embedding_service._ensure_initialized, name="embedding-warmup", daemon=True
    )
    thread.start()
    return thread


def _setup_server_logging(db_path: str) -> Path:
    """HTTPサーバーのログをファイルへ永続化する。

    launcher（`src/launcher.py`）はサーバープロセスを `stdout=DEVNULL` で起動する
    （stdout はMCPプロトコル用途のため塞げない）。サーバーのstderrは
    `logs/server.stderr.log` へ別途向けられるが、import直後に落ちるような
    致命的な失敗（トップレベルimportの例外等）はこのハンドラでは拾えない
    ため、stderrのファイル化と併用する。

    ログは DB ファイルと同階層の `logs/server.log` に書き、10MBごとに
    最大3世代までローテーションする。

    Args:
        db_path: DBファイルのパス。ログディレクトリはこの親ディレクトリ配下に作る。

    Returns:
        作成したログディレクトリのパス。
    """
    from logging.handlers import RotatingFileHandler

    log_dir = Path(db_path).parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    handler = RotatingFileHandler(
        log_dir / "server.log", maxBytes=10_000_000, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(name)s] %(levelname)s %(message)s"))
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)
    return log_dir


if __name__ == "__main__":
    import argparse
    import signal

    parser = argparse.ArgumentParser(description="calm MCP server")
    parser.add_argument(
        "--transport",
        default="stdio",
        choices=["stdio", "http"],
        help="トランスポート方式（デフォルト: stdio）",
    )
    args = parser.parse_args()

    from src.db import init_database, verify_sqlite_vec

    if args.transport == "http":
        # verify_sqlite_vec/init_databaseより前にログをファイルへ永続化する。
        # この2つが`logger.error`してから`SystemExit`する失敗（sqlite-vec検証失敗、
        # migrationの内容ハッシュ不一致等）は、logging未設定のままだと痕跡が残らない。
        _log_dir = _setup_server_logging(get_db_path())
        logger.info("Server log persisted to %s", _log_dir / "server.log")

    verify_sqlite_vec()
    init_database()
    run_startup_tasks(heal_habit_projection=True)

    if args.transport == "http":
        from src.infra.lock_file import acquire, release
        from src.infra.session_manager import SessionManager, read_liveness_timeout_sec

        # 前のサーバープロセスの時代からended_atが空のまま残っているsessions行を
        # 閉じる（session_ledger_service.close_stale_sessions参照）。ベストエフォート:
        # 失敗してもサーバー起動自体は継続する。
        try:
            closed = session_ledger_service.close_stale_sessions(read_liveness_timeout_sec())
            if closed:
                logger.info(f"Closed {closed} stale session row(s) from a previous server era")
        except Exception:
            logger.exception("close_stale_sessions failed")

        # 起動時cwdをプロジェクトルートに固定する。worktree内などからの起動による
        # cwd差し替えリスクを構造的に潰す（詳細は _ensure_project_root_cwd 参照）。
        _fixed_root = _ensure_project_root_cwd()
        logger.info("HTTP server cwd fixed to %s", _fixed_root)

        # ポートの空き確認
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind((HTTP_HOST, HTTP_PORT))
        except OSError as exc:
            logger.error(f"Port {HTTP_PORT} is already in use")
            raise SystemExit(1) from exc

        # ロックファイル取得
        if not acquire(HTTP_PORT):
            logger.error("Failed to acquire lock file. Another server may be running.")
            raise SystemExit(1)

        # セッションマネージャー初期化
        _session_manager = SessionManager(
            on_session_removed=lambda sid, reason: session_ledger_service.mark_ended(sid, reason),
        )

        def _shutdown_server() -> bool:
            """ウォッチドッグから呼ばれるシャットダウンハンドラ

            処理中のMCPリクエストが無いときだけSIGINTを送る。待ち上限内に
            捌けなければ送らずFalseを返す。

            os.kill(os.getpid(), signal.SIGINT)はWindowsではTerminateProcess
            相当になりfinallyのrelease()が走らない。signal.raise_signalは
            プロセス内にシグナルを送る標準の手段で、全OSでPythonのシグナル
            ハンドラ経由の正常終了経路に乗る。
            """
            def _send():
                logger.info("Shutdown triggered by watchdog, sending SIGINT")
                signal.raise_signal(signal.SIGINT)

            return shutdown_when_idle(_send)

        _session_manager.set_shutdown_callback(_shutdown_server)
        _session_manager.start_watchdog()

        # ファイル陳腐化検知ウォッチドッグ（プラグイン更新後に古いコードで動き続けない
        # ため）。session_managerとは独立したスレッド・独立した判定で動かす。
        # CALM_AUTO_SHUTDOWN_SEC=0 で自動停止を無効化している場合は起動しない。
        from src.infra.staleness_watchdog import StalenessWatchdog

        if _session_manager.is_auto_shutdown_disabled:
            logger.info(
                "Auto-shutdown disabled (CALM_AUTO_SHUTDOWN_SEC=0), "
                "skipping staleness watchdog start"
            )
        else:
            _staleness_watchdog = StalenessWatchdog(
                project_root=_fixed_root,
                shutdown_callback=_shutdown_server,
            )
            _staleness_watchdog.start()

        try:
            _start_embedding_warmup()
            logger.info(f"Starting HTTP server on {HTTP_HOST}:{HTTP_PORT}")
            mcp.run(
                transport="http",
                host=HTTP_HOST,
                port=HTTP_PORT,
                stateless_http=HTTP_STATELESS,
                middleware=[_build_trusted_host_middleware(), _build_cors_middleware()],
            )
        finally:
            release()
    else:
        mcp.run()
