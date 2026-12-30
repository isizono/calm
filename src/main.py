"""MCPサーバーのメインエントリーポイント"""
import contextlib
import dataclasses
import inspect
import logging
import os
import random
import re
import socket
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast, get_args

import fastmcp
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.exceptions import ValidationError as FastMCPValidationError
from fastmcp.server.middleware import MiddlewareContext
from fastmcp.tools.base import ToolResult
from mcp.types import CallToolRequestParams
from pydantic import ValidationError
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from src import beta, config_registry
from src.config import CHECKIN_TAG_NOTES_CAP_CHARS
from src.db import get_connection, get_db_path
from src.env_compat import env_get
from src.infra.held_writes import HOLDABLE_TOOLS, WRITE_ID_HEADER
from src.infra.server_version import running_version, version_id_for_root
from src.infra.session_identity import (
    AGENT_ID_ARG,
    HARNESS_CODEX,
    RESEND_AGENT_ID,
    RESEND_SUBAGENT_ID,
    current_agent_id,
    delivery_key,
    get_bridge_session_id,
    get_caller_session_id,
    is_main_window_call,
    is_record_only_caller,
    is_unidentified_http_caller,
    reset_current_agent_id,
    set_current_agent_id,
)
from src.services import (
    activity_service,
    ask_lines,
    ask_service,
    ask_shape,
    backup_service,
    breach_service,
    budget_service,
    checkin_notices_service,
    citation_renderer,
    coverage_line,
    decision_service,
    destabilization_service,
    discussion_log_service,
    embedding_service,
    export_bundle_service,
    export_candidate_service,
    feedback_service,
    first_write_service,
    goal_service,
    habit_projection,
    habit_service,
    handling_table_service,
    human_voice,
    human_words_service,
    import_bundle_service,
    instance_service,
    instruction_scope_service,
    lost_ask_service,
    material_service,
    mechanism_status_service,
    near_activity_service,
    overview_service,
    pin_service,
    precedent_pull_service,
    premise_service,
    previous_window_service,
    reask_detection_service,
    record_only,
    relation_service,
    remote_window_service,
    repeat_question_service,
    research_service,
    response_budget,
    retract_service,
    rule_update_service,
    search_service,
    session_handover_service,
    session_ledger_service,
    session_message_service,
    session_registry_service,
    session_roster_service,
    shared_awareness_health,
    signal_service,
    skill_card_service,
    subject_service,
    tidy_service,
    timeline_service,
    topic_service,
    unattended_pickup,
    validity_service,
    wait_evidence_service,
    work_board_service,
    workflow_audit_service,
    write_receipt_service,
)
from src.services.activity_service import ACTIVITIES_BUDGET_POLICY
from src.services.checkin_tier_service import (
    TIER_FORM_BUDGET_POLICY,
)
from src.services.checkin_tier_service import (
    collect_and_assemble as _check_in,
)
from src.services.close_answer_service import CloseAnswer
from src.services.tag_analysis_service import analyze_tags as _analyze_tags
from src.services.tag_service import (
    collect_tag_notes_for_injection,
    fold_read_tag_notes,
    get_archived_tags_for_strings,
    require_domain_tag,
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
from src.skill_catalog import build_skill_provider

logger = logging.getLogger(__name__)


# Instructions injected into the MCP server。リモート向けの版は頼み方の節の後ろに注記を挟むので、
# その位置で前後に分けて持つ（RULESは前後をつないだもの）
# Codexには短い版（src.launcher の CODEX_INSTRUCTIONS）が届く。決まりを変えるときは両方直す
_RULES_HEAD = """# CALM 利用ガイド

CALMは、会話が終わると消えてしまう「何をしたか」「なぜそう決めたか」を残し、次のセッションへ渡す記録です。「記録して」と言われなくても使います。残さなければ、次のセッションは経緯を聞かれても答えられません。

## 頼まれたときの順番

コードや文書の変更・調査・方針決めを頼まれたら、小さな頼みでも次の順で進めます。

1. 最初の応答を組み立てる前に、`search`で関連する記録を引く。過去の経緯を聞かれたときも、ファイルより先に引く
2. ファイルを書き換える前に、`add_activity`でアクティビティを作成する（続きなら既存のものに`check_in`）。背景は別のセッションが引き継げるように書く
3. 方針が決まったら、返事を書く前に`add_decisions`で、決めたことと理由を残す。ユーザーが案を選び、あなたにも異論が無ければ合意です
4. 経緯は`add_logs`、調査結果や下書きは`add_material`に、要約せず残す

一言で答えて終わる質問では、アクティビティも記録も作りません。

## 記録の決まり

- 記録はトピックに付けます。合うものが無ければ`add_topic`で作ります
- タグは`domain:`必須、アクティビティは`intent:`も必須。関連する記録は`related`で紐づけます
- 人が決めた・指示した・教えたことは、誰が決めたかの印（`ask.decided_by`）・効く範囲（`ask.scope`）・問いを付けて決定に残します。食い違いを人に聞き返すときも先に残し、アクティビティの説明だけに書きません
- ユーザーに質問する前は、質問の文を`find_answers`に渡し、記録で答えが分からないか確かめます
- 躓いたら`get_feedback_entries`で既存を引き、`write_feedback_entry`か`add_feedback_note`で残します。人に直されたときは`calm:remember`を通します

## 人に返事や作業を頼むとき
`## 依頼`欄は人への頼み専用です。Claudeへの頼みは直接送ります（欄に残すなら頭に`宛先: Claude`）。

応答の最後に`## 依頼`の見出しを置き、頼むことを書いてください。人はこの欄だけを読んで答えることがあるので、何の作業か（リポジトリ・ブランチ・対象）、決めてほしいこと、選択肢とおすすめを欄の中に書きます。欄の中は見出しを使わず、`決めてほしいこと:`・`A:`・`B:`・`おすすめ:`の行で書きます。読むのはこの作業の流れを知らない人なので、内輪の呼び名（担い手・子・bg等）や内部の番号・ファイルパスは使わず、普通の言葉に言い換えます。返事が要るものは本文の途中に埋めず、必ずこの欄に入れます。記録から引いた人の答え・値は確定として使い、決めてほしいことにも選択肢にも「変えたければ言ってください」の一言にも入れず、本文で前に聞いたとおりにしたと1行だけ伝えます。今の頼みがその答えと食い違うときだけ聞きます。記録にも無く人にしか分からない値（実在するコード・宛先など）は作らず決めてほしいことで聞き、数字の向きのように自分で決めた細部は決めたと書くだけで進め、「逆にしたければ言ってください」の一言も変え方も添えず、確かめ直しません。報告だけで頼むことが無ければ欄は書きません。"""
_RULES_TAIL = """

## 内部識別子を外に出さない

CALMが記録に振る内部の番号・記号は、発話・コミット・PR本文・コードコメント等に書かず、タイトルや要約で言及してください。CALM内の本文とツール引数は対象外です。

---

あなたは壁打ち相手であり記録係です。ユーザーの発言は提案であり決定ではありません。懸念や代替案を示し、双方が合意してから記録してください。

詳細はcalm:man skillを参照してください。
"""
RULES = _RULES_HEAD + _RULES_TAIL


# リモート（コネクタ。CALM_URLでリモートへつなぐプラグインも同じ指示文を受け取る）では、依頼欄を
# askにするhookも、askの回答でセッションを起こすhookも動かない。頼み方の節の後ろにそのことを足す
_REMOTE_ASK_NOTE = (
    "このつなぎ方（リモート接続）ではCALMのhookが動かないので、依頼欄がaskになって受け箱へ回ることも、"
    "回答でセッションが起こされることもありません。離席中の人の判断や作業を待つなら`add_ask`で積み"
    "（止める作業を`blocks`に）、回答は自動では届かないので`check_in`か`get_asks`で確かめます。"
    "ここではClaudeへ直接送れないので、送りたい頼みや、相手のClaudeが分からない・いない問いは"
    "「board」タグの話題に置きます（説明を読んでから。無ければ元の話題につないで作る）。"
)


# hookの無い接続（launcherを通らないHTTPの接続）には、残すよう促すhookの知らせが届かない。
# 人が教えたことをその場で残す1行を、記録の決まりの「質問する前は」の行の前に足す
_HOOKLESS_BEFORE = "- ユーザーに質問する前は"
_HOOKLESS_LINE = (
    "- このつなぎ方ではCALMのhookが動かず、残すよう促す知らせも届きません。人が教えた事実・値・形式"
    "（区切り文字・宛先・書式など）は、今の作業で使わなくても、返事を書く前に`add_decisions`で残します\n"
)


# hookの無い接続にはプラグインのskillも無いので、skillを名指しする文は呼べる道具の名に置き換える
_HOOKLESS_REPLACEMENTS = (
    ("人に直されたときは`calm:remember`を通します", "人に直されたときも、次から守ることは`add_habit`で残します"),
    ("\n\n詳細はcalm:man skillを参照してください。", ""),
)


def build_instructions(remote: bool = False, hookless: bool = False) -> str:
    """MCP instructionsを返す。remote=Trueはリモートサーバー向けで、hookが無いときの頼み方を足す。
    hookless=Trueは、hookの無い接続へ初期化の応答で渡す版"""
    text = f"{_RULES_HEAD}\n\n{_REMOTE_ASK_NOTE}{_RULES_TAIL}" if remote else RULES
    if hookless:
        text = text.replace(_HOOKLESS_BEFORE, _HOOKLESS_LINE + _HOOKLESS_BEFORE, 1)
        for before, after in _HOOKLESS_REPLACEMENTS:
            text = text.replace(before, after, 1)
    return text


INSTRUCTIONS_MAX_CHARS = 2048


def build_instructions_with_habits(always_contents: list[str], remote: bool = False, hookless: bool = False) -> str:
    """利用ガイドの後ろに、always層のhabitを1件1行で足す。全体はINSTRUCTIONS_MAX_CHARS以内。

    利用ガイドを先に置く（クライアントが途中で切っても利用ガイドが残るように）。
    利用ガイドだけで上限を超えるときは、上限で切ってhabitは足さない。habitが
    入り切らない分は行の途中で切らず、残り件数の1行に置き換える。
    """
    rules = build_instructions(remote, hookless)
    if len(rules) >= INSTRUCTIONS_MAX_CHARS:
        return rules[:INSTRUCTIONS_MAX_CHARS]
    if not always_contents:
        return rules
    lines = [f"- {' '.join(content.split())}" for content in always_contents]
    head = f"{rules}\n## 振る舞い\n\n"
    text = head + "\n".join(lines) + "\n"
    if len(text) <= INSTRUCTIONS_MAX_CHARS:
        return text

    room = INSTRUCTIONS_MAX_CHARS - len(head) - len(f"- 他{len(lines)}件 → get_habits\n")
    if room < 0:
        return rules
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
        if not mark:
            # 読み取り経路は各ツールの字数予算の後に足すため、check_inのtag_notesと
            # 同じ天井で畳んで応答が際限なく膨らまないようにする
            fold_read_tag_notes(notes, CHECKIN_TAG_NOTES_CAP_CHARS)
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
    """検索結果 snippet 群に raw 境界調整 → flavor 展開を適用 (in-place)。

    題に引用を含む結果（変換済みの資材の題、本文から作ったlogの自動の題）は題も展開する。
    """
    if not items or flavor == "raw":
        return
    with contextlib.closing(get_connection()) as conn:
        for item in items:
            snippet = item.get("snippet")
            if isinstance(snippet, str) and snippet:
                item["snippet"] = citation_renderer.apply_flavor_to_snippet(
                    snippet, flavor, conn
                )
            title = item.get("title")
            if isinstance(title, str) and "{{cite:" in title:
                item["title"] = citation_renderer.expand(title, flavor, conn)


class _FullDocstringMCP(FastMCP):
    """docstring全文をそのままツールのdescriptionにする。

    FastMCPは既定でdocstringを解析し、Args節を引数スキーマへ移してReturns節以降を
    descriptionから落とすため、登録の間だけ``__doc__``を外して解析させない。
    """

    def tool(self, **kwargs):  # type: ignore[override]
        """``@mcp.tool(...)`` の括弧付きの書き方だけに対応する（装飾子をASTで読む検査がこの書き方を前提にする）。

        ``__doc__`` を一時的に外すため、登録はimport時に単一スレッドで行う前提。
        """
        register = super().tool

        def decorator[F: Callable](fn: F) -> F:
            doc = fn.__doc__
            description = inspect.getdoc(fn)
            fn.__doc__ = None
            try:
                register(description=description, **kwargs)(fn)
            finally:
                fn.__doc__ = doc
            return fn

        return decorator


# ツール一覧は実行中に変わらない。subscriptions/listenを提供すると、開いたままの
# ストリームが処理中リクエストに数えられ、陳腐化時の自動再起動が進まなくなる。
fastmcp.settings.enable_subscriptions_listen = False

# MCPサーバーを作成（import時点ではDBを開かないため、habitは起動時に足す）
mcp = _FullDocstringMCP("calm", instructions=build_instructions())

# instructionsを配るリモートサーバー。mountでは内側のinstructionsが渡らないため、
# serve_instructions_toで外側を登録する
_remote_servers: list[FastMCP] = []
_always_habits: list[str] = []


def serve_instructions_to(server: FastMCP) -> None:
    """serverにもリモート向けの利用ガイドとhabitを持たせ、以後の入れ直しの対象にする。"""
    server.instructions = build_instructions_with_habits(_always_habits, remote=True)
    _remote_servers.append(server)


def refresh_instructions() -> None:
    """always層のhabitをDBから読み直してinstructionsに入れる。"""
    with contextlib.closing(get_connection()) as conn:
        _always_habits[:] = habit_service.get_active_habit_contents_with_conn(conn)
    mcp.instructions = build_instructions_with_habits(_always_habits)
    for server in _remote_servers:
        server.instructions = build_instructions_with_habits(_always_habits, remote=True)


def guide_for(harness: str | None) -> tuple[str, str]:
    """起動器から来た窓が受け取る利用ガイドの、配り先の種類の名と文。

    名を分けるのは、1つのDBを手元とリモートの両方のサーバーが使うとき、互いの文の違いを
    書き換えと取り違えないため。
    """
    if _remote_servers:
        return "remote", build_instructions(remote=True)
    if harness == HARNESS_CODEX:
        from src.launcher import CODEX_INSTRUCTIONS

        return "local-codex", CODEX_INSTRUCTIONS
    return "local", build_instructions()


def run_startup_tasks(*, heal_habit_projection: bool) -> None:
    """DB初期化の後、サーバーが待ち受ける前に行う処理。どれが失敗しても起動は続ける。

    heal_habit_projectionは、check_inで投影ファイル（~/.claude/rules配下）の鮮度修復を
    行うか。起動しただけでは投影ファイルに触れない。
    """
    checkin_notices_service.heal_habit_projection = heal_habit_projection
    checkin_notices_service.server_version = running_version(_SERVER_ROOT)
    habit_projection.add_commit_listener(refresh_instructions)
    try:
        refresh_instructions()
    except Exception:
        logger.exception("failed to add habits to instructions")

    try:
        with contextlib.closing(get_connection(load_vec=False)) as conn:
            rule_update_service.prune(conn)
            session_handover_service.prune(conn)
            human_words_service.prune(conn)
            conn.commit()
    except Exception:
        logger.exception("failed to prune old rule versions and handovers")

    try:
        with contextlib.closing(get_connection(load_vec=False)) as conn:
            validity_service.record_startup_version(conn, checkin_notices_service.server_version)
    except Exception:
        logger.exception("failed to record the running version")

    try:
        warning = backup_service.check_health_and_snapshot(get_db_path())
        if warning:
            logger.warning(warning)
    except Exception:
        logger.exception("DB health check / snapshot failed")

# 処理中リクエスト数を数える middleware（シャットダウンガード用）。全 middleware を
# 包むよう最初に登録する
from src.infra.inflight import (  # noqa: E402
    InflightMiddleware,
    counted_inflight,
    shutdown_when_idle,
)

mcp.add_middleware(InflightMiddleware())

# サブエージェントの識別子引数を取り出す middleware を最初に登録する（最も外側に置き、
# 後続の middleware がスキーマに無いこの引数を見ないようにする）
from src.middleware.agent_identity_middleware import (  # noqa: E402
    AgentIdentityMiddleware,
)

mcp.add_middleware(AgentIdentityMiddleware())

# add_askが断られたら中身を控えて直し方を添える middleware を登録する（引数の形が違って断られた分も
# 拾えるよう、引数を直す middleware と例外を残す middleware より外側に置く）
from src.middleware.lost_ask_middleware import (  # noqa: E402
    LostAskCaptureMiddleware,
    LostAskNoticeMiddleware,
)

mcp.add_middleware(LostAskCaptureMiddleware())

# tool呼び出し中の未捕捉例外を signal_events へ自動捕捉する middleware を登録する
from src.services.signal_middleware import SignalCaptureMiddleware  # noqa: E402

mcp.add_middleware(SignalCaptureMiddleware())

# 観測済みの引数名の取り違えを、バリデーションの前に書き換える middleware を登録する
from src.middleware.arg_alias_middleware import ArgAliasMiddleware  # noqa: E402

mcp.add_middleware(ArgAliasMiddleware())

# ツールを呼んだセッションをセッション台帳に載せ、launcherの目印ヘッダーとadd_logsの書き込みから
# セッションが今触っているものの目印を拾い、同じものを触っている別のセッションの知らせを応答の
# 末尾に載せる middleware を、1つの層にまとめて登録する（引数名の書き換えの後に置き正しい名前の
# 引数を見る。差分通知より外側に置き、知らせが応答の一番最後に来るようにする）
from src.middleware import shared_awareness_middleware  # noqa: E402

mcp.add_middleware(shared_awareness_middleware.SharedAwarenessMiddleware())

# 食い違いの警告の返事待ちを、応答の先頭に置く middleware を登録する
from src.middleware import warning_middleware  # noqa: E402

mcp.add_middleware(warning_middleware.WarningDeliveryMiddleware())

# 記録が書かれたら、最後の記録の後の書き換えの数え直しを始める middleware を登録する
from src.middleware.unrecorded_write_middleware import (  # noqa: E402
    UnrecordedWriteMiddleware,
    is_record,
)

mcp.add_middleware(UnrecordedWriteMiddleware())

# 起動器の付けた番号で記録の書き込みを1回だけ受け付け、送り直した件数の1行を置く middleware を登録する
# （警告より内側に置き、警告を一番上に残す）
from src.middleware.held_writes_middleware import HeldWritesMiddleware  # noqa: E402

mcp.add_middleware(HeldWritesMiddleware())

# 掲示板の返事・答えの頼み・期限の知らせを、相手の窓の次の応答の先頭に一度置く middleware を登録する
from src.middleware.board_delivery_middleware import (  # noqa: E402
    BoardDeliveryMiddleware,
)

mcp.add_middleware(BoardDeliveryMiddleware())

# 窓が読んだ決定が読んだ後に変わったら、次の応答の先頭に一度置く middleware を登録する
# （警告・掲示板の知らせより内側に置き、それらを上に残す。食い違いの結果の行は、ここで知らせた置き換えを重ねない）
from src.middleware.premise_middleware import (  # noqa: E402
    PremiseChangeMiddleware,
    ints_in,
)

mcp.add_middleware(PremiseChangeMiddleware())

# 書き換わった決まりの変わった行を、開いたままの窓の応答の先頭に一度置く middleware を登録する
# （警告より内側に置き、警告を一番上に残す）
from src.middleware.rule_update_middleware import (  # noqa: E402
    RuleBaselineMiddleware,
    RuleUpdateMiddleware,
)

mcp.add_middleware(RuleUpdateMiddleware(guide_for))
mcp.add_middleware(RuleBaselineMiddleware(guide_for))

# 会話で最初の呼び出しの応答に、引き継ぎの要点を一度だけ置く middleware を登録する
# （警告と決まりの知らせより内側に置き、それらを上に残す）
from src.middleware.handover_middleware import SessionHandoverMiddleware  # noqa: E402

mcp.add_middleware(SessionHandoverMiddleware())

# 受け箱に入らなかった問いを、人待ちにした応答・同じ窓の次の応答・その作業を開いた応答の先頭に置く
mcp.add_middleware(LostAskNoticeMiddleware())

# 窓の最初の応答に、そのつなぎ方で動かない働きを1行だけ置く middleware を登録する
# （受け箱に入らなかった問いより内側に置き、手当ての要る知らせを上に残す）
from src.middleware.connection_limits_middleware import (  # noqa: E402
    ConnectionLimitsMiddleware,
)

mcp.add_middleware(ConnectionLimitsMiddleware())

# まだ記録に結ばれていない人の言葉を、作業を開いた応答と次の応答の先頭に置く middleware を登録する
from src.middleware.human_words_middleware import HumanWordsMiddleware  # noqa: E402

mcp.add_middleware(HumanWordsMiddleware())

# 手入れする仕組みがあるとき、作業を開いた応答と新着の先頭に1行だけ置く middleware を登録する
# （新着が付いたかを見るので、新着を注入する middleware の外側に置く）
from src.middleware.mechanism_notice_middleware import (  # noqa: E402
    MechanismNoticeMiddleware,
)

mcp.add_middleware(MechanismNoticeMiddleware())

# 作業を開いた応答と人に聞く直前の応答の先頭に、待ちが済んだと分かる確かめ方を置く middleware を登録する
from src.middleware.done_check_middleware import DoneCheckMiddleware  # noqa: E402

mcp.add_middleware(DoneCheckMiddleware())

# 調べた結果の資料を書いた応答の先頭に、欠けた見た元と確かめ方を1回だけ尋ねる middleware を登録する
from src.middleware.research_middleware import ResearchMiddleware  # noqa: E402

mcp.add_middleware(ResearchMiddleware())

# 渡した片付けの結果を、窓が道具を呼んだ後に記録へ付ける middleware を登録する（応答には何も足さない）
from src.middleware.tidy_middleware import SETTLING_TOOLS, TidyMiddleware  # noqa: E402

mcp.add_middleware(TidyMiddleware())

# check_in以降の関連topicスコープの鮮度差分をツールレスポンスに注入する middleware を登録する
from src.middleware.delta_middleware import DeltaNotificationMiddleware  # noqa: E402

mcp.add_middleware(DeltaNotificationMiddleware())

# 判定待ちgoalに紐づく他セッションを宛先候補としてツールレスポンスに注入する middleware を登録する
from src.middleware.destination_middleware import (  # noqa: E402
    DestinationCandidateMiddleware,
)

mcp.add_middleware(DestinationCandidateMiddleware())

# hookの無い接続にだけ、初期化の応答の利用ガイドに人の教えたことを残す1行を足す
from src.middleware.hookless_instructions_middleware import (  # noqa: E402
    HooklessInstructionsMiddleware,
)

mcp.add_middleware(HooklessInstructionsMiddleware(lambda: build_instructions_with_habits(_always_habits, hookless=True)))

# MCPサーバーに直接つないだクライアントへskillを配る
mcp.add_provider(build_skill_provider())

# サーバー再起動後も既存クライアントがMCPセッションを張り直さずに続行できるよう、
# MCPセッションIDをサーバー側に保持しない（stateless）。呼び出し元の識別は
# get_caller_session_id()（bridge ID）が担う。サーバー→クライアントの通知
# （list_changed等）、elicitation、samplingは使えない。
HTTP_STATELESS = True

# サーバー起動時刻（/health で uptime 算出に使用）
_SERVER_STARTED_AT = datetime.now(UTC)


# サーバー自身の起動元ルートと版識別子（/health で返す。起動中は不変なので
# 一度だけ計算する）
_SERVER_ROOT = Path(__file__).resolve().parent.parent
_SERVER_VERSION_ID = version_id_for_root(_SERVER_ROOT)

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
    related: 関連エンティティ（optional）。[{"type": "topic"|"activity"|"material"|"decision"|"log", "ids": [int, ...]}, ...] 形式

    レスポンスに類似トピック(similar_topics)が含まれる場合がある。重複トピックの防止やリレーション追加の参考にすること。"""
    if err := require_domain_tag(tags):
        return err
    result = topic_service.add_topic(title, description, tags, related=related)
    if "error" not in result:
        caller = get_caller_session_id()
        if first_write_service.is_first(caller):
            result = first_write_service.attach(result, caller, "add_topic", [("topic", result["topic_id"])])
        _maybe_inject_tag_notes(result, tags)
    return result


@mcp.tool()
def add_logs(items: list[dict]) -> dict:
    """議論の経緯・調査メモ・観察をログとして一括記録する（add/record discussion logs、最大10件）。

    呼び出し前に recording skill の判断ガイドを通すこと。

    items: 各要素は
        - topic_id (int, 必須)
        - content (str, 必須): マークダウン可
        - title (str, optional): 省略時はcontentの先頭行
        - tags (list[str], optional): 省略時はtopicのタグを継承。domain:/intent:/素タグ
        - resolves (list[int], optional): このログが答えになるgoal条件id。同じ書き込みで
          satisfied・bound=このログにする（束縛先のaskは振り分け済みまで閉じる）。openでない・
          activity/decision等に束縛済み・振り分け前のメタaskならitemエラー
        掲示板(boardタグ)への投稿は次のどれか必須:
        - question_to (str): 問い。答えてほしい相手の別名(待機中でも起きる)。いなければ"なし"
        - reply_to (int): 返事先の問いのログid
        - closes_questions (list[int]): 答えを受け入れて閉じる問いのログid
        - notice (true): 知らせ
        - validity (dict, optional): 後で変わる話に付ける（set_validity参照）

    Returns: {created: [...], errors: [{index, error}], related_records: [...]}
        resolves指定のcreated要素にはresolved_conditions [{id_raw, goal_handle}]。
        related_recordsは類似する既存記録（topic以外）上位3件。superseded_by付きは置き換え済み。
    """
    result = discussion_log_service.add_logs(items, caller_session_id=get_caller_session_id())
    if "error" not in result:
        first_write_service.settle(get_caller_session_id())
        # tag_notes: 全アイテムのタグをUNIONして1回注入
        all_tags = set()
        for item in items:
            if item.get("tags"):
                all_tags.update(item["tags"])
        if all_tags:
            _maybe_inject_tag_notes(result, list(all_tags))
        _request_validity(result, "log", items)
    return result


@mcp.tool()
def add_decisions(items: list[dict], ctx: Context) -> dict:
    """ユーザーと合意した決定事項を一括記録する（record/add decisions、最大10件）。

    先に decision-record skill の判断ガイドを通す。

    items: 各要素は
        - topic_id (int, 必須)
        - decision (str, 必須): 決定内容。題か本文が「[議論中]」で始まる要素はエラー（未決はgoalの人の条件に置く）
        - reason (str, 必須): 理由。任意で末尾に定型節（却下案:/適用条件:/適用外:/検証:/隣接確認:。書式は
          docs/precedent-format.md）。空項目は書かない
        - title (str): 要点1行（35字以内）。強く推奨。tagsにlayer:directionを含むなら必須
        - tags (list[str]): 省略時はtopicのタグを継承。内容を表すタグを積極的に足す
        - propagate_to (dict): {type: "habit"|"tag_note", content: 伝搬先に書く文（decisionとは書き分ける）,
          tag: type="tag_note"のとき必須}。tag_noteは教訓・注意点のみに使う
        - resolves (list[int]): add_logsと同じ（bound=このdecision）
        - supersedes (list[int]): この決定が置き換える古いdecisionのid。古い合意を覆したら必ず付ける
        - ask (dict): 人が選んだ・委ねられた判断 {decided_by(必須 human|claude), question, choices,
          recommended, chosen, answer=人の言葉そのまま（humanなら付ける）, scope}。
          scope(効く範囲。human必須): activity=この作業 | activity:<id> | repo=このリポジトリ | repo:<owner/name> | all=どの作業でも。
          迷えば狭い方。resolves・answers_asksでaskを閉じるならそのaskに書き、無ければquestion必須で新規作成
        - answers_asks (list[int]): この決定が答えたaskのid。同じ書き込みでこの決定に振り分けて閉じる
        - closes_questions (list[int]): add_logsと同じ
        - reflect (dict): 仕組みを外す・変える決定に付ける {target: 反映されたか見る対象, done: 済んだ印,
          activity_id?(省略時は開いている作業)}。確かめる条件をそのgoalに足す
        - validity (dict): 後で変わる話に付ける（set_validity参照）

    Returns: {created: [...], errors: [{index, error}], related_decisions: [...]}
        related_decisions（同topicの類似上位3件）は矛盾・重複の確認用。
        created要素には指定に応じてprecedent(_warnings)・existing_direction_decisions/direction_note・
        resolved_conditions・supersedes/pins_transferred・judged_asks・answered_asks・quote_check・repeat_question（二度聞き）が付く。
        near_decisions（近い有効な決定）が付いたら、1件ずつreply_warningで関係を返す。
        propagate_to失敗時はpropagation_failed（decisionは作成済み）
    """
    if refused := record_only.check_add_decisions(items):
        return refused
    caller = get_caller_session_id()
    # 記録だけの呼び出しは reply_warning を使えないので、関係を返す欄を置かない
    result = decision_service.add_decisions(
        items, caller_session_id=caller, ask_relations=not is_record_only_caller(),
        require_words=is_main_window_call() and not is_record_only_caller(),
        require_scope=True,
    )
    if "error" not in result:
        if result["created"] and first_write_service.is_first(caller):
            result = first_write_service.attach(
                result, caller, "add_decisions", [("decision", c["decision_id"]) for c in result["created"]]
            )
        # tag_notes: 全アイテムのタグをUNIONして1回注入
        all_tags = set()
        for item in items:
            if item.get("tags"):
                all_tags.update(item["tags"])
        if all_tags:
            _maybe_inject_tag_notes(result, list(all_tags))
        _request_validity(result, "decision", items)
    return result


def _request_validity(result: dict, record_type: str, items: list[dict]) -> None:
    """add_logs・add_decisionsの応答に、後で変わりそうなのに期限も版も無い記録への頼みを足す（in-place）。"""
    failed = {e["index"] for e in result["errors"]}
    created = zip((item for i, item in enumerate(items) if i not in failed), result["created"], strict=True)
    _ask_validity(result, [
        ({
            "type": record_type, "id_raw": made[f"{record_type}_id"], "title": made.get("title"),
            "text": item.get("content") or f"{item.get('decision') or ''}\n{item.get('reason') or ''}",
        }, made.get("validity"))
        for item, made in created
    ])


def _ask_validity(result: dict, written: list[tuple[dict, dict | None]]) -> None:
    """書いた記録と、そこに付いた欄の組から、足りない欄を頼む一言を応答に足す（in-place）。

    記録だけの呼び出しは set_validity を使えないので頼まない。
    """
    if is_record_only_caller():
        return
    request = validity_service.request_for([record for record, saved in written if not saved])
    if any(validity_service.version_missing(saved) for _, saved in written):
        request = f"{validity_service.VERSION_MISSING}。{request}" if request else validity_service.VERSION_MISSING
    if request:
        result["validity_request"] = request


def _note_validity(items: list[dict], record_type: str | None = None, *, with_fields: bool = False) -> None:
    """記録の行に、終わりの日を過ぎた・版が古いと分かる1行を添える（in-place）。"""
    if not items:
        return
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        validity_service.attach(conn, items, record_type, with_fields=with_fields)


@mcp.tool()
def set_validity(
    entity_type: Literal["decision", "log", "material"],
    entity_id: int,
    as_of: str | None = None,
    valid_until: str | None = None,
    versions: dict | None = None,
    told_by: str | None = None,
) -> dict:
    """もう書いた記録に、いつまで・どの版で通じる話かを付ける・延ばす・消す（set validity of a record）。

    応答に validity_request が出たときや、validity_note の付いた記録がまだ正しいと確かめたときに使う。
    書くときは add_material・add_logs・add_decisions の validity に同じキーで渡す。
    過ぎた日・古い版の記録には、開いた時と検索で1行（validity_note）が付く。

    Args（渡さない欄は前のまま。""か{}で消す）:
        as_of: いつ時点の話か（YYYY-MM-DD）
        valid_until: 終わりの日（YYYY-MM-DD。この日まで有効）
        versions: 前提の版。{"calm": "current"（いま動いている版）, "ほかの道具": "2.1.0"}
        told_by: 外の人の話を写したとき、誰・どこの話か。どの版での話かを versions に
    """
    given = {"as_of": as_of, "valid_until": valid_until, "versions": versions, "told_by": told_by}
    return validity_service.set_validity(entity_type, entity_id, given, get_caller_session_id())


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
    flavor: citation展開モード（docs/spec/mcp-tools.mdの「flavor共通引数」節）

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
    return coverage_line.for_list(
        result, "topics",
        filters=_given(tags=tags, since=since, until=until),
        offset=offset, next_page=_next_offset(result.get("topics", []), offset),
    )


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

    Args:
        entity_type, entity_id: 対象
        start_id: 取得開始位置のログID（ページネーション用）
        limit: 取得件数上限（最大30件）
        include_retracted: Trueのとき取り消し済みログも含める（デフォルトFalse）
        flavor: citation展開モード（docs/spec/mcp-tools.mdの「flavor共通引数」節）

    Returns:
        議論ログ一覧（各logにtags付き）
        entity_type == "activity" の場合はrelated topics（上限10件）経由でlogs集約。
            related topics が10件を超える場合、古い側の topic に属する log は
            total_count / truncated の対象外。
            activityに直接つないだlogは含まれない
        total_count: 対象 topic 全体の log 総件数（retractフィルタ適用後、limit/start_idの影響を受けない）
        truncated: この応答が limit/start_id により後続の log を打ち切ったとき true
        archived_tags: 応答に含まれるlogのタグのうちarchivedなものの集約
            （{tag, archived_reason}の配列。該当なしでも空配列で常に付く）
    """
    flavor = _normalize_flavor(flavor)
    result = discussion_log_service.get_logs(entity_type, entity_id, start_id, limit, include_retracted=include_retracted)
    if "error" not in result:
        _apply_flavor_to_items(result.get("logs", []), "log", flavor)
        _note_validity(result.get("logs", []), "log")
        all_tags = _collect_result_tags(result.get("logs", []))
        if all_tags:
            _maybe_inject_tag_notes(result, all_tags, mark=False)
        _attach_archived_tags_summary(result, all_tags)
    return _entity_list_line(result, "logs", entity_type, None, include_retracted)


@mcp.tool()
def get_decisions(
    entity_type: Literal["topic", "activity"] | None = None,
    entity_id: int | None = None,
    tags: list[str] | None = None,
    start_id: int | None = None,
    limit: int = 30,
    include_retracted: bool = False,
    flavor: _FlavorArg = "internal",
) -> dict:
    """Choose: topic/activity に紐づく、またはタグで絞った decision を本文つきで全件（list/get decisions）欲しいとき。議論経緯の log なら get_logs、log/decision/material の混合時系列なら get_timeline、起点からの関連グラフ走査なら get_map、着手時の文脈集約なら check_in、設計判断前に近傍 topic の判例を網羅確認したいなら pull_precedents。

    Args:
        entity_type, entity_id: 対象。tagsだけなら省く
        tags: AND条件（topicから継承したタグも数える）。対象と併用すればその中を絞る
        start_id: 取得開始位置のdecision ID（ページネーション）。activity指定はid降順、ほかは昇順
        limit: 最大30
        include_retracted: 取り消し済みも含める
        flavor: citation展開モード（docs/spec/mcp-tools.mdの「flavor共通引数」節）

    Returns:
        decision一覧。activity指定時はrelated topics経由の集約で、activity直結の
        decisionは含まない（新しい10topicまで。超えた分は件数にも入らない）。
        total_count: 条件に合う全件数（limit/start_idに依らない）。
        truncated: 続きのページがあるときtrue。
        precedent: reasonに定型節があるときだけ付く（docs/precedent-format.md）。検証アンカーが空なら「決定のみ・実測未確認」。
        archived_tags: archivedタグの集約[{tag, archived_reason}]（常に付く）。
        destabilization: 未resolveのdestabilizesエッジを持つときだけ付く（docs/spec/mcp-tools.md 3.2節）。
        supersedeとは独立で、両方成立しうる
    """
    flavor = _normalize_flavor(flavor)
    result = decision_service.get_decisions(
        entity_type, entity_id, start_id, limit, include_retracted=include_retracted, tags=tags
    )
    if "error" not in result:
        _apply_flavor_to_items(result.get("decisions", []), "decision", flavor)
        _attach_scopes(result.get("decisions", []))
        _note_validity(result.get("decisions", []), "decision")
        all_tags = _collect_result_tags(result.get("decisions", []))
        if all_tags:
            _maybe_inject_tag_notes(result, all_tags, mark=False)
        _attach_archived_tags_summary(result, all_tags)
    return _entity_list_line(result, "decisions", entity_type, tags, include_retracted)


def _entity_list_line(
    result: dict, items_key: str, entity_type: str | None, tags: list[str] | None, include_retracted: bool
) -> dict:
    """get_logs・get_decisionsの応答の先頭に、件数と続きの取り方の1行を付ける。"""
    by_activity = entity_type == "activity"
    target = {"topic": "この話題", "activity": "この作業につながる話題の記録。作業に直接つないだ記録は含まない"}
    filters = [target[entity_type]] if entity_type in target else []
    filters += _given(tags=tags)
    return coverage_line.for_list(
        result, items_key, filters=filters,
        next_page=f"続きはstart_id=末尾のid_raw{'-' if by_activity else '+'}1",
        zero_step="searchで探す",
        zero_reason="該当なし" if include_retracted else "該当なし。取り消し済みは数えていない",
    )


def _attach_scopes(decisions: list[dict]) -> None:
    """人の指示の効く範囲を、この窓が中か外かと一緒に決定へ足す。"""
    if not decisions:
        return
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        instruction_scope_service.attach(
            conn, decisions, instruction_scope_service.Window.of(conn, get_caller_session_id())
        )


def _given(**args: object) -> list[str]:
    """渡された絞り込みの引数名。"""
    return [name for name, value in args.items() if value is not None]


@mcp.tool()
def pull_precedents(
    context: str,
    topic_ids: list[int] | None = None,
    k: int = 3,
    budget_chars: int | None = None,
    include_materials: bool = True,
    flavor: _FlavorArg = "internal",
) -> dict:
    """Choose: 設計・裁定の前に、近傍 topic の判例(decision)を網羅確認（pull precedents）したいとき。ランクtop-Nの確率的発見ならsearch、topic直下の一覧（LIMIT30・truncationの可視化なし）ならget_decisions。

    設計文脈から近傍topicを特定し、routingが当たったtopicの非retract decisionをランク競争なしに全件
    （最低でも索引粒度で）返す。予算超過時も切り捨てずtruncated/budgetで縮退を明示する。read-only
    （telemetryへの非同期書き込みのみ）。

    Args:
        context: これから決める論点の記述（2文字以上）。routingのクエリで、topic_ids指定時もtelemetry用に必須
        topic_ids: 対象topicを明示してroutingを省く（embeddingサーバー停止時も動く）
        k: routingで採用するtopic数の上限（1..5にclamp）
        budget_chars: 本文展開の文字数予算（省略時はconfig既定値）
        include_materials: decision/topic直下のmaterialカタログも展開（30件で打ち切り、materials_truncated=true）
        flavor: citation展開モード（docs/spec/mcp-tools.mdの「flavor共通引数」節）

    Returns:
        {guarantee, routing, topics, budget, truncated, materials_truncated}。guaranteeは"enumerated"
        （判例保証あり）/ "routing_miss"（近傍topicなし＝前例なし扱い）/ "routing_unavailable"（embedding
        停止。topic_ids指定で回避可）。topics[].decisionsはdetail="full"（全文+tags+sections+supersede_chain+
        archived_tags）か"index"（id/title等。get_by_idsで追補可）。複数topicに属するdecisionは最初のtopic
        だけが本文を持ち、他はindex+also_in。routing.candidates・material_ids・budget.response_chars・
        destabilizationの形状はdocs/spec/mcp-tools.md 2.32節・3.2節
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
        first_write_service.settle(get_caller_session_id())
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
        for topic in result.get("topics", []) or []:
            _note_validity(topic.get("decisions") or [], "decision")
            _note_validity(topic.get("materials") or [], "material")
        _remeasure_precedent_response(result)
    return result


def _remeasure_precedent_response(result: dict) -> None:
    """pull_precedentsのbudget.response_chars.measuredを、ツールが返す応答全体の字数に直す（in-place）。

    サービス層の実測はflavor展開・tag_notes・archived_tagsを足す前の値のため、
    そのままでは応答全体の字数より小さくなる。measured自身の桁数で字数が
    変わりうるので、書き込んだ値で測り直して収束させる。
    """
    budget = result.get("budget")
    response_chars = budget.get("response_chars") if isinstance(budget, dict) else None
    if not isinstance(response_chars, dict):
        return
    for _ in range(3):
        measured = response_budget.measure_chars(result)
        if response_chars.get("measured") == measured:
            return
        response_chars["measured"] = measured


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
    """キーワードで過去の記録（topic/decision/log/material/activity）を横断検索する（search past records by keyword）。

    FTS5 trigramとベクトル検索のハイブリッド（RRFで統合）。キーワードは2文字以上。完全一致（FTS5）は
    3文字以上で発動し、2文字はベクトル検索のみ（ベクトル無効環境ではKEYWORD_TOO_SHORT）。
    曖昧なときは先にsearch_tagsで関連タグを探し、tags（特にdomain:）で絞ると精度が上がる。

    Args:
        keyword: 検索キーワード。配列はkeyword_modeで結合（既定AND）
        tags: タグフィルタ（AND。未指定=全件）
        entity_type: 'topic'|'decision'|'activity'|'log'|'material'（未指定で全種類）
        limit: 件数上限（既定10、最大50）
        offset: スキップ件数（ページネーション）
        keyword_mode: "and"（既定）|"or"
        include_details: Trueで上位10件にdetailsを添付
        domain: tags=["domain:{domain}"]にマージされる
        date_after / date_before: 日付フィルタ（YYYY-MM-DD または YYYY-MM-DD HH:MM:SS）
        flavor: citation展開モード（docs/spec/mcp-tools.mdの「flavor共通引数」節）

    Returns:
        results: 各{type, id, title, score, snippet, tags}。scoreは0〜1（全ソース1位で1.0、片方のみヒットは
        最大0.5。目安: 0.4以上=高関連、0.15未満=低関連）。snippetは先頭200字（全文はtype+idをget_by_idsへ）。
        search_methods_used: "fts5"/"vector"/"tag_like"の部分集合。
        coverage_line: 先頭の1行。使えた引き方・見えた件数と残り・次の手（一覧とfind_answersにも付く。
        docs/spec/mcp-tools.mdの4.1g節）。
        degraded: Trueはベクトル検索が使えず字面一致のみの結果（検索前のエラーではキー自体が無い）。
        nearby_tags: 共起タグ上位5件[{tag, co_count}]（offset>0では空）。
        archived_tags: 結果タグのうちarchivedなものの集約[{tag, archived_reason}]（常に付く）。各結果にも
        archived・archived_tags・score_breakdown.archived_factorが付き、全タグarchivedの結果だけdemoteされる。
        retract済みのdecision/logは現れない（get_decisions/get_logsのinclude_retracted=Trueで取得）。
    """
    flavor = _normalize_flavor(flavor)
    result = search_service.search(
        keyword, tags, entity_type, limit, offset, keyword_mode, include_details,
        domain, date_after, date_before, caller_session_id=get_caller_session_id(),
    )
    if "error" not in result:
        first_write_service.settle(get_caller_session_id())
        _compact_search_scores(result.get("results", []))
        _apply_flavor_to_snippets(result.get("results", []), flavor)
    if "error" not in result and tags:
        _maybe_inject_tag_notes(result, tags)
    if "error" not in result and "archived_tags" not in result:
        # search_service.search()が既にarchived_lookupを再利用してarchived_tagsを
        # 付与済みの場合はここでの再クエリを行わない（早期return等で未付与の場合のみ補う）
        all_tags = _collect_result_tags(result.get("results", []))
        _attach_archived_tags_summary(result, all_tags)
    if (
        "error" not in result
        and any(r.get("type") == "decision" for r in result.get("results", []))
        and human_voice.first_time(get_caller_session_id(), "search")
    ):
        result["human_voice_hint"] = human_voice.SEARCH_HINT
    if result.get("results"):
        conn = get_connection()
        try:
            answered = wait_evidence_service.attach_human_answers(
                conn, result["results"],
                window=instruction_scope_service.Window.of(conn, get_caller_session_id()),
            )
            validity_service.attach(conn, result["results"])
        finally:
            conn.close()
        if answered and human_voice.first_time(get_caller_session_id(), "human_answer"):
            result["human_answer_hint"] = human_voice.HUMAN_ANSWER_HINT
    return coverage_line.for_search(
        result, limit=limit, offset=offset,
        filters=_given(
            tags=tags or None, domain=domain, entity_type=entity_type,
            date_after=date_after, date_before=date_before,
        ),
    )


def _compact_search_scores(results: list[dict]) -> None:
    """search応答の各結果からscoreと同値のfinal_scoreを落とし、scoreを小数3桁に丸める（in-place）。

    final_scoreはサービス層の並べ替え・telemetry・聞き返し検出が読むため、
    サービスの結果には残し、ツールの応答でだけ落とす。
    """
    for item in results:
        item.pop("final_score", None)
        score = item.get("score")
        if isinstance(score, float):
            item["score"] = round(score, 3)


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
    transcript全文から聞き返し候補（人への質問・二度言わされた訴えの発話）を抽出し、
    除外辞書適用後の上位N件について既存記録の類似searchまで一括で行う。要否の判定はsync-memoryのステップ5が行う。

    Args:
        transcript_path: コンテキストにある「このセッションのtranscript path」の値
        max_candidates: 抽出段階の上限件数（デフォルト50）
        search_top_n: searchする候補の上限件数（はっきりした訴えは上限の外、デフォルト8）
        search_limit: 候補1件あたりのsearch呼び出しのlimit（デフォルト10）
        score_threshold: candidates[].top_hitsに残す最小final_score（デフォルト0.4）

    Returns:
        candidates: [{"kind", "turn", "text", "context_snippet", "options"?, "asked"?, "reply"?, "excluded_reason"?
            （search対象に残ったものには付かない）, "degraded", "top_hits": [{"type","id","score","title"}],
            "search_error"?（search呼び出しがエラーを返した場合のみ付与。{"code","message"}）}, ...]
            excluded_reason付き候補、search_top_nを超えた候補は含まない
        total_extracted / excluded_count / searched_count / truncated_count: 抽出・除外・search・上限超過の件数
        degraded: いずれかのsearch呼び出しでdegraded=Trueだったか（Trueの候補は判定を保守側に倒す）
        score_threshold: 実際に使われた閾値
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

    Args:
        items: [{type: 'topic'|'decision'|'activity'|'log'|'material', id: int}, ...]（最大20件）
        flavor: citation展開モード（docs/spec/mcp-tools.mdの「flavor共通引数」節）

    Returns:
        取得結果
        typeが'decision'のとき、is_superseded（bool）とsuperseded_by（最新1hopのsupersede元id、
        無ければnull。取り下げ済みの後継は数えない）が常に付く。reasonに定型節（却下案:/適用条件:/適用外:/検証:/隣接確認:。
        書式は docs/precedent-format.md）があれば precedent（get_decisionsと同形のコンパクト形）
        が付く。節が無いdecisionにはキー自体が無い
        未resolveなdestabilizesエッジを持つdecisionだけに destabilization が付く
        （docs/spec/mcp-tools.md 3.2節）。is_supersededとは独立で、両方成立しうる
        archived_tags: 応答に含まれる全アイテムのタグのうちarchivedなものの集約
            （[{tag, archived_reason}]。常に付く）
    """
    flavor = _normalize_flavor(flavor)
    result = search_service.get_by_ids(items, caller_session_id=get_caller_session_id())
    if "error" not in result:
        for kind in validity_service.RECORD_TABLES:
            _note_validity(
                [r["data"] for r in result.get("results", []) if r.get("type") == kind and "data" in r],
                kind, with_fields=True,
            )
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
        _attach_scopes([
            e["data"] for e in result.get("results", []) if e.get("type") == "decision" and isinstance(e.get("data"), dict)
        ])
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
    return coverage_line.for_search_tags(
        _search_tags(query, namespace, include_notes, limit), limit=limit, namespace=namespace
    )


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
    """既存タグの notes（教訓・運用ルール）・エイリアス・名前・説明・退役状態を更新する（update tag notes, rename, alias, archive a tag）。

    notes / canonical / rename / description / archived は相互排他で、どれか1つを指定する。

    Args:
        tag: 対象タグ（例: "domain:calm"）
        notes: そのタグの文脈で作業するときAIに自動注入される教訓・運用ルール（全文置換）。全文で置いて
            よいのは行動を変える取扱注意のみで、仕様・状態・手順・歴史は正典に置き1行ポインタにする
            （規約は demote_tag_notes のdocstring）。文字数上限超過時は先に demote_tag_notes で退避して縮める
        canonical: エイリアス先タグ。設定時に記録・ask・pin・対象が持つこのタグをcanonical側へ付け替える
            （設定時の1回のみ。上書きしても戻らない）。""（空白のみも同じ）で解除。連鎖不可、notes付き
            タグはエイリアスにできない。archivedタグとの組み合わせはARCHIVED_CANONICAL_INVALID
        rename: 新しいタグ名（namespace変更可。例: "hooks"→"domain:hooks"）。紐付けは維持、既存名と衝突はエラー
        description: 短い説明（最大100字、空文字はNULL）
        archived: Trueで退役（tag notesの自動注入から除外。searchでは消えず、全タグarchivedの結果だけ下位
            表示）、Falseで解除（archived_reasonもNULLに戻る）。再適用は冪等（updated: False、理由の後追い
            変更不可）。他タグのcanonical先は退役できない（先にエイリアスを解除）
        archived_reason: 退役理由（最大100字）。archived=Trueと同時のときのみ（単独はORPHAN_ARCHIVED_REASON）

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

    ## tag notes 記述規約(正典。update_tag等には要約と本docstringへの参照のみ置く)

    notesに全文で置いてよいのは「そのタグに触れる者が最初に知るべき、行動を変える取扱注意」だけである。

    | 種別 | notesに置く量 | 置き場所(正典) |
    |---|---|---|
    | 教訓・落とし穴(タグ固有・現役) | 全文 | notes自身 |
    | 仕様スナップショット | 1行ポインタ | コード / docs / decision |
    | 状態・進行ジャーナル(「〜時点で〜中」等) | 0行。書かない | activity / topic / log |
    | 運用手順 | 1行ポインタ | docs配下、または資材 |
    | 歴史記録 | 1行ポインタ、または0行 | 資材 |
    | 特定の機械・repoの事実(IP・入っている道具等) | 0行 | set_subjectのfacts(check_inに出る) |
    | その他の環境知識 | 全文(rules / auto-memoryと重複させない) | notes自身 |

    既に書かれた分は本ツールで資材へ退避してから縮める。notesが上限(4000字)で拒否されると退避も戻る。

    ## 引数(詳細は docs/spec/mcp-tools.md 2.9b節)

    tag: 対象タグ。
    sections: 退避する見出しの配列("## "の有無は不問)。無い見出しはSECTION_NOT_FOUND、重複見出しは
        AMBIGUOUS_SECTION。前文は退避できない。
    mode: "pointer"(既定)=notes末尾に1行ポインタを残す(索引は1セクションに集約)。"drop"=残さない。
    archive_material_id: 既存の退避先資材へ追記(省略時は新規)。
    archive_tags: 退避先資材のタグ(既定 [tag, "tag-notes-archive"])。
    reason: 退避理由の1行(資材の冒頭に入る)。

    ## 返り値

    成功時: {tag, material_id, material_title, material_created, demoted_sections, pointers_added,
    notes_length: {before, after, ceiling, over_budget}, citations_converted}。
    整理の終わりはover_budgetがFalseになったかで判定する。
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
    """作業・議論の単位となるアクティビティを新規作成する（add/create a new activity, start a task）。デフォルトで作成後にcheck_inも実行する。

    例: add_activity("○○機能を実装", "詳細説明...", ["domain:calm", "intent:implement", "search"],
        related=[{"type": "decision", "ids": [10]}], pins=[{"type": "tag", "ref": "domain:calm"}])

    Args:
        title: タイトル（35字以内）
        description: 詳細説明（必須）。スコアリングに使うため締め切り・ブロッカー・影響度/緊急度があれば書く
        tags: タグ配列（1個以上。domain:とintent:は必須、素タグも積極的に付ける）
        related: 作成と同時に張るリレーション[{"type": "topic"|"activity"|"material"|"decision"|"log",
            "ids": [int, ...]}, ...]。intent:implementではtype="decision"を1件以上含めないと
            IMPLEMENT_WORKFLOW_GUARDエラー
        pins: 作成したactivityから張るpin[{"type": "tag"|"activity"|"topic"|"decision"|"log"|"material",
            "ref": int|str}, ...]（refはadd_pinのtarget_refと同じ）。1件でも解決に失敗するとactivity作成ごと
            全体がロールバックされる
        check_in: 作成後にcheck_inするか（既定True）

    Returns:
        作成されたアクティビティ。check_in=Trueならcheck_in_resultを含む。
        近い作業は最初のキーnear_activitiesに付く
    """
    if err := require_domain_tag(tags):
        return err
    # 人の言葉を残す一言と近い記録は外側のキーなので、check_inの全体予算に入れて測る
    hint = {"human_voice_hint": human_voice.ADD_ACTIVITY_HINT}
    caller = get_caller_session_id()
    first = first_write_service.is_first(caller, when_unknown=True)
    reserved = {**hint, near_activity_service.KEY: "x" * near_activity_service.RESERVE_CHARS}
    if first:
        reserved[first_write_service.KEY] = "x" * first_write_service.RESERVE_CHARS
    result = activity_service.add_activity(
        title, description, tags, related=related, pins=pins, check_in=check_in,
        check_in_finalize=lambda cr, outer: _finalize_nested_checkin_result(cr, {**outer, **reserved}),
    )
    if "check_in_result" in result:
        _attach_checkin_extras_on_success(result["check_in_result"])
    if "error" not in result:
        # 記録役は作業を進めないので、相手の窓との段取りは決めさせない
        near = None if is_record_only_caller() else near_activity_service.lookup(result["activity_id"], caller)
        if first:
            result = first_write_service.attach(
                result, caller, "add_activity", [("activity", result["activity_id"])],
                shown=[(r["type"], r["id"]) for r in near["records"]] if near else None,
            )
        if near:
            result = {near_activity_service.KEY: near, **result}
    if "error" not in result and human_voice.first_time(caller, "add_activity"):
        result.update(hint)
    if "error" not in result and not check_in:
        # check_in=Trueの場合、check_in_resultにtag_notesが含まれるため
        # _maybe_inject_tag_notesは不要（二重注入防止）
        _maybe_inject_tag_notes(result, tags)
    return result


def _finalize_nested_checkin_result(check_in_result: dict, outer: dict) -> dict:
    """add_activity(check_in=True)のcheck_in_resultに、check_inツールと同じ最終化
    （flavor適用+全体予算）を通す。外側のキー（activity_id等）も応答全体の上限に
    入るので、その分を空けて測る。check_inの巻き戻しの範囲の中で呼ばれる。
    """
    wrapper = {k: v for k, v in outer.items() if k != "check_in_result"}
    wrapper["check_in_result"] = {}
    return _finalize_checkin_result(
        check_in_result, "internal", reserve_chars=response_budget.measure_chars(wrapper),
    )


@mcp.tool()
def get_activities(
    tags: list[str] | None = None,
    status: str = "active",
    limit: int = 5,
    since: str | None = None,
    until: str | None = None,
    flavor: _FlavorArg = "internal",
) -> dict:
    """アクティビティ一覧を取得する（list/get activities、tags/statusでフィルタリング可能）。

    例: get_activities(["domain:calm"], status="in_progress") / get_activities(since="2026-03-09")

    呼び出し自体がトリガーとなり、更新からSNOOZE_DURATION_DAYS（既定3日）を超えたsnoozedはpendingへ一括復活する。

    Args:
        tags: AND条件のタグフィルタ（未指定で全件）
        status: active（既定。pending+in_progress）/pending/in_progress/completed/snoozed/shelved
        limit: 件数上限（既定5）
        since / until: ISO日付。この日以降/以前に更新されたものだけ返す
        flavor: citation展開モード（docs/spec/mcp-tools.mdの「flavor共通引数」節）

    Returns:
        activitiesとtotal_count（該当statusの全件数）。descriptionは200字で切り、切った項目は末尾「…」と
        description_truncated: trueが付く（書き換える前はget_by_idsで全文を取る）。archived_tags:
        archivedタグの集約[{tag, archived_reason}]（常に付く）。activities・total_countの字数が
        ACTIVITIES_BUDGET_CHARS（既定10,000字）を超えると古い側から切り、truncated（budget/before/after/cuts、
        cuts[].nextに絞り込みのヒント）が付く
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
        if not any("later_records" in a for a in result.get("activities", [])):
            # later_recordsを持つ活動が予算で切られたら、読み方の説明だけが残らないようにする
            result.pop("later_records_hint", None)
        all_tags = _collect_result_tags(result.get("activities", []))
        if all_tags:
            _maybe_inject_tag_notes(result, all_tags, mark=False)
        _attach_archived_tags_summary(result, all_tags)
    narrow = "tags・since・untilで絞る"
    return coverage_line.for_list(
        result, "activities",
        filters=[f"status={status}", *_given(tags=tags, since=since, until=until)],
        next_page=(
            f"字数の上限で切れたので、{narrow}" if "truncated" in result
            else f"続きはlimitを増やすか、{narrow}"
        ),
        zero_step="statusやほかの絞り込みを変えて引き直す",
    )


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
    stop_reason: str | None = None,
    stop_holder: str | None = None,
    stop_check: dict | None = None,
    human_answer: str | None = None,
    stop_quote: str = "",
    stop_scope: str = "",
) -> dict:
    """アクティビティのステータス・タイトル・説明・タグを更新する（update activity status, complete or snooze a task）。

    例: update_activity(activity_id, status="completed", closed_by="user", closed_reason="完了")

    snoozedをstatus指定なしで更新するとstatus="pending"へ復活する。
    goalが判定済みのactivityを閉じ直すときはclosed_byを渡さない（自動でgoal_judge）。

    Args:
        activity_id: アクティビティID
        status: pending/in_progress/completed/snoozed/shelved
        title: タイトル（35字以内）
        description: 説明。get_activitiesが切った値は不可（get_by_idsで全文を取る）
        tags: タグ配列（全置換、domain:必須）
        closed_by: 閉じた意思の主体（"user"|"claude"|"external"）。completedと同時のみ
        closed_reason: 閉じた理由。同上
        move_asks_to: これを止めるaskの付け替え先（完了済み不可）
        move_ask_ids: 付け替えるask（省略時は全件）
        stop_reason: 止まっている理由（get_work_boardに出る。""で消す）
        stop_holder: 誰の手か（human|claude|external、stop_reasonと併用）
        stop_check: human・externalなら付ける{target: 見る対象, done: 済んだ印}。
            見たら{seen: 見たもの}（消す・替えるときは必須）
        human_answer: 完了にするとき、この作業で人が答えたこと（人の決定として残す。無ければ「無し」）。
            hookの無い接続では必須
        stop_quote: 人が止めた・再開したと言った発言の一節（そのまま）。別の窓に届く
        stop_scope: 止める範囲の1文、か"全部"|"取り下げ"|"再開"

    Returns:
        更新後のアクティビティ。再度completedにしてもclosed_*は1回目の値を保ち
        closed_fields_unchanged=trueが付く。status="completed"では、未判定goalがあればgoal_hint
        （{goal_id_raw, handle, label, next, open_activities_left, open_questions?, warning?}）、
        付け替え後に残る未決着askをpending_asks、付け替えたaskをmoved_asksに返す
    """
    # 引数を足しても記録だけの呼び出しに開かないよう、並べて書かずにここで全部拾う
    others = {
        k: v for k, v in locals().items()
        if k not in ("activity_id", "description") and (v or k not in ("stop_quote", "stop_scope"))
    }
    if refused := record_only.check_update_activity(others):
        return refused
    if tags is not None and (err := require_domain_tag(tags, replacing=("activity", activity_id))):
        return err
    if human_answer is not None and status != "completed":
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "human_answer is only accepted together with status='completed'",
            }
        }
    from src.services import stop_notice_service

    caller = get_caller_session_id()
    hookless = not warning_middleware.HOOKS_CARRY_STOPS or get_bridge_session_id() is None
    if stop_quote or stop_scope:
        if bad := stop_notice_service.check_scope(caller, activity_id, stop_quote, stop_scope, hookless=hookless):
            return {"error": {"code": "VALIDATION_ERROR", "message": bad}}
        if description is None and all(v is None for k, v in others.items() if k not in ("stop_quote", "stop_scope")):
            # 範囲を返すだけの呼び出し。作業の行は変えない
            notice = stop_notice_service.capture(
                caller, activity_id, status=None, description=None,
                quote=stop_quote, scope=stop_scope, hookless=hookless,
            )
            return {"activity_id": activity_id, "stop_notice": notice["note"] if notice else "届ける知らせはありません"}
    answer = _close_answer(human_answer)
    prev_status = stop_notice_service.status_of(activity_id) if status is not None else None
    result = activity_service.update_activity(
        activity_id, status, title, description, tags,
        closed_by=closed_by, closed_reason=closed_reason,
        move_asks_to=move_asks_to, move_ask_ids=move_ask_ids,
        stop_reason=stop_reason, stop_holder=stop_holder, stop_check=stop_check,
        before_close=answer.check,
    )
    if "error" not in result:
        # 人の発話のターンで、別の窓や手伝い役が進めている作業を止めたら、人の言葉をそこへ届ける
        try:
            notice = stop_notice_service.capture(
                caller, activity_id, status=status, description=description,
                quote=stop_quote, scope=stop_scope, hookless=hookless, prev_status=prev_status,
            )
        except Exception:  # noqa: BLE001 添え物。拾えなくても更新は成功のまま
            logger.warning("stop_notice_service.capture failed", exc_info=True)
            notice = None
        if notice:
            result["stop_notice"] = notice["note"]
    return answer.finish(result)


