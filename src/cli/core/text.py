"""askの本文（Markdown）を端末の行に整形する純粋関数群。

画面の部品に依存しない。行は (文字列, 様式) の区切りの並びで表し、描画側が様式を色に置き換える。
扱うMarkdownは askの question/context に実際に出るものに絞る: 見出し・箇条書き・番号付き
リスト・引用・罫線・コードブロック・**強調**・`コード`。

折り返しは表示幅（全角=2）で自前に行う。英数字の語は1行に収まるなら途中で切らない。
句読点・閉じ括弧が行頭に来るときは、直前の1文字（語）を次の行へ送る（簡易の禁則）。
送ると次の行の幅を超えるときは送らない。タブ・制御文字は端末へ渡さない（コードのタブは空白に開く）。
箇条書きと番号付きリストの2行目以降は記号の幅だけ字下げする（ぶら下げ）。
"""
from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime

# 様式の名前。描画側（app.py）がこの名前を色・太字に割り当てる。
NORMAL = "normal"
HEADING = "heading"
BOLD = "bold"
CODE = "code"
DIM = "dim"
ACCENT = "accent"

Segment = tuple[str, str]
Line = list[Segment]

# 行頭に置かない文字（簡易の禁則）。
NO_LINE_START = set("、。，．,.)）」』】〕〉》！？!?ー…・：:；;ゃゅょっャュョッぁぃぅぇぉァィゥェォ")

_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_./:\-@#%+=~?&]+")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET_RE = re.compile(r"^(\s*)([-*+・•])\s+(.*)$")
_NUMBERED_RE = re.compile(r"^(\s*)(\d{1,3}[.)])\s+(.*)$")
_QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
_RULE_RE = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_INLINE_RE = re.compile(r"(\*\*(.+?)\*\*|`([^`]+)`)")


ORCH_TITLE_PREFIX = "[統合]"
_ORCH_PREFIX_RE = re.compile(r"^\s*\[統合\]\s*")


def plain_title(title: object) -> str:
    """題の頭の「[統合]」を表示のときだけ外す（記録の題はそのまま）。統合の印は記号（✷）が受け持つ。"""
    text = str(title or "")
    stripped = _ORCH_PREFIX_RE.sub("", text)
    return stripped or text


