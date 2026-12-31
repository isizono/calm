"""決定事項管理サービス"""
import logging
import sqlite3
from typing import Any, cast

from src.db import get_connection, inserted_row_id, row_to_dict
from src.services import (
    board_service,
    conflict_recheck_service,
    conflict_service,
    done_check_service,
    human_voice,
    human_words_service,
    instruction_scope_service,
    near_decision_service,
    own_rule_writes,
    subject_service,
    validity_service,
    wait_evidence_service,
    warning_service,
    write_receipt_service,
)
from src.services.budget_service import count_entities_for_topics
from src.services.citations_pure import truncate_keeping_cites
from src.services.citations_service import (
    apply_and_writeback_conversions,
    upsert_citations_for_owner_with_conn,
)
from src.services.condition_resolution import (
    notify_answered_asks,
    parse_resolves,
    resolve_conditions_with_conn,
)
from src.services.direction_service import (
    DIRECTION_NAME,
    DIRECTION_NAMESPACE,
    get_direction_decisions,
)
from src.services.embedding_service import (
    build_embedding_text,
    generate_and_store_embedding,
)
from src.services.habit_service import _add_habit_with_conn
from src.services.item_keys import unknown_key_warnings
from src.services.precedent_pure import (
    attach_precedent,
    parse_precedent_sections,
    summarize_precedent,
)
from src.services.readable_id import strip_entity_id_inplace
from src.services.relation_service import (
    _add_relation_with_conn,
    supersede_decisions_with_conn,
)
from src.services.supersede_service import (
    OPEN_QUESTION_PREFIX,
    compute_destabilization_info_batch,
    compute_supersede_info_batch,
    is_open_question_decision,
)
from src.services.tag_service import (
    _append_tag_notes_with_conn,
    ensure_tag_ids,
    get_effective_tags_batch,
    get_effective_tags_batch_by_ids,
    link_tags,
    parse_tag,
    resolve_tag_ids,
    validate_and_parse_tags,
)
from src.services.title_validation import validate_title

PROPAGATE_TYPES = {"habit", "tag_note"}

# intent:design タグ付き decision で「隣接確認:」節の記入有無を soft validation する判定に使う
DESIGN_NAMESPACE = "intent"
DESIGN_NAME = "design"
_DESIGN_TAG = f"{DESIGN_NAMESPACE}:{DESIGN_NAME}"
_ADJACENT_CHECK_WARNING = (
    "intent:design decision missing '隣接確認:' section "
    "(axes to consider: 実行時, 関連既決との整合)"
)

logger = logging.getLogger(__name__)


def _apply_adjacent_check_warning(item: dict, tags: list[str]) -> None:
    """tagsにintent:designが含まれ「隣接確認:」節が無ければ、item['precedent']['warnings']と
    item['precedent_warnings']の両方にwarningを合流させる（in-place）。

    add_decisions（書き込み時、itemが明示したtagsのみ判定）と_build_decision_item
    （読み出し時、実効タグで判定）の両方から呼ばれる共通ロジック。item['precedent']が
    既に付与されている場合はそのwarningsリストにも追記し、precedent.warningsと
    precedent_warningsが常に同一内容になるようにする。
    """
    if _DESIGN_TAG not in tags:
        return
    precedent = item.get("precedent")
    if precedent and precedent.get("adjacent_check"):
        return
    if precedent is not None:
        precedent.setdefault("warnings", []).append(_ADJACENT_CHECK_WARNING)
    item.setdefault("precedent_warnings", []).append(_ADJACENT_CHECK_WARNING)


def _parse_supersedes(value: object) -> list[int]:
    """items[].supersedes を検証し、重複を除いた decision id の列を返す。不正なら ValueError。"""
    if value is None:
        return []
    if not isinstance(value, list) or not all(
        isinstance(v, int) and not isinstance(v, bool) for v in value
    ):
        raise ValueError("supersedes must be a list of decision ids (integers)")
    return list(dict.fromkeys(value))


# activityの一覧でたどる、つながる話題の数の上限（新しい順）
_ACTIVITY_TOPICS_MAX = 10

_ITEM_KEYS = (
    "topic_id", "decision", "reason", "title", "tags", "propagate_to", "resolves",
    "supersedes", "ask", "answers_asks", "closes_questions", "reflect", "validity",
)