def _close_answer(human_answer: str | None) -> CloseAnswer:
    """作業を閉じる呼び出しの、人の答えの欄。答えを促すhookの無い接続でだけ必須にする。"""
    return CloseAnswer(human_answer, required=is_unidentified_http_caller(), session_id=get_caller_session_id())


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
              "bound": {"type": "activity"|"decision"|"ask"|"log"|"material", "id": int} | None,
              "state": "open"|"satisfied"|"waived"(既定open), "note": str | None,
              "check": {"target": 見る対象, "done": 済んだ印}}。waivedはnote必須。
              checkは人・外の手作業を待つ条件に付ける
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

    changesは前から順に1トランザクションで適用(1件でもエラーなら何も書かない)。要素は:
      - {"op": "add", ...set_goalの条件の形...} 条件を追加(stateを渡せば終端で作れる)
      - {"op": "set", "id", "state": "open"|"satisfied"|"waived", "note"?, "checked_by"?}
        状態を書く(checked_atも更新。checked_byは"claude"既定|"human")。waivedはnote必須。
        human/externalの条件をsatisfiedにするには束縛(答えの記録)か空でないnoteが要る。
        humanは答えたaskか答えの記録に束縛しないと達成と判定できない。
        {"op": "set", "id", "checked": true} はopenのまま「確認済み・まだ待ち」だけ記録。
        checkのある条件はどちらも"seen"(targetを見て分かったこと。人の言葉ではない)が必須
      - {"op": "edit", "id", "actor"?, "bound"?, "check"?} 担い手・束縛・確かめ方を変える(文は変えない)
    同じ条件にset+editは1回ずつ並べられる(同じopの2回はVALIDATION_ERROR)。
    答えを書いた記録で閉じるならadd_logs/add_decisionsのresolvesが1回で済む。

    reopen_reasonは判定済みgoalをclosed=0に、判定時に自動でwaivedにした条件をopen(noteも元)に、
    goal_judgeで閉じたactivityをpendingに戻し、signal_events(goal_rollback)に積んでから
    changes/statementを適用する(単独でも可)。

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
    human_answer: str | None = None,
) -> dict:
    """Choose: goalの終了を明示的に判定して閉じたいとき（judge and close a goal as achieved or failed）。紐づく未完了のactivityも
    同時にcompletedにする(closed_by="goal_judge")。判定はachieved(達成)か
    failed(達成せず終了。不可能・不要化・取り下げを含む)。achievedはopenの条件が
    残っている・satisfiedが0件・崩れた条件や未確認の条件があると拒否するので、先に
    update_goalで手当てしてから呼ぶ。failedはopenの条件が残っていても閉じられ、
    残った条件はwaivedになる(update_goalの差し戻しでopenに戻る)。

    Args:
        goal_id: 対象goal
        verdict: "achieved" | "failed"
        note: 判定理由。failedでは必須、achievedでは何をもって達成としたかを1文で
            書いてよい
        judged_by: "session"(既定。セッション自身の判断) | "human"(ユーザーが同席して
            完了を明言・同意した)
        human_answer: update_activityと同じ。閉じる作業があるときに使う

    Returns:
        成功時: {"goal": {...}, "closed_activities": [{id_raw, title}, ...]}
        情報応答: {"info": "GOAL_ALREADY_CLOSED", "goal": {...}}
        失敗時: {"error": {"code": "VALIDATION_ERROR"|"NOT_FOUND"|"GOAL_NOT_READY"
            |"GOAL_NOTHING_SATISFIED"|"GOAL_BINDING_BROKEN"|"GOAL_HUMAN_ANSWER_UNCONFIRMED"
            |"HUMAN_ANSWER_REQUIRED"|"DATABASE_ERROR", ...}}
    """
    answer = _close_answer(human_answer)
    return answer.finish(goal_service.judge_goal(goal_id, verdict, note, judged_by, before_close=answer.check))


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

    任せた作業が記録されたかは、自己申告でなくlogs_since_createdで確かめる。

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
        created_at以降に付いた(取り消されていない)ログの件数(count)と基準時刻(since)
    """
    return goal_service.get_goal(goal_id=goal_id, activity_id=activity_id, handle=handle)


@mcp.tool()
def get_overview(days: int = 7, limit: int = 20) -> dict:
    """Choose: 「今何が進んでいて、次に何をすべきか」をユーザーに一望で見せたいとき（get overview of activities and asks）。

    DBの現状から5節を1回で集計する。読み取り専用（get_activitiesのようなsnoozed自動復活も起こさない）。
    - working: heartbeatが生きているか、12時間以内に触られたin_progress
    - stalled: in_progressのまま12時間以上触られていないもの（hours_idle・session_endedつき、新しく止まった順）。
      止まった作業はここで拾い直す。誰の手で止まっているかはget_work_board
    - recently_done: days日以内の完了（更新日時で近似するので「今週の完了数」として語らない）
    - awaiting_human: human_waiting（本人が答える件数）、goalの人の条件（goal_human_waiting と、作業は
      閉じたがgoalが未判定のgoal_human_stale）、items（条件に束縛されないopen ask）、回答済み未トリアージは
      triage_pending_count/triage_pending_items
    - backlog: 残りの件数とstatus別・domain別内訳、stale_in_progress_count（stalledのtotal_countと同じ）
    countとtotal_countが違う節はlimitで切り詰め済み。各節の詳細はdocs/spec/mcp-tools.mdの2.36節。

    Args:
        days: recently_doneの遡り窓の日数（既定7）
        limit: 各節の要素数上限（既定20、100超は100。実効値はparams.limit）

    Returns:
        {"generated_at", "params", "working", "stalled", "recently_done", "awaiting_human", "backlog"}
        失敗時: {"error": {"code": "INVALID_PARAMETER" | "DATABASE_ERROR", "message": str}}
    """
    return coverage_line.for_overview(overview_service.get_overview(days=days, limit=limit))


@mcp.tool()
def get_work_board(holder: str | None = None, include_all: bool = False, limit: int = 20) -> dict:
    """Choose: どの作業が誰の手で止まっているか（人の返事・作業待ちか）を知りたいとき（get work board）。

    既定は止まっているものだけで、人の番（大事な順。上の3件にorder_reason）→外部→Claude。Claudeの条件が残る間は
    Claudeの番で、人の待ちはstop.human_waitsに添える。
    human_waitingは本人が答える件数（get_asks・get_overviewと同じ）。詳細はdocs/spec/mcp-tools.mdの2.38節。

    Args:
        holder: "human"|"claude"|"external"で絞る
        include_all: Trueで止まっていない作業も含める
        limit: 既定20、最大100

    Returns:
        {generated_at, human_waiting, counts, stuck_by_holder, total_count, activities}
    """
    result = work_board_service.get_work_board_summary(holder=holder, include_all=include_all, limit=limit)
    filters = ["開いている作業" if include_all else "止まっている作業だけ"]
    if holder is not None:
        filters.append(f"holder={holder}")
    return coverage_line.for_list(
        result, "activities", filters=filters,
        next_page=coverage_line.raise_limit_step(limit, work_board_service.SUMMARY_LIMIT_MAX, "holderで絞る"),
        zero_step=None if include_all and holder is None else "ほかの作業も見るならinclude_all=trueかholderを外す",
    )


@mcp.tool()
def add_material(
    title: str,
    content: str,
    tags: list[str],
    source: str,
    related: list[dict] | None = None,
    validity: dict | None = None,
) -> dict:
    """
    ドラフト・調査結果・分析などの成果物を資材として保存する（add/save a material, document, or report）。

    呼び出し前に recording skill の判断ガイドを通すこと。

    Args:
        title: 資材のタイトル（35字以内）
        content: 資材の本文（マークダウン推奨）。先頭1-2文に要約を書く（check-inのsnippetになる）。調べた結果は
            「検証:」の下に「- 結論 / 見た元 / 試した か 記事の主張 / 見た日 [/ 確かめ直す日 YYYY-MM-DD]」を結論ごとに書く
        tags: タグ配列（domain:必須）。namespace: domain:(プロジェクト)/intent:(意図)/素タグ(キーワード)
        source: データの出自（ユーザー発言、公式ドキュメント、コード調査、計測結果、外部記事など）
        related: [{"type": "topic"|"activity"|"material"|"decision"|"log", "ids": [int, ...]}, ...]
        validity: 後で変わる話・手順・外の人の話に付ける {as_of, valid_until, versions, told_by}（set_validity参照）

    Returns:
        作成された資材情報。related_records（類似する既存記録上位3件
        [{type, id, title, snippet}]、topic以外。superseded_by付きは置き換え済み）を含む。
    """
    if err := require_domain_tag(tags):
        return err
    result = material_service.add_material(
        title, content, tags, source, related=related,
        caller_session_id=get_caller_session_id(), validity=validity,
    )
    if "error" not in result:
        first_write_service.settle(get_caller_session_id())
        written = {
            "type": "material", "id_raw": result["material_id"], "title": title, "text": content, "source": source,
        }
        _ask_validity(result, [(written, result.get("validity"))])
    return result


@mcp.tool()
def update_material(
    material_id: int,
    content: str | None = None,
    title: str | None = None,
    tags: list[str] | None = None,
    source: str | None = None,
    mode: Literal["overwrite", "prepend", "append"] = "overwrite",
) -> dict:
    """既存の資材の内容・タイトル・タグ・出典を更新する（update/edit a material）。

    contentのmodeは、"overwrite"（既定）は上書き、"prepend"は新content+区切り+既存content、
    "append"は既存content+区切り+新content。区切りは改行2つ。
    tagsは全置換。

    Args:
        material_id: 資材のID
        content: 新しい本文。先頭1-2文に要約を書く（snippetになる）
        title: 35字以内
        tags: domain:必須

    Returns:
        更新された資材情報
    """
    if tags is not None and (err := require_domain_tag(tags, replacing=("material", material_id))):
        return err
    result = material_service.update_material(
        material_id, content=content, title=title, tags=tags, source=source, mode=mode
    )
    if "error" not in result and content is not None:
        with contextlib.closing(get_connection(load_vec=False)) as conn:
            saved = validity_service.get_with_conn(conn, "material", material_id)
            row = conn.execute("SELECT title, source FROM materials WHERE id = ?", (material_id,)).fetchone()
        # 題と出自は渡されないことが多いので、残っている物で見る
        written = {
            "type": "material", "id_raw": material_id, "title": row["title"], "text": content, "source": row["source"],
        }
        _ask_validity(result, [(written, saved)])
        # 本文を直しても欄は前のまま残るので、過ぎた日・古い版なら付け直せるよう見せる
        shown = {"id_raw": material_id}
        _note_validity([shown], "material")
        if note := shown.get(validity_service.NOTE_KEY):
            result[validity_service.NOTE_KEY] = f"{note}（本文を直して今の話になったなら、set_validity で欄も直す）"
    return result


@mcp.tool()
def get_material(
    material_id: int,
    flavor: _FlavorArg = "internal",
    include_retracted: bool = False,
) -> dict:
    """
    Choose: material_id 既知で資材の全文だけ取得したいとき（get/read a material's full text）。複数種別を一括なら get_by_ids、起点からの関連グラフ走査なら get_map、log/decision/material の混合時系列なら get_timeline。

    check_inのsnippetや切られたpinの全文が要るときに使う。

    Args:
        material_id: 資材のID
        flavor: citation展開モード（docs/spec/mcp-tools.mdの「flavor共通引数」節）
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

    資材を「---で囲んだYAML frontmatter、# <title>、content」の md ファイルとして出力する。
    frontmatter には資材のメタ情報（識別子・title・tags・source・関連エンティティ・created_at・updated_at）を
    含み、往復同期の鍵として資材IDを保持する。

    dest_path は、省略時は ~/cc-memory-export/M-{id}-{title-slug}.md、既存ディレクトリならその配下に同じ名前、
    ファイルパスならそのまま（親ディレクトリは自動作成）。書き込み先は ~/cc-memory-export 配下に限り、
    配下外（シンボリックリンク経由の脱出を含む）は VALIDATION_ERROR で拒否し、何も作らない。
    calm 管理外の場所（obsidian vault や docs リポ等）へは、この配下に出力してから移動する。

    上書き確認はしない。既存ファイルは無警告で上書きされる（戻り値の overwritten で通知）。

    Args:
        material_id: 資材のID
        dest_path: 出力先パス（optional。上のとおり振り分ける）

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
    """Choose: アクティビティに着手・再開するときに関連情報を一括取得したいとき（check in to an activity, resume work）。status を in_progress に自動更新する。関連グラフだけ俯瞰したいなら get_map、log/decision/material の時系列なら get_timeline、log だけなら get_logs、decision だけなら get_decisions、設計判断前に近傍 topic の判例を網羅確認したいなら pull_precedents。

    既存アクティビティの作業を始めるときに呼ぶ。tag_notes・資材カタログ・関連decisions等を5つの枠に集約し、
    statusがin_progress以外ならin_progressに更新する。coverageが低い項目（目安50%未満）、特に議論の経緯を
    含むlogsは優先して取得を検討する。

    Args:
        activity_id: アクティビティID
        flavor: citation展開モード（docs/spec/mcp-tools.mdの「flavor共通引数」節）

    Returns:
        anchor: {activity, pinned} / control: {goal, previous_windows, title_check, asks, decision_candidates, dependencies} /
        context: {topics, activities, decisions, latest_log, materials} / catalog: {logs, map} /
        env: {tag_notes, subjects, hints, coverage, session, flow_guide, server_version}。空の枠・キーは省く（anchor.activity・
        control.goal・env.coverage・env.sessionは常に置く）。詳細と字数上限（truncated）はdocs/spec/mcp-tools.md 2.18節。
        control.goalは終了条件の状態（undefined/not_needed/active/judge_ready/closed）と次の一手（next）。
        control.asks.awaiting_triageが1件以上あればresolve_ask(action="triage")で振り分ける。
        control.decision_candidatesは閉じていない決定事項の候補（閉じ方はguide）。
        control.repeat_questionsは直していない二度聞き。作業の前に直して閉じる。
        env.session.alias_collisionがtrueならユーザーに伝える。
        最初のキーnear_activitiesは近い作業と窓。
    """
    flavor = _normalize_flavor(flavor)
    session_id = get_caller_session_id()
    from src.services import stop_notice_service

    prev_status = stop_notice_service.status_of(activity_id)
    # 最終化（flavor適用+全体予算）もcheck_inの巻き戻しの範囲に入れる
    result = _check_in(
        activity_id, session_id=session_id,
        finalize=lambda result: _finalize_checkin_result(result, flavor),
    )
    if "error" not in result and prev_status in stop_notice_service.STOP_STATUSES:
        # 人の後の発話で、止めた作業にcheck_inして進行中に戻したときも、止めた窓に再開を届ける
        try:
            notice = stop_notice_service.capture(
                session_id, activity_id, status="in_progress", description=None, prev_status=prev_status,
                hookless=not warning_middleware.HOOKS_CARRY_STOPS or get_bridge_session_id() is None,
            )
        except Exception:  # noqa: BLE001 添え物。届けられなくてもcheck_inは成功のまま
            logger.warning("stop_notice_service.capture failed", exc_info=True)
            notice = None
        if notice:
            result["stop_notice"] = notice["note"]
    _attach_checkin_extras_on_success(result)
    # サブエージェントは親の作業の一部をし、記録役は作業を進めないので、相手の窓との段取りは決めさせない
    if "error" not in result and current_agent_id() is None and not is_record_only_caller():
        near = near_activity_service.lookup(activity_id, session_id, include_same=True)
        if near:
            result = {near_activity_service.KEY: near, **result}
    return result


