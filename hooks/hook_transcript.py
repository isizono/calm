"""hook共通: transcript解析ユーティリティ

イベント駆動アーキテクチャ用のイベント抽出と、レガシー関数
（テストからの参照のみのため残置）を含む。

イベント抽出（is_user_message / extract_events / extract_last_activity_id）は
ハーネス非依存の中間表現 TranscriptEntry を入力に取る。transcriptファイルの
読み出し・形式差の正規化はHarness実装
（ClaudeCodeHarness / CodexHarness の read_transcript_entries 系）が担い、
本モジュールは正規化済みエントリからのイベント判定だけを担当する。
"""
import json
import re
from pathlib import Path

from src.harness.interface import TranscriptEntry

# --- CALM MCPツール判定用マーカー ---
# ローカルプラグイン: mcp__plugin_calm_calm__*
# リモートMCP:       mcp__claude_ai_calm__*
# 接続経路に依存せず "calm__" の有無で判定する。
#
# 旧名 "cc-memory__" も受理する。hookは過去に記録されたtranscriptも解析対象に
# するため、改名前のツール名しか含まないtranscriptで検出が全滅しないようにする。
# 判定は先頭のマーカーから順に行い、最初に一致したものでshort_nameを切り出す。

_TOOL_NAME_MARKERS: tuple[str, ...] = ("calm__", "cc-memory__")


def _find_tool_name_marker(name: str) -> str | None:
    """ツール名に含まれるマーカーを返す。含まれなければNone。"""
    for marker in _TOOL_NAME_MARKERS:
        if marker in name:
            return marker
    return None


def _is_calm_tool(name: str) -> bool:
    """ツール名がCALMのツールかどうかを判定する。"""
    return _find_tool_name_marker(name) is not None


def _extract_short_name(name: str) -> str:
    """ツール名からshort_name（check_in, add_logs等）を取り出す。

    CALMのツール名でない場合はValueErrorを送出する。呼び出し側は
    `_is_calm_tool` で判定してから使うこと。
    """
    marker = _find_tool_name_marker(name)
    if marker is None:
        raise ValueError(f"CALMのツール名ではありません: {name!r}")
    return name.split(marker, 1)[1]

# --- 記録ツール ---

_RECORDING_TOOLS = {
    "add_decisions",
    "add_topic",
    "add_logs",
}

# --- check-in系ツール ---

_CHECKIN_TOOLS = {
    "check_in",
    "add_activity",
}

# --- 完了の合図となるツール(CALM MCPツールではない、名前をそのまま照合) ---

_COMPLETION_SIGNAL_TOOLS = {
    "SendMessage",
}


# ===================================================================
# イベント駆動アーキテクチャ: イベント抽出
# ===================================================================


def is_user_message(entry: TranscriptEntry) -> bool:
    """エントリがUser Message（ターン境界）かどうかを判定する。

    User Message = ユーザーが実際に送信したuserエントリ。
    tool_resultを含むuserエントリ・機械注入エントリ（is_meta）は除外する。
    content空（元エントリにcontentが無い等）はUser Message扱いしない。
    string形式のsystem-reminderの誤判定は許容（発生率0.02%）。
    """
    if entry.kind != "user" or entry.is_meta:
        return False
    if not entry.content:
        return False
    return not any(block.get("type") == "tool_result" for block in entry.content)


# ファイルを書き換えるツール（apply_patchはCodex）。結果がエラー（拒否を含む）のものはイベントにしない
_FILE_WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch"})

# Bashのうち、既にあるファイルをその場で書き換える書き方。リダイレクトとteeは、
# 一時ファイルやログへの出力と見分けられないので含めない
_BASH_WRITE_RE = re.compile(
    r"""\bsed\s+(?:-\w+\s+)*-i|\bperl\s+-\w*i|\bgit\s+apply\b|\.write_text\(|\bopen\([^)\n]*,\s*(?:mode=)?['"][wa]"""
)


