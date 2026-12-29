"""feedback_entries.condition_json の正規化・検証・評価。

spec = {"tool": str|null, "all": [{"field": str, "op": "regex"|"len_gt", "value": ...}, ...]}
（all は0〜3要素）。tool はツール名全体への正規表現（re.fullmatch。記号を含まない名前は
そのまま完全一致になる）。フィールドの予約名・ドットパス解決・文字列化規則の実行時
アルゴリズムはこのモジュールが実装の真実源であり、他に仕様書は無い。

timing='pre_tool'・'tool_fail' の field には、tool_inputのドットパスのほかに予約名が使える。
- "$cwd": hook入力のcwdそのもの
- "$repo": コマンドが動く場所（先頭の `cd X` があればX、無ければcwd）のgitリモート
  originを "owner/name" にしたもの
どちらも解決できなければ「不一致」。

標準ライブラリだけで書く（hookからも呼ばれるため、numpy・yoyo等を引き込む
importは避ける）。
"""
from __future__ import annotations

import functools
import json
import os
import re
import subprocess

MAX_CLAUSES = 3
MAX_REGEX_VALUE_LEN = 200
MAX_EVAL_TEXT_LEN = 20_000

_VALID_OPS = ("regex", "len_gt")
_VALID_TIMINGS = ("utterance", "tool_fail", "pre_tool", "output")
_RESERVED_FIELDS = ("$cwd", "$repo")
GIT_TIMEOUT_SEC = 2

_LEADING_CD_RE = re.compile(r"\s*cd(?![^\s;&|])[ \t]*")
_CD_TARGET_RE = re.compile(r"""("[^"]*"|'[^']*'|[^\s;&|<>"'\\]+)[ \t]*(?=&&|\|\||;|\n|\Z)""")

# entryの行を`e`として持つクエリからの相関サブクエリとして書く
# （呼び出し側は必ず `FROM feedback_entries e` で問い合わせること）。
# 「最後のnoteより後のstumble件数」を1回のSELECTで数える。
PENDING_STUMBLES_SQL = (
    "(SELECT COUNT(*) FROM feedback_notes n"
    " WHERE n.entry_id = e.id AND n.kind = 'stumble'"
    " AND n.id > COALESCE((SELECT MAX(m.id) FROM feedback_notes m"
    " WHERE m.entry_id = e.id AND m.kind = 'note'), 0))"
)

REVIEW_EVERY = 10
PROMOTE_AT = 1
# 押し切り率の見直し: この回数以上配達して、半分を超えて押し切られていたら知らせる
OVERRIDE_REVIEW_MIN_DELIVERIES = 10

_REVIEW_HINT = (
    "  見直し時期: 場面に合わなければwrite_feedback_entryで条件を直すか消す"
    "(read_markはget_feedback_entriesで取る)"
)


def override_rate_high(delivered_count: int, overridden_count: int) -> bool:
    """OVERRIDE_REVIEW_MIN_DELIVERIES回以上配達し、その半分を超えて押し切られているか。"""
    return delivered_count >= OVERRIDE_REVIEW_MIN_DELIVERIES and overridden_count * 2 > delivered_count


def maintenance_hint(delivered_n: int, pending_stumbles: int, overridden_count: int | None = None) -> str:
    """配達文に添える手入れの行を返す。

    delivered_n: 今回の配達が何回目か（= delivered_count + 1）。配達でない呼び出しは0。
    pending_stumbles: 最後のnoteより後のstumble件数。
    overridden_count: blockの配達のときだけ渡す押し切り回数。これまでの配達
            （delivered_n - 1回）の半分を超えていれば押し切りの行を足す。
    戻り値: 見直しの行 → 押し切りの行 → 格上げの行の順に"\\n"で連結。先頭と末尾に
            改行は付けない。どれも無ければ""。
    """
    lines = []
    if delivered_n > 0 and delivered_n % REVIEW_EVERY == 0:
        lines.append(_REVIEW_HINT)
    if overridden_count is not None and override_rate_high(delivered_n - 1, overridden_count):
        lines.append(
            f"  押し切り{overridden_count}/{delivered_n - 1}回: 止める場面が広すぎないか見直し、"
            "結果をnoteに残す(blockを外す・弱める変更は人に聞く)"
        )
    if pending_stumbles >= PROMOTE_AT:
        lines.append(
            f"  未処理の躓き{pending_stumbles}件: "
            "条件修正・block化・rules/habits格上げを検討し、結果をnoteに残す(blockを外す・弱める変更だけは人に聞く)"
        )
    return "\n".join(lines)