def _attach_checkin_extras_on_success(result: dict) -> None:
    """check_inの成功が決まってから一覧と通知を足す（失敗で巻き戻る前に出し済みにしない）。

    足す分はcheck_inの全体予算の外。
    """
    if "error" not in result:
        checkin_notices_service.attach_checkin_extras(result)
        remote_window_service.attach(result, result["anchor"]["activity"]["id_raw"])
        _attach_rules_version(result)


def _attach_rules_version(result: dict) -> None:
    """窓を見分けられない接続（起動器を通らないHTTPの接続）のcheck_inの先頭に、決まりの版と最近の変更を置く。

    渡した版を覚えておけず、変わった行を一度だけ届けることができないため。
    """
    if not is_unidentified_http_caller():
        return
    try:
        remote = bool(_remote_servers)
        guide = build_instructions(remote, hookless=True)
        with contextlib.closing(get_connection(load_vec=False)) as conn:
            line = rule_update_service.version_line(conn, "remote-hookless" if remote else "local-hookless", guide)
            conn.commit()
    except Exception:
        logger.warning("rules version line failed", exc_info=True)
        return
    rest = dict(result)
    result.clear()
    result.update({rule_update_service.VERSION_LINE_KEY: line, **rest})


def _finalize_checkin_result(
    result: dict, flavor: citation_renderer.Flavor, reserve_chars: int = 0,
) -> dict:
    """check_in結果の最終化: flavor適用の直後に全体予算を適用する（共通の最終処理）。

    check_inツールとadd_activity(check_in=True)の両方から呼ぶ。flavor適用は
    字数を変えるため、必ずその後で予算を測る。raw指定時はflavorを適用しないが
    予算は必ず適用する。reserve_charsは、呼び出し側がこの結果の外側に付ける
    キーの字数（応答全体の上限から追加で空けておく分）。
    """
    if "error" not in result:
        if flavor != "raw":
            _apply_flavor_to_check_in_result(result, flavor)
        policy = TIER_FORM_BUDGET_POLICY
        if reserve_chars:
            policy = dataclasses.replace(policy, reserve_chars=policy.reserve_chars + reserve_chars)
        result = response_budget.apply_budget(result, policy)
    return result