def _is_file_write(block: dict) -> bool:
    """作業の成果物になるファイルを書き換える呼び出しか。"""
    if block.get("name") == "Bash":
        tool_input = block.get("input")
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        return isinstance(command, str) and _BASH_WRITE_RE.search(command) is not None
    return block.get("name") in _FILE_WRITE_TOOLS and not _is_claude_dir_write(block)


def is_file_write(tool_name: object, tool_input: object) -> bool:
    """hook入力の道具の名前と引数が、作業の成果物になるファイルを書き換える呼び出しか。"""
    return _is_file_write({"name": tool_name, "input": tool_input})


def _is_claude_dir_write(block: dict) -> bool:
    """書き込み先が`.claude`ディレクトリの下（auto-memory・計画・設定）か。

    これらは作業の成果物ではないので、file_writeに数えない。`.claude/worktrees`の下は
    リポジトリの作業ツリーなので、作業の成果物として数える。複数のファイルを一度に
    書き換えるもの（apply_patchの`file_paths`）は、全部がこの下にあるときだけ数えない。
    """
    tool_input = block.get("input")
    if not isinstance(tool_input, dict):
        return False
    paths = tool_input.get("file_paths")
    if isinstance(paths, list) and paths:
        return all(_is_under_claude_dir(path) for path in paths)
    return _is_under_claude_dir(tool_input.get("file_path") or tool_input.get("notebook_path"))


def _is_under_claude_dir(path: object) -> bool:
    if not isinstance(path, str):
        return False
    parts = re.split(r"[/\\]", path)
    return any(p == ".claude" and parts[i + 1:i + 2] != ["worktrees"] for i, p in enumerate(parts))


def extract_events(
    entries: list[TranscriptEntry], current_turn: int
) -> tuple[list[dict], int]:
    """transcriptエントリ群からイベントを抽出する。

    次の型のイベントを抽出:
    - tool: calmツール呼び出し（assistantのtool_useブロック）。check_in・
      add_activityは、同じ範囲にある対応するtool_resultがエラーなら除く
    - file_write: Edit/Write/MultiEdit/NotebookEdit/apply_patchと、Bashでのその場の書き換え。
      対応するtool_resultがエラーなら除く
    - skill: スキル開始検出（User Messageの<command-name>タグ）

    Args:
        entries: 正規化済みエントリ（Harness.read_transcript_entries系の戻り値）
        current_turn: 現在のturn番号

    Returns:
        (抽出されたイベントのリスト, 更新後のturn番号)
    """
    events: list[dict] = []
    # check-in系とファイル書き換えの呼び出しは、対応するtool_resultがエラーならイベントにしない
    # （失敗したcheck_inをcheck-in済みと数えると、Stopが生存印を打ち直す）
    events_by_use_id: dict[str, dict] = {}

    for entry in entries:
        # Turn境界検出: User Message到着で新turnが始まる
        if is_user_message(entry):
            current_turn += 1
            # skillイベント: User Messageに<command-name>が含まれる場合
            text = _extract_user_content_text(entry)
            match = re.search(r"<command-name>/?(.*?)</command-name>", text)
            if match:
                events.append({
                    "e": "skill",
                    "name": match.group(1).strip(),
                    "turn": current_turn,
                })
            continue

        # assistantエントリからtoolイベントを抽出
        if entry.kind == "assistant":
            for block in entry.content:
                block_type = block.get("type")

                if block_type == "tool_use":
                    name = block.get("name", "")
                    if _is_calm_tool(name):
                        short_name = _extract_short_name(name)
                        event: dict = {
                            "e": "tool",
                            "name": short_name,
                            "turn": current_turn,
                        }
                        if short_name in _CHECKIN_TOOLS:
                            # check_inは入力から、add_activityは対応するtool_resultから
                            # （_drop_failed_eventsで）activity_idを載せる
                            if short_name == "check_in":
                                aid = block.get("input", {}).get("activity_id")
                                if aid is not None:
                                    try:
                                        event["activity_id"] = int(aid)
                                    except (ValueError, TypeError):
                                        pass
                            elif not _add_activity_checks_in(block):
                                # check_in=Falseで作っただけ（子を積む等）。check-in先は変わらない
                                event["no_check_in"] = True
                            ts = entry.raw.get("timestamp") if isinstance(entry.raw, dict) else None
                            if isinstance(ts, str) and ts:
                                event["ts"] = ts
                        elif short_name == "add_decisions":
                            items = block.get("input", {}).get("items", [])
                            topic_ids: list[int] = []
                            if isinstance(items, list):
                                for item in items:
                                    if not isinstance(item, dict):
                                        continue
                                    tid = item.get("topic_id")
                                    if tid is None:
                                        continue
                                    try:
                                        topic_ids.append(int(tid))
                                    except (ValueError, TypeError):
                                        pass
                            if topic_ids:
                                event["topic_ids"] = topic_ids
                        elif short_name == "update_goal":
                            changes = block.get("input", {}).get("changes", [])
                            if isinstance(changes, list) and any(
                                isinstance(c, dict) and c.get("op") == "set" and c.get("state") == "satisfied"
                                for c in changes
                            ):
                                event["satisfied"] = True
                        events.append(event)
                        use_id = block.get("id")
                        if short_name in _CHECKIN_TOOLS and use_id:
                            events_by_use_id[use_id] = event
                    elif _is_file_write(block):
                        write_event = {"e": "file_write", "turn": current_turn}
                        events.append(write_event)
                        if block.get("id"):
                            events_by_use_id[block["id"]] = write_event
                    elif name in _COMPLETION_SIGNAL_TOOLS:
                        events.append({
                            "e": "tool",
                            "name": name,
                            "turn": current_turn,
                        })

        # Codexは呼び出しと結果が同じエントリに載るので、呼び出しを拾った後に見る
        _drop_failed_events(entry, events, events_by_use_id)

    return events, current_turn