class ConditionError(ValueError):
    """condition_jsonの形式・内容が不正なときに送出する。"""


def parse_condition(condition) -> dict:
    """dictまたはJSON文字列を受け取り、dictを返す。JSON構文エラーはConditionErrorにする。"""
    if isinstance(condition, str):
        try:
            condition = json.loads(condition)
        except json.JSONDecodeError as e:
            raise ConditionError(f"condition のJSONが不正: {e}") from e
    if not isinstance(condition, dict):
        raise ConditionError("condition はオブジェクトである必要がある")
    return condition


def validate_condition(condition: dict, *, strength: str, timing: str) -> dict:
    """condition_jsonの形状 + strength/timingごとの制約を検査し、正規化した形を返す。

    不正な場合は ConditionError を送出する。戻り値は {"tool": str|None, "all": [...]}
    のみのキーに揃えた辞書（そのまま json.dumps して condition_json に保存できる）。
    """
    if timing not in _VALID_TIMINGS:
        raise ConditionError(f"未知のtiming: {timing}")
    extra_keys = set(condition) - {"tool", "all"}
    if extra_keys:
        raise ConditionError(f"condition に不明なキー: {sorted(extra_keys)}")

    tool = condition.get("tool")
    if tool is not None:
        if not isinstance(tool, str) or not tool.strip():
            raise ConditionError("tool は非空文字列またはnull")
        tool = tool.strip()
        if len(tool) > MAX_REGEX_VALUE_LEN:
            raise ConditionError(f"tool は{MAX_REGEX_VALUE_LEN}字まで")
        try:
            re.compile(tool)
        except re.error as e:
            raise ConditionError(f"tool の正規表現が不正: {e}") from e
    if timing in ("utterance", "output") and tool is not None:
        raise ConditionError(f"timing='{timing}' の tool は null 固定")

    raw_clauses = condition.get("all", [])
    if not isinstance(raw_clauses, list) or len(raw_clauses) > MAX_CLAUSES:
        raise ConditionError(f"all は最大{MAX_CLAUSES}要素の配列")

    clauses: list[dict] = []
    for c in raw_clauses:
        if not isinstance(c, dict) or set(c) != {"field", "op", "value"}:
            raise ConditionError("all の各要素は field/op/value の3キーのみを持つオブジェクト")
        field, op, value = c["field"], c["op"], c["value"]
        if not isinstance(field, str) or not field.strip():
            raise ConditionError("field は非空文字列")
        if timing == "utterance" and field != "prompt":
            raise ConditionError("timing='utterance' の field は 'prompt' 固定")
        if timing == "output" and field != "text":
            raise ConditionError("timing='output' の field は 'text' 固定")
        if field.startswith("$") and field not in _RESERVED_FIELDS:
            raise ConditionError(f"'$' で始まる field は {_RESERVED_FIELDS} のいずれか")
        if op not in _VALID_OPS:
            raise ConditionError(f"op は {_VALID_OPS} のいずれか")
        if op == "regex":
            if not isinstance(value, str) or len(value) > MAX_REGEX_VALUE_LEN:
                raise ConditionError(f"regexのvalueは{MAX_REGEX_VALUE_LEN}字までの文字列")
            try:
                re.compile(value)
            except re.error as e:
                raise ConditionError(f"regexが不正: {e}") from e
        else:  # len_gt
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConditionError("len_gtのvalueは数値")
        clauses.append({"field": field, "op": op, "value": value})

    if strength == "block" and not clauses and (tool is None or _matches_any_tool(tool)):
        raise ConditionError(
            "strength='block' で tool=null(またはどのツールにも当たる正規表現) かつ all=[] は書き込めない"
            "（無条件で全ツール呼び出しを止められてしまうため）"
        )

    return {"tool": tool, "all": clauses}


# どのツールにも当たる tool の正規表現（".*" 等）を見分けるための、互いに無関係な名前
_ANY_TOOL_PROBES = ("Bash", "Read", "Edit", "mcp__calm__search", "zz")


def _matches_any_tool(tool: str) -> bool:
    return all(tool_matches(tool, probe) for probe in _ANY_TOOL_PROBES)


def tool_matches(tool: str, tool_name: str | None) -> bool:
    """condition の tool（ツール名全体への正規表現）が tool_name に当たるか。

    保存済みの tool が正規表現として読めない場合（正規表現を検査する前に書かれた
    エントリ）は、文字どおりの一致で比べる。
    """
    if not isinstance(tool_name, str):
        return False
    try:
        return re.fullmatch(tool, tool_name) is not None
    except re.error:
        return tool == tool_name