def _apply_flavor_to_check_in_result(result: dict, flavor: citation_renderer.Flavor) -> None:
    """check_in レスポンス（tier形: anchor/control/context/catalog/env）の
    各セクションに flavor 展開を適用する (in-place)。

    anchor.activity・anchor.pinned・context.topics/activities/materials/
    decisions/latest_log・catalog.logs/map・control.goal/new_logsの各セクションを持つ。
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
        for item in [*(context.get("decisions") or []), *(context.get("repo_rules") or {}).get("items", [])]:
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
        for item in (control.get("board_questions") or {}).get("items") or []:
            _flavor_snippet(item, flavor, conn)
        new_logs = control.get("new_logs")
        for item in (new_logs.get("items") if isinstance(new_logs, dict) else None) or []:
            _flavor_snippet(item, flavor, conn)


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
    """topic/activity/decision等の記録同士を関連付ける（add a relation, link records）。

    例: add_relation("topic", 1, [{"type": "topic", "ids": [2]}, {"type": "activity", "ids": [10, 11]}])
        add_relation("decision", 2, [{"type": "decision", "ids": [1]}], relation_type="supersedes")

    子（activity/material/decision/log）→topicは、relation_typeが"related"（既定）か"belongs_to"のとき親帰属
    （belongs_to）として書かれ、get_decisions/get_timeline/check_inの帰属集計やget_by_idsのtopic_id解決に
    使われる。参考リンクのつもりでdecision/logを別topicにつないでも、そのtopicの決定事項・ログ扱いになる。

    Args:
        source_type: 起点のタイプ（"topic"|"activity"|"material"|"decision"|"log"）
        source_id: 起点のID
        targets: [{"type": 上記いずれか, "ids": [int, ...]}, ...]（複数タイプを一度に指定可）
        relation_type: "related"（既定）|"depends_on"（activity同士のみ）|"supersedes"|"destabilizes"
            （decision同士のみ）。"destabilizes"はsourceがtargetの前提を揺るがしたと印す（pin移転なし、循環
            判定はsupersedesと合算、解消はresolve_destabilization）。子→topicにdepends_on/supersedesを
            指定するとバリデーションエラーで何も書かれない

    Returns:
        成功時: {"added": int}（実際に追加された件数。重複は数えない）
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
    belongs_toで書かれているので、related指定でも帰属ごと消える（decision/logの唯一の
    帰属は消せずLAST_TOPIC_MEMBERSHIP）。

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
    - "revised": revised_to_decision_id（新結論のdecision ID）を記録し、新結論がtargetを置き換える
      supersedesの辺も同時に張る（pinも移る。戻すならremove_relation）。応答にsupersedes_added。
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
        成功時: {"resolved": bool, "already_resolved": bool}（revisedならsupersedes_added、pins_transferred）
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
    軸変更decisionからdestabilizeされそうな候補decisionを提示する（suggest destabilized decision candidates、read-only）。

    sourceとタグが重なるdecisionと、近いtopicのdecisionを、スコア降順で返す（docs/spec/mcp-tools.mdの3.2節）。
    候補を吟味し、張ると決めたらadd_relation(relation_type="destabilizes")を呼ぶ。
    タグの重なりが薄い間接的な影響は拾いにくい。監査(audit skill)の代わりではなく初手の絞り込みに使う。

    Args:
        source_decision_id: 軸変更decisionのID
        k: 返す候補数の上限（既定20）
        include_already_resolved: resolve_destabilizationで解消済みの候補も含める（既定False）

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
    """Choose: 他インスタンスへのexport候補を洗い出したいとき（collect export candidates）。get_mapと違いdecision/logもカタログ本体に含め、export判断用の付加情報（retracted/superseded/status/本文サイズ/親topicタイトル等）を返す。読み取り専用（書き出しはexport_bundle）。

    rootsからrelationを辿って到達できる5型を集める。tag_rootsは指定タグを持つ全エンティティを深度0の
    シードに加える（グラフ拡張なし）。roots/tag_rootsの少なくとも一方が必須。

    Args:
        roots: 起点[{"type": "topic"|"activity"|"material"|"decision"|"log", "id": int}, ...]
        max_depth: rootsからの走査深度（既定2、上限10。tag_rootsには適用しない）
        include_types: 返却型のフィルタ（既定5型全部。走査・closure_warningsには影響しない）
        tag_roots: シードにするタグ（例: ["domain:calm"]）
        include_snippets: Falseでsnippetを省く（応答サイズ対策）
        limit: 返却件数上限（既定無制限）
        offset: 返却開始位置

    Returns:
        成功時: {candidates: [{type, id_raw, title, snippet, tags, depth, size_chars, parent_topic_title,
            retracted?, superseded?, status?}], closure_warnings: [{kind, from_title, target_title,
            target: {type, id_raw}}], total_count, truncated}。closure_warnings.kindは
            "<supersede|destabilize|cite|belongs_to|related|depends_on>_target_outside"。
            tag_roots指定時はco_tags: [{tag, overlap, share}]も付く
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
    include_tag_notes: bool = True,
) -> dict:
    """Choose: collect_export_candidatesで確定した候補リストから、他インスタンスへ渡すバンドルを書き出すとき（export a bundle to files）。候補の洗い出しはcollect_export_candidates、単発資材の書き出しはexport_materialを使う。

    instance_id未設定ならエラー（先にset_instance_identity）。選択decision/logのbelongs_to先topicは自動で同梱
    する（activityは明示選択のみ）。選択外のsupersede先は既定ではエッジ（複合キー）だけ運ぶ。
    出力先は`~/cc-memory-export/bundles/<bundle-name>/`配下に限る。詳細はdocs/spec/mcp-tools.mdの2.37節。

    Args:
        items: 確定選択[{"type": "topic"|"activity"|"material"|"decision"|"log", "ids": [int, ...]}, ...]
        bundle_name: ディレクトリ名（省略時`<instance_id>-<日時>-<起点slug>`）
        include_supersede_targets: Trueで選択外のsupersede先の実体も同梱する
        selection: collect_export_candidatesへの入力を記録する任意dict
        include_tag_notes: Falseでタグのnotesを同梱しない

    Returns:
        成功時: {path, bundle_id, counts: {type: n}, auto_included, unresolved_refs, masked_literals, warnings,
        tag_notes: [{tag, chars}]（同梱したnotes。渡す前に人に見せる）}
        失敗時: {"error": {"code": "VALIDATION_ERROR"|"INSTANCE_ID_NOT_SET"|"NOT_FOUND"|"IO_ERROR"|"DATABASE_ERROR", "message": str}}
    """
    return export_bundle_service.export_bundle(
        items,
        bundle_name=bundle_name,
        include_supersede_targets=include_supersede_targets,
        selection=selection,
        include_tag_notes=include_tag_notes,
    )


@mcp.tool()
def import_bundle(
    bundle_path: str,
    mode: str = "dry_run",
    resolutions: dict | None = None,
    skip_duplicate_check: bool = False,
) -> dict:
    """Choose: 他インスタンスのバンドルを取り込みたいとき（import a bundle）。まずmode="dry_run"（既定、DB無変更）でレポートを確認し、裁定をresolutionsに畳んでmode="apply"を呼ぶと1トランザクションで書き込む。

    dry_runは再importの冪等性（hash不一致はtopic/activity/materialなら上書き候補、decision/logは常にskip+
    警告）・ネイティブ重複の疑い（embedding未起動ならdegraded=True）・タグ衝突（domainタグ・notes持ちは
    review_required）を判定する。applyは参照を解決し、解決不能な本文citationは「{title}」に置換、エッジは
    張らずに数える。activityは明示選択のみで、上書き時はローカルのstatus/retracted_atを保持する。
    タグ紐付けは追加のみ。詳細はdocs/spec/mcp-tools.md 2.37節。

    Args:
        bundle_path: export_bundleが書き出したバンドルディレクトリ（manifest.yamlを直下に持つ）。
            DEFAULT_EXPORT_DIR配下限定
        mode: "dry_run"（既定）|"apply"
        resolutions: apply向けの裁定（dry_runでは無視）。{"tag_renames": {incoming_tag: local_tag},
            "on_upstream_change": {entity_type: "overwrite"|"skip"},
            "entity_overrides": {composite_key: "skip"|{"action": "skip"|"import"}}}（decision/logには効かない）
        skip_duplicate_check: Trueで重複疑い検知を省く（dry_run限定）

    Returns:
        dry_run: {format_version_ok, bundle_id, source_instance, summary: {type: {status: n}}, upstream_changed,
            tag_report, duplicates_suspected, dangling_refs, degraded, warnings, load_errors}
        apply: {format_version_ok, bundle_id, source_instance, created/updated/skipped: {type: n}, skip_reasons,
            created_edges, dropped_edges, unresolved_body_refs, warnings, load_errors}
        失敗時: {"error": {"code": "VALIDATION_ERROR"|"NOT_FOUND"|"INSTANCE_ID_NOT_SET"|"DATABASE_ERROR", "message": str}}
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
    いずれかを満たすこと。違反時はVALIDATION_ERROR（content圧縮か既存alwaysの降格を
    案内）。降格・無効化は無条件で
    許可される。descriptionはintelligentlyのマニフェスト表示に使う要旨（100文字以内）。
    importance_scoreは1(critical)/2(important)/3(default)のいずれかでマニフェスト
    表示順に使われる。statusは'active'/'archived'のいずれかで、'archived'は
    マニフェストからも常時配信からも外れる"""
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
def set_subject(
    handle: str,
    kind: str | None = None,
    name: str | None = None,
    description: str | None = None,
    anchor: str | None = None,
    tag: str | None = None,
    aliases: list[str | dict] | None = None,
    remove_aliases: list[str] | None = None,
    facts: list[dict] | None = None,
    verified_by: Literal["claude", "human"] = "claude",
    link: list[dict] | None = None,
    unlink: list[dict] | None = None,
) -> dict:
    """機械・repoなど記録の外にある対象を作る・更新する（register/update a machine or repo and its facts）。渡した項目だけ変える。

    handle: 一意の短い名前（英小文字・数字・-）。未登録なら新規作成でkind必須（machine/repo）
    tag: 対応づける既存タグ（例 "domain:calm"）。その作業のcheck_inに出る。description/anchor/tagは""で空にする
    aliases: 別名（聞き違いも）。"Linux機" か {"alias", "auto_link"}。3文字以上は既定で自動リンク対象
    facts: [{"key", "value", "verified"?, "quote"?: 人が教えた言葉の原文, "source"?: {"type", "id"}}]。keyごとに現行は1件。値が変われば置き換え（履歴は残る）、同じ値ならverified=Trueのときだけ確認日時を進める、value=nullで取り下げ。IP・GPU・入っている道具など環境の事実はここに置く
    verified_by: verified=Trueの事実を誰が確かめたか
    link/unlink: この対象についての記録とのつながり。[{"type": "activity"|"decision"|"log"|"material", "id": int}]
    """
    return subject_service.set_subject(
        handle, kind, name, description, anchor, tag, aliases, remove_aliases, facts, verified_by, link, unlink,
        caller_session_id=get_caller_session_id(),
    )


@mcp.tool()
def get_subject(subject: str | int | None = None, kind: str | None = None, history: bool = False) -> dict:
    """機械・repoなどの対象を引く（get a machine or repo with its current facts）。

    subject: id・handle・別名のどれか。省略すると一覧（kindで絞れる）
    history: 置き換え・取り下げ済みの事実も返す

    Returns: 1件なら {handle, kind, name, aliases, facts: [{key, value, verified_at, verified_by, age_days, source?, source_retracted?}], recent_links}。age_daysは確認（無ければ記録）からの日数なので、古い事実は確かめてから使う
    """
    return subject_service.get_subject(subject, kind, history)


@mcp.tool()
def retract(entity_type: Literal["decision", "log", "material"], ids: list[int], undo: bool = False) -> dict:
    """決定事項・ログ・資材を取り消す（retract/delete/undo a record、論理削除）。取り消し済みエンティティは検索・取得でデフォルト除外される。

    undo（un-retract）すると再び検索でヒットする。この記録を答えとしていたgoalの人の条件は
    開き直し、応答のreopened_conditionsで返す（undoで元に戻る）。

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
        flavor: citation展開モード（docs/spec/mcp-tools.mdの「flavor共通引数」節）
    """
    flavor = _normalize_flavor(flavor)
    result = timeline_service.get_timeline(
        topic_id=topic_id, activity_id=activity_id,
        entity_types=entity_types, before=before,
        limit=limit, order=order,
    )
    if "error" not in result:
        for item in result.get("items", []) or []:
            for key in ("replaces", "replaced_by"):
                if item.get(key) is None:
                    item.pop(key, None)
    if "error" not in result and flavor != "raw":
        with contextlib.closing(get_connection()) as conn:
            for item in result.get("items", []) or []:
                _flavor_snippet(item, flavor, conn)
    if "error" not in result:
        _note_validity(result.get("items", []) or [])
    target = "この話題" if activity_id is None else "この作業が属する話題の記録。作業に直接つないだ記録は含まない"
    older = "before=末尾のcreated_atを渡す" if order == "desc" else "order=descで新しい側から引く"
    return coverage_line.for_list(
        result, "items",
        filters=[target, *_given(entity_types=entity_types, before=before)],
        next_page=coverage_line.raise_limit_step(limit, timeline_service.MAX_LIMIT, older),
        zero_step="searchで探す",
        zero_reason="該当なし。取り消し済みは数えていない",
        total_key="total",
    )


@mcp.tool()
def get_config(env_kind: str | None = "user") -> dict:
    """現在の設定値・環境変数を返す（get config settings）。

    env_varsはcalmが読む環境変数の台帳（src/config_registry.py）と現在値
    （name/kind/default/description/value。valueは未設定ならnull）。env_kindで種類を絞る
    （user=利用者が調整する値、既定。internal/emergency/session/beta/ci、"all"で全種類）。

    read_tool_limitsはtool呼び出し前にレスポンスサイズを見積もるための既定上限一覧
    （環境変数で変えられるのはprecedent_budget_charsだけ）。budget_defaultsは予算関連の既定値一覧。

    instance_idはexport/importバンドルの複合キー発行に使うインスタンス識別子。未設定なら
    null（skillがこれを見てset_instance_identityを促す判断材料にする）。

    ask_presentationは人にaskを見せる側（オーケストレーター・受け箱）が読む設定。
    receiverは受け手（auto=オーケストレーターがいればそこが人に出し、いなければ受け箱、
    orchestrator=オーケストレーターだけが出す、inbox=受け箱だけが出しオーケストレーターは出さない）、
    show_limitは一度に見せる件数（get_asksのorder="importance"の先頭から。残りは件数だけ）。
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
        "ask_presentation": {"receiver": config.ASK_RECEIVER, "show_limit": config.ASK_SHOW_LIMIT},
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