def add_decisions(
    items: list[dict],
    caller_session_id: str | None = None,
    *,
    open_warnings: bool = True,
    ask_relations: bool = False,
    require_words: bool = False,
    require_scope: bool = False,
) -> dict:
    """
    複数の決定事項を一括記録する（最大10件）。

    SAVEPOINT方式で各アイテムを個別に処理し、部分成功を許容する。
    embedding生成はcreated分のみ一括で行う。

    Args:
        items: 決定事項情報のリスト。各要素は以下のキーを持つ:
            - topic_id (int, 必須): 関連するトピックのID
            - decision (str, 必須): 決定内容
            - reason (str, 必須): 決定の理由
            - title (str, optional): 決定の要点を表す1行（35字以内）。省略時はNULL（表示はdecision本文にfallback）。
              tagsに layer:direction を含む場合は必須（省略・空文字はエラー）
            - tags (list[str], optional): 追加タグ。省略時はtopicのタグを継承。layer:direction は
              人間の抽象方向性判断であることを明示するタグ（付けた場合はtitle必須）。intent:design を
              含む場合はreasonに「隣接確認:」節（実行時／関連既決との整合の2軸）の記入を推奨する
              （無くてもエラーにはならないsoft validation、warningがcreated要素に付く）
            題か本文が「[議論中]」で始まるitemはエラー（未決はgoalの人の条件に置く）
            - supersedes (list[int], optional): この決定が置き換える古いdecisionのid。同じitemの中で
              置き換えの辺を張る（add_relation(relation_type="supersedes")と同じく pin も移る）。
              無いidを含むとitemエラー（decisionも作られない）。created要素に supersedes と、
              pinが移ったときは pins_transferred が付く
            - resolves (list[int], optional): このdecisionが答えになるgoal条件のid。同じitemの中で
              state='satisfied'・bound=(decision, 新id)・checked_at=now にする。束縛先がaskなら
              そのaskを振り分け済み（promoted、promoted_decision_idにこのdecision）まで進める。条件が無い・openでない・activity/decision/log/materialに
              束縛済みのときはitemエラー（decisionも作られない）
            - ask (dict, optional): この決定で答えた判断。{decided_by (必須、"human"|"claude"),
              question, context, choices, recommended, chosen, ask_again}。choicesがあればrecommended・chosenは
              そのどれか。resolvesがaskに結んだ条件を閉じるときは、そのaskにdecided_by・chosenを書き、
              recommendedは未記入のときだけ埋める（question/context/choicesは渡せない）。結んだaskが
              無ければquestion必須で、その場で決めた判断としてaskを1件作る（origin='inline'、
              振り分け済みpromoted、promoted_decision_idにこのdecision、タグは有効タグを写す）。
              ask_againは、人が「この型の問いは次からは聞いて」と言ったときの型（decided_by="human"で、
              askを閉じないitemだけ）。作るaskにその型と「覆した」を付けて聞く側に戻し、created要素に
              asking_again が付く。直す決定が無くても戻せる。
              created要素に judged_asks [{ask_id, created}] が付く。answerは人の言葉そのもの（一部でよい）で、
              人の言葉の控えがあればそれと照らし、合えばその発言を結ばれたものにして、created要素に
              quote_check {state: verified|not_found|unverified, bulk?, note?} を付ける。
              scopeはその指示が効く範囲（"activity"|"activity:<id>"|"repo"|"repo:<owner/name>"|"all"）で、
              created要素に scope（範囲の文）が付く。狭い範囲の決定では、広い範囲の決定を置き換えられない
            - answers_asks (list[int], optional): この決定が答えになったaskのid。goalの条件に
              結ばれていなくても、同じSAVEPOINTの中でそのaskを（openなら回答してから）振り分け済み
              （promoted、promoted_decision_idにこのdecision）まで進め、askに結ばれた条件も閉じる。
              人どうしの話し合いなどaskの外で決まったことを記録するとき、答えを待っていたaskを
              開いたまま残さないため。askが無い・openでも振り分け待ちでもない・メタaskのときは
              itemエラー。askを渡せばそのaskにdecided_by・chosenを書く（resolvesと同じ）。
              created要素に answered_asks [ask_id] が付く
            - closes_questions (list[int], optional): この決定で答えを受け入れて閉じる、掲示板の
              問い（add_logsのquestion_to）のログid。問いでない・閉じているときはitemエラー
            - reflect (dict, optional): 仕組みを外す・変える決定の、反映の確かめ方
              {target, done, activity_id?}。その作業（省略時は呼び出した窓が開いている作業）の未判定の
              goalに、反映を確かめるclaudeの条件を1つ足す。created要素に reflect_wait が付く。
              無いのに仕組みを外す・変えると読める決定には、応答トップレベルの reflect_request で求める
            - validity (dict, optional): いつ時点の話か・終わりの日・前提の版・外の人（validity_service参照）
        caller_session_id: 呼出セッションの相関キー。記録=クエリ添付のセッション内重複排除と
            injection_telemetryの記録に使う。MCP context外の直接呼出ではNone
        open_warnings: Falseなら食い違うかもしれない作業を探さず、返事の欄も置かない
            （呼び出し側が宛先を決めて欄を置くとき）
        ask_relations: Trueなら近い生きた決定ごとに返事の欄を置き、created要素のnear_decisionsに載せる。
            応答を窓がそのまま読む呼び出しだけが渡す（読まない呼び出しで置くと、誰も返せない欄が残る）
        require_words: Trueなら、この会話の人の言葉が控えてあるのに decided_by="human" のitemに
            ask.answer（人の言葉）が無いとき、itemエラーにする（askを閉じるitemは、答えがaskに残っているので求めない）
        require_scope: Trueなら、decided_by="human" のitemに ask.scope（どこまで効くか）が無いときitemエラーにする。
            人が答えたaskを閉じるitemも、askを付けなければ同じ

    Returns:
        {created: [...], errors: [{index, error}], related_decisions: [...]}
        related_decisions（応答トップレベル、呼び出し全体で同topic内の類似decision上位3件
        [{type, id, title, snippet}]、similarity降順）は既存decisionとの矛盾・重複に気づく
        導線。閾値未満・embeddingサーバー未起動・セッション内で提示済みの記録は含まれない。
        tagsに layer:direction を含む要素には existing_direction_decisions（同domainの有効な
        方向性decision全件、自身除外・非ランク）と direction_note（supersede/併存の判断を促す文言）も付く。
        reasonに `docs/precedent-format.md` の定型節（却下案:/適用条件:/適用外:/検証:/隣接確認:）が
        あれば precedent（コンパクト形）をechoする。節はすべて任意で、書式ゆれ等のwarningが
        あってもdecision作成自体は拒否しない（soft validation）。warningがあればcreated
        要素に precedent_warnings（文字列のリスト）を付ける。tagsに intent:design を含む要素で
        「隣接確認:」節が無い場合も同様にprecedent_warningsへwarningが積まれる（decision作成は拒否しない）。
        どの引数でもないキーを渡したitemがあれば、応答トップレベルに
        warnings [{index, unknown_keys, message}] が付く（decisionは作成する）。
        propagate_to type='habit' が1件以上成功していれば~/.claude/rules配下への
        投影ファイル書き出しを試み、失敗時のみ "rules_projection" キーが付く（decision
        作成自体の成否には影響しない）。
        propagate_toの伝搬が1件以上失敗した場合、応答トップレベルに
        propagation_failed（[{index, decision_id, type, tag?, message}, ...]）が付く
        （decision作成自体は成功として扱われる。各itemのcreated要素にも同じ内容が
        propagationキーで個別に付くが、失敗の見落としを防ぐため集約もトップレベルに出す）。
        書いた決定が答えになっていそうな回答待ちのaskがあれば、応答トップレベルに
        open_asks_this_may_answer（[{decision_id, asks: [{id_raw, question, matched}]}]）と
        読み方の open_asks_this_may_answer_hint が付く（別のセッションで答えが出たaskを
        開いたまま残さないため。閉じるかどうかは呼んだ側が問いを読んで決める）。
    """
    # バリデーション: 1 <= len(items) <= 10
    if not items:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "items must not be empty",
            }
        }
    if len(items) > 10:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "items must not exceed 10",
            }
        }

    # ask_service は decision_service を import しているため遅延 import にする
    from src.services import ask_lines, ask_service

    created: list[dict[str, Any]] = []
    errors = []
    without_reflect: list[tuple[int, str | None, str]] = []
    notify_asks: list[int] = []
    inline_ask_ids: list[int] = []
    habit_propagated = False
    propagation_failures = []
    rule_writes: list[own_rule_writes.RuleWrite] = []

    conn = get_connection()
    try:
        conversation = human_words_service.caller_conversation(conn, caller_session_id)
        # 読んでから書くと、間に別の接続が書き終えたとき、待たずに locked で落ちる。読む前に書き込みロックを取る
        conn.execute("BEGIN IMMEDIATE")
        for i, item in enumerate(items):
            conn.execute(f"SAVEPOINT item_{i}")
            try:
                topic_id = item.get("topic_id")
                if topic_id is None:
                    raise ValueError("topic_id is required")
                decision = item.get("decision", "")
                reason = item.get("reason", "")
                # 空文字・空白のみのtitleはNULLへ正規化する。表示fallbackは
                # SQL側がCOALESCE(NULLのみfallback)・Python側が`or`(""もfallback)で
                # 意味論が分かれるため、""をNULLに寄せて全箇所の挙動を一致させる。
                title = (item.get("title") or "").strip() or None
                tags = item.get("tags")
                resolves = parse_resolves(item.get("resolves"))
                supersedes = _parse_supersedes(item.get("supersedes"))
                closes_questions = board_service.parse_closes_questions(item.get("closes_questions"))
                judgment = ask_service.parse_decision_judgment(item.get("ask"))
                answers_asks = ask_service.parse_answers_asks(item.get("answers_asks"))
                reflect = done_check_service.parse_reflect(item.get("reflect"))
                validity = validity_service.parse(item.get("validity"))

                quote = judgment["answer"] if judgment else None
                if (
                    require_words and judgment and quote is None and judgment["decided_by"] == "human"
                    and not resolves and not answers_asks
                    and (refused := human_words_service.missing_quote(conn, conversation))
                ):
                    raise ValueError(refused)
                scope = judgment["scope"] if judgment else None
                if require_scope and judgment and judgment["decided_by"] == "human" and scope is None:
                    raise ValueError(instruction_scope_service.MISSING)

                # titleのバリデーション（None は skip）
                title_err = validate_title(title)
                if title_err:
                    raise ValueError(title_err["error"]["message"])

                # 未決の論点を decision として残す旧運用は受け付けない（判例として配られてしまう）
                if is_open_question_decision(title, decision):
                    raise ValueError(
                        f"decisions starting with '{OPEN_QUESTION_PREFIX}' are not accepted: "
                        "an undecided point is not a decision. Put it on the activity's goal "
                        "as a condition with actor='human' (set_goal / update_goal), and record "
                        "the decision once it is agreed"
                    )

                # タグのバリデーション（tagsが指定された場合のみ）
                parsed_tags: list[tuple[str, str]] | None = None
                if tags is not None:
                    parsed = validate_and_parse_tags(tags)
                    if isinstance(parsed, dict):
                        raise ValueError(parsed["error"]["message"])
                    parsed_tags = parsed

                # layer:direction タグ付きitemはtitle必須（少数に保つ運用のため
                # 一覧で一目で識別できる必要があり、通常decisionより入力の摩擦を高くしている）
                is_direction_item = bool(
                    parsed_tags and (DIRECTION_NAMESPACE, DIRECTION_NAME) in parsed_tags
                )
                if is_direction_item and title is None:
                    raise ValueError(
                        f"title is required for {DIRECTION_NAMESPACE}:{DIRECTION_NAME} decisions"
                    )

                # 親 topic の存在チェック (旧 FK 制約相当の不変条件を維持)
                if topic_id is not None:
                    exists = conn.execute(
                        "SELECT 1 FROM discussion_topics WHERE id = ?",
                        (topic_id,),
                    ).fetchone()
                    if not exists:
                        raise sqlite3.IntegrityError(
                            f"topic_id {topic_id} does not exist in discussion_topics"
                        )

                # decisionをINSERT (親 topic は relations.belongs_to で表現するため topic_id は持たせない)
                cursor = conn.execute(
                    "INSERT INTO decisions (decision, reason, title) VALUES (?, ?, ?)",
                    (decision, reason, title),
                )
                decision_id = inserted_row_id(cursor)

                # 親 topic との belongs_to リレーションを記録
                if topic_id is not None:
                    _add_relation_with_conn(
                        conn, "decision", decision_id,
                        [{"type": "topic", "ids": [topic_id]}],
                    )

                # タグをリンク（指定された場合のみ）
                if parsed_tags:
                    tag_ids = ensure_tag_ids(conn, parsed_tags)
                    link_tags(conn, "decision_tags", "decision_id", decision_id, tag_ids)

                # 範囲は置き換えより先に付ける（狭い範囲で広い決まりを置き換えないかを、辺を張る所で見る）
                scope_label = (
                    instruction_scope_service.save_with_conn(conn, decision_id, scope, caller_session_id)
                    if scope else None
                )

                # この決定が置き換える古い decision への辺を同じ SAVEPOINT の中で張る
                # （無い id を指すと item ごと巻き戻る）
                pins_transferred = 0
                if supersedes:
                    _, pins_transferred = supersede_decisions_with_conn(conn, decision_id, supersedes)

                # 生 ID リテラルを {{cite:...}} に変換し、書き換わった本文を DB に書き戻す
                converted = apply_and_writeback_conversions(
                    conn,
                    entity_type="decision",
                    entity_id=decision_id,
                    fields_payload={"decision": decision, "reason": reason},
                    tool_name="add_decisions",
                    table="decisions",
                )
                # 非 None で渡した field は変換後も非 None で返る
                decision = cast(str, converted["decision"])
                reason = cast(str, converted["reason"])

                # 本文中の {{cite:X#NNN}} を citations テーブルに保存
                upsert_citations_for_owner_with_conn(
                    conn, "decision", decision_id, decision=decision, reason=reason
                )

                # answers_asksで閉じるaskは、resolvesが条件を閉じて状態を進める前に確かめる
                # （閉じられないaskを含むならitemごと巻き戻す。同じ呼び出しの先のitemで
                # もう閉じたaskは二度閉じない）
                answers_asks = [
                    ask_id for ask_id in answers_asks
                    if ask_service.check_settleable_by_decision_with_conn(
                        conn, ask_id, frozenset(c["decision_id"] for c in created)
                    )
                ]

                # resolvesが閉じる条件のうちaskに結ばれたもの。条件の束縛は次で記録へ張り替わるので先に読む
                bound_ask_ids = (
                    ask_service.bound_ask_ids_with_conn(conn, resolves) if judgment or require_scope else []
                )
                if require_scope and judgment is None and (
                    refused := instruction_scope_service.missing_for_answered_asks(conn, bound_ask_ids + answers_asks)
                ):
                    raise ValueError(refused)

                # このdecisionが答えになる待ち（goal条件）を同じSAVEPOINTの中で閉じる
                item_notify: list[int] = []
                resolved = resolve_conditions_with_conn(
                    conn, resolves, "decision", decision_id, item_notify, session_id=caller_session_id
                )

                # この決定が答えになったaskを、条件に結ばれていなくてもこの決定に振り分けて閉じる
                # （人どうしの話し合いなど、askの外で決まったことを記録するとき）
                answered_asks = ask_service.settle_asks_by_decision_with_conn(
                    conn, answers_asks, decision_id, item_notify, session_id=caller_session_id
                )

                # この決定で答えた判断（誰が選んだか・推奨・選ばれた答え）をaskの行に残す。
                # 結んだaskが無ければ、その場で決めた判断としてaskを1件作る
                judged_asks = (
                    ask_service.record_decision_judgment_with_conn(
                        conn, judgment, decision_id,
                        list(dict.fromkeys(bound_ask_ids + answered_asks)),
                        session_id=caller_session_id,
                    )
                    if judgment else []
                )
                # 人が、聞かずにおすすめで決めたことを直したなら、その型をまた人に聞く側に戻す
                asking_again = (
                    ask_lines.record_correction_with_conn(
                        conn, decision_id, [j["ask_id"] for j in judged_asks], judgment["chosen"]
                    )
                    if judgment and judgment["decided_by"] == "human" else []
                )

                if judgment and judgment["ask_again"]:
                    asking_again = sorted({*asking_again, judgment["ask_again"]})

                # 食い違いの問いが開いていた決定を人の決定で置き換えたなら、その決定が答え
                if supersedes:
                    item_notify.extend(conflict_service.close_questions(conn, supersedes))

                # 人の言葉を控えと照らし、合えばその発言を結ばれたものにする
                quote_check = (
                    human_words_service.bind(conn, conversation, "decision", decision_id, quote) if quote else None
                )

                closed_questions = board_service.close_questions_with_conn(
                    conn, closes_questions, "decision", decision_id, caller_session_id
                )
                validity = validity_service.save_with_conn(conn, "decision", decision_id, validity, caller_session_id)

                # propagate_to 処理
                propagate_to = item.get("propagate_to")
                propagation_result = None
                if propagate_to:
                    conn.execute(f"SAVEPOINT propagate_{i}")
                    try:
                        p_type = propagate_to.get("type")
                        p_content = propagate_to.get("content", "")
                        if p_type not in PROPAGATE_TYPES:
                            raise ValueError(f"Invalid propagate_to.type: {p_type}")
                        if scope and (refused := instruction_scope_service.refuse_propagation(scope, p_type)):
                            raise ValueError(refused)
                        if p_type == "habit":
                            p_id = _add_habit_with_conn(conn, p_content)
                            propagation_result = {"status": "ok", "type": "habit", "id": p_id}
                            habit_propagated = True
                        elif p_type == "tag_note":
                            p_tag = propagate_to.get("tag")
                            if not p_tag:
                                raise ValueError("propagate_to.tag is required when type is 'tag_note'")
                            p_id = _append_tag_notes_with_conn(conn, p_tag, p_content, rule_writes)
                            propagation_result = {"status": "ok", "type": "tag_note", "id": p_id}
                        conn.execute(f"RELEASE SAVEPOINT propagate_{i}")
                    except Exception as e:
                        conn.execute(f"ROLLBACK TO SAVEPOINT propagate_{i}")
                        conn.execute(f"RELEASE SAVEPOINT propagate_{i}")
                        propagation_result = {"status": "error", "type": propagate_to.get("type", "unknown"), "message": str(e)}
                        failure_entry = {
                            "index": i,
                            "decision_id": decision_id,
                            "type": propagation_result["type"],
                            "message": propagation_result["message"],
                        }
                        if propagate_to.get("tag"):
                            failure_entry["tag"] = propagate_to.get("tag")
                        propagation_failures.append(failure_entry)

                reflect_wait = (
                    done_check_service.add_reflect_wait(
                        conn, decision_id, title or decision, reflect, caller_session_id
                    )
                    if reflect else None
                )

                conn.execute(f"RELEASE SAVEPOINT item_{i}")
                if reflect is None:
                    without_reflect.append((decision_id, title, decision))
                notify_asks.extend(item_notify)
                inline_ask_ids.extend(a["ask_id"] for a in judged_asks if a["created"])
                created_item = {
                    "decision_id": decision_id,
                    "topic_id": topic_id,
                    "decision": decision,
                    "reason": reason,
                    "_is_direction_item": is_direction_item,
                    "_human_voice": isinstance(item.get("ask"), dict) and item["ask"].get("decided_by") == "human",
                    "_supersedes": supersedes,
                }
                # soft validation: 定型節（docs/precedent-format.md）があれば
                # precedentをecho、書式ゆれ等のwarningがあればprecedent_warningsを付ける。
                # パースに失敗してもdecision作成自体は拒否しない。
                parsed_precedent = parse_precedent_sections(reason)
                if parsed_precedent is not None:
                    created_item["precedent"] = summarize_precedent(parsed_precedent)
                    if parsed_precedent["warnings"]:
                        created_item["precedent_warnings"] = parsed_precedent["warnings"]

                # intent:design タグ付きitemに「隣接確認:」節が無ければwarningを合流する
                # （itemが明示したtagsのみ判定、topic継承タグは見ない）。
                _apply_adjacent_check_warning(created_item, item.get("tags") or [])

                if asking_again:
                    created_item["asking_again"] = asking_again
                if supersedes:
                    created_item["supersedes"] = supersedes
                    if pins_transferred:
                        created_item["pins_transferred"] = pins_transferred
                    if note := instruction_scope_service.replaced_unscoped_note(conn, decision_id, supersedes):
                        created_item["supersedes_note"] = note
                if propagation_result:
                    created_item["propagation"] = propagation_result
                if resolved:
                    created_item["resolved_conditions"] = resolved
                if closed_questions:
                    created_item["closed_questions"] = closed_questions
                if judged_asks:
                    created_item["judged_asks"] = judged_asks
                if reflect_wait:
                    created_item["reflect_wait"] = reflect_wait
                if answered_asks:
                    created_item["answered_asks"] = answered_asks
                    if leftover := conflict_service.leftover_note(conn, decision_id):
                        created_item["conflict_leftover"] = leftover
                if quote_check:
                    created_item["quote_check"] = quote_check
                if scope_label:
                    created_item["scope"] = scope_label
                if validity:
                    created_item["validity"] = validity
                if item.get("ask") is None:
                    created_item["decided_by_missing"] = human_voice.DECIDED_BY_MISSING
                created.append(created_item)

            except Exception as e:
                conn.execute(f"ROLLBACK TO SAVEPOINT item_{i}")
                conn.execute(f"RELEASE SAVEPOINT item_{i}")
                # DBが塞がっていたなどは、中身を直さなくても、もう一度送れば入る
                error_code = (
                    "CONSTRAINT_VIOLATION" if isinstance(e, sqlite3.IntegrityError)
                    else "DATABASE_ERROR" if isinstance(e, sqlite3.OperationalError) else "ITEM_ERROR"
                )
                errors.append({
                    "index": i,
                    "error": {"code": error_code, "message": str(e)},
                })

        subject_service.autolink_in_write_with_conn(conn, [("decision", c["decision_id"]) for c in created])
        write_receipt_service.mark_with_conn(conn, [("decision", c["decision_id"]) for c in created])
        conn.commit()
        own_rule_writes.note(*rule_writes)
        notify_answered_asks(notify_asks)
        # その場で決めた判断のaskに問いのembeddingを足す（失敗してもdecisionの記録は成功のまま）
        try:
            ask_service.add_judgment_embeddings(conn, inline_ask_ids)
        except Exception:
            conn.rollback()

        # created分の有効タグを一括取得
        if created:
            created_ids = [c["decision_id"] for c in created]
            tags_map = get_effective_tags_batch_by_ids(conn, "decision", created_ids)

            # created_atを一括取得
            placeholders = ",".join("?" * len(created_ids))
            rows = conn.execute(
                f"SELECT id, created_at FROM decisions WHERE id IN ({placeholders})",
                tuple(created_ids),
            ).fetchall()
            created_at_map = {row["id"]: row["created_at"] for row in rows}

            for c in created:
                c["tags"] = tags_map.get(c["decision_id"], [])
                c["created_at"] = created_at_map.get(c["decision_id"])

            # embedding一括生成（created分のみ。失敗してもエラーにしない）。
            # search_serviceは関数内importでcircular import（decision→search→...）を回避する。
            from src.services import search_service
            related_records_items = []
            for c in created:
                tag_text = " ".join(c["tags"]) if c["tags"] else ""
                embedding = generate_and_store_embedding(
                    "decision", c["decision_id"],
                    build_embedding_text(c["decision"], c["reason"], tag_text),
                )
                related_records_items.append({
                    "source_type": "decision",
                    "source_id": c["decision_id"],
                    "embedding": embedding,
                    "topic_id": c["topic_id"],
                })

                # layer:direction item には同domainの既存active方向性decisionを
                # 網羅列挙して付ける（矛盾・重複気づき導線のrelated_decisionsと違い
                # ランク検索に依存しない全件。少数性の前提でrecallを壊さない）
                if c.pop("_is_direction_item", False):
                    domain_tag_ids = resolve_tag_ids(
                        conn,
                        [parse_tag(t) for t in c["tags"] if t.startswith("domain:")],
                    )
                    existing = [
                        d for d in get_direction_decisions(conn, domain_tag_ids=domain_tag_ids)
                        if d["id"] != c["decision_id"]
                    ]
                    c["existing_direction_decisions"] = [
                        {"id": d["id"], "title": d["title"], "created_at": d["created_at"]}
                        for d in existing
                    ]
                    # domainタグが解決できないと get_direction_decisions は全domain横断で
                    # 返すため、文言も「同domain」ではなく横断であることを正確に示す
                    scope_label = (
                        "同domainに" if domain_tag_ids
                        else "全domain横断で（このdecisionにdomainタグが無いため）"
                    )
                    c["direction_note"] = (
                        f"{scope_label}有効な方向性decisionが{len(existing)}件あります。"
                        "この決定が置き換えるものは、add_decisionsのsupersedesに指定するか"
                        "（作成済みならadd_relation(relation_type='supersedes')）で置き換えの印を"
                        "張ってください。併存する場合は、併存理由をreasonに明記してください。"
                    )

            # 食い違うかもしれない作業を探し、返事の欄を置く（失敗しても決定の記録は成功のまま）
            for c, rec in zip(created, related_records_items, strict=True):
                is_human, supersedes_ids = c.pop("_human_voice"), c.pop("_supersedes")
                if is_human:
                    from src.services import repeat_question_service
                    repeat_question_service.attach_from_answer(conn, c, c["decision_id"], caller_session_id)
                if ask_relations:
                    try:
                        if near := near_decision_service.open_choices(
                            conn, c["decision_id"], c["topic_id"], embedding=rec["embedding"], human_voice=is_human,
                            writer_session_id=caller_session_id, exclude_ids=created_ids,
                            explain=not any("near_decisions" in x for x in created),
                        ):
                            c["near_decisions"] = near
                        conn.commit()
                    except Exception:  # noqa: BLE001 添え物。候補探しに失敗しても応答は返す
                        conn.rollback()
                        c.pop("near_decisions", None)
                        logger.warning("near_decision_service.open_choices failed", exc_info=True)
                if not open_warnings:
                    continue
                report: dict = {}
                try:
                    partners = warning_service.open_for_decision(
                        conn, c["decision_id"], embedding=rec["embedding"], human_voice=is_human,
                        writer_session_id=caller_session_id, supersedes=supersedes_ids, report=report,
                    )
                    conn.commit()
                except Exception:  # noqa: BLE001 添え物。相手探しに失敗しても応答は返す
                    conn.rollback()
                    logger.warning("warning_service.open_for_decision failed", exc_info=True)
                    partners, report = [], {}
                # 「相手がいなかった」と「探せなかった」を分けて返し、探し切れなかった分は次の決定の時に照らし直す
                c["conflict_check"] = conflict_recheck_service.result_of(
                    conn, c["decision_id"], partners, report, writer_session_id=caller_session_id, human_voice=is_human,
                )
                if partners:
                    # 人が置き換えた決定では書いた窓の返事は作った時点で済んでいる。済んだ返事を求めない
                    if conn.execute(
                        "SELECT 1 FROM warnings WHERE decision_id = ? AND role = 'writer' AND near_decision_id IS NULL "
                        "AND replied_at IS NULL",
                        (c["decision_id"],),
                    ).fetchone():
                        # 窓の識別が無い接続には次からの応答で届けられないので、返事待ちの文をここに置く
                        c["conflict_check"]["note"] = (
                            warning_service.unidentified_ask(conn, c["decision_id"])
                            if caller_session_id is None
                            else "応答の先頭の返事待ちを読み、reply_warning で返事を書く"
                        )
                    elif targets := warning_service.unreachable_partners(conn, c["decision_id"]):
                        # 返事待ちの文が出ないので、起こせない相手の分はここで頼む
                        c["conflict_check"]["unreachable"] = warning_service.render_unreachable(targets)

            rechecked = []
            if open_warnings and any(r["embedding"] is not None for r in related_records_items):
                try:
                    rechecked = conflict_recheck_service.run(
                        conn, exclude=[c["decision_id"] for c in created], caller_session_id=caller_session_id
                    )
                except sqlite3.Error:
                    conn.rollback()
                    logger.warning("conflict_recheck_service.run failed", exc_info=True)

            # レスポンス軽量化: embedding生成後は decision/reason/topic_id/tags/created_at を除去
            # （decision_id/precedent/precedent_warnings/propagation/
            # existing_direction_decisions/direction_note は残す）
            for c in created:
                c.pop("decision", None)
                c.pop("reason", None)
                c.pop("topic_id", None)
                c.pop("tags", None)
                c.pop("created_at", None)

            # 記録=クエリ添付: 呼び出し全体（created全件のembedding）で同topic内の
            # 類似decision上位3件を組み立てる（単位A、created各要素ではなく応答
            # トップレベルに1つ）。矛盾・重複への気づきを促す導線。
            related_decisions = search_service.build_related_records_manifest(
                trigger_tool="add_decisions",
                created_items=related_records_items,
                entity_types=["decision"],
                caller_session_id=caller_session_id,
            )
        else:
            related_decisions, rechecked = [], []

        response: dict[str, Any] = {"created": created, "errors": errors, "related_decisions": related_decisions}
        if rechecked:
            response["rechecked_conflicts"] = rechecked
        if unknown := unknown_key_warnings(items, _ITEM_KEYS):
            response["warnings"] = unknown
        if request := done_check_service.reflect_request(without_reflect):
            response["reflect_request"] = request

        # 別のセッションで答えが出たaskを開いたまま残さないよう、書いた決定が答えになっていそうな
        # 回答待ちのaskを添える（resolvesで同じ書き込みで閉じたaskはもうopenでないので出ない）。失敗しても書き込みは済んでいる
        if created:
            try:
                settles = _open_asks_this_may_answer(conn, [c["decision_id"] for c in created])
            except Exception:  # noqa: BLE001 添え物。照合に失敗しても応答は返す
                # 失敗が続いても気づけるよう、握りつぶさずに残す
                logger.warning("open_asks_this_may_answer failed", exc_info=True)
                settles = []
            if settles:
                response["open_asks_this_may_answer"] = settles
                response["open_asks_this_may_answer_hint"] = wait_evidence_service.SETTLES_HINT

        if propagation_failures:
            response["propagation_failed"] = propagation_failures

        if habit_propagated:
            from src.services import habit_projection
            habit_projection.export_and_annotate(response)

        return response

    except Exception as e:
        conn.rollback()
        return {
            "error": {
                "code": "DATABASE_ERROR",
                "message": str(e),
            }
        }
    finally:
        conn.close()