def _drop_failed_events(
    entry: TranscriptEntry, events: list[dict], events_by_use_id: dict[str, dict]
) -> None:
    """entry内のtool_resultのうち、check-in系・ファイル書き換えの呼び出しが
    失敗したもののイベントをeventsから取り除く。成功したadd_activityのイベントには、
    結果から読めたactivity_idを載せる。

    tool_resultはClaude Codeではuserエントリ、Codexではtool_useと同じ
    assistantエントリに載るため、エントリの種別を問わず見る。
    """
    for block in entry.content:
        if block.get("type") != "tool_result":
            continue
        use_id = block.get("tool_use_id")
        if not isinstance(use_id, str):
            continue
        event = events_by_use_id.pop(use_id, None)
        if event is None:
            continue
        if _is_failed_checkin_result(block):
            for idx, existing in enumerate(events):
                if existing is event:
                    del events[idx]
                    break
            continue
        if event.get("name") == "add_activity" and not event.get("no_check_in"):
            aid = _parse_activity_id_from_result(block.get("content", ""))
            if aid is not None:
                event["activity_id"] = aid


def _add_activity_checks_in(block: dict) -> bool:
    """add_activityのtool_useが作成と同時にcheck_inするか（check_inの既定はTrue）。"""
    tool_input = block.get("input")
    return not (isinstance(tool_input, dict) and tool_input.get("check_in") is False)


def _is_failed_checkin_result(block: dict) -> bool:
    """check_in/add_activityのtool_resultが失敗を表すかを判定する。

    is_errorが立っているか、応答のJSONに"error"キーがあるか、
    add_activityの中のcheck_in_resultに"error"キーがあれば失敗とみなす。
    中身を読めない結果は失敗とみなさない（従来どおりcheck-in済みと数える）。
    """
    if block.get("is_error") is True:
        return True
    content = block.get("content", "")
    texts: list[str] = []
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        texts.extend(
            item.get("text", "") for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        )
    for text in texts:
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        if "error" in data:
            return True
        nested = data.get("check_in_result")
        if isinstance(nested, dict) and "error" in nested:
            return True
    return False