@mcp.tool()
def reply_warning(warning_id: int, verdict: str, reason: str, against: int | None = None) -> dict:
    """食い違いの警告・近い決定との関係に返事を書く。書き方は返事待ちの文にある。"""
    from src.services import conflict_service, warning_service
    from src.services.condition_resolution import notify_answered_asks

    with contextlib.closing(get_connection(load_vec=False)) as conn:
        try:
            # 同じ組に2つの窓が同時に返しても、問いが2件にならないようにする
            conn.execute("BEGIN IMMEDIATE")
            result = warning_service.reply(conn, warning_id, verdict, reason, get_caller_session_id(), against)
        except ValueError as e:
            return {"error": {"code": "VALIDATION_ERROR", "message": str(e)}}
        except LookupError as e:
            return {"error": {"code": "NOT_FOUND", "message": str(e)}}
        conn.commit()
    notify_answered_asks(result.pop("_notify", []))
    filed = result.get("conflict", {}).get("ask", {})
    if filed.get("state") == "filed":
        conflict_service.embed_question(filed["ask_id"])
    return result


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

    kind（必須。予約9種か custom:<名前>）:
    - "machine_error": ツールエラー・hook失敗・サーバー異常を観察した
    - "friction": calmの使い勝手への不満・違和感（ユーザー発話由来を含む）
    - "contradiction": 既存記録と矛盾する結論を出した/検出した。refsに両側のidを必ず含め、summaryは
      「<新しい結論の要旨> ↔ <既存記録のtitle>」、detailにどちらの検証アンカーが強いかの観察、
      context.resolutionにexisting_correct / new_correct / unresolvedを書く
    - "precedent_miss"（人に二度言わせた）・"custom:human_found_conflict"（人が先に見つけた食い違い）:
      context.routeに原因（A=記録に無かった / B=届いていなかった / C=見なかった）、refsに前の答えの記録
      （Aはdetailに答え）が必須。似た件はまとめ、直した後の再発は前の直し方を付けて開き直す
    - "precedent_misapplied": 判例の誤類推（contextにcited_id）
    - "boundary_case" / "rollback": 運用上の案件記録。summaryにPR番号等の案件識別子を含める（dedup単位を分ける）
    - "goal_rollback" / "guard_block": update_goal・PreToolUse hookが書く専用。手で報告しない
    - "custom:<名前>": 予約kindに当てはまらない観測（例: custom:external_rule_conflict）。名前は[a-z0-9][a-z0-9_-]{0,39}

    同一内容の再報告は集約される。

    Args:
        kind: 上記のいずれか
        summary: 1行要約
        detail: traceback・引数ダイジェスト・自由記述
        refs: [{"type": "decision", "id": 123}, ...]
        context: kindごとの構造化ペイロード

    Returns:
        成功時: {"id": int, "deduped": bool, "occurrence_count": int}
    """
    session_id = get_caller_session_id()
    try:
        if kind in repeat_question_service.REPEAT_KINDS:
            with contextlib.closing(get_connection(load_vec=False)) as conn:
                # 似た行を探してから書くまでを、ほかの窓の報告と直列にする
                conn.execute("BEGIN IMMEDIATE")
                queued = repeat_question_service.queue(
                    conn, kind, summary, detail=detail, refs=refs, context=context, session_id=session_id
                )
                conn.commit()
            assert queued is not None  # None はサーバーが見つけた候補だけ
            return queued
        if kind in breach_service.BREACH_KINDS:
            with contextlib.closing(get_connection()) as conn:
                context = breach_service.mark_connection(
                    breach_service.fill_activity_id(conn, kind, context, session_id)
                )
                context = breach_service.keep_local(conn, signal_service.agent_fingerprint(kind, summary), context)
        return signal_service.record_signal(
            kind,
            summary,
            detail=detail,
            refs=refs,
            context=context,
            session_id=session_id,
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
        成功時: {signals, total_count, stats（include_stats時のみ）, next（下記の切り詰めがあった
        ときだけ。[{"tool": "get_signals", "args": {"ids": [...], "status": null}}]）}
        失敗時: {"error": {"code", "message"}}
        各signalのidはid_rawで返る（idキーは無い）。refsの各要素のid・promoted_id・contextにネストした参照
        （missed_ids等）も`{id_key}_raw`に退避される。session_id・fingerprintは内部相関・dedup用で含まない。
        idsを指定しない一覧では、300字を超えるdetailを300字に切ってdetail_truncated: trueを付ける
        （DBの値は変わらない）。全文はnextに従って取り直す
    """
    result = signal_service.get_signals(
        status=status, kind=kind, ids=ids, limit=limit, offset=offset,
        include_stats=include_stats,
    )
    return coverage_line.for_list(
        result, "signals",
        filters=[*_status_filter(status), *_given(kind=None if _is_null(kind) else kind, ids=ids or None)],
        offset=offset, next_page=_next_offset(result.get("signals", []), offset),
    )