def _build_decision_item(
    dec: dict,
    tags_map: dict[int, list[str]],
    supersede_map: dict[int, dict],
    destabilization_map: dict[int, dict] | None = None,
) -> dict:
    """SELECT * FROM decisions の 1 行から返却用の decision item を組み立てる。

    is_superseded / is_retracted / supersede_chain をここで付与する。詳細:
    - is_retracted は decisions.retracted_at の NOT NULL 判定
    - is_superseded / supersede_chain は supersede_service.compute_supersede_info_batch の結果
    - retracted_at 生値は従来通り retracted 済みのときのみ含める (retract 時刻が呼出側で必要)

    reason に `docs/precedent-format.md` の定型節（却下案:/適用条件:/適用外:/検証:/
    隣接確認:）があれば precedent（コンパクト形）を付与する。節が無い decision には
    キーを付けない（legacy 本文と規約準拠本文を区別できるようにする）。

    destabilization_map に対象 decision の id が含まれる場合のみ destabilization キーを
    付与する（未resolveな destabilizes エッジが1本も無い decision にはキー自体を付けない）。
    省略時（precedent_cluster_service 等、destabilization 非対応の呼出元）は付与しない。
    """
    display_title = dec.get("title") or truncate_keeping_cites(dec["decision"] or "", 50)
    supersede_info = supersede_map.get(
        dec["id"], {"is_superseded": False, "supersede_chain": [dec["id"]]}
    )
    item = {
        "id": dec["id"],
        "title": display_title,
        "decision": dec["decision"],
        "reason": dec["reason"],
        "tags": tags_map.get(dec["id"], []),
        "created_at": dec["created_at"],
        "is_superseded": supersede_info["is_superseded"],
        "is_retracted": bool(dec.get("retracted_at")),
        "supersede_chain": supersede_info["supersede_chain"],
    }
    if dec.get("retracted_at"):
        item["retracted_at"] = dec["retracted_at"]
    destab_info = (destabilization_map or {}).get(dec["id"])
    if destab_info is not None:
        item["destabilization"] = destab_info
    attach_precedent(item, dec.get("reason"))
    # 読み出し時にも書き込み時と同じnudgeを再現する（tags_mapは実効タグ=topic継承込み）。
    _apply_adjacent_check_warning(item, item["tags"])
    strip_entity_id_inplace(item)
    return item