# 実行直前・ツール失敗で、tool_input に無くフィールドとして決して解決されない名前。
# hook が受け取るのは tool_input と（ツール失敗なら）エラー本文だけで、出力は受け取らない。
_NEVER_INPUT_FIELDS = frozenset({
    "output", "stdout", "stderr", "tool_output", "tool_response", "tool_error",
    "response", "result", "exit_code", "returncode",
})

# 組み込みツールの tool_input の最上位キー。tool がこのどれかを名指ししているときだけ照らす。
_KNOWN_TOOL_INPUT_KEYS: dict[str, frozenset[str]] = {
    "Bash": frozenset({"command", "description", "timeout", "run_in_background", "dangerouslyDisableSandbox"}),
    "Read": frozenset({"file_path", "offset", "limit", "pages"}),
    "Write": frozenset({"file_path", "content"}),
    "Edit": frozenset({"file_path", "old_string", "new_string", "replace_all"}),
    "Glob": frozenset({"pattern", "path"}),
}


def unresolvable_field_warnings(condition: dict, *, timing: str) -> list[str]:
    """正規化済みconditionのうち、実行時に決して値が入らないfieldを指す節の警告文を返す。

    書き込みを拒否はしない（tool_input の形はツールごとに違い、網羅して判定できない
    ため）。分かる範囲だけ知らせる: 出力側の名前（output・stdout 等）、実行直前の
    'error'、組み込みツールを名指ししたときの tool_input に無いキー。
    """
    if timing not in ("pre_tool", "tool_fail"):
        return []
    tool = condition.get("tool")
    known_keys = _KNOWN_TOOL_INPUT_KEYS.get(tool) if isinstance(tool, str) else None
    warnings = []
    for clause in condition.get("all", []):
        field = clause["field"]
        if field in _RESERVED_FIELDS or (timing == "tool_fail" and field == "error"):
            continue
        head = field.split(".", 1)[0]
        if timing == "pre_tool" and field == "error":
            reason = "実行直前にはエラー本文が無い"
        elif head in _NEVER_INPUT_FIELDS:
            reason = "hookはツールの出力を受け取らない(ツール失敗のエラー本文は'error')"
        elif known_keys is not None and head not in known_keys:
            reason = f"{tool}のtool_inputに'{head}'は無い(あるのは{', '.join(sorted(known_keys))})"
        else:
            continue
        warnings.append(f"field '{field}' は{timing}で値が入らず、この条件は当たらない: {reason}")
    return warnings


def _resolve_dot_path(data, path: str) -> str | None:
    """dictキーのみを辿ってpathを解決し、文字列化して返す。

    途中でlist等（非dict）に当たった場合・キーが存在しない場合はNone
    （「不一致」を表す。例外にはしない）。最終的に解決された値は、辞書・
    リストを含めどんな型でもstr()で文字列化して返す。
    """
    if not isinstance(data, dict):
        return None
    current = data
    for key in path.split("."):
        if not isinstance(current, dict) or key not in current:
            return None
        current = current[key]
    return str(current)


def _command_location(tool_input: dict | None, cwd: str | None) -> str | None:
    """コマンドが動く場所を返す。読み取れない場合はNone。

    先頭がcdでなければcwd。先頭がcdなら、行き先の直後が `&&`・`||`・`;`・改行・
    末尾のときだけ行き先を返し、それ以外はcwdへ戻さずNoneにする
    （違うリポジトリを答えないため）。
    """
    # ponytail: 見るのは先頭の `cd X` だけ。途中のcd・サブシェル・pushd・`git -C`・
    # `GH_REPO`・fork元を指すupstreamは見ない。必要になったらコマンドの構文解析に替える。
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return cwd
    head = _LEADING_CD_RE.match(command)
    if head is None:
        return cwd
    # 引数なし・オプション付き・パイプ・`&`・リダイレクト等はここで一致しないか、下で弾く
    target = _CD_TARGET_RE.match(command, head.end())
    if target is None:
        return None
    path = target.group(1).strip("\"'")
    if not path or path.startswith("-") or "$" in path or "`" in path:
        return None
    path = os.path.expanduser(path)
    if os.path.isabs(path):
        return path
    return os.path.join(cwd, path) if cwd else None