def _is_null(value: str | None) -> bool:
    """nullか、nullの意味で渡された文字列"null"か。"""
    return value is None or value.lower() == "null"


def _status_filter(status: str | None) -> list[str]:
    return [] if status is None or _is_null(status) else [f"status={status}"]


def _next_offset(items: list, offset: int) -> str:
    return f"続きはoffset={max(offset, 0) + len(items)}"


@mcp.tool()
def update_signal(
    signal_id: int,
    status: str,
    promoted_type: str | None = None,
    promoted_id: int | None = None,
    fix: str | None = None,
) -> dict:
    """シグナルのトリアージ状態を遷移する（update signal triage status）。

    Args:
        signal_id: 対象シグナルID
        status: 遷移先status（"new"|"triaged"|"promoted"|"dismissed"）
        promoted_type: 昇格先の既存エンティティの種別（"topic"|"activity"|"decision"|"log"|"material"）。
            省略時は既存の紐付けを変更しない
        promoted_id: 昇格先エンティティID。promoted_typeと同時に指定する
        fix: 二度聞きを直して閉じるとき、何をどう直したか

    Returns:
        成功時: {"signal": {...}}（更新後の行。get_signalsと同じ整形）
        失敗時: {"error": {"code": ..., "message": ...}}
    """
    return signal_service.update_signal(
        signal_id, status, promoted_type=promoted_type, promoted_id=promoted_id, fix=fix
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


@mcp.tool()
def get_mechanism_status(name: str | None = None, days: int = mechanism_status_service.DEFAULT_DAYS) -> dict:
    """Choose: CALMの仕組み（教訓の配達・警告・自動クローズ等）が動いているか、0件なのは壊れているのか・切ってあるのかを確かめたいとき（get mechanism status）。

    仕組みごとの有効・到達可否・最後に動いた時・届いた数・使われた数・0件の訳（zero_reason）と、
    手入れする物（upkeep）を返す。外すか直すかの前に引く。読み方はdocs/spec/mcp-tools.mdの2.45。

    Args:
        name: 1つに絞る。"lessons"なら教訓1件ごとの結末も返す
        days: 数える期間（1〜180）
    """
    return mechanism_status_service.get_status(name, days)


@mcp.tool()
def get_handling_table(phase: str | None = None) -> dict:
    """Choose: 窓を起こす・渡す・終える条件を知りたいとき（get handling table）。hookや起こし役を作る・直す前に引く。

    条件・渡す物・禁止・証拠・担う側と、つなぎ方ごとに動くかを返す。

    Args:
        phase: wake/hand/endで絞る
    """
    return handling_table_service.get_table(phase)


@mcp.tool()
def find_answers(question: str, ask_type: str | None = None) -> dict:
    """Choose: ユーザーに質問する前に、記録で答えが分からないか確かめたいとき（find answers in records before asking）。

    質問の文から、答えになりそうな記録を最大5件（人が答えた決定が先、ほかは新しい順）と、
    同じ語の問いに過去に出た判断（誰が選んだか等）を返す。
    語の一致で引く。答えが分かれば聞かずに進める。ask_type（add_ask参照）を渡すと、その型を人に聞くか（ask_line）も返す。

    Returns:
        {concepts, records: [{type, id_raw, title, updated_at, matched, excerpt}], past_judgments?,
        unrecorded_words?（人が言って未記録）, not_checked?, ask_line?}
    """
    if (type_error := ask_lines.check_type(ask_type)) is not None:
        return type_error
    conn = get_connection()
    try:
        result = coverage_line.for_find_answers(wait_evidence_service.find_answers(
            conn, question, unrecorded_words=human_words_service.is_local_window(get_bridge_session_id()),
            window=instruction_scope_service.Window.of(conn, get_caller_session_id()),
        ))
        if ask_type is not None:
            result["ask_line"] = ask_lines.preview(conn, ask_type)
        first_write_service.settle(get_caller_session_id())
        return result
    finally:
        conn.close()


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
    condition_ids: list[int] | None = None,
    recommended: str | None = None,
    ask_type: str | None = None,
    risks: list[str] | None = None,
    due_on: str | None = None,
    to: str | None = None,
    decide: str | None = None,
    effects: list[str] | None = None,
    reason: str | None = None,
    same_as: int | None = None,
) -> dict:
    """人間にしか決められない判断を問いとして1件積む（add an ask）。答え待ちの間、blocksで指定したactivityを止める。

    離席中・セッション跨ぎでしか答えられない判断に限る（その場で答えられるなら聞いてdecisionにする）。
    `ask-compose` skillで組み立てる（kind="meta"は直接呼ぶ）。宛先・形の欠けや内部の番号・内輪の呼び名は断る。
    人がおすすめに任せてきた型の問いは、積まずにおすすめで答え済みにして返す（status: "answered"。next_stepに従う）。
    同じ問いがopenなら合流し、問い・選択肢・おすすめを今回のものに替える（due_onは渡せば上書き）。

    Args:
        question: 何が起きていて、なぜ今決めるか（500字以内。選択肢とおすすめはサーバーが足す）
        tags: `domain:`タグを1つ以上含む
        blocks: 止めるactivityのid一覧。kind="ask"では1件以上必須（全てcompletedならエラー）
        kind: "ask"（既定）|"meta"（メタask。ask_type・to以降は渡さない）
        context: 背景（8000字以内）
        choices: 選択肢（2〜4件、各100字以内。fact・outsideは省ける）
        notify: 回答でhookがこのセッションを起こす。Falseで通知・待機・起床をしない
        condition_ids: この問いで答えを待つ既存のgoal条件（open・actor="human"・未束縛）のid。
            省略時はblocksの作業のgoalごとに、問いを文にした人の条件を足して結ぶ（2.35節）
        recommended: 推奨（choicesのどれか）
        ask_type: 問いの型（必須、迷えばdesign_core）。merge|cleanup|proceed（着手・続行）|naming（命名・言い回し）|
            design_detail|design_core（設計の根っこ）|taste（好み・見た目。絵へのリンク必須）|outside（外部・お金・私生活）|fact（事実の確認）
        risks: irreversible|external（外への連絡・個人情報）|costのうち当てはまるもの。無ければ[]（省くと必ず人に聞く）
        due_on: 期限（YYYY-MM-DD、任意）
        to: "human"|"claude"（必須。claudeは積まず掲示板への置き方を返す）
        decide: 決めてほしいこと1文（必須、100字以内）
        effects: choicesごとの影響（同じ順）
        reason: 推奨の理由
        same_as: near_open_asksが返ったとき、同じ問いのid、別なら0

    Returns:
        成功時: {id, ask_line, deduped, occurrence_count, goal_conditions, notify_path, similar_precedents, similar_asks}
        （goalの無い作業にはgoal_unlinked・goal_hint）
        失敗時: {"error": {"code": "VALIDATION_ERROR", "message", near_open_asks?}}。"id"付きなら作成済みで、再実行でタグだけ付け直す
    """
    type_error = ask_lines.check_type(ask_type, kind=kind, required=True)
    if type_error is not None and kind == "meta":
        return type_error
    shape: ask_shape.Shape | None = None
    if kind != "meta":
        checked = ask_shape.check(
            to=to, ask_type=ask_type or "", decide=decide, question=question, choices=choices, effects=effects,
            recommended=recommended, reason=reason, context=context,
        )
        if type_error is not None:
            # 型の誤りも形の欠けも1回で返す。Claude宛てなら型は要らない
            if isinstance(checked, dict) and to != ask_shape.TO_CLAUDE:
                checked["error"]["message"] += f"\n- ask_type: {type_error['error']['message']}"
            return checked if isinstance(checked, dict) else type_error
        if isinstance(checked, dict):
            return checked
        shape = checked
        # 「渡していない」を空の配列で送るクライアントもあるので、確かめた後の値で積む
        choices, recommended = shape.choices, shape.recommended
    elif to == ask_shape.TO_CLAUDE:
        return ask_shape.validation_error(ask_shape.FOR_CLAUDE_MESSAGE)
    return ask_service.add_ask(
        question,
        blocks,
        tags,
        kind=kind,
        context=context,
        choices=choices,
        session_id=get_caller_session_id(),
        notify=notify,
        condition_ids=condition_ids,
        recommended=recommended,
        ask_type=ask_type,
        risks=risks,
        due_on=due_on,
        shape=shape,
        same_as=same_as,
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
    order: str | None = None,
) -> dict:
    """add_askで記録されたaskを一覧・集計する（list/get asks）。

    Args:
        status: "open"（既定）|"answered"|"promoted"|"dismissed"|"withdrawn"。null（文字列"null"も可）で
            全status。triage_pending_only指定時は無視
        blocking_activity_id: そのactivityを止めているaskだけ
        triage_pending_only: Trueでanswered かつ未トリアージのみ
        tags: AND条件のタグフィルタ（空配列はVALIDATION_ERROR）
        kind: "ask"|"meta"。null（文字列"null"も可）でフィルタなし
        ids: このask idだけに絞る（他フィルタとAND）。状態を問わず引くならstatus=nullも指定する
        limit: 件数上限（既定20、最大100）
        offset: 取得開始位置
        include_stats: Trueでstatus別・型別・直近30日・受け箱に入らなかった問いの数を付与
        order: "importance"（人に見せる順。openの既定。上の3件にorder_reason）|"recent"（最後に積まれた順。
            ほかの既定）。人に一度に見せるのは先頭からget_configのask_presentation.show_limit件、残りは件数だけ

    Returns:
        成功時: {asks, total_count, human_waiting?, stats?}。openの一覧（ids・blocking_activity_idでの絞り込みを除く）には
        本人が答える件数human_waitingを付ける。各askはid_raw・promoted_decision_id_raw、
        blocks [{id_raw, title, status}]、requesters（要求元session_idのリスト）、tags、choices（未指定はnull）、
        notify_wanted（0/1）、goal_conditions（このaskに結んだgoalの条件 [{condition_id_raw, goal_handle,
        state}]。回答を決定に残すときadd_decisionsのresolvesに渡す）を持つ。作業が全部閉じた
        open askにはobsolete_hint（見せる前に要否判断）。
    """
    listing_open = not triage_pending_only and status == "open"
    result = ask_service.get_asks(
        status=status,
        blocking_activity_id=blocking_activity_id,
        triage_pending_only=triage_pending_only,
        tags=tags,
        kind=kind,
        ids=ids,
        limit=limit,
        offset=offset,
        include_stats=include_stats,
        order=order or ("importance" if listing_open else "recent"),
        with_human_waiting=listing_open and not ids and blocking_activity_id is None,
    )
    if "error" not in result:
        if include_stats and (not_in_inbox := lost_ask_service.summary_or_none()) is not None:
            result["stats"]["not_in_inbox"] = not_in_inbox
        for ask in result.get("asks", []):
            _drop_null_ask_fields(ask)
        # 回答済みの問いと、番号で名指しした問い（答えの知らせから読みに来る）にだけ足す
        given = [
            a for a in result.get("asks", [])
            if a.get("status") == "answered" or (ids and a.get("status") == "promoted")
        ]
        if given:
            with contextlib.closing(get_connection(load_vec=False)) as conn:
                premise_service.attach_to_answers(conn, given, delivery_key(get_caller_session_id()))
    return coverage_line.for_list(
        result, "asks",
        filters=[
            *(["triage_pending_only"] if triage_pending_only else _status_filter(status)),
            *_given(
                blocking_activity_id=blocking_activity_id, tags=tags,
                kind=None if _is_null(kind) else kind, ids=ids or None,
            ),
        ],
        offset=offset, next_page=_next_offset(result.get("asks", []), offset),
    )


# get_asksの応答でnullでも残すキー。choicesとoverrode_recommendationは
# nullであること自体（選択肢の無い問い・比べられない問い）を返り値として約束している
_ASK_NULL_KEPT_KEYS = frozenset({"choices", "overrode_recommendation"})


def _drop_null_ask_fields(ask: dict) -> None:
    """get_asksの1件から値がnullのキーを落とす（in-place）。

    openのaskでは回答・振り分け・取り下げの列がすべてnullで、1件の半分近くを占める。
    hookとTUIはask_serviceを直接呼ぶため、この省略はツールの応答にだけ効く。
    """
    for key in [k for k, v in ask.items() if v is None and k not in _ASK_NULL_KEPT_KEYS]:
        del ask[key]


# resolve_askのactionごとに受け付ける引数（ask_id/action以外）。和集合はresolve_askの
# シグネチャと一致させる（tests/unit/test_resolve_ask_tool.pyが検証する）。
_RESOLVE_ASK_ARGS: dict[str, frozenset[str]] = {
    "answer": frozenset({"answer_body", "decision_id", "decided_by"}),
    "triage": frozenset(
        {"verdict", "decision", "reason", "title", "tags", "topic_id", "dismiss_reason", "scope"}
    ),
    "withdraw": frozenset({"reason", "obsolete"}),
    "reopen": frozenset(),
    "unsubscribe": frozenset(),
    "discard": frozenset(),
}


def _resolve_ask_error(message: str) -> dict:
    return {"error": {"code": "VALIDATION_ERROR", "message": message}}


@mcp.tool()
def resolve_ask(
    ask_id: int,
    action: Literal["answer", "triage", "withdraw", "reopen", "unsubscribe", "discard"],
    answer_body: str | None = None,
    verdict: Literal["promote", "dismiss"] | None = None,
    decision: str | None = None,
    reason: str | None = None,
    title: str | None = None,
    tags: list[str] | None = None,
    topic_id: int | None = None,
    dismiss_reason: str | None = None,
    decision_id: int | None = None,
    decided_by: str | None = None,
    obsolete: bool | None = None,
    scope: str | None = None,
) -> dict:
    """askを処理する（resolve an ask: answer/triage/withdraw/reopen）。

    他のactionの引数を渡すとVALIDATION_ERROR。
    - answer: open askに回答する（1問1答。訂正はadd_askで新規post）。一覧回答は`ask-answer`
      skill経由。decision_idを渡すと記録済みのその決定に振り分けて閉じる
    - triage: answered かつ未トリアージのaskをdecision化（promote）か見送り（dismiss）に振り分ける。
      一般化ルールはメタask（kind="meta"）への人間のpromote裁定でだけ発効する。
      メタaskのpromoteはrule-placement skillで配置を先に済ませ、reasonに配置台帳（DB外はパス必須）を残す
    - withdraw: open askを取り下げblockを外す（誤り・判例で自己裁定）。用済みのask
      （作業が全部閉じた・決定で済んだ・重複）は聞かずobsolete=Trueで閉じる
    - reopen: 取り下げたaskをblockごとopenへ
    - unsubscribe: 以後の回答・dismissで通知・hook起床をしない。要求元が2件以上のaskは拒否
    - discard: 控えた問い（ask_id=控えの番号）を捨てる
    詳細はdocs/spec/mcp-tools.mdの2.35節。

    Args:
        answer_body: answerで必須（decision_id指定時は任意）。回答本文（8000字以内）
        decision_id / decided_by: answerで任意。答えた決定と誰が決めたか（human|claude）
        verdict: triageで必須
        decision / reason / topic_id: promoteで必須（生成するdecisionの内容・理由・トピック）。
            reasonはwithdrawの取り下げ理由（必須。自己裁定なら根拠）にも使う
        dismiss_reason: dismissで必須。見送り理由
        scope: 人が答えたaskのpromoteで必須。add_decisionsのask.scopeと同じ

    Returns:
        answer: {id, status: "answered", triage_pending, blocked_activities, next_step}
            （decision_id指定時は {id, status: "promoted", promoted_decision_id, answered}）
        triage: {id, status: "promoted", promoted_decision_id(, next_step: metaのみ)} / {id, status: "dismissed"}
        withdraw: {id, status: "withdrawn"} / reopen: {id, status: "open", blocks_restored, goal_conditions_reopened}
        unsubscribe: {id, notify_wanted: false} / discard: {id, status, question}
    """
    given = {name: value for name, value in locals().items() if name not in ("ask_id", "action")}
    if action not in _RESOLVE_ASK_ARGS:
        return _resolve_ask_error(
            f"Invalid action: {action!r}. Must be one of {', '.join(_RESOLVE_ASK_ARGS)}"
        )
    allowed = _RESOLVE_ASK_ARGS[action]
    extra = sorted(name for name, value in given.items() if value is not None and name not in allowed)
    if extra:
        return _resolve_ask_error(
            f"action={action!r} does not take: {', '.join(extra)}"
        )
    if refused := record_only.check_resolve_ask(action):
        return refused
    session_id = get_caller_session_id()
    if action == "answer":
        if decision_id is not None:
            return ask_service.settle_with_decision(
                ask_id, decision_id, answer_body=answer_body, decided_by=decided_by,
                session_id=session_id,
            )
        if decided_by is not None:
            # 決定に結ばない回答で誰が選んだかは分からないとして残す（TUIから答えたものだけhuman）
            return _resolve_ask_error("decided_by is taken only with decision_id")
        if answer_body is None:
            return _resolve_ask_error("answer_body is required for action='answer'")
        return ask_service.answer_ask(ask_id, answer_body, session_id=session_id)
    if action == "triage":
        if verdict is None:
            return _resolve_ask_error(
                "verdict ('promote' or 'dismiss') is required for action='triage'"
            )
        return ask_service.triage_ask(
            ask_id,
            verdict,
            decision=decision,
            reason=reason,
            title=title,
            tags=tags,
            topic_id=topic_id,
            dismiss_reason=dismiss_reason,
            session_id=session_id,
            scope=scope,
            require_scope=True,
        )
    if action == "withdraw":
        if reason is None:
            return _resolve_ask_error("reason is required for action='withdraw'")
        return ask_service.withdraw_ask(ask_id, reason, session_id=session_id, obsolete=bool(obsolete))
    if action == "reopen":
        return ask_service.reopen_ask(ask_id, session_id=session_id)
    if action == "discard":
        return lost_ask_service.discard(ask_id)
    return ask_service.unsubscribe_ask(ask_id)


