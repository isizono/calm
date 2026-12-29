"""Stop hook: 返事待ちのまま人が戻らないとき、応答の最後で人に頼んだことをaskにする。

応答の最後に人への依頼があれば、asyncRewakeで裏に残って待つ。依頼として拾うのは
次のどちらかだけで、本文の途中の質問は拾わない（応答の途中の疑問文や状況報告を
askにすると、人の受け箱が業務報告で埋まるため）。
- 依頼欄: `## 依頼` 等の見出し、または `依頼:` で始まる行から、次の見出しの手前まで
- 依頼欄が無いときは、最後の段落が問いかけ・お願いの形のもの（最後の見出しが
  まとめ・結果・報告のときは拾わない）
応答の末尾が `宛先: Claude…` の行で始まるひとかたまりのClaude宛ての頼みは、人の受け箱に積まない。
宛先の無いもの・人への頼みが混ざりうるものは人宛てとして扱う。

CALM_ABSENT_ASK_MINUTES（既定10分）の間このセッションに人の発話が来なければ、拾った
文をcheck_in中の作業（完了していないもの）を止めるaskとして積み、回答が来たら
セッションを起こす（exit 2）。

askはその問いだけ読んで判断できるよう、ask-compose skillの形に寄せて組む。
- 質問の頭に作業名と、依頼したときのリポジトリ・ブランチ（Stopの時点でgitから取る）
- 依頼欄に `A: …` のような選択肢の行があれば、その見出しを choices に渡す
- contextの先頭に対象activity、続けて背景（経緯・作業場所・止めている作業）、
  作業の説明（activityのdescription）、最後の応答

- 次のStop・発話（人以外のターンも含む）・/clear で世代（absent_ask_gen）が
  変わったら、何もせず抜ける
- セッションが先に終わった（CLAUDE_PIDが消えた）ら、その時点でaskにする（回答はこの作業で最後に動いた窓が拾う。ask_wake.py）。
  /exit等でhookごと止められた場合は absent_ask_session_end_hook.py が同じことをする
- 同じセッションが前に自動で作ってまだ開いているaskは、新しいaskを作ったあとで取り下げる
- 人がセッションに戻って発話したら、開いている自動askを取り下げる（on_user_returned）。
  その番の終わりまでに答えに結ばれなかった分は、受け箱に戻す（restore_unanswered）。
  戻したaskは、新しい依頼が同じことを聞いたときだけ置き換える（_asked_again_ids）
- 自動で作ったaskは stop-escalation タグと、作ったセッション（first_seen_session_id）で
  見分ける。状態ファイルに持たないので、compact・resumeをまたいでも取り下げられる
- 待ち時間0は無効。ベータ機能 absent-ask を CALM_BETA で有効にしていなければ動かない
  （作り済みの自動askの取り下げは切った後も行う）。サブエージェント・無人実行・リモート接続では動かない

想定外の例外はstderrに1行残して exit 0 にする（誤って起こさないことを優先する）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

import filelock

_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks import ask_wake
from hooks.hook_state import HookState
from hooks.remote_mode import is_remote_connection
from src.env_compat import env_get
from src.handling_table import amount
from src.harness import select_harness
from src.infra.lock_file import is_process_alive
from src.services.ask_constants import (
    AUTO_ASK_TAG,
    SUPERSEDED_REASON,
    USER_RETURNED_REASON,
)

DEFAULT_MINUTES = amount("absent_ask_minutes")
POLL_INTERVAL_SECONDS = ask_wake.POLL_INTERVAL_SECONDS
# ask_answer_rewake_hook.pyと同じ理由で、hooks.jsonのtimeout(86400)より先に自分から終わる
WAIT_LIMIT_SECONDS = ask_wake.WAIT_LIMIT_SECONDS

QUESTION_MAX_LEN = 500
CONTEXT_MAX_LEN = 8000
CONTEXT_MESSAGE_MAX_LEN = 6000
DESCRIPTION_MAX_LEN = 1200
CHOICES_MAX = 3
CHOICE_MAX_LEN = 100
GIT_TIMEOUT_SECONDS = 2
# git_location 全体でかける時間の上限。待ち始めを遅らせすぎないよう、呼び出しごとの上限とは別に持つ
GIT_TOTAL_BUDGET_SECONDS = 3
# 質問の頭に付ける作業名・場所それぞれの上限（依頼の本文が質問から押し出されないように）
HEAD_PART_MAX_LEN = 80
# この機能のベータ名（src/beta.py の BETA_FEATURES）
BETA_FEATURE = "absent-ask"

_KEYWORDS = (
    r"(?:依頼|お願い|確認のお願い|ご確認のお願い|返事待ち|返答待ち|回答待ち|確認したいこと|"
    r"聞きたいこと|質問|決めてほしいこと|判断してほしいこと|判断待ち|確認事項)"
)
# 見出しだけの行: `## 依頼` / `**依頼**` / `【依頼】` / `依頼:`。飾りもコロンも無い
# 「質問」だけの行は見出しとみなさない
_HEADING_RE = re.compile(
    rf"^\s*(?:(?:#{{1,6}}\s*|\*\*|【)\s*{_KEYWORDS}\s*(?:\*\*|】)?\s*[:：]?|"
    rf"{_KEYWORDS}\s*[:：])\s*(?:\*\*)?\s*$"
)
# 見出しと本文が1行: `依頼: ○○` / `**依頼**: ○○` / `- 依頼: ○○`
_INLINE_RE = re.compile(
    rf"^\s*(?:[-・*]\s*)?(?:\*\*)?{_KEYWORDS}\s*(?:\*\*)?\s*[:：]\s*(?:\*\*\s*)?(\S.*)$"
)
# 「なし」系の書き出し: `なし` / `特にありません` / `今のところなし（このまま進めます）`
_NONE_RE = re.compile(
    r"^\s*(?:[-・*]\s*)?(?:特に|今のところ|現時点で|いまは)?\s*"
    r"(?:なし|無し|ありません|ないです|ない)\s*(?:[（(][^）)]*[）)])?\s*[。.]?\s*$"
)
_MD_HEADING_RE = re.compile(r"^\s*#{1,6}\s")
# 1行形式の依頼欄の本文を切る行（`回答: …` のような別の項目）
_LABEL_LINE_RE = re.compile(r"^\s*(?:[-・*]\s*)?(?:\*\*)?[^\s:：]{1,12}(?:\*\*)?\s*[:：]")
# 最後の段落を依頼とみなす文末（問いかけ・お願い）
_ASKY_END_RE = re.compile(
    r"(?:[？?]|(?:ください|てほしい|ほしいな|教えて|聞かせて|決めて|選んで|言ってね|でいい(?:か|かな)?"
    r"|ますか|ですか|でしょうか|かな|どっち|どうする))[。！!）)」]*\s*$"
)
_REPORT_HEADING_RE = re.compile(r"^\s*#{1,6}\s.*(?:ふりかえり|振り返り|まとめ|結果|報告)")
# 頼む相手を示す行: `宛先: 別の窓のClaude` / `**宛先**：…` / `- 宛先: …`
_ADDRESSEE_RE = re.compile(r"^\s*(?:[-・]\s*)?宛先\s*[:：](.*)$")
# 宛先を複数並べたときの区切り。すべてがClaudeを指すときだけClaude宛てとみなす
_ADDRESSEE_SPLIT_RE = re.compile(r"[、,・/&＆+＋]|と")
# Claude（Codex・別の窓を含む）を指す名前の末尾。`Claude担当の田中` のような人は当たらない
_CLAUDE_NAME_RE = re.compile(r"(?:claude(?:\s*code)?|クロード|codex|窓|セッション)$", re.I)
# 宛先や本文に人が出てくる目印
_HUMAN_WORD_RE = re.compile(r"ユーザー|あなた|さん|様|本人")
_HUMAN_REQUEST_LINE_RE = re.compile(r"(?:決め|判断し)て(?:ほしい|もらいたい|ください)")
# 依頼欄の選択肢の行: `- A: …` / `**B**：…` / `C) …`
_CHOICE_RE = re.compile(
    r"^\s*(?:[-・*]\s*)?(?:\*\*)?(?:案\s*)?([A-Z])(?:\*\*)?\s*[:：)）]\s*(?:\*\*\s*)?(\S.*)$"
)
_RECOMMEND_RE = re.compile(r"^\s*(?:[-・*]\s*)?(?:\*\*)?(?:おすすめ|推奨)")
# 選択肢の行から見出しだけを残すための区切り（`A: 待つ — 良い点…` の ` — ` 以降を落とす）
# `--` は前後に空白がある時だけ区切りとみなす（`git push --force-with-lease` のようなオプションを切らない）
_CHOICE_DETAIL_RE = re.compile(r"\s*(?:—|–)\s*|\s+--\s+|（良い点|\(良い点|[、,]\s*良い点")
# remoteのURLから owner/name を取る。https://user:token@host/... の認証情報は先に落とす
_URL_USERINFO_RE = re.compile(r"^([a-z][a-z0-9+.-]*://)[^/@]*@", re.I)
_REMOTE_REPO_RE = re.compile(
    r"^(?:[a-z][a-z0-9+.-]*://[^/]+/|[^/:@\s]+@[^:/\s]+:)(?:.*/)?([^/:\s]+/[^/\s]+?)(?:\.git)?/?$",
    re.I,
)


def _is_none(body: str) -> bool:
    first = next((line for line in body.splitlines() if line.strip()), "")
    return bool(_NONE_RE.match(first))


def _heading_level(line: str) -> int:
    m = re.match(r"^\s*(#{1,6})\s", line)
    return len(m.group(1)) if m else 0


def _section_body(lines: list[str], *, inline: bool = False, level: int = 0) -> str | None:
    """依頼欄の本文。空や「なし」はNone。

    `## 依頼` のような見出し形式は、同じかより上の階層の見出しの手前まで（`### 選択肢`
    のような小見出しは欄の中に含める）。`**依頼**` 等の飾りの見出しは次の見出しの手前まで。
    1行形式（`依頼: …`）は空行か別の項目の手前まで（選択肢・おすすめの行は欄の続きとみなす）。
    """
    body_lines = []
    for i, line in enumerate(lines):
        heading = _heading_level(line)
        if heading and (level == 0 or heading <= level):
            break
        if inline and i > 0 and (
            not line.strip()
            or (_LABEL_LINE_RE.match(line) and not _CHOICE_RE.match(line) and not _RECOMMEND_RE.match(line))
        ):
            break
        body_lines.append(line)
    body = "\n".join(body_lines).strip()
    if not body or _is_none(body):
        return None
    return body


def _plain(line: str) -> str:
    """太字とコードの記号を外す（`**宛先:** Claude` などをそのまま読むため）。"""
    return line.replace("**", "").replace("`", "")


def _names_only_claude(addressee: str) -> bool:
    if _HUMAN_WORD_RE.search(addressee):
        return False
    bare = re.sub(r"（[^（）]*）|\([^()]*\)", "", addressee)
    names = [n.strip(" 　。「」へ宛") for n in _ADDRESSEE_SPLIT_RE.split(bare)]
    return all(_CLAUDE_NAME_RE.search(n) for n in names)


def _is_for_claude_only(tail: str) -> bool:
    """応答の末尾が、Claudeだけに宛てたひとかたまりの頼みか。迷うものはFalse（人宛てに積む）。

    tailは依頼の目印より後ろから応答の終わりまで。先頭の行が `宛先:` でClaudeを指し、
    空行・小見出し・別の項目・人が出てくる行が無いときだけTrue。
    """
    lines = [_plain(line) for line in tail.strip().splitlines()]
    if not lines or not _ADDRESSEE_RE.match(lines[0]):
        return False
    for line in lines:
        if not line.strip() or _MD_HEADING_RE.match(line):
            return False
        m = _ADDRESSEE_RE.match(line)
        if m:
            if not _names_only_claude(m.group(1).strip()):
                return False
        elif (
            _HEADING_RE.match(line)
            or _INLINE_RE.match(line)
            or _HUMAN_WORD_RE.search(line)
            or _HUMAN_REQUEST_LINE_RE.search(line)
        ):
            return False
    return True


def _strip_noise(text: str) -> str:
    """引用・コード・URLを除く（その中の「？」を問いかけと数えないため）。"""
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    text = re.sub(r"https?://\S+", "", text)
    return re.sub(r"「[^」]*」|`[^`]*`|\"[^\"]*\"", "", text)


_ANSWERED_TEMPLATE = (
    "CALM: 返事待ちの依頼から自動で作ったask #{id} に回答がありました(status: {status})。"
    "get_asks(ids=[{id}], status=null) で回答を読み、回答に沿って作業を続けてください。"
    "答えを決定として残すなら add_decisions の item に resolves=[get_asksのgoal_conditionsにある条件id] "
    "を付けて記録し、残さないなら resolve_ask(action='triage', verdict='dismiss', dismiss_reason=...) で閉じてください。"
)


def threshold_minutes() -> int:
    """依頼欄をaskにするまでの分数。0以下なら作らない。

    ベータ機能 absent-ask を有効にしていなければ0（src/beta.py）。作り済みの自動askを
    人が戻ったときに取り下げる処理（on_user_returned）はこれを見ないので、無効にした後も
    残っている自動askは片付く。
    """
    # hookは発話ごとに起動するので、サーバー側の部品は使う関数の中で読み込む（ここだけの方針）
    from src import beta

    if not beta.is_enabled(BETA_FEATURE):
        return 0
    raw = env_get("CALM_ABSENT_ASK_MINUTES", str(DEFAULT_MINUTES))
    try:
        return int(str(raw).strip())
    except ValueError:
        return DEFAULT_MINUTES


def _inline_request_body(lines: list[str], idx: int, first: str) -> str | None:
    """1行形式（`依頼: …`）の行が属する依頼の本文。firstはその行の見出し語より後ろ。"""
    # `## 依頼` の欄の中に `決めてほしいこと: …` のような行があるときは、その行からでなく
    # 欄の頭から拾う（欄に書いた「何の作業か」等を落とさないため）。遡るのは直近の `#` 見出しまでで、
    # それが依頼欄の見出しのときだけ。`確認事項:` のような飾りの無い行や別の見出しまでは届かせない
    for above in range(idx - 1, -1, -1):
        if _MD_HEADING_RE.match(lines[above]):
            if _HEADING_RE.match(lines[above]):
                return _section_body(lines[above + 1:], level=_heading_level(lines[above]))
            break
    return _section_body([first, *lines[idx + 1:]], inline=True)


def _claude_tail_of_inline(lines: list[str], idx: int, first: str) -> str | None:
    """`宛先:` の行の直後に `依頼: …` を書いた形の、宛先の行から応答の終わりまで。

    宛先の行がひとかたまりの先頭でないとき（送った内容の控えの中など）と、
    人に決めてもらう見出し語の行はNone。
    """
    if idx == 0 or not _ADDRESSEE_RE.match(_plain(lines[idx - 1])):
        return None
    if idx >= 2 and lines[idx - 2].strip() and not _MD_HEADING_RE.match(lines[idx - 2]):
        return None
    if re.search(r"(?:決め|判断)", lines[idx][: len(lines[idx]) - len(first)]):
        return None
    return "\n".join([lines[idx - 1], first, *lines[idx + 1:]])


def extract_request(message: str | None) -> str | None:
    """応答の最後で人に頼んだことを返す。無ければNone。

    最後に現れた依頼欄があればその本文、無ければ最後の段落が問いかけ・お願いで
    終わっているときだけその段落を返す。末尾がClaudeだけに宛てた欄なら飛ばし、
    その手前に依頼欄があればそちらを返す。
    """
    if not message:
        return None
    lines = message.rstrip().splitlines()
    end = len(lines)
    skipped_for_claude = False
    for idx in range(len(lines) - 1, -1, -1):
        if idx >= end:
            continue
        line = lines[idx]
        if _HEADING_RE.match(line):
            body = _section_body(lines[idx + 1:end], level=_heading_level(line))
            tail = "\n".join(lines[idx + 1:end])
        elif m := _INLINE_RE.match(line):
            body = _inline_request_body(lines[:end], idx, m.group(1))
            tail = _claude_tail_of_inline(lines[:end], idx, m.group(1)) or "\n".join(lines[idx + 1:end])
        else:
            continue
        if body and _is_for_claude_only(tail):
            skipped_for_claude = True
            end = idx
            continue
        return body
    if skipped_for_claude:
        return None
    for line in reversed(lines):
        if _MD_HEADING_RE.match(line):
            if _REPORT_HEADING_RE.match(line):
                return None
            break
    paras = [p for p in re.split(r"\n\s*\n", message.strip()) if p.strip()]
    if paras and _ASKY_END_RE.search(_strip_noise(paras[-1]).rstrip()):
        last = paras[-1].strip()
        return None if _is_for_claude_only(last) else last
    return None


def extract_choices(request: str) -> list[str] | None:
    """依頼欄の `A: …` の行から、askのchoicesに渡す見出しを返す（2件未満ならNone）。"""
    choices: list[str] = []
    expected = "A"
    for line in request.splitlines():
        m = _CHOICE_RE.match(line)
        # A, B, C …と順に並んだ行だけを選択肢とみなす（`Q:`/`A:` の問答などを拾わない）
        if not m or m.group(1) != expected:
            continue
        expected = chr(ord(expected) + 1)
        body = _CHOICE_DETAIL_RE.split(m.group(2), maxsplit=1)[0].strip().strip("*").strip()
        if not body:
            continue
        label = f"{m.group(1)}: {body}"
        if len(label) > CHOICE_MAX_LEN:
            label = label[: CHOICE_MAX_LEN - 1] + "…"
        choices.append(label)
        if len(choices) >= CHOICES_MAX:
            break
    return choices if len(choices) >= 2 else None


def _git(cwd: str, *args: str, deadline: float | None = None) -> str | None:
    timeout: float = GIT_TIMEOUT_SECONDS
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            return None
    try:
        out = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def repo_name_from_remote(url: str) -> str | None:
    """remoteのURLからowner/nameを取る。URLに入った認証情報は読まずに捨てる。"""
    m = _REMOTE_REPO_RE.match(_URL_USERINFO_RE.sub(r"\1", url))
    return m.group(1) if m else None


def git_location(cwd: str | None) -> tuple[str | None, str | None]:
    """作業場所のリポジトリ名（owner/name。remoteが無ければ最上位のディレクトリ名）とブランチ。"""
    if not cwd or not Path(cwd).is_dir():
        return None, None
    deadline = time.monotonic() + GIT_TOTAL_BUDGET_SECONDS
    top = _git(cwd, "rev-parse", "--show-toplevel", deadline=deadline)
    if top is None:
        return None, None
    url = _git(cwd, "config", "--get", "remote.origin.url", deadline=deadline)
    repo = (repo_name_from_remote(url) if url else None) or Path(top).name or None
    # symbolic-refはコミットの無いブランチでも名前を返す。外れていれば（detached）コミットを書く
    branch = _git(cwd, "symbolic-ref", "--short", "-q", "HEAD", deadline=deadline)
    if branch is None:
        sha = _git(cwd, "rev-parse", "--short", "HEAD", deadline=deadline)
        branch = f"detached {sha}" if sha else None
    return repo, branch


def _location_label(repo: str | None, branch: str | None) -> str:
    if repo and branch:
        return f"{repo}・{branch}"
    return repo or ""


def last_assistant_text(transcript_path: str | None) -> str | None:
    """transcriptの末尾から、最後の人の発話より後にある最後のassistantの文を返す。"""
    if not transcript_path:
        return None
    try:
        raw_lines = Path(transcript_path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for raw in reversed(raw_lines):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        etype = entry.get("type")
        content = (entry.get("message") or {}).get("content")
        if etype == "user":
            is_prompt = isinstance(content, str) or (
                isinstance(content, list)
                and any(isinstance(c, dict) and c.get("type") == "text" for c in content)
            )
            if is_prompt:
                return None
            continue
        if etype != "assistant":
            continue
        if isinstance(content, str) and content.strip():
            return content
        if isinstance(content, list):
            parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
            text = "\n".join(p for p in parts if p)
            if text.strip():
                return text
    return None


def _claim_lock(session_id: str) -> filelock.BaseFileLock:
    lock_dir = HookState.BASE_DIR / "absent_ask"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return filelock.FileLock(str(lock_dir / f"{session_id.replace('/', '_')}.lock"), timeout=10)


def open_auto_ask_ids(session_id: str, *, restored: bool = False) -> list[int]:
    """このセッションのために自動で作って、まだ開いているaskのid。

    同じ問いを別のセッションも待っている（重複としてまとめられた）askは、
    そちらの待ちを消さないよう除く。一度下げて受け箱に戻したaskも除く（人が戻るたびに
    下げて戻すのを繰り返さない。手で積んだaskと同じ扱いにする）。restored=Trueなら、
    その受け箱に戻したaskだけを返す。
    """
    import sqlite3

    from src.db import get_db_path

    try:
        conn = sqlite3.connect(f"file:{get_db_path()}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            f"""
            SELECT a.id FROM asks a
            JOIN ask_tags at ON at.ask_id = a.id
            JOIN tags t ON t.id = at.tag_id
            WHERE a.status = 'open' AND a.reopened_at IS {'NOT NULL' if restored else 'NULL'}
              AND a.first_seen_session_id = ?
              AND t.namespace = '' AND t.name = ?
              AND NOT EXISTS (
                  SELECT 1 FROM ask_requesters r
                  WHERE r.ask_id = a.id AND r.requester_session_id != ?
              )
            ORDER BY a.id
            """,
            (session_id, AUTO_ASK_TAG, session_id),
        ).fetchall()
        return [r[0] for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _asked_again_ids(session_id: str, request: str) -> list[int]:
    """受け箱に戻したaskのうち、新しい依頼が（言い回しを変えて）もう一度聞いているもの。

    置き換えないと、聞き直すたびに同じ問いが受け箱に増える。違う問いは答えが出るまで残す。
    """
    ids = open_auto_ask_ids(session_id, restored=True)
    if not ids:
        return []
    from src.db import get_connection
    from src.services.repeat_question_service import asks_again

    conn = get_connection()
    try:
        marks = ",".join("?" * len(ids))
        rows = conn.execute(f"SELECT id, question FROM asks WHERE id IN ({marks}) ORDER BY id", ids).fetchall()
    finally:
        conn.close()
    return [r["id"] for r in rows if asks_again(r["question"], request)]


def _withdraw(ask_ids: list[int], reason: str, session_id: str) -> list[int]:
    """取り下げて、取り下げられたidを返す（回答済み等で取り下げられないものは除く）。

    受け箱から下げるだけで答えは確かめていないので、goalの条件は待ちとして残す。人が戻って
    下げたaskは、番の終わりに受け箱へ戻せるように控え、置き換えで残った条件は、次に人が話した
    ときに知らせられるように控える（hooks/ask_notify_section.py）。
    """
    from src.services import ask_service

    done = []
    kept = []
    returned = {}
    for ask_id in ask_ids:
        result = ask_service.withdraw_ask(ask_id, reason, session_id=session_id, keep_wait=True)
        if "error" not in result:
            done.append(ask_id)
            waits = [
                c["condition_id_raw"]
                for c in result.get("goal_conditions_closed", [])
                if c["state"] == "open"
            ]
            if reason == USER_RETURNED_REASON:
                returned[ask_id] = waits
            else:
                kept += waits
    if returned:
        HookState(session_id).add_returned_asks(returned)
    if kept:
        HookState(session_id).add_absent_ask_kept_waits(kept)
    return done


def create_auto_ask(session_id: str, gen: str, *, session_ended: bool = False) -> int | None:
    """待っていた依頼（世代genのもの）をaskにする。作ったaskのidを返す。

    同じ依頼を二度askにしないよう、ロックの中で保留中の依頼を取り出してから作る
    （Stopで待っているhook・SessionEndのhook・人の発話が同時に来ることがある）。
    """
    state = HookState(session_id)
    with _claim_lock(session_id):
        if state.get_absent_ask_gen() != gen:
            return None
        pending = state.get_absent_ask_pending()
        if not pending or pending.get("gen") != gen:
            return None
        state.clear_absent_ask_pending()

    activity_id = state.get_checked_in_activity()
    if activity_id is None:
        return None

    from src.db import get_connection
    from src.services import ask_service
    from src.services.tag_service import get_entity_tags

    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT title, description, status FROM activities WHERE id = ?", (activity_id,)
        ).fetchone()
        if row is None or row["status"] == "completed":
            return None
        activity_title = row["title"]
        description = (row["description"] or "").strip()
        tags = [
            t for t in get_entity_tags(conn, "activity_tags", "activity_id", activity_id)
            if t.startswith("domain:")
        ]
    finally:
        conn.close()
    if not tags:
        return None

    previous = open_auto_ask_ids(session_id)

    # 質問の頭に作業名と依頼したときのリポジトリ・ブランチを付ける。人が受け箱で読んだときに
    # 何の話か分かるようにし、同じ文の手動のaskや別セッションのaskに重複としてまとめられないようにする
    location = _location_label(pending.get("repo"), pending.get("branch"))[:HEAD_PART_MAX_LEN]
    title = activity_title[:HEAD_PART_MAX_LEN]
    head = f"（{title}｜{location}）" if location else f"（{title}）"
    request = pending["request"]
    room = QUESTION_MAX_LEN - len(head)
    question = head + (request if len(request) <= room else request[: room - 1] + "…")
    if len(question) > QUESTION_MAX_LEN:
        question = question[: QUESTION_MAX_LEN - 1] + "…"
    choices = extract_choices(request)

    waited = "セッションが終わった" if session_ended else f"{pending.get('minutes', DEFAULT_MINUTES)}分返事が無かった"
    cwd = str(pending.get("cwd") or "不明")[: HEAD_PART_MAX_LEN * 2]
    place = f"{location}（{cwd}）" if location else cwd
    if len(description) > DESCRIPTION_MAX_LEN:
        description = description[: DESCRIPTION_MAX_LEN - 1] + "…"
    head_context = (
        f"対象activity: 「{activity_title}」\n\n"
        "## 背景\n"
        f"- 経緯：{waited}ため、セッションの最後の応答で人に頼んでいたことから自動で作ったask。\n"
        f"- 作業場所：{place}\n"
        f"- 放置するとどうなるか：回答があるまで「{activity_title}」が止まったまま。\n"
    )
    if description:
        head_context += f"\n## 作業の説明\n{description}\n"
    head_context += "\n## 最後の応答\n"
    message = pending.get("message") or ""
    room = min(CONTEXT_MESSAGE_MAX_LEN, CONTEXT_MAX_LEN - len(head_context))
    if len(message) > room:
        message = "…" + message[-(room - 1):] if room > 1 else ""
    context = (head_context + message)[:CONTEXT_MAX_LEN]
    result = ask_service.add_ask(
        question,
        blocks=[activity_id],
        tags=[*tags, AUTO_ASK_TAG],
        context=context,
        choices=choices,
        session_id=session_id,
        notify=True,
    )
    if "error" in result:
        # 作れなかった。タグ付けだけ失敗した行（id付き）は、自動askとして見つけられず
        # 取り下げもできなくなるので消しておく。人がまだ戻っていなければ、次の機会
        # （SessionEnd等）に作り直せるよう依頼を戻す
        if "id" in result:
            _withdraw([result["id"]], SUPERSEDED_REASON, session_id)
        with _claim_lock(session_id):
            if state.get_absent_ask_returned() != gen and state.get_absent_ask_pending() is None:
                state.set_absent_ask_pending({**pending, "gen": state.get_absent_ask_gen() or gen})
        return None
    ask_id = result["id"]

    # 作っている間に人が戻ってきたなら、作ったaskは要らない（重複としてまとめられた
    # 別セッションのaskは向こうのものなので取り下げない）
    if state.get_absent_ask_returned() == gen:
        if not result.get("deduped"):
            _withdraw([ask_id], USER_RETURNED_REASON, session_id)
        return None

    stale = [a for a in [*previous, *_asked_again_ids(session_id, request)] if a != ask_id]
    if stale:
        state.remove_tracked_ask_ids(_withdraw(stale, SUPERSEDED_REASON, session_id))
    if not session_ended:
        # 待っているこのhookが途切れても、次の発話の一覧で知らせられるように
        state.add_tracked_ask_ids([ask_id])
    return ask_id


def on_user_returned(session_id: str) -> None:
    """人がこのセッションで発話したときに呼ぶ（UserPromptSubmit・/clear）。

    待っている依頼を取り消し、すでに作った自動askが開いていれば取り下げる。
    人以外のターン（裏の作業の報告等）では呼ばない。そのときは依頼も待ち始めた
    時刻もそのまま残し、次のStopが引き継ぐ。
    """
    state = HookState(session_id)
    with _claim_lock(session_id):
        gen = state.get_absent_ask_gen()
        if gen:
            # 作成中のhookが、作ったaskを取り下げるための目印
            state.set_absent_ask_returned(gen)
        state.clear_absent_ask_gen()
        state.clear_absent_ask_pending()
    if is_remote_connection():
        return
    ids = open_auto_ask_ids(session_id)
    if ids:
        HookState(session_id).remove_tracked_ask_ids(_withdraw(ids, USER_RETURNED_REASON, session_id))


def _still_unanswered(conn, ask_id: int, condition_ids: list[int]) -> bool:
    """人が戻って下げたaskが、答えに結ばれず、まだ要るままか。"""
    row = conn.execute(
        "SELECT status, withdraw_reason, withdrawn_blocks FROM asks WHERE id = ?", (ask_id,)
    ).fetchone()
    if row is None or row["status"] != "withdrawn" or row["withdraw_reason"] != USER_RETURNED_REASON:
        return False
    if condition_ids:
        marks = ",".join("?" * len(condition_ids))
        waiting = conn.execute(
            f"SELECT 1 FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id WHERE gc.id IN ({marks}) "
            "AND gc.state = 'open' AND gc.bound_type IS NULL AND g.closed = 0 LIMIT 1",
            condition_ids,
        ).fetchone()
        if waiting is None:
            return False
    # 止めていた作業がどれも閉じていれば、もう要らない問い
    return conn.execute(
        "SELECT 1 FROM activities WHERE status != 'completed' AND id IN (SELECT value FROM json_each(?)) LIMIT 1",
        (row["withdrawn_blocks"] or "[]",),
    ).fetchone() is not None


def restore_unanswered(session_id: str) -> None:
    """人が戻って下げた自動askのうち、答えに結ばれなかった分を受け箱に戻す（番の終わり・セッションの終わり）。"""
    if is_remote_connection():
        return
    state = HookState(session_id)
    returned = state.get_returned_asks()
    if not returned:
        return
    from src.db import get_connection
    from src.services import ask_service

    conn = get_connection()
    try:
        waiting = [a for a, conditions in returned.items() if _still_unanswered(conn, a, conditions)]
    finally:
        conn.close()
    restored = []
    failed = []
    for ask_id in waiting:
        result = ask_service.reopen_ask(ask_id, session_id=session_id)
        if "error" not in result:
            restored.append(ask_id)
        elif result["error"]["code"] == "DATABASE_ERROR":
            failed.append(ask_id)  # 次の番の終わりにもう一度試す
    state.add_tracked_ask_ids(restored)
    state.remove_returned_asks([a for a in returned if a not in failed])


def _read_int_env(name: str) -> int | None:
    raw = os.environ.get(name)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _ask_status(ask_id: int) -> str | None:
    import sqlite3

    from src.db import get_db_path

    try:
        conn = sqlite3.connect(f"file:{get_db_path()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute("SELECT status FROM asks WHERE id = ?", (ask_id,)).fetchone()
        return row[0] if row else "missing"
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _ask_blocks(ask_id: int) -> list[int]:
    import sqlite3

    from src.db import get_db_path

    try:
        conn = sqlite3.connect(f"file:{get_db_path()}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        return ask_wake.ask_blocks(conn, ask_id)
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _wait(session_id: str, gen: str, minutes: int, since: float, *, sleep, now) -> int:
    state = HookState(session_id)
    claude_pid = _read_int_env("CLAUDE_PID")
    start = now()

    # 1. 人が戻るのを待つ
    while True:
        if state.get_absent_ask_gen() != gen:
            return 0
        if claude_pid is not None and not is_process_alive(claude_pid):
            # 質問したこの窓はもう起こせないが、同じ作業を続ける窓が拾えるよう通知ありで作る
            create_auto_ask(session_id, gen, session_ended=True)
            return 0
        if now() - since >= minutes * 60:
            break
        sleep(POLL_INTERVAL_SECONDS)

    ask_id = create_auto_ask(session_id, gen)
    if ask_id is None:
        return 0

    # 2. 回答を待つ（世代が変わっても待つ。人が戻ればon_user_returnedが取り下げる）
    resolved_seen = False
    yielding_since: float | None = None
    while True:
        if claude_pid is not None and not is_process_alive(claude_pid):
            return 0
        status = _ask_status(ask_id)
        if status in ("answered", "promoted", "dismissed"):
            if not resolved_seen:
                # 自分でresolve_askしたなら、少しの間に知らせ済みになるので待ってから見る
                resolved_seen = True
                sleep(ask_wake.SELF_ACTION_GRACE_SECONDS)
                if claude_pid is not None and not is_process_alive(claude_pid):
                    return 0
            if ask_id in state.get_delivered_ask_ids():
                return 0  # 次の発話の一覧で先に知らせた（自分で処理した分も含む）
            # 同じ作業で後からターンを終えた窓の待機が生きていれば、そちらが起きる。
            # 譲った間も、引き取られるかその待機が居なくなるまで見守る
            t = now()
            verdict = ask_wake.decide_for_asker(ask_id, _ask_blocks(ask_id), session_id, t, yielding_since)
            if verdict == "wait" and yielding_since is None:
                yielding_since = t
            if verdict == "skip":
                return 0
            if verdict == "wake":
                ask_wake.mark_delivered_best_effort(state, [ask_id])
                sys.stderr.write(_ANSWERED_TEMPLATE.format(id=ask_id, status=status) + "\n")
                return 2
        elif status is not None and status != "open":
            return 0
        if now() - start > WAIT_LIMIT_SECONDS:
            return 0
        sleep(POLL_INTERVAL_SECONDS)


def _drop_waiting(state: HookState, session_id: str) -> None:
    """待っている依頼があれば消し、世代を進めて待っているhookを降ろす。無ければ何も書かない。"""
    with _claim_lock(session_id):
        if state.get_absent_ask_pending() is None:
            return
        state.set_absent_ask_gen(uuid.uuid4().hex)
        state.clear_absent_ask_pending()


def main(*, sleep=time.sleep, now=time.time) -> int:
    try:
        if os.environ.get("HOOK_STATE_DIR"):
            HookState.BASE_DIR = Path(os.environ["HOOK_STATE_DIR"])

        data = select_harness(hook_event_name="Stop").read_hook_input()
        session_id = data.get("session_id")
        if not session_id or data.get("agent_type"):
            return 0
        if os.environ.get("CLAUDE_CODE_SESSION_ATTENDED") == "0":
            return 0
        minutes = threshold_minutes()
        if minutes <= 0:
            # 機能を切る前から待っているhookがあれば、世代を進めて降ろす（切った後にaskを作らせない）
            _drop_waiting(HookState(session_id), session_id)
            return 0
        # hooks.jsonのtimeoutより先にaskを作れるよう、待ち時間に上限を置く
        minutes = min(minutes, WAIT_LIMIT_SECONDS // 60 - 60)

        remote = is_remote_connection()
        if remote:
            message = request = None
        else:
            message = data.get("last_assistant_message") or last_assistant_text(
                data.get("transcript_path")
            )
            request = extract_request(message)

        cwd = data.get("cwd") or os.getcwd()

        state = HookState(session_id)
        # このStopより前に待っていたhookは、依頼の有無にかかわらずここで降りる。
        # 人以外のターンをはさんで前の依頼が残っていれば、待ち始めた時刻ごと引き継ぐ
        gen = uuid.uuid4().hex
        with _claim_lock(session_id):
            previous = state.get_absent_ask_pending()
            state.set_absent_ask_gen(gen)
            if request:
                pending = {
                    "gen": gen,
                    "request": request,
                    "message": message or "",
                    "cwd": cwd,
                    "minutes": minutes,
                    "since": now(),
                }
            elif previous and (previous.get("request") or "").strip() == state.get_rechecked_request():
                # 人の前の答えがあるので返事の終わりに止めた依頼。書き直して外したので、もう待たない
                pending = None
            elif previous and not remote:
                # 人以外のターン（裏の作業の報告、文章を出さない放置時の掃除など）をはさんだ。
                # 人が戻ればUserPromptSubmitが先に消しているので、残っていれば引き継ぐ
                pending = {**previous, "gen": gen}
            else:
                pending = None
            if pending:
                state.set_absent_ask_pending(pending)
            else:
                state.clear_absent_ask_pending()
        if not pending:
            return 0
        if request:
            # 依頼したときのリポジトリ・ブランチ。gitは遅いことがあるので、世代を書いて
            # 前のhookを降ろしてから取り、その間に人が戻っていなければ書き足す
            repo, branch = git_location(cwd)
            if repo or branch:
                with _claim_lock(session_id):
                    current = state.get_absent_ask_pending()
                    if state.get_absent_ask_gen() == gen and current and current.get("gen") == gen:
                        state.set_absent_ask_pending({**current, "repo": repo, "branch": branch})
        return _wait(
            session_id, gen, minutes, float(pending.get("since") or now()), sleep=sleep, now=now
        )
    except Exception as e:
        # 失敗してもセッションは止めない。ただ、askが作られないまま待ちが消えた
        # ときに原因を追えるよう、1行残す
        print(f"absent_ask_hook.py error: {e!r}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