def _count_decisions_for_topics(
    conn: sqlite3.Connection,
    topic_ids: list[int],
    decision_retract_filter: str,
    id_bound: tuple[str, int] | None = None,
) -> int:
    """topic_ids にbelongs_toするdecision件数（DISTINCTで重複除外）を返す。

    id_bound=None なら topic 全体の総件数（start_id/limit の影響を受けない）。
    id_bound=(op, value) を渡すと `d.id op value` の範囲制約を追加する（op は内部
    生成の ">=" / "<=" リテラルのみ）。ページの残件数算出に使う。
    """
    return count_entities_for_topics(
        conn, "decisions", "d", "decision", topic_ids, decision_retract_filter, id_bound
    )


def _tag_filter_sql(tag_ids: list[int]) -> str:
    """tag_ids を全部持つ decision に絞る条件句。タグは所属 topic から継承したものも数える。

    呼び出し側のパラメータの並びを変えずに済むよう、id は int() を通して直に埋める（整数以外は例外になる）。
    """
    ids = ",".join(str(int(t)) for t in tag_ids)
    # topic_tags（指定タグの索引）を外側に固定する。普通の JOIN だと、統計の無い DB で
    # relations の belongs_to を全走査する順になる
    return f""" AND d.id IN (
        SELECT decision_id FROM (
            SELECT br.source_id AS decision_id, tt.tag_id FROM topic_tags tt
            CROSS JOIN relations br ON br.target_type = 'topic' AND br.target_id = tt.topic_id
                                   AND br.source_type = 'decision' AND br.relation_type = 'belongs_to'
            WHERE tt.tag_id IN ({ids})
            UNION
            SELECT decision_id, tag_id FROM decision_tags WHERE tag_id IN ({ids})
        ) GROUP BY decision_id HAVING COUNT(DISTINCT tag_id) = {len(tag_ids)}
    )"""