# ===================================================================
# 共通ユーティリティ（イベント駆動でも使用）
# ===================================================================


def _extract_user_content_text(entry: TranscriptEntry) -> str:
    """userエントリのtext blockを連結した文字列を返す。"""
    return " ".join(b.get("text", "") for b in entry.content)


# ===================================================================
# レガシー関数（テストからの参照のみのため残置）
# ===================================================================


_CONTEXT_RETRIEVAL_SHORT_NAMES = {
    "search", "get_topics", "get_decisions",
    "get_logs", "get_activities", "get_by_ids",
}


def _has_tool_calls(entries: list[dict], short_names: set[str]) -> bool:
    """entriesに指定short_nameのcalmツール呼び出しがあるかチェック。"""
    for entry in entries:
        message = entry.get("message", {})
        content = message.get("content", [])

        if isinstance(content, str):
            continue

        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "tool_use":
                continue
            name = block.get("name", "")
            if _is_calm_tool(name) and _extract_short_name(name) in short_names:
                return True

    return False


def has_recent_recording(entries: list[dict]) -> bool:
    """entriesにadd_decisions/add_topic/add_logsのツール呼び出しがあるかチェック。"""
    return _has_tool_calls(entries, _RECORDING_TOOLS)


def has_activity_checkin_calls(entries: list[dict]) -> bool:
    """entriesにcheck_in/add_activityのツール呼び出しがあるかチェック。"""
    return _has_tool_calls(entries, _CHECKIN_TOOLS)


def extract_checkin_activity_id(entries: list[dict]) -> int | None:
    """transcriptからcheck_inのtool_use入力を逆順走査し、最後のactivity_idを返す"""
    for entry in reversed(entries):
        message = entry.get("message", {})
        content = message.get("content", [])

        if isinstance(content, str):
            continue

        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "tool_use":
                continue
            name = block.get("name", "")
            if _is_calm_tool(name) and _extract_short_name(name) == "check_in":
                tool_input = block.get("input", {})
                aid = tool_input.get("activity_id")
                if aid is not None:
                    return int(aid)

    return None


def extract_last_activity_id(entries: list[TranscriptEntry]) -> int | None:
    """正規化済みエントリ群からcheck_in/add_activityのactivity_idを取得する。

    check_in: tool_useのinput.activity_idから取得
    add_activity: tool_use_idを記録し、対応するtool_resultのactivity_idから取得
    順序通りに走査し、最後に見つかったactivity_idを返す。結果がエラーだった
    check_in・add_activity（中のcheck_inの失敗を含む）は数えない。
    """
    last_activity_id = None
    add_activity_use_ids: set[str] = set()
    # check_inのtool_use_id -> (そのactivity_id, 呼び出し前のlast_activity_id)
    checkin_use_ids: dict[str, tuple[int, int | None]] = {}

    for entry in entries:
        for block in entry.content:
            block_type = block.get("type")

            if block_type == "tool_use":
                name = block.get("name", "")
                if not _is_calm_tool(name):
                    continue
                short = _extract_short_name(name)
                if short == "check_in":
                    aid = block.get("input", {}).get("activity_id")
                    if aid is not None:
                        try:
                            aid_int = int(aid)
                        except (ValueError, TypeError):
                            continue
                        use_id = block.get("id")
                        if use_id:
                            checkin_use_ids[use_id] = (aid_int, last_activity_id)
                        last_activity_id = aid_int
                elif short == "add_activity" and _add_activity_checks_in(block):
                    use_id = block.get("id")
                    if use_id:
                        add_activity_use_ids.add(use_id)

            elif block_type == "tool_result":
                use_id = block.get("tool_use_id")
                if use_id in checkin_use_ids:
                    aid_int, previous = checkin_use_ids.pop(use_id)
                    # 失敗したcheck_inは数えず、その前の値に戻す
                    if _is_failed_checkin_result(block) and last_activity_id == aid_int:
                        last_activity_id = previous
                    continue
                if use_id not in add_activity_use_ids:
                    continue
                if _is_failed_checkin_result(block):
                    continue
                result_content = block.get("content", "")
                aid = _parse_activity_id_from_result(result_content)
                if aid is not None:
                    last_activity_id = aid

    return last_activity_id