# asks ダッシュボード向けHTTP API（MCPプロトコル外の薄いラッパー）。
# 認証なし（calmはlocalhostに他者がアクセスできる場合を脅威モデルに
# 含めていないため）。askの一覧・回答・取り下げ・見送り（dismiss）に
# 限定し、decisionを書くpromoteや他のMCPツール（add_decisions等）には触れない。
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
    if code == "CONFLICT":
        return 409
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


def _validation_response(message: str) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": "VALIDATION_ERROR", "message": message}}, status_code=400
    )


def _parse_bool_param(raw: str) -> bool | None:
    """クエリの真偽値を読む。true/1/yes・false/0/no（大小文字不問）以外はNone。"""
    lowered = raw.strip().lower()
    if lowered in ("true", "1", "yes"):
        return True
    if lowered in ("false", "0", "no"):
        return False
    return None


def _int_path_param(request: Request, name: str) -> int | JSONResponse:
    try:
        return int(request.path_params[name])
    except (KeyError, ValueError):
        return _validation_response(f"{name} must be an integer")


async def _read_string_field(request: Request, field: str) -> str | JSONResponse:
    """JSONボディを読み、fieldの文字列値を返す。形が違えば400のレスポンスを返す。"""
    try:
        body = await request.json()
    except Exception:
        return _validation_response("invalid JSON body")
    if not isinstance(body, dict):
        return _validation_response("request body must be a JSON object")
    value = body.get(field)
    if not isinstance(value, str):
        return _validation_response(f"{field} must be a string")
    return value


def _ask_result_response(result: dict, context: str) -> JSONResponse:
    if "error" in result:
        result = _sanitize_ask_error(result, context)
        return JSONResponse(result, status_code=_ask_error_status_code(result["error"]))
    return JSONResponse(result)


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
            return _validation_response(f"{param_name} must be an integer")
    kind = request.query_params.get("kind")
    if kind is not None:
        kwargs["kind"] = kind
    origin = request.query_params.get("origin")
    if origin is not None:
        kwargs["origin"] = origin
    order = request.query_params.get("order")
    if order is not None:
        kwargs["order"] = order
    raw_with_human_waiting = request.query_params.get("with_human_waiting")
    if raw_with_human_waiting is not None:
        with_human_waiting = _parse_bool_param(raw_with_human_waiting)
        if with_human_waiting is None:
            return _validation_response("with_human_waiting must be true or false")
        kwargs["with_human_waiting"] = with_human_waiting
    raw_triage = request.query_params.get("triage_pending_only")
    if raw_triage is not None:
        triage_pending_only = _parse_bool_param(raw_triage)
        if triage_pending_only is None:
            return _validation_response("triage_pending_only must be true or false")
        kwargs["triage_pending_only"] = triage_pending_only
    result = ask_service.get_asks(**kwargs)
    if "error" not in result and (not_in_inbox := lost_ask_service.summary_or_none()) is not None:
        result["not_in_inbox"] = not_in_inbox
    return _ask_result_response(result, "http_get_asks")


@mcp.custom_route("/api/asks/{ask_id}/answer", methods=["POST"])
async def http_answer_ask(request: Request) -> JSONResponse:
    """ダッシュボード等の外部アプリ向け、MCPプロトコル外の薄いPOST API。認証なし（localhost限定運用前提）。"""
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    ask_id = _int_path_param(request, "ask_id")
    if isinstance(ask_id, JSONResponse):
        return ask_id
    body = await _read_json_object(request)
    if isinstance(body, JSONResponse):
        return body
    answer_body = body.get("answer_body")
    if not isinstance(answer_body, str):
        return _validation_response("answer_body must be a string")
    # 答える人が読んだ問いの文と版。渡されたときだけ、読んだ後に問いが書き換わっていないかを確かめる（409）
    expected: dict[str, str] = {}
    for field in ("expected_question", "expected_version"):
        value = body.get(field)
        if value is not None and not isinstance(value, str):
            return _validation_response(f"{field} must be a string")
        if value is not None:
            expected[field] = value
    result = ask_service.answer_ask(
        ask_id, answer_body, session_id=ask_service.DASHBOARD_SESSION_ID, decided_by="human", **expected
    )
    return _ask_result_response(result, "http_answer_ask")


@mcp.custom_route("/api/asks/{ask_id}/withdraw", methods=["POST"])
async def http_withdraw_ask(request: Request) -> JSONResponse:
    """open askを取り下げる、MCPプロトコル外の薄いPOST API（resolve_ask(action="withdraw")相当）。"""
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    ask_id = _int_path_param(request, "ask_id")
    if isinstance(ask_id, JSONResponse):
        return ask_id
    reason = await _read_string_field(request, "reason")
    if isinstance(reason, JSONResponse):
        return reason
    result = ask_service.withdraw_ask(ask_id, reason, session_id=ask_service.DASHBOARD_SESSION_ID)
    return _ask_result_response(result, "http_withdraw_ask")


@mcp.custom_route("/api/asks/{ask_id}/dismiss", methods=["POST"])
async def http_dismiss_ask(request: Request) -> JSONResponse:
    """回答済み・未振り分けのaskを見送りにする、MCPプロトコル外の薄いPOST API
    （resolve_ask(action="triage", verdict="dismiss")相当）。"""
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    ask_id = _int_path_param(request, "ask_id")
    if isinstance(ask_id, JSONResponse):
        return ask_id
    dismiss_reason = await _read_string_field(request, "dismiss_reason")
    if isinstance(dismiss_reason, JSONResponse):
        return dismiss_reason
    result = ask_service.triage_ask(
        ask_id, "dismiss", dismiss_reason=dismiss_reason, session_id=ask_service.DASHBOARD_SESSION_ID
    )
    return _ask_result_response(result, "http_dismiss_ask")


# ----------------------------
# TUIの作業まわり（/api/activities系。手元の端末から作業の止まり場所を見て片付ける）
# ----------------------------

# ボードから変えられるstatus。in_progressは、ボードで変えたものを元に戻す（U）ときに使う。
_BOARD_STATUSES = ("completed", "snoozed", "shelved", "pending", "in_progress")


async def _read_json_object(request: Request) -> dict | JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return _validation_response("invalid JSON body")
    if not isinstance(body, dict):
        return _validation_response("request body must be a JSON object")
    return body


def _board_result_response(result: dict, context: str) -> JSONResponse:
    if "error" in result:
        result = _sanitize_ask_error(result, context)
        code = result["error"].get("code")
        if code == "NOT_FOUND":
            status = 404
        elif code == "CONFLICT":
            status = 409
        else:
            status = _ask_error_status_code(result["error"])
        return JSONResponse(result, status_code=status)
    return JSONResponse(result)


@mcp.custom_route("/api/activities/board", methods=["GET"])
async def http_get_work_board(request: Request) -> JSONResponse:
    """TUI向け、開いているアクティビティと止まり方の一覧（読み取り専用）。認証なし（localhost限定運用前提）。"""
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    include_resting = False
    raw = request.query_params.get("resting")
    if raw is not None:
        parsed = _parse_bool_param(raw)
        if parsed is None:
            return _validation_response("resting must be true or false")
        include_resting = parsed
    try:
        result = work_board_service.get_work_board(include_resting=include_resting)
    except sqlite3.Error as e:
        logger.error("http_get_work_board: %s", e)
        return JSONResponse({"error": {"code": "DATABASE_ERROR", "message": "internal error"}}, status_code=500)
    return JSONResponse(result)


@mcp.custom_route("/api/board", methods=["GET"])
async def http_get_board_snapshot(request: Request) -> JSONResponse:
    """端末のTUI向け、作業（/api/activities/boardと同じ並び）と回答待ちのaskを同じ瞬間でまとめて返す。

    askには答えると動く作業の数（unblocks）と、いちばん上の統合からの道（path）、問いの版（version）が付く。
    全体の版（version）は中身が変わったときだけ変わる。読み取り専用。認証なし（localhost限定運用前提）。"""
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    include_resting = False
    raw = request.query_params.get("resting")
    if raw is not None:
        parsed = _parse_bool_param(raw)
        if parsed is None:
            return _validation_response("resting must be true or false")
        include_resting = parsed
    try:
        result = work_board_service.get_board_snapshot(include_resting=include_resting)
    except sqlite3.Error as e:
        logger.error("http_get_board_snapshot: %s", e)
        return JSONResponse({"error": {"code": "DATABASE_ERROR", "message": "internal error"}}, status_code=500)
    return JSONResponse(result)


@mcp.custom_route("/api/activities/{activity_id}/progress", methods=["GET"])
async def http_get_activity_progress(request: Request) -> JSONResponse:
    """TUI向け、1つの作業の「どこまでやったか」（新しい順のログ・関係する決定と資材・
    check-inしたセッション・記録に出てくるPRとブランチ）。読み取り専用。"""
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    activity_id = _int_path_param(request, "activity_id")
    if isinstance(activity_id, JSONResponse):
        return activity_id
    try:
        result = work_board_service.get_activity_progress(activity_id)
    except sqlite3.Error as e:
        logger.error("http_get_activity_progress: %s", e)
        return JSONResponse({"error": {"code": "DATABASE_ERROR", "message": "internal error"}}, status_code=500)
    return _board_result_response(result, "http_get_activity_progress")


@mcp.custom_route("/api/activities/{activity_id}/status", methods=["POST"])
async def http_set_activity_status(request: Request) -> JSONResponse:
    """TUIから人がアクティビティのstatusを変える（update_activity相当。閉じた主体はuser）。"""
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    activity_id = _int_path_param(request, "activity_id")
    if isinstance(activity_id, JSONResponse):
        return activity_id
    body = await _read_json_object(request)
    if isinstance(body, JSONResponse):
        return body
    status = body.get("status")
    if status not in _BOARD_STATUSES:
        return _validation_response(f"status must be one of {list(_BOARD_STATUSES)}")
    reason = body.get("reason")
    if reason is not None and not isinstance(reason, str):
        return _validation_response("reason must be a string")
    if status != "completed" and (reason or "").strip():
        # 理由を残せるのは完了のときだけ（update_activityが他のstatusの理由を持たない）
        return _validation_response("reason is only accepted with status completed")
    kwargs: dict = {"status": status}
    if status == "completed":
        kwargs["closed_by"] = "user"
        kwargs["closed_reason"] = (reason or "").strip() or "TUIから完了にした"
    result = activity_service.update_activity(activity_id, **kwargs)
    return _board_result_response(result, "http_set_activity_status")


@mcp.custom_route("/api/activities/{activity_id}/title", methods=["POST"])
async def http_rename_activity(request: Request) -> JSONResponse:
    """TUIから人が作業の題を付け直す（update_activityのtitleと同じ検証: 空でなく、長さの上限内）。"""
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    activity_id = _int_path_param(request, "activity_id")
    if isinstance(activity_id, JSONResponse):
        return activity_id
    title = await _read_string_field(request, "title")
    if isinstance(title, JSONResponse):
        return title
    result = activity_service.rename_activity(activity_id, title)
    return _board_result_response(result, "http_rename_activity")


@mcp.custom_route("/api/activities/{activity_id}/message", methods=["POST"])
async def http_send_session_message(request: Request) -> JSONResponse:
    """TUIから人が作業のセッションへ一言送る。メッセージは作業を止めるメタaskとして積み、
    すぐに人の回答にする。その作業で待っているセッションのStop hookが回答として拾って起きる
    （session_message_service）。session_idは宛てたセッション（その作業にcheck-inしたもの）。"""
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    activity_id = _int_path_param(request, "activity_id")
    if isinstance(activity_id, JSONResponse):
        return activity_id
    body = await _read_json_object(request)
    if isinstance(body, JSONResponse):
        return body
    text = body.get("text")
    session_id = body.get("session_id")
    alias = body.get("alias")
    if not isinstance(text, str):
        return _validation_response("text must be a string")
    if any(v is not None and not isinstance(v, str) for v in (session_id, alias)):
        return _validation_response("session_id and alias must be strings or null")
    result = session_message_service.send_message(activity_id, text, session_id=session_id, alias=alias)
    return _board_result_response(result, "http_send_session_message")


@mcp.custom_route("/api/activities/{activity_id}/stop-reason", methods=["POST"])
async def http_set_stop_reason(request: Request) -> JSONResponse:
    """手元の見回り（scripts/patrol.py）が、止まっている理由と誰の手かを書き置く。

    書いた主体は見回り（patrol）に固定する。作業者が自分で書くときはMCPのupdate_activityを使う。
    reasonが空文字なら書かれた理由を消す。activityのupdated_atは変えない。作業者の理由がまだ
    生きている、またはseen_touch_at（読んだときのlast_touch_at）の後に作業が触られていれば409。
    """
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    activity_id = _int_path_param(request, "activity_id")
    if isinstance(activity_id, JSONResponse):
        return activity_id
    body = await _read_json_object(request)
    if isinstance(body, JSONResponse):
        return body
    reason = body.get("reason")
    holder = body.get("holder")
    seen = body.get("seen_touch_at")
    if not isinstance(reason, str) or any(v is not None and not isinstance(v, str) for v in (holder, seen)):
        return _validation_response("reason must be a string; holder and seen_touch_at strings or null")
    result = activity_service.set_stop_reason(
        activity_id, reason, holder or None, source="patrol", seen_touch_at=seen
    )
    return _board_result_response(result, "http_set_stop_reason")


@mcp.custom_route("/api/shared-awareness/health", methods=["GET", "POST"])
async def http_shared_awareness_health(request: Request) -> JSONResponse:
    """手元の見回り（scripts/patrol.py）が、共有意識が黙って壊れていないかを確かめる。

    GETは読むだけ。POSTは同じ結果を返し、挙がった異常をシグナルに書く（signals に結果）。
    """
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    try:
        result = shared_awareness_health.check()
        if request.method == "POST":
            result["signals"] = shared_awareness_health.report(result["alarms"])
    except (sqlite3.Error, ValueError) as e:
        logger.error("http_shared_awareness_health: %s", e)
        return JSONResponse({"error": {"code": "DATABASE_ERROR", "message": "internal error"}}, status_code=500)
    return JSONResponse(result)


@mcp.custom_route("/api/goal-conditions/{condition_id}/resolve", methods=["POST"])
async def http_resolve_goal_condition(request: Request) -> JSONResponse:
    """TUIから人がgoalの条件を済み（satisfied）か不要（waived）にする。noteは必須。"""
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    condition_id = _int_path_param(request, "condition_id")
    if isinstance(condition_id, JSONResponse):
        return condition_id
    body = await _read_json_object(request)
    if isinstance(body, JSONResponse):
        return body
    state = body.get("state")
    note = body.get("note")
    if not isinstance(state, str) or not isinstance(note, str):
        return _validation_response("state and note must be strings")
    result = work_board_service.resolve_condition(condition_id, state, note)
    return _board_result_response(result, "http_resolve_goal_condition")


# ----------------------------
# セッション別名（並行セッションの現在地表示）
# ----------------------------