def get_decisions(
    entity_type: str | None = None,
    entity_id: int | None = None,
    start_id: int | None = None,
    limit: int = 30,
    include_retracted: bool = False,
    tags: list[str] | None = None,
) -> dict:
    """
    指定エンティティに関連する決定事項、または指定タグを持つ決定事項を取得する。

    Args:
        entity_type: エンティティタイプ（"topic" または "activity"）。entity_idと一緒に渡すか、
            どちらも省いてtagsだけを渡す
        entity_id: 対象エンティティのID
        start_id: 取得開始位置の決定事項ID（ページネーション用）
        limit: 取得件数上限（最大30件）
        tags: AND条件のタグ。所属topicから継承したタグも数える。entityと一緒に渡せば、その中を絞る

    Returns:
        決定事項一覧（各decisionにtags付き）
        tagsだけ: 全topicを横断してid順に取得
        entity_type == "topic": topic_id で直接取得
        entity_type == "activity": related topics（上限10件）経由でdecisions集約。
            related topics が10件を超える場合、古い側の topic に属する decision は
            total_count / truncated の対象外（この上限による切り捨ては可視化されない）
        total_count: 対象 topic 全体の decision 総件数（retractフィルタ適用後、limit/start_idの影響を受けない）
        truncated: この応答が limit/start_id により後続の decision を打ち切ったとき true
            （＝続きのページが存在する）。start_id 未指定時は total_count > limit と一致し、
            start_id 指定時は start_id 以降にさらに残件があるかを表す
        remaining_count: この応答より後ろに残っている件数
        topics_capped: activity指定で、つながる話題が上限を超えて古い話題を数えていないときtrue
    """
    retract_filter = "" if include_retracted else " AND retracted_at IS NULL"

    if limit < 1:
        # 負の値は min(limit, 30) を素通りして SQLite の LIMIT -1（無制限）になる
        return {"error": {"code": "INVALID_PARAMETER", "message": "limit must be >= 1"}}
    if (entity_type is None) != (entity_id is None) or (entity_type is None and tags is None):
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "entity_type と entity_id を一緒に渡すか、tags を渡す",
            }
        }
    parsed_tags = None if tags is None else validate_and_parse_tags(tags, required=True)
    if isinstance(parsed_tags, dict):
        return parsed_tags

    conn = get_connection()
    try:
        # limitを30件に制限
        limit = min(limit, 30)

        tag_filter = ""
        if parsed_tags is not None:
            tag_ids = resolve_tag_ids(conn, parsed_tags)
            if len(tag_ids) < len(parsed_tags):
                # 無いタグを含むので、全部を持つdecisionは無い
                return {"decisions": [], "total_count": 0, "truncated": False}
            # 別名と正規名を両方渡すと同じidが2回返る
            tag_filter = _tag_filter_sql(list(dict.fromkeys(tag_ids)))

        if entity_type is None or entity_id is None:
            where = f"WHERE 1=1{retract_filter.replace('retracted_at', 'd.retracted_at')}{tag_filter}"
            page = "" if start_id is None else " AND d.id >= ?"
            page_params = () if start_id is None else (start_id,)
            rows = conn.execute(
                f"SELECT d.* FROM decisions d {where}{page} ORDER BY d.id LIMIT ?", (*page_params, limit)
            ).fetchall()
            decision_ids = [row["id"] for row in rows]
            tags_map = get_effective_tags_batch_by_ids(conn, "decision", decision_ids)
            supersede_map = compute_supersede_info_batch(conn, decision_ids)
            destabilization_map = compute_destabilization_info_batch(conn, decision_ids)
            count = f"SELECT COUNT(*) AS cnt FROM decisions d {where}"
            total_count = conn.execute(count).fetchone()["cnt"]
            remaining_count = conn.execute(count + page, page_params).fetchone()["cnt"]
            return {
                "decisions": [
                    _build_decision_item(row_to_dict(row), tags_map, supersede_map, destabilization_map)
                    for row in rows
                ],
                "total_count": total_count,
                "truncated": len(rows) < remaining_count,
                "remaining_count": remaining_count - len(rows),
            }

        if entity_type == "topic":
            topic_id = entity_id

            # topic_nameを取得
            topic_row = conn.execute(
                "SELECT title FROM discussion_topics WHERE id = ?",
                (topic_id,),
            ).fetchone()
            topic_name = topic_row["title"] if topic_row else None

            if topic_name is None:
                return {
                    "topic_id": topic_id,
                    "topic_name": None,
                    "decisions": [],
                    "total_count": 0,
                    "truncated": False,
                }

            # decisions の親 topic は relations.belongs_to 経由で解決する
            decision_retract_filter = retract_filter.replace("retracted_at", "d.retracted_at") + tag_filter
            if start_id is None:
                rows = conn.execute(
                    f"""
                    SELECT d.* FROM decisions d
                    JOIN relations r ON r.source_type = 'decision' AND r.source_id = d.id
                                    AND r.target_type = 'topic' AND r.target_id = ?
                                    AND r.relation_type = 'belongs_to'
                    WHERE 1=1{decision_retract_filter}
                    ORDER BY d.created_at ASC, d.id ASC
                    LIMIT ?
                    """,
                    (topic_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT d.* FROM decisions d
                    JOIN relations r ON r.source_type = 'decision' AND r.source_id = d.id
                                    AND r.target_type = 'topic' AND r.target_id = ?
                                    AND r.relation_type = 'belongs_to'
                    WHERE d.id >= ?{decision_retract_filter}
                    ORDER BY d.created_at ASC, d.id ASC
                    LIMIT ?
                    """,
                    (topic_id, start_id, limit),
                ).fetchall()

            # バッチでタグ取得
            tags_map = get_effective_tags_batch(conn, "decision", topic_id)
            decision_ids = [row_to_dict(row)["id"] for row in rows]
            supersede_map = compute_supersede_info_batch(conn, decision_ids)
            destabilization_map = compute_destabilization_info_batch(conn, decision_ids)

            decisions = []
            for row in rows:
                dec = row_to_dict(row)
                item = _build_decision_item(dec, tags_map, supersede_map, destabilization_map)
                decisions.append(item)

            total_count = _count_decisions_for_topics(conn, [topic_id], decision_retract_filter)
            if start_id is None:
                remaining_count = total_count
            else:
                remaining_count = _count_decisions_for_topics(
                    conn, [topic_id], decision_retract_filter, id_bound=(">=", start_id)
                )

            return {
                "topic_id": topic_id,
                "topic_name": topic_name,
                "decisions": decisions,
                "total_count": total_count,
                "truncated": len(decisions) < remaining_count,
                "remaining_count": remaining_count - len(decisions),
            }

        elif entity_type == "activity":
            # activity → related topics（新しい順に上限10件）→ decisions集約
            relation_rows = conn.execute(
                "SELECT target_id FROM relations_view"
                " WHERE source_type = ? AND source_id = ? AND target_type = 'topic'"
                " ORDER BY target_id DESC LIMIT ?",
                ("activity", entity_id, _ACTIVITY_TOPICS_MAX + 1),
            ).fetchall()
            topics_capped = len(relation_rows) > _ACTIVITY_TOPICS_MAX
            topic_ids = [r["target_id"] for r in relation_rows[:_ACTIVITY_TOPICS_MAX]]

            if not topic_ids:
                return {"decisions": [], "total_count": 0, "truncated": False}

            placeholders = ",".join("?" * len(topic_ids))
            # decisions の親 topic 集約も relations.belongs_to 経由。
            # DISTINCT で複数 topic に belongs_to する decision の重複を抑制
            decision_retract_filter = retract_filter.replace("retracted_at", "d.retracted_at") + tag_filter
            if start_id is None:
                rows = conn.execute(
                    f"""
                    SELECT DISTINCT d.* FROM decisions d
                    JOIN relations r ON r.source_type = 'decision' AND r.source_id = d.id
                                    AND r.target_type = 'topic' AND r.relation_type = 'belongs_to'
                                    AND r.target_id IN ({placeholders})
                    WHERE 1=1{decision_retract_filter}
                    ORDER BY d.id DESC
                    LIMIT ?
                    """,
                    tuple(topic_ids) + (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT DISTINCT d.* FROM decisions d
                    JOIN relations r ON r.source_type = 'decision' AND r.source_id = d.id
                                    AND r.target_type = 'topic' AND r.relation_type = 'belongs_to'
                                    AND r.target_id IN ({placeholders})
                    WHERE d.id <= ?{decision_retract_filter}
                    ORDER BY d.id DESC
                    LIMIT ?
                    """,
                    tuple(topic_ids) + (start_id, limit),
                ).fetchall()

            # 全topic_idを横断してバッチでタグ取得
            decision_ids = [row_to_dict(row)["id"] for row in rows]
            tags_map = get_effective_tags_batch_by_ids(conn, "decision", decision_ids) if decision_ids else {}
            supersede_map = compute_supersede_info_batch(conn, decision_ids)
            destabilization_map = compute_destabilization_info_batch(conn, decision_ids)

            decisions = []
            for row in rows:
                dec = row_to_dict(row)
                item = _build_decision_item(dec, tags_map, supersede_map, destabilization_map)
                decisions.append(item)

            total_count = _count_decisions_for_topics(conn, topic_ids, decision_retract_filter)
            if start_id is None:
                remaining_count = total_count
            else:
                remaining_count = _count_decisions_for_topics(
                    conn, topic_ids, decision_retract_filter, id_bound=("<=", start_id)
                )

            return {
                "decisions": decisions,
                "total_count": total_count,
                "truncated": len(decisions) < remaining_count,
                "remaining_count": remaining_count - len(decisions),
                "topics_capped": topics_capped,
            }

        else:
            return {
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": f"Invalid entity_type: {entity_type}. Must be 'topic' or 'activity'",
                }
            }

    except Exception as e:
        return {
            "error": {
                "code": "DATABASE_ERROR",
                "message": str(e),
            }
        }
    finally:
        conn.close()


def _open_asks_this_may_answer(conn, decision_ids: list[int]) -> list[dict]:
    """書いた決定ごとに、答えになっていそうな回答待ちのask。[{decision_id, asks}]。"""
    found = wait_evidence_service.open_asks_answered_by(conn, [("decision", d) for d in decision_ids])
    return [
        {"decision_id": d, "asks": found[("decision", d)]}
        for d in decision_ids
        if ("decision", d) in found
    ]