def _normalize_repo_url(url: str) -> str | None:
    """git remoteのURLを "owner/name" にする。2要素にならない形（ローカルパス等）はNone。"""
    match = re.match(r"(?:https?|ssh|git)://[^/]*/(.*)$", url) or re.match(
        r"(?:[^/@:]+@)?[^/:@]{2,}:(?!//)(.*)$", url
    )
    if match is None:
        return None
    parts = match.group(1).strip("/").removesuffix(".git").rstrip("/").split("/")
    return "/".join(parts) if len(parts) == 2 and all(parts) else None


@functools.lru_cache(maxsize=32)
def origin_repo(location: str) -> str | None:
    """read_origin_repoの結果を覚えておく版。

    Noneも含めてキャッシュする。hookのような短命プロセスが前提で、長寿命プロセスから呼ぶとorigin設定後も古いNoneを返し続ける。
    タイムアウトが重なったときの待ちは、場所ごとに最大GIT_TIMEOUT_SEC秒（同じ場所のgit呼び出しは1回）。
    """
    return read_origin_repo(location)


def read_origin_repo(location: str) -> str | None:
    """locationのgitリモートoriginを "owner/name" で返す。取れなければNone。"""
    try:
        result = subprocess.run(
            ["git", "-C", location, "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=GIT_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return _normalize_repo_url(result.stdout.strip())


def _resolve_field_text(
    field: str,
    *,
    timing: str,
    tool_input: dict | None,
    error_text: str | None,
    prompt_text: str | None,
    output_text: str | None,
    cwd: str | None,
    repo: str | None,
) -> str | None:
    """フィールド名を実際の評価対象テキストへ解決する。該当なしはNone。"""
    if timing == "utterance":
        return prompt_text if field == "prompt" else None
    if timing == "output":
        return output_text if field == "text" else None
    if timing == "tool_fail" and field == "error":
        return error_text
    if field in _RESERVED_FIELDS:
        cwd = cwd if isinstance(cwd, str) and cwd else None
        if field == "$cwd":
            return cwd
        if repo is not None:
            return repo or None
        # 空文字列の `git -C` はhookプロセス自身のcwdを見るので、場所が無ければ呼ばない
        location = _command_location(tool_input, cwd)
        return origin_repo(location) if location else None
    return _resolve_dot_path(tool_input, field)


def _evaluate_clause(
    clause: dict,
    *,
    timing: str,
    tool_input: dict | None,
    error_text: str | None,
    prompt_text: str | None,
    output_text: str | None,
    cwd: str | None,
    repo: str | None,
) -> bool:
    text = _resolve_field_text(
        clause["field"],
        timing=timing,
        tool_input=tool_input,
        error_text=error_text,
        prompt_text=prompt_text,
        output_text=output_text,
        cwd=cwd,
        repo=repo,
    )
    if text is None:
        return False
    text = text[:MAX_EVAL_TEXT_LEN]
    if clause["op"] == "regex":
        # ponytail: タイムアウト・破局的バックトラック対策なし。strength='block'
        # (timing='pre_tool'固定)はPreToolUseの同期パスでこの評価結果を待つため、
        # 悪い正規表現を書けば該当セッションのツール実行が止まりうる。エントリを
        # 書けるのはClaude自身のみで外部入力ではないため最小形では許容する。
        # 悪化したら書き込み時の複雑度検査 or signal / re2 等への切り替えを検討する。
        return re.search(clause["value"], text) is not None
    return len(text) > clause["value"]  # len_gt


def evaluate_condition(
    condition: dict,
    *,
    timing: str,
    tool_name: str | None = None,
    tool_input: dict | None = None,
    error_text: str | None = None,
    prompt_text: str | None = None,
    output_text: str | None = None,
    cwd: str | None = None,
    repo: str | None = None,
) -> bool:
    """正規化済みcondition（validate_conditionの戻り値と同じ形状）を実データに対して評価する。

    tool条件・all の全clauseを満たせばTrue。all が空なら（tool条件だけ満たせば）True。
    repo を渡すと、"$repo" をgitに聞かずその値にする（空文字列は「場所が分からない」）。

    保存済みデータの正規表現が壊れている場合はre.errorを送出する（呼び出し側が
    エントリ単位でtry/exceptし、そのエントリだけスキップする設計を前提にしている
    ため、ここでは握りつぶさない）。
    """
    tool = condition.get("tool")
    if tool is not None:
        if timing in ("utterance", "output") or not tool_matches(tool, tool_name):
            return False

    for clause in condition.get("all", []):
        if not _evaluate_clause(
            clause,
            timing=timing,
            tool_input=tool_input,
            error_text=error_text,
            prompt_text=prompt_text,
            output_text=output_text,
            cwd=cwd,
            repo=repo,
        ):
            return False
    return True