def char_width(ch: str) -> int:
    """1文字の表示幅。全角・広い文字は2、結合文字・制御文字は0、それ以外は1。"""
    if unicodedata.combining(ch):
        return 0
    if unicodedata.category(ch) in ("Cc", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def text_width(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def truncate(text: str, width: int, ellipsis: str = "…") -> str:
    """表示幅widthに収まるように末尾を切り、切ったときはellipsisを付ける。

    端末へそのまま渡せない制御文字は除く（描画はどれもここを通る）。"""
    if width <= 0:
        return ""
    text = _screen_safe(text)
    if text_width(text) <= width:
        return text
    room = width - text_width(ellipsis)
    out: list[str] = []
    used = 0
    for ch in text:
        w = char_width(ch)
        if used + w > room:
            break
        out.append(ch)
        used += w
    return "".join(out) + ellipsis


def parse_inline(text: str, base: str = NORMAL) -> list[Segment]:
    """**強調** と `コード` を区切りに分ける。記号は外す。"""
    segments: list[Segment] = []
    pos = 0
    for match in _INLINE_RE.finditer(text):
        if match.start() > pos:
            segments.append((text[pos : match.start()], base))
        if match.group(2) is not None:
            segments.append((match.group(2), BOLD if base == NORMAL else base))
        else:
            segments.append((match.group(3), CODE))
        pos = match.end()
    if pos < len(text):
        segments.append((text[pos:], base))
    return [seg for seg in segments if seg[0]]


_TAB_SIZE = 4
# 貼った端末の出力に残る色などの指定（ESC [ … 終端文字）。中身ごと落とす
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _screen_safe(text: str) -> str:
    """端末へそのまま渡せない文字を除く。

    端末はタブを次のタブ位置まで進め、そのほかの制御文字を「^[」のような2桁で描くことがあるが、
    表示幅ではどれも0と数えるので、描いた位置と数えた幅がずれる。空白類の制御文字
    （タブ・改行など）は空白1つに、それ以外は落とす。色などの指定（ESC [ …）は中身ごと落とす。"""
    if not any(unicodedata.category(ch) == "Cc" for ch in text):
        return text
    text = _ANSI_CSI_RE.sub("", text)
    return "".join(
        (" " if ch.isspace() else "") if unicodedata.category(ch) == "Cc" else ch for ch in text
    )


def _units(segments: list[Segment]) -> list[list[tuple[str, str]]]:
    """折り返しの単位に分ける。英数字の語は1単位、それ以外は1文字1単位。"""
    units: list[list[tuple[str, str]]] = []
    for text, style in segments:
        text = _screen_safe(text)
        pos = 0
        for match in _ASCII_WORD_RE.finditer(text):
            for ch in text[pos : match.start()]:
                units.append([(ch, style)])
            units.append([(ch, style) for ch in match.group(0)])
            pos = match.end()
        for ch in text[pos:]:
            units.append([(ch, style)])
    return units


def _unit_width(unit: list[tuple[str, str]]) -> int:
    return sum(char_width(ch) for ch, _ in unit)


def _merge(chars: list[tuple[str, str]]) -> Line:
    line: Line = []
    for ch, style in chars:
        if line and line[-1][1] == style:
            line[-1] = (line[-1][0] + ch, style)
        else:
            line.append((ch, style))
    return line


def wrap_segments(
    segments: list[Segment],
    width: int,
    first_prefix: Segment = ("", NORMAL),
    rest_prefix: Segment | None = None,
) -> list[Line]:
    """区切りの並びを表示幅widthで折り返す。1行目にfirst_prefix、2行目以降にrest_prefixを付ける。

    rest_prefixを省くと、first_prefixと同じ幅の空白にする（ぶら下げ）。
    """
    if rest_prefix is None:
        rest_prefix = (" " * text_width(first_prefix[0]), first_prefix[1])
    width = max(width, text_width(first_prefix[0]) + 2, text_width(rest_prefix[0]) + 2)

    lines: list[list[list[tuple[str, str]]]] = []
    current: list[list[tuple[str, str]]] = []
    used = text_width(first_prefix[0])

    def room_for(line_index: int) -> int:
        prefix = first_prefix if line_index == 0 else rest_prefix
        return width - text_width(prefix[0])

    def start_new_line() -> None:
        nonlocal current, used
        lines.append(current)
        current = []
        used = text_width(rest_prefix[0])

    for unit in _units(segments):
        w = _unit_width(unit)
        if used + w <= width:
            current.append(unit)
            used += w
            continue
        full_room = room_for(len(lines) + 1)
        if w > full_room:
            # 1行に収まらない長い語は文字単位で詰める
            for ch_style in unit:
                cw = char_width(ch_style[0])
                if used + cw > width:
                    start_new_line()
                current.append([ch_style])
                used += cw
            continue
        carry: list[list[tuple[str, str]]] = []
        if (
            unit[0][0] in NO_LINE_START
            and len(current) > 1
            and _unit_width(current[-1]) + w <= full_room
        ):
            # 送った語と句読点で次の行の幅を超えるなら送らない（句読点が行頭に来るほうを取る）
            carry.append(current.pop())
        if not current and not lines:
            # 1行目に何も置けないまま折り返さない（幅が極端に狭いとき）
            current.append(unit)
            used += w
            continue
        start_new_line()
        for c in carry:
            current.append(c)
            used += _unit_width(c)
        current.append(unit)
        used += w
    lines.append(current)

    result: list[Line] = []
    for index, units in enumerate(lines):
        prefix = first_prefix if index == 0 else rest_prefix
        chars = [ch for unit in units for ch in unit]
        line = _merge(chars)
        if prefix[0]:
            line = [prefix, *line]
        result.append(line)
    # 行末の空白は描画に要らない
    for line in result:
        while line and line[-1][0].endswith(" "):
            stripped = line[-1][0].rstrip(" ")
            if stripped:
                line[-1] = (stripped, line[-1][1])
                break
            line.pop()
    return result


def render_markdown(text: str, width: int) -> list[Line]:
    """Markdownの本文を表示幅widthの行に整形する。空行は連続させない。"""
    out: list[Line] = []
    in_code = False

    def blank() -> None:
        if out and out[-1]:
            out.append([])

    for raw in (text or "").replace("\r\n", "\n").split("\n"):
        line = raw.rstrip()
        if _FENCE_RE.match(line):
            in_code = not in_code
            continue
        if in_code:
            # コードのタブは行頭からの桁で空白に開いて字下げを保つ（ほかの行のタブは折り返しで空白にする）
            out.extend(wrap_segments([(line.expandtabs(_TAB_SIZE) or " ", CODE)], width, ("  ", NORMAL)))
            continue
        if not line.strip():
            blank()
            continue
        if _RULE_RE.match(line):
            out.append([("─" * max(width, 1), DIM)])
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            blank()
            out.extend(wrap_segments(parse_inline(heading.group(2), HEADING), width))
            continue
        bullet = _BULLET_RE.match(line)
        if bullet:
            indent = " " * (len(bullet.group(1).expandtabs(2)) // 2 * 2)
            out.extend(
                wrap_segments(parse_inline(bullet.group(3)), width, (indent + "• ", ACCENT), (indent + "  ", NORMAL))
            )
            continue
        numbered = _NUMBERED_RE.match(line)
        if numbered:
            indent = " " * (len(numbered.group(1).expandtabs(2)) // 2 * 2)
            marker = numbered.group(2) + " "
            out.extend(
                wrap_segments(
                    parse_inline(numbered.group(3)),
                    width,
                    (indent + marker, ACCENT),
                    (indent + " " * text_width(marker), NORMAL),
                )
            )
            continue
        quote = _QUOTE_RE.match(line)
        if quote:
            out.extend(wrap_segments(parse_inline(quote.group(1), DIM), width, ("│ ", DIM)))
            continue
        out.extend(wrap_segments(parse_inline(line.strip()), width))
    while out and not out[-1]:
        out.pop()
    while out and not out[0]:
        out.pop(0)
    return out


_DECIDE_RE = re.compile(r"^決めてほしいこと\s*[：:]\s*(\S.*)$")
_DECIDE_EMPTY_RE = re.compile(r"^決めてほしいこと\s*[：:]\s*$")
# 自動askの問いの頭「（作業名｜場所）」で作業名を切る長さ（hooks/absent_ask_hook.py の HEAD_PART_MAX_LEN）
_AUTO_HEAD_TITLE_MAX_LEN = 80


def _body_lines(question: str) -> list[str]:
    """見出し・罫線・コードブロックを除いた本文行を、箇条書き・引用・強調の記号を外して返す。"""
    lines: list[str] = []
    in_code = False
    for raw in (question or "").split("\n"):
        line = raw.strip()
        if _FENCE_RE.match(line):
            in_code = not in_code
            continue
        if in_code or not line or _RULE_RE.match(line) or _HEADING_RE.match(line):
            continue
        line = _clean_body_line(line)
        if line:
            lines.append(line)
    return lines


def _clean_body_line(line: str) -> str:
    """1行から箇条書き・番号・引用・強調の記号を外す。"""
    line = line.strip()
    for pattern in (_BULLET_RE, _NUMBERED_RE):
        match = pattern.match(line)
        if match:
            line = match.group(3)
            break
    quote = _QUOTE_RE.match(line)
    if quote:
        line = quote.group(1)
    line = "".join(seg[0] for seg in parse_inline(line))
    return line.lstrip("…").strip(" -")


def summarize(question: str) -> str:
    """一覧に出す1行の要約。

    ask-composeの形（概要に「決めてほしいこと：」の行がある）なら、その中身を出す。読み手が
    一覧で知りたいのは何を答えればよいかで、「問題：」の行は状況の説明にとどまるため。
    その行が無ければ、見出しだけの行を飛ばした最初の本文行からMarkdown記号を外して出す。
    """
    lines = _body_lines(question)
    for index, line in enumerate(lines):
        match = _DECIDE_RE.match(line)
        if match:
            return match.group(1).strip()
        if _DECIDE_EMPTY_RE.match(line) and index + 1 < len(lines):
            # 「決めてほしいこと：」の中身を次の行（入れ子の箇条書き等）に書いた形
            return lines[index + 1]
    if lines:
        return lines[0]
    first = (question or "").strip().split("\n", 1)[0]
    return first.lstrip("# ").strip()


_WORK_LABEL_MAX_WIDTH = 24


def not_in_inbox_label(count: int) -> str:
    """受け箱に入らなかった問いの数の見出し。サーバーが気づけた分だけなので「以上」と書く。"""
    return f"積み漏れ {count}件以上" if count else ""


def list_row(
    ask: dict,
    width: int,
    *,
    selected: bool = False,
    mark: str = " ",
    show_status: bool = False,
    now: datetime | None = None,
) -> str:
    """一覧の1行: 番号・経過・（状態）・何の作業か・何を決めてほしいか。表示幅widthに収める。

    上の数件には、サーバーが付けた並べた理由を添える。経過は初出からの日数等で出す（時刻より、どれだけ待たせているかが一目で分かるように）。
    作業名は長いと要約を押し出すので、表示幅24までで切る。
    """
    head = f"{'▶' if selected else ' '}{mark}#{ask['id_raw']:<4} "
    age = age_text(ask.get("first_seen_at"), now=now) or local_time(ask.get("first_seen_at"))
    head += age + " " * max(1, 8 - text_width(age))
    if show_status:
        head += f"{status_text(ask)} "
    if (ask.get("occurrence_count") or 1) > 1:
        head += f"×{ask['occurrence_count']} "
    if ask.get("order_reason"):
        head += f"［{ask['order_reason']}］"
    label = work_label(ask, _WORK_LABEL_MAX_WIDTH)
    if label:
        head += f"【{label}】"
    summary = _drop_work_head(summarize(ask.get("question") or ""), ask) if label else summarize(ask.get("question") or "")
    return truncate(head + truncate(summary, max(width - text_width(head), 4)), width)


def _drop_work_head(summary: str, ask: dict) -> str:
    """自動askの問いの頭に付く「（作業名｜場所）」を、作業名を別に出している一覧では外す。

    作業名そのものに括弧が入ることがあるので、閉じ括弧は作業名の後ろから探す。
    """
    if not summary.startswith("（"):
        return summary
    for block in ask.get("blocks") or []:
        title = str(block.get("title") or "")[:_AUTO_HEAD_TITLE_MAX_LEN]
        if not title or not summary.startswith("（" + title):
            continue
        end = summary.find("）", 1 + len(title))
        if end < 0:
            return summary
        rest = _clean_body_line(summary[end + 1 :])
        return rest or summary
    return summary


def plain(line: Line) -> str:
    """様式を落とした行の文字列（テスト・幅計算用）。"""
    return "".join(text for text, _ in line)


_STATUS_TEXT = {
    "open": "Open",
    "answered": "Answered · to triage",
    "promoted": "Promoted",
    "dismissed": "Dismissed",
    "withdrawn": "Withdrawn",
}


def local_time(utc_text: str | None) -> str:
    """DBのUTC時刻（"YYYY-MM-DD HH:MM:SS"）を手元の時刻の "MM-DD HH:MM" にする。"""
    if not utc_text:
        return "?"
    try:
        moment = datetime.strptime(utc_text[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return utc_text
    return moment.astimezone().strftime("%m-%d %H:%M")


def _parse_utc(utc_text: str | None) -> datetime | None:
    if not utc_text:
        return None
    try:
        return datetime.strptime(utc_text[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return None


def age_text(utc_text: str | None, now: datetime | None = None) -> str:
    """DBのUTC時刻から今までの経過を「12m ago」「5h ago」「3d ago」の形にする。読めなければ空文字。"""
    moment = _parse_utc(utc_text)
    if moment is None:
        return ""
    seconds = max(((now or datetime.now(UTC)) - moment).total_seconds(), 0)
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)}m ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 86400)}d ago"


_TITLE_PREFIX_RE = re.compile(r"^\s*(\[[^\]]{1,12}\]\s*)+")


def work_label(ask: dict, width: int = 24) -> str:
    """一覧に出す「何の作業の話か」。止めている作業のうち終わっていないもののタイトル。

    止めている作業が全部終わっているときは、終わった作業のタイトルを出す（askが残っている間は、
    何の作業の話だったかが分からないと読み手が答えられないため）。
    タイトル頭の「[作業]」のような種別の印は一覧では読み手に要らないので外す。
    作業が複数あれば、先頭のタイトルを切ったうえで「ほかN件」を必ず残す。
    止めている作業が無い（メタask等）ときは空文字。
    """
    blocks = ask.get("blocks") or []
    live = [b for b in blocks if b.get("status") != "completed"] or blocks
    titles = [_TITLE_PREFIX_RE.sub("", str(b.get("title") or "")).strip() for b in live]
    titles = [t for t in titles if t]
    if not titles:
        return ""
    suffix = f" +{len(titles) - 1} more" if len(titles) > 1 else ""
    return truncate(titles[0], max(width - text_width(suffix), 4)) + suffix


def status_text(ask: dict) -> str:
    status = ask.get("status", "?")
    if status == "answered" and ask.get("triage") is not None:
        return "Answered"
    return _STATUS_TEXT.get(status, status)


def _section(out: list[Line], title: str, width: int) -> None:
    if out and out[-1]:
        out.append([])
    label = f"── {title} "
    out.append([(label + "─" * max(width - text_width(label), 0), DIM)])


def _later_records(out: list[Line], ask: dict, width: int) -> None:
    later = ask.get("later_records") or []
    if later:
        _section(out, "Related records made later (check whether it is already settled)", width)
        for record in later:
            line = f"{record.get('type')} {record.get('title')}  {local_time(record.get('created_at'))}"
            out.extend(wrap_segments([(line, NORMAL)], width, ("• ", ACCENT), ("  ", NORMAL)))


def ask_body_lines(ask: dict, width: int) -> list[Line]:
    """askの本文欄の行: 見出し情報 → 問い → 選択肢 → 回答や処理の結果 → 後の記録 → 背景。

    回答待ちのaskだけは、背景を選択肢・後の記録のすぐ下（回答・振り分け・取り下げより前）に置く。
    """
    out: list[Line] = []
    meta = f"#{ask.get('id_raw')}  {status_text(ask)}"
    if ask.get("kind") == "meta":
        meta += "  meta"
    meta += f"  first seen {local_time(ask.get('first_seen_at'))}"
    age = age_text(ask.get("first_seen_at"))
    if age:
        meta += f" ({age})"
    if (ask.get("occurrence_count") or 1) > 1:
        meta += f"  asked {ask['occurrence_count']}x (last {local_time(ask.get('last_seen_at'))})"
    if ask.get("due_on"):
        meta += f"  due {ask['due_on']}"
    out.extend(wrap_segments([(meta, DIM)], width))
    blocks = ask.get("blocks") or []
    if blocks:
        names = ", ".join(f"{b.get('title')} ({b.get('status')})" for b in blocks)
        out.extend(wrap_segments([(names, NORMAL)], width, ("Blocks: ", DIM)))
    tags = ask.get("tags") or []
    if tags:
        out.extend(wrap_segments([(", ".join(tags), DIM)], width, ("Tags: ", DIM)))

    _section(out, "Question", width)
    out.extend(render_markdown(ask.get("question") or "", width))

    choices = ask.get("choices") or []
    if choices:
        title = "Choices  pick one to put it in the draft" if (ask.get("status") or "open") == "open" else "Choices"
        _section(out, title, width)
        for number, choice in enumerate(choices, start=1):
            out.extend(wrap_segments(parse_inline(choice), width, (f" [{number}] ", ACCENT)))

    # まだ答えていないaskでは、答えを決めるのに要る背景を、選択肢と「この後にできた記録」の
    # すぐ下に置く。答えた後は、何と答えたか・どう処理したかのほうを先に見せ、背景は最後に回す
    background_first = ask.get("status") == "open"
    if background_first:
        _later_records(out, ask, width)
        if ask.get("context"):
            _section(out, "Context", width)
            out.extend(render_markdown(ask["context"], width))

    if ask.get("answer_body"):
        _section(out, f"Answer {local_time(ask.get('answered_at'))}", width)
        out.extend(render_markdown(ask["answer_body"], width))
    if ask.get("triage"):
        verdict = "promoted" if ask["triage"] == "promote" else "dismissed"
        reason = ask.get("triage_reason") or ""
        out.extend(wrap_segments([(reason, NORMAL)], width, (f"Triage: {verdict} ", DIM)))
    if ask.get("withdraw_reason"):
        _section(out, f"Withdrawn {local_time(ask.get('withdrawn_at'))}", width)
        out.extend(render_markdown(ask["withdraw_reason"], width))

    if not background_first:
        _later_records(out, ask, width)

    if ask.get("context") and not background_first:
        _section(out, "Context", width)
        out.extend(render_markdown(ask["context"], width))
    return out