def _parse_activity_id_from_result(result_content) -> int | None:
    """tool_resultのcontentからactivity_idをパースする。"""
    if isinstance(result_content, str):
        return _try_parse_activity_id(result_content)
    if isinstance(result_content, list):
        for item in result_content:
            if isinstance(item, dict) and item.get("type") == "text":
                aid = _try_parse_activity_id(item.get("text", ""))
                if aid is not None:
                    return aid
    return None


def _try_parse_activity_id(text: str) -> int | None:
    """JSON文字列からactivity_idを抽出する"""
    try:
        data = json.loads(text)
        aid = data.get("activity_id")
        if aid is not None:
            return int(aid)
    except (json.JSONDecodeError, ValueError, TypeError):
        pass
    return None


def extract_ask_registrations(
    entries: list[TranscriptEntry],
) -> tuple[list[int], list[int]]:
    """add_askと通知解除（resolve_ask(action="unsubscribe")、旧unsubscribe_ask）の
    呼び出しをtranscriptエントリ群から抽出する。

    add_askはtool_use入力にask_idを含まない（レスポンスの"id"が正）ため、
    add_activityと同じ二段パターン（tool_use_idでtool_use/tool_resultを
    対応付ける、extract_last_activity_id参照）でask_idを取り出す。
    unsubscribe_askはask_idがtool_use入力に直接含まれるが、呼び出しが成立
    したことと、対応するtool_resultが成功を返したことは別なので、add_ask側と
    対称に、tool_use_idでtool_resultと突き合わせてから採否を決める
    （成功時のみ{"notify_wanted": false}を含む。"error"キーを含む場合や
    notify_wantedがfalseで返らない場合は追加しない）。

    このask_id一覧は、そのセッション自身がadd_ask/unsubscribe_askを呼んだ
    という事実だけから導かれる（呼び出し元のHookStateへの反映もsession_id起点で
    行われる）。他セッションとの同一性推定（identity解決）は一切行わない。

    Returns:
        (registered_ask_ids, unsubscribed_ask_ids)。出現順、重複を含みうる
        （呼び出し側の追跡state反映は冪等な集合操作を想定する）
    """
    registered: list[int] = []
    unsubscribed: list[int] = []
    add_ask_use_ids: set[str] = set()
    unsubscribe_pending: dict[str, int] = {}

    for entry in entries:
        for block in entry.content:
            block_type = block.get("type")

            if block_type == "tool_use":
                name = block.get("name", "")
                if not _is_calm_tool(name):
                    continue
                short = _extract_short_name(name)
                if short == "add_ask":
                    use_id = block.get("id")
                    if use_id:
                        add_ask_use_ids.add(use_id)
                elif _is_unsubscribe_call(short, block.get("input", {})):
                    use_id = block.get("id")
                    aid = block.get("input", {}).get("ask_id")
                    if use_id and aid is not None:
                        try:
                            unsubscribe_pending[use_id] = int(aid)
                        except (ValueError, TypeError):
                            pass

            elif block_type == "tool_result":
                use_id = block.get("tool_use_id")
                if use_id in add_ask_use_ids:
                    aid = _parse_ask_id_from_result(block.get("content", ""))
                    if aid is not None:
                        registered.append(aid)
                elif use_id in unsubscribe_pending:
                    if _is_unsubscribe_success(block.get("content", "")):
                        unsubscribed.append(unsubscribe_pending[use_id])

    return registered, unsubscribed