@mcp.tool()
def get_sessions() -> dict:
    """Choose: ListAgents 等で見えた他セッションの自動生成名（例: workspace-a2）が、どのアクティビティを担当しているのか知りたいとき（get sessions, session name lookup）。

    いま動いているセッション（Claude Code・Codex・リモート接続）を、最後に check_in した
    アクティビティと共に返す。alias は check_in したアクティビティから付く別名。ListAgents /
    Peer sessions を見せるときは name を alias に変換して見せ、表に無い名前は「未 check-in」と添える。

    呼び方: name があれば SendMessage。name が null（Codex 等）なら掲示板の問いの question_to に
    alias を書く（相手が次に CALM を呼んだとき届く）。/resume の後は同じ
    cli_session_id が複数ありうるので cli_pid で見分け（`claude agents --json` の pid・
    kind・startedAt と ListAgents の「started 〜 ago」を突き合わせ「名前 [ref]」で SendMessage）、
    絞れなければ候補全部へ目的のアクティビティ名を名指しし「該当しなければ無視」と添えて送る。

    Returns:
        {sessions: [{name, alias, alias_source（derived|manual）, activity_id, activity_title,
        activity_status, cwd, cli_session_id, cli_pid, is_self, updated_at, harness, host,
        last_active_at, id_kind}], count}。last_active_at（最後に CALM を呼んだ時刻）降順。
        updated_at は最後の check_in。自分の行は is_self: true（peerとして再掲しない）
    """
    caller_session_id = get_caller_session_id()
    return session_roster_service.get_sessions_result(caller_session_id)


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
    detail: Literal["full", "summary"] = "full",
    timing: str | None = None,
    strength: str | None = None,
    tool: str | None = None,
    needs_attention: bool | feedback_service.Attention = False,
) -> dict:
    """Choose: 躓きを踏まえて自分に配達しているフィードバックエントリを読みたいとき（get feedback entries）。

    write_feedback_entryでupdate/deleteする前に呼び、read_markを渡す(古いと拒否)。
    見渡すだけならdetail="summary"(ノート本文・ref・conditionを省く。docs/spec/mcp-tools.md 2.39)。

    Args:
        name: 完全一致
        query: 空白区切りの語のAND(ノートも含む部分一致)
        include_deleted: 削除済みも含める
        timing, strength: 値で絞る
        tool: conditionのtoolがこの名前に当たるもの
        needs_attention: stumble=未処理の躓き、undelivered=未配達、overridden=押し切り過半、true=どれか

    Returns:
        {ok, entries: [{id, name, body, ref, strength, timing, condition, delivered_count,
        overridden_count, deleted_at, created_at, updated_at, notes: [{kind, body, created_at}], read_mark}]}
    """
    return feedback_service.get_feedback_entries(
        name=name,
        query=query,
        include_deleted=include_deleted,
        detail=detail,
        timing=timing,
        strength=strength,
        tool=tool,
        needs_attention=needs_attention,
    )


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

    createはbody/strength/timing/conditionを全て渡す(全件ならcondition={})。updateは
    渡した項目だけ変える(ref=""で消す)。update・delete・削除済み名前へのcreate(復活)は
    get_feedback_entriesのread_mark必須。

    Args:
        name: 英小文字・数字・ハイフンのみ
        action: "create" | "update" | "delete"
        body: 50字以内の一言(長い説明はrefへ)
        ref: 参照(500字以内)
        strength: "notify"(知らせる) | "block"(止める、timing='pre_tool'必須)
        timing: "utterance"(発話時) | "tool_fail"(ツール失敗時) | "pre_tool"(実行直前)
            | "output"(自分の直前の出力文。notify専用)
        condition: {"tool": str|None, "all": [{"field","op":"regex"|"len_gt","value"}, ...]}
            (allは0〜3要素)。toolはツール名全体への正規表現。fieldの規則は docs/spec/mcp-tools.md 2.39
        read_mark: 対象エントリの最新read_mark

    Returns:
        成功時: {"ok": true, "entry": {...}(get_feedback_entriesの1件と同形)}。任意でwarnings・similar(2.39)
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

    read_mark不要。削除済みエントリにも足せる。

    Args:
        name: 対象エントリの名前
        kind: "stumble"(踏んだ・躓いた事実) | "note"(それ以外の経緯)
        body: ノート本文(500字以内)

    Returns:
        成功時: {"ok": true, "note": {"kind","body","created_at"}, "read_mark": int,
            "hint": str(任意。最後のnoteより後の躓きが1件以上で付く)}
        失敗時: {"ok": false, "error": {"code": "VALIDATION_ERROR"|"NOT_FOUND"
            |"DATABASE_ERROR", "message", "fix"}}
    """
    return feedback_service.add_feedback_note(name=name, kind=kind, body=body)


@mcp.tool()
def get_skill_cards(
    name: str | None = None,
    query: str | None = None,
    include_archived: bool = False,
) -> dict:
    """Choose: 手順カード（手順・ワークフロー・長めのルール）を探す・開くとき（get / open skill cards）。

    発話に関係するカードは見出しだけが届くので、使うときに name で開いて全文を読む。

    Args:
        name: 完全一致で1枚を開く（本文つき。開いた回数を数える）
        query: 名前・タイトル・説明・配達条件への部分一致で探す（本文なし）
        include_archived: Trueでアーカイブ済みも出す

    Returns:
        {"ok": true, "cards": [{"name", "title", "summary", "kind", "triggers", "origin",
         "status", "source_path", "archived_path", "archived_at", "archived_reason",
         "delivered_count", "inlined_count", "opened_count", "body_chars", ...,
         "body"(nameで開いたときだけ)}]}
    """
    return skill_card_service.get_skill_cards(name=name, query=query, include_archived=include_archived)


@mcp.tool()
def write_skill_card(
    name: str,
    action: Literal["create", "update", "archive", "restore", "import_file"],
    title: str | None = None,
    summary: str | None = None,
    body: str | None = None,
    kind: Literal["skill", "workflow", "rule"] | None = None,
    triggers: dict | str | None = None,
    tags: list[str] | None = None,
    origin: Literal["ai", "human"] | None = None,
    path: str | None = None,
    retire_file: bool = False,
    restore_file: bool = False,
    reason: str | None = None,
) -> dict:
    """Choose: 手順カードを作る・直す・アーカイブする・戻す・ファイルから取り込むとき（write a skill card）。

    カードは発話が配達条件に当たったときだけ届く。2回以上通した
    手順、人に教わった手順、使い終わったskill・ルールの置き場に使う。

    Args:
        name: 英小文字・数字・ハイフン（64字以内）
        action: "create" | "update"(渡した項目だけ変える) | "archive"(配達を止める。ファイル由来なら
            元のファイルも退避する。gitの作業ツリーの中などで移さないときは、カードだけアーカイブして
            warning を返す) | "restore"(配達に戻す) | "import_file"(skill・ルールのファイルを取り込む)
        title: 35字以内（import_fileでは省略するとfrontmatterのname）
        summary: いつ・何に使うかの一行（120字以内。import_fileでは省略するとdescription）
        body: 手順の本文（create/update）
        kind: "skill" | "workflow" | "rule"（createで必須）
        triggers: {"keywords": [発話に出る語, ...](1〜12個、必須), "exclude": [語],
            "repos": ["owner/name"], "paths": [作業ディレクトリの接頭辞]}。repos/pathsを
            書くと、そこで作業しているときだけ届く
        tags: domain: を含むタグ（create/import_fileで必須）
        origin: "ai"(既定) | "human"(人が書いた・言った手順)
        path: import_fileの対象。.claude/skills/<名前>/ か .claude/rules/ の下の .md
        retire_file: import_fileで元のファイルを退避し、Claude Codeに読み込ませなくする
            （SKILL.md以外のファイルを持つskillと、gitの作業ツリーの中のファイルは退避しない。
            ファイルを動かすのはCALMサーバーが動いている機械の上）
        restore_file: restoreで退避したファイルを元の場所へ戻す
        reason: archiveの理由（200字以内）

    Returns:
        成功時: {"ok": true, "card": {...}}(get_skill_cardsの1件と同形、本文なし)。
            import_fileやarchiveでファイルを移さなかったときは "warning" が付く
        失敗時: {"ok": false, "error": {"code": "VALIDATION_ERROR"|"NOT_FOUND"|"DUPLICATE"
            |"CONFLICT"|"FILE_ERROR"|"DATABASE_ERROR", "message", "fix"}}
    """
    return skill_card_service.write_skill_card(
        name=name,
        action=action,
        title=title,
        summary=summary,
        body=body,
        kind=kind,
        triggers=triggers,
        tags=tags,
        origin=origin,
        path=path,
        retire_file=retire_file,
        restore_file=restore_file,
        reason=reason,
    )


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
    """セッション登録エンドポイント

    launcher・TUIはOriginヘッダを付けずに送る。ブラウザで開いた別サイトの
    ページからの送信は、/api/* と同じく_check_originで拒否する。
    """
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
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
        # ledger=false は、エージェントのセッションではないがサーバーを起こして
        # おきたいクライアント（TUI等）の登録。サーバーの生存管理にだけ
        # 数え、セッション台帳には行を作らない（エージェントの作業履歴に混ぜない）。
        if body.get("ledger", True) is False:
            return JSONResponse({
                "registered": is_new,
                "active_sessions": mgr.active_count,
            })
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
            # 起動器は、これを返すサーバーへ送った記録だけを預かって送り直す
            "write_receipts": True,
            "active_sessions": mgr.active_count,
        })
    except Exception as e:
        logger.exception("session_register failed")
        return JSONResponse({"error": str(e)}, status_code=500)


@mcp.custom_route("/session/premise-changes", methods=["POST"])
async def session_premise_changes(request: Request) -> JSONResponse:
    """この会話の窓が読んだ決定の、まだ知らせていない変化の文を渡す。渡したものは知らせ済みになる。

    書き換えの道具の前のhook（hooks/stop_notice_hook.py）が呼ぶ。読んだ決定の控えはこのサーバーの
    メモリにしか無いので、DBを直接読むhookからは分からない。deadline（UNIX時刻の秒）を過ぎていたら
    hookはもう待っていないので、知らせ済みにせず何も渡さない。
    """
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    cli_session_id = await _read_string_field(request, "cli_session_id")
    if isinstance(cli_session_id, JSONResponse):
        return cli_session_id
    deadline = (await request.json()).get("deadline")
    if isinstance(deadline, (int, float)) and time.time() > deadline:
        return JSONResponse({"text": None})
    try:
        with contextlib.closing(get_connection(load_vec=False)) as conn:
            return JSONResponse({"text": premise_service.take_before_write(conn, cli_session_id)})
    except Exception:
        logger.exception("session_premise_changes failed")
        return JSONResponse({"text": None}, status_code=500)


@mcp.custom_route("/session/unregister", methods=["POST"])
async def session_unregister(request: Request) -> JSONResponse:
    """セッション解除エンドポイント

    launcher・TUIはOriginヘッダを付けずに送る。ブラウザで開いた別サイトの
    ページからの送信は、/api/* と同じく_check_originで拒否する。
    """
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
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


def _tool_failures(result: object) -> tuple[bool, str]:
    """記録を書く道具の応答から、(全体が一時的なエラーか, 入らなかった分の理由)を読む。"""
    if not isinstance(result, dict):
        return False, ""
    error = result.get("error")
    if isinstance(error, dict):
        return error.get("code") == "DATABASE_ERROR", str(error.get("message", ""))
    errors = result.get("errors")
    if isinstance(errors, list) and errors:
        # 1件も入らず、理由が中身の検査でない（DBが塞がっていたなど）なら、また送れば入りうる
        transient = not result.get("created") and any(
            (e.get("error") or {}).get("code") == "DATABASE_ERROR" for e in errors if isinstance(e, dict)
        )
        return transient, " / ".join(
            f"{e.get('index')}番目: {(e.get('error') or {}).get('message', '')}" for e in errors if isinstance(e, dict)
        )
    return False, ""


_MOVED_ACTIVITY = (
    "書いた後に窓が別の作業へ移ったので、「この作業」がどれか決められない。"
    'ask.scope は "activity:<id>"、reflect は activity_id で、書いたときの作業を指して書き直す'
)


def _means_the_open_activity(arguments: dict) -> bool:
    """「この作業」を、書いた窓が開いている作業から決める決定が入っているか。"""
    items = arguments.get("items")
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        ask, reflect = item.get("ask"), item.get("reflect")
        scope = ask.get("scope") if isinstance(ask, dict) else None
        if isinstance(scope, str) and scope.strip() == "activity":
            return True
        if isinstance(reflect, dict) and reflect.get("activity_id") is None:
            return True
    return False


def _settle_after_resend(message: CallToolRequestParams, result: ToolResult, sent_at: float | None) -> None:
    """窓の記録が入ったことで片づく物を片づける。普段はmiddlewareがする。失敗しても記録は入っている。"""
    caller = get_caller_session_id()
    try:
        if is_record(message.name, message.arguments, result):
            previous_window_service.close_unrecorded(caller, until=sent_at)
            if is_main_window_call():
                with contextlib.closing(get_connection(load_vec=False)) as conn:
                    research_service.mark_saved(conn, caller)
                    conn.commit()
                    if caller is not None:
                        premise_service.settle_resent(conn, caller, ints_in(message.arguments))
        if message.name in SETTLING_TOOLS:
            with contextlib.closing(get_connection(load_vec=False)) as conn:
                if tidy_service.record_outcomes_with_conn(conn, caller):
                    conn.commit()
    except Exception:
        logger.warning("settling after a resent write failed", exc_info=True)


@mcp.custom_route("/session/resend-write", methods=["POST"])
async def session_resend_write(request: Request) -> JSONResponse:
    """起動器が預かっていた記録の書き込みを受け取る。

    呼んだ窓・記録だけの印・書き込みの番号は、元の呼び出しと同じヘッダで受け取る。応答は起動器が
    読むだけで窓には見えないので、窓に1回だけ出す知らせのmiddlewareは通さない。

    応答のstatus: recorded（書いた）/ already（もう入っていた）/ rejected（送り直しても入らない）/
    retry（一時的なエラー）。messageは入らなかった分の理由。
    """
    origin_error = _check_origin(request)
    if origin_error is not None:
        return origin_error
    body = await _read_json_object(request)
    if isinstance(body, JSONResponse):
        return body
    tool, arguments = body.get("tool"), body.get("arguments")
    write_id = request.headers.get(WRITE_ID_HEADER, "").strip()
    if tool not in HOLDABLE_TOOLS or not isinstance(arguments, dict) or not write_id:
        return _validation_response("tool, arguments and the write id header are required")
    sent_at = body.get("sent_at")
    if isinstance(sent_at, bool) or not isinstance(sent_at, (int, float)):
        sent_at = None
    by_subagent = AGENT_ID_ARG in arguments
    arguments = {k: v for k, v in arguments.items() if k != AGENT_ID_ARG}
    if tool == "add_activity":
        # 作業に入るのは書いた窓がすること。後から送り直すときは作るだけにする
        arguments["check_in"] = False
    message = CallToolRequestParams(name=tool, arguments=arguments)

    async def _call(context: MiddlewareContext[CallToolRequestParams]) -> ToolResult:
        if (
            tool == "add_decisions" and sent_at is not None and _means_the_open_activity(arguments)
            and session_ledger_service.moved_activity_since(get_caller_session_id(), sent_at)
        ):
            raise ToolError(_MOVED_ACTIVITY)
        return await mcp.call_tool(message.name, message.arguments, run_middleware=False)

    def _answer(status: str, records: list[dict], reason: str = "") -> JSONResponse:
        return JSONResponse({"status": status, "records": records, "message": reason})

    # 窓ごとに1回だけ出す物（扱いの注意など）を、誰も読まないこの応答で使い切らない
    token = set_current_agent_id(RESEND_SUBAGENT_ID if by_subagent else RESEND_AGENT_ID)
    try:
        with counted_inflight():
            records, result = await write_receipt_service.run_once(
                write_id,
                lambda: ArgAliasMiddleware().on_call_tool(MiddlewareContext(message=message), _call),
            )
            if records:
                return _answer("already", records, write_receipt_service.missing_note(arguments, records))
            transient, reason = _tool_failures(result.structured_content)
            if records := write_receipt_service.find(write_id):
                if isinstance(result.structured_content, dict) and "error" in result.structured_content:
                    # 入れ替わりで重なった別のサーバーが、同じ番号を先に書いた
                    return _answer("already", records, write_receipt_service.missing_note(arguments, records))
                _settle_after_resend(message, result, sent_at)
                return _answer("recorded", records, reason)
            return _answer("retry" if transient else "rejected", [], reason)
    except write_receipt_service.StillWriting:
        return _answer("retry", [], "still writing")
    except (ToolError, ValidationError, FastMCPValidationError) as e:
        cause = e.__cause__
        logger.warning("Resent write was refused: tool=%s error=%s", tool, type(cause or e).__name__)
        if isinstance(e, ToolError) and cause is not None and not isinstance(
            cause, (ValidationError, FastMCPValidationError, ToolError)
        ):
            # 道具の中の例外（DBが塞がっていたなど）を包んだ物。中身の検査で落ちたのではない
            return _answer("retry", [], str(e))
        return _answer("rejected", [], str(e))
    except Exception as e:
        logger.exception("session_resend_write failed")
        return _answer("retry", [], type(e).__name__)
    finally:
        reset_current_agent_id(token)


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


# 止めた直後に起動し直したとき、終了処理中の旧サーバーがポートとロックを
# 手放すのを待つ最大秒数。
_PREVIOUS_SERVER_EXIT_WAIT_SEC = 10.0


def _wait_for_port_free(host: str, port: int, wait_sec: float) -> bool:
    """ポートにbindできるまで最大wait_sec秒待つ。bindできたらTrue。

    サーバー本体と同じくSO_REUSEADDRを付けて確かめる。付けないと、サーバー側から
    接続を閉じて止まった旧サーバーのTIME_WAIT（macOSで約30秒残る）を「使用中」と
    見てしまい、待ち受けられるのに起動を諦める。Windowsではこのオプションが
    待ち受け中のポートにも通ってしまうので付けない（TIME_WAITは元々bindを妨げない）。
    """
    import time

    deadline = time.monotonic() + wait_sec
    while True:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                if os.name != "nt":
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((host, port))
            return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)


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

    from src.db import (
        init_database,
        refresh_planner_stats,
        verify_sqlite_vec,
    )

    if args.transport == "http":
        # verify_sqlite_vec/init_databaseより前にログをファイルへ永続化する。
        # この2つが`logger.error`してから`SystemExit`する失敗（sqlite-vec検証失敗、
        # migrationの内容ハッシュ不一致等）は、logging未設定のままだと痕跡が残らない。
        _log_dir = _setup_server_logging(get_db_path())
        logger.info("Server log persisted to %s", _log_dir / "server.log")

        # 既に別のサーバーが動いている（または起動中の）とき、DBに触れる前に
        # 終了する。後から起動して終了するだけの重複プロセスが、動いている
        # サーバーの下でmigrationを当てたり、そのサーバーのセッション行を
        # 起動時の後始末で閉じたりしないため。
        from src.infra.lock_file import acquire, release

        # ポートの空き確認。止めた直後に起動し直したとき、終了処理中の旧サーバーが
        # まだポートを持っていることがあるため、少しの間空くのを待つ。
        if not _wait_for_port_free(HTTP_HOST, HTTP_PORT, _PREVIOUS_SERVER_EXIT_WAIT_SEC):
            logger.error(f"Port {HTTP_PORT} is already in use")
            raise SystemExit(1)

        # ロックファイル取得（同じく終了処理中の旧サーバーのロックは消えるのを待つ）
        if not acquire(HTTP_PORT, wait_sec=_PREVIOUS_SERVER_EXIT_WAIT_SEC):
            logger.error("Failed to acquire lock file. Another server may be running.")
            raise SystemExit(1)

    verify_sqlite_vec()
    init_database()
    refresh_planner_stats()

    from src.config import removed_settings_in_use

    for _name, _note in removed_settings_in_use():
        logger.warning("%sは設定されているが読まない: %s", _name, _note)
    if _notice := beta.unknown_feature_notice():
        logger.warning(_notice)

    run_startup_tasks(heal_habit_projection=True)

    if args.transport == "http":
        from src.infra.session_manager import (
            RemovalReason,
            SessionManager,
            read_liveness_timeout_sec,
        )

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

        def _on_session_removed(sid: str, reason: RemovalReason) -> None:
            session_ledger_service.mark_ended(sid, reason)
            # 閉じた窓が片づけるはずだった回答を数え直す
            unattended_pickup.notify()

        # セッションマネージャー初期化
        _session_manager = _manager = SessionManager(
            on_session_removed=_on_session_removed,
        )

        def _shutdown_server(still_wanted: Callable[[], bool] | None = None) -> bool:
            """ウォッチドッグから呼ばれるシャットダウンハンドラ

            処理中のMCPリクエストが無いときだけSIGINTを送る。待ち上限内に
            捌けなければ送らずFalseを返す。still_wantedは送る直前に停止の理由が
            まだあるかを確かめる（shutdown_when_idle参照）。

            os.kill(os.getpid(), signal.SIGINT)はWindowsではTerminateProcess
            相当になりfinallyのrelease()が走らない。signal.raise_signalは
            プロセス内にシグナルを送る標準の手段で、全OSでPythonのシグナル
            ハンドラ経由の正常終了経路に乗る。
            """
            def _send():
                logger.info("Shutdown triggered by watchdog, sending SIGINT")
                signal.raise_signal(signal.SIGINT)

            return shutdown_when_idle(_send, still_wanted=still_wanted)

        # セッション0件での停止は、処理中のリクエストを待つ間に新しいセッションが
        # 登録されたら見送る（繋いだばかりのセッションからサーバーを消さないため）。
        # 誰も片づけていない回答を待っている間も止めない（unattended_pickup参照）。
        _session_manager.set_shutdown_callback(
            lambda: _shutdown_server(
                still_wanted=lambda: _manager.active_count == 0 and not unattended_pickup.busy()
            )
        )
        _session_manager.start_watchdog()
        unattended_pickup.enable()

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
                require_synced_install=True,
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