def _is_unsubscribe_call(short: str, tool_input: object) -> bool:
    """通知解除の呼び出しかを判定する。

    現行はresolve_ask(action="unsubscribe")。統合前の旧ツールunsubscribe_askも
    過去のtranscriptに残るため引き続き認識する。
    """
    if short == "unsubscribe_ask":
        return True
    return (
        short == "resolve_ask"
        and isinstance(tool_input, dict)
        and tool_input.get("action") == "unsubscribe"
    )


def _parse_ask_id_from_result(result_content) -> int | None:
    """add_askのtool_resultのcontentからask_id（"id"）をパースする。"""
    if isinstance(result_content, str):
        return _try_parse_ask_id(result_content)
    if isinstance(result_content, list):
        for item in result_content:
            if isinstance(item, dict) and item.get("type") == "text":
                aid = _try_parse_ask_id(item.get("text", ""))
                if aid is not None:
                    return aid
    return None


def _try_parse_ask_id(text: str) -> int | None:
    """JSON文字列からadd_askレスポンスの"id"を抽出する"""
    try:
        data = json.loads(text)
        aid = data.get("id")
        if aid is not None:
            return int(aid)
    except (json.JSONDecodeError, ValueError, TypeError):
        pass
    return None


def _is_unsubscribe_success(result_content) -> bool:
    """unsubscribe_askのtool_resultが成功応答かどうかを判定する。

    成功応答は{"id": ..., "notify_wanted": false}、失敗応答は"error"キーを
    含む（unsubscribe_ask_with_conn参照）。"error"を含まず、かつ
    notify_wantedがfalseで返っている場合のみ成功とみなす。
    """
    if isinstance(result_content, str):
        return _try_parse_unsubscribe_success(result_content)
    if isinstance(result_content, list):
        for item in result_content:
            if isinstance(item, dict) and item.get("type") == "text":
                if _try_parse_unsubscribe_success(item.get("text", "")):
                    return True
    return False


def _try_parse_unsubscribe_success(text: str) -> bool:
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError, TypeError):
        return False
    if not isinstance(data, dict) or "error" in data:
        return False
    return data.get("notify_wanted") is False


def has_context_retrieval_calls(entries: list[dict]) -> bool:
    """entriesにget系APIの呼び出しがあるかチェック。"""
    return _has_tool_calls(entries, _CONTEXT_RETRIEVAL_SHORT_NAMES)


def has_decision_without_activity(entries: list[dict]) -> bool:
    """entriesにadd_decisionがあり、かつcheck_in/add_activityがない場合True。"""
    has_decision = _has_tool_calls(entries, {"add_decisions"})
    if not has_decision:
        return False
    has_activity = _has_tool_calls(entries, _CHECKIN_TOOLS)
    return not has_activity


def get_transcript_info(transcript_path: str) -> tuple[list[dict], bool]:
    """transcript全行を1パスで読み、(assistant_entries, has_skill_command)を返す。

    has_skill_commandは直近のuserエントリに<command-name>が含まれるかを示す。
    """
    path = Path(transcript_path).expanduser()
    if not path.exists():
        return [], False

    entries: list[dict] = []
    last_user_has_command = False

    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    entry_type = entry.get("type", "")
                    if entry_type == "assistant":
                        entries.append(entry)
                    elif entry_type in ("user", "human"):
                        content = entry.get("message", {}).get("content", "")
                        if isinstance(content, list) and content and isinstance(content[0], dict) and content[0].get("type") == "tool_result":
                            continue
                        if isinstance(content, str):
                            text = content
                        elif isinstance(content, list):
                            text = " ".join(
                                b.get("text", "") if isinstance(b, dict) else str(b)
                                for b in content
                            )
                        else:
                            text = ""
                        last_user_has_command = "<command-name>" in text
                except json.JSONDecodeError:
                    continue
    except Exception:
        return [], False

    return entries, last_user_has_command
