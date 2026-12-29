"""教訓の条件を場面に当てる。場面は、教訓に付ける例と、手元の過去の会話の2つ。

場面の形は timing で決まる:
- utterance・output: 文（人の発話・自分の出力）
- pre_tool・tool_fail: {"tool": ツール名, "input": 引数, "error": エラー本文, "cwd": 場所, "repo": "owner/name"}
  （tool だけ必須。error は tool_fail だけ）

照合は別プロセスで行う（_run）。重い正規表現は re が GIL を握ったまま返らず、サーバーの中で
動かすと全ての窓が止まるため、時間を切って止められるようにしている。
標準ライブラリだけで書く（起動を軽く保つため）。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

from hooks.turn_origin import is_nonhuman_turn
from src.services.feedback_rules import (
    MAX_EVAL_TEXT_LEN,
    ConditionError,
    evaluate_condition,
    tool_matches,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

EXAMPLES_MIN = 2
EXAMPLES_MAX = 5
# 1つの例の字数。len_gt の条件を満たす例を書けるよう、その値だけ上乗せする
EXAMPLE_MAX_LEN = 500

EXAMPLES_TIMEOUT_SEC = 5
# 過去の会話を読む時間。新しい会話から読み、過ぎたらそこまでの数を返す
SCAN_BUDGET_SEC = 2.0
SCAN_TIMEOUT_SEC = 6
SAMPLES_MAX = 3
SAMPLE_CHARS = 120
# これだけの場面を見て、この割合を超えて当たるなら広すぎると知らせる
BROAD_MIN_SCANNED = 20
BROAD_RATE = 0.1

_TOOL_TIMINGS = ("pre_tool", "tool_fail")
_SIDES = ("hit", "miss")
_SIDE_LABELS = {"hit": "当たるはずの例", "miss": "当たらないはずの例"}


# ---------------------------------------------------------------------------
# 例の形
# ---------------------------------------------------------------------------


def is_unconditional(condition: dict) -> bool:
    return condition.get("tool") is None and not condition.get("all")


def _scene_shape(timing: str) -> str:
    if timing not in _TOOL_TIMINGS:
        return "文(非空文字列)"
    error = ', "error": エラー本文' if timing == "tool_fail" else ""
    return f'{{"tool": ツール名, "input": 引数{error}, "cwd": 場所, "repo": "owner/name"}}(toolだけ必須)'


def _validate_scene(scene, *, timing: str, max_len: int):
    if timing not in _TOOL_TIMINGS:
        if not isinstance(scene, str) or not scene.strip():
            raise ConditionError(f"timing='{timing}' の例は{_scene_shape(timing)}")
        size = len(scene)
    else:
        keys = {"tool", "input", "cwd", "repo"} | ({"error"} if timing == "tool_fail" else set())
        if (
            not isinstance(scene, dict)
            or set(scene) - keys
            or not isinstance(scene.get("tool"), str)
            or not scene["tool"].strip()
            or not isinstance(scene.get("input", {}), dict)
            or any(not isinstance(scene.get(k, ""), str) for k in ("error", "cwd", "repo"))
        ):
            raise ConditionError(f"timing='{timing}' の例は{_scene_shape(timing)}")
        size = len(json.dumps(scene, ensure_ascii=False))
    if size > max_len:
        raise ConditionError(f"例は1つ{max_len}字まで(現在{size}字)")
    return scene


def validate_examples(examples, condition: dict, *, timing: str) -> dict:
    """例の形と数を検査し、{"hit": [...], "miss": [...]} に揃えて返す。不正なら ConditionError。

    無条件の教訓には当たらない場面が無いので、miss を求めない（あれば必ず当たるので拒否になる）。
    """
    if isinstance(examples, str):
        try:
            examples = json.loads(examples)
        except json.JSONDecodeError as e:
            raise ConditionError(f"examples のJSONが不正: {e}") from e
    if not isinstance(examples, dict) or set(examples) - set(_SIDES):
        raise ConditionError('examples は {"hit": [場面, ...], "miss": [場面, ...]}')
    # 照合は MAX_EVAL_TEXT_LEN 字までしか見ないので、それより長い例は書いても満たせない
    lengths = [int(max(0, min(MAX_EVAL_TEXT_LEN, c["value"]))) for c in condition.get("all", []) if c["op"] == "len_gt"]
    max_len = EXAMPLE_MAX_LEN + max([0, *lengths])
    result: dict[str, list] = {}
    for side in _SIDES:
        scenes = examples.get(side) or []
        if not isinstance(scenes, list):
            raise ConditionError(f"examples の {side} は配列")
        minimum = 0 if side == "miss" and is_unconditional(condition) else EXAMPLES_MIN
        if not minimum <= len(scenes) <= EXAMPLES_MAX:
            raise ConditionError(
                f"examples の {side}({_SIDE_LABELS[side]})は{minimum}〜{EXAMPLES_MAX}個。"
                f"1つは{_scene_shape(timing)}"
            )
        scenes = [_validate_scene(s, timing=timing, max_len=max_len) for s in scenes]
        if len({json.dumps(s, sort_keys=True) for s in scenes}) < len(scenes):
            raise ConditionError(f"examples の {side} に同じ例がある。言い方や場面を変える")
        result[side] = scenes
    return result


# ---------------------------------------------------------------------------
# 当てる
# ---------------------------------------------------------------------------


def _scene_kwargs(scene, *, timing: str, past: bool) -> dict:
    """場面を evaluate_condition の引数にする。

    例の $repo は書かれた値だけで決める（例の場所でgitを動かさない）。過去の場面は実際の場所から引く。
    """
    if timing == "utterance":
        return {"timing": timing, "prompt_text": scene}
    if timing == "output":
        return {"timing": timing, "output_text": scene}
    return {
        "timing": timing, "tool_name": scene["tool"], "tool_input": scene.get("input", {}),
        "error_text": scene.get("error"), "cwd": scene.get("cwd"),
        "repo": None if past else scene.get("repo", ""),
    }


def scene_hits(condition: dict, scene, *, timing: str, past: bool = False) -> bool:
    if timing == "utterance" and is_nonhuman_turn(scene):
        return False
    return evaluate_condition(condition, **_scene_kwargs(scene, timing=timing, past=past))


def _why_missed(condition: dict, scene, *, timing: str) -> str:
    if timing == "utterance" and is_nonhuman_turn(scene):
        return "人の発話でないターン(中継・通知)には配達しない"
    tool = condition.get("tool")
    if tool is not None and not tool_matches(tool, scene["tool"]):
        return f"tool '{tool}' が '{scene['tool']}' に当たらない"
    kwargs = _scene_kwargs(scene, timing=timing, past=False)
    for clause in condition.get("all", []):
        if not evaluate_condition({"tool": None, "all": [clause]}, **kwargs):
            present = evaluate_condition({"tool": None, "all": [{**clause, "op": "regex", "value": ""}]}, **kwargs)
            reason = f"{clause['op']} {clause['value']!r} を満たさない" if present else "が例の場面に無い"
            return f"field '{clause['field']}' {reason}"
    return ""


def check_examples(condition: dict, examples: dict, *, timing: str) -> list[dict]:
    """条件に合わない例を {"side", "example", "reason"} の一覧で返す。"""
    mismatches = []
    for side in _SIDES:
        for scene in examples[side]:
            hit = scene_hits(condition, scene, timing=timing)
            if hit == (side == "hit"):
                continue
            reason = "条件に当たってしまう" if hit else _why_missed(condition, scene, timing=timing)
            mismatches.append({"side": side, "example": scene, "reason": reason})
    return mismatches


# ---------------------------------------------------------------------------
# 手元の過去の会話
# ---------------------------------------------------------------------------


def _text_of(content: object) -> str | None:
    """userメッセージのcontentから発話文を取り出す。tool_result等を含むものはNone。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list) and content:
        if any(not isinstance(b, dict) or b.get("type") not in ("text", "image") for b in content):
            return None
        return "\n".join(b.get("text", "") for b in content if b.get("type") == "text")
    return None


def utterance_of(d: dict) -> str | None:
    """transcriptの1行が人間の発話ならその文を返す。"""
    if d.get("type") == "user" and not d.get("isMeta") and not d.get("toolUseResult"):
        text = _text_of((d.get("message") or {}).get("content"))
    elif d.get("type") == "attachment" and (d.get("attachment") or {}).get("type") == "queued_command":
        text = d["attachment"].get("prompt")
        text = text if isinstance(text, str) else None
    else:
        return None
    if not text or is_nonhuman_turn(text):
        return None
    return text


def transcript_files(root: Path) -> list[Path]:
    # <project>/<session>/subagents/ 配下はエージェント同士のやり取りなので、直下だけを見る
    return sorted(p for p in root.glob("*/*.jsonl"))


def _blocks(d: dict, kind: str) -> list[dict]:
    message = d.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict) and b.get("type") == kind]


def _scenes_of(d: dict, timing: str, calls: dict[str, dict]) -> Iterator:
    """transcriptの1行から、timing の場面を取り出す。calls は同じ会話で見たツール呼び出し。"""
    if timing == "utterance":
        if (text := utterance_of(d)) is not None:
            yield text
        return
    if timing == "output":
        if d.get("type") == "assistant":
            yield from (b["text"] for b in _blocks(d, "text") if isinstance(b.get("text"), str) and b["text"])
        return
    if d.get("type") == "assistant":
        for b in _blocks(d, "tool_use"):
            tool_input = b.get("input")
            scene = {"tool": str(b.get("name")), "input": tool_input if isinstance(tool_input, dict) else {}}
            if isinstance(d.get("cwd"), str):
                scene["cwd"] = d["cwd"]
            if timing == "pre_tool":
                yield scene
            else:
                calls[str(b.get("id"))] = scene
    elif timing == "tool_fail" and d.get("type") == "user":
        for b in _blocks(d, "tool_result"):
            call = calls.pop(str(b.get("tool_use_id")), None)
            if call is not None and b.get("is_error"):
                yield {**call, "error": _text_of(b.get("content")) or ""}


# 要らない行をJSONとして読まずに飛ばすための目印（どれかを含む行だけ読む）
_LINE_MARKS = {
    "utterance": (b'"user"', b'"queued_command"'),
    "output": (b'"text"',),
    "pre_tool": (b'"tool_use"',),
    "tool_fail": (b'"tool_use"', b'"tool_result"'),
}


def _past_scenes(root: Path, timing: str, deadline: float) -> Iterator[tuple[str, object]]:
    """(時刻, 場面) を、新しい会話から順に返す。resumeで複製された分は1回だけ。"""

    def mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    marks = _LINE_MARKS[timing]
    seen: set[int] = set()
    for path in sorted(transcript_files(root), key=mtime, reverse=True):
        calls: dict[str, dict] = {}
        try:
            with path.open("rb") as f:
                for line in f:
                    if time.monotonic() > deadline:
                        return
                    if not any(m in line for m in marks) or (timing == "utterance" and b'"tool_result"' in line):
                        continue
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(d, dict) or d.get("isSidechain"):
                        continue
                    for scene in _scenes_of(d, timing, calls):
                        key = hash(json.dumps(scene, sort_keys=True))
                        if key not in seen:
                            seen.add(key)
                            yield str(d.get("timestamp") or ""), scene
        except OSError:
            continue


def _sample(condition: dict, scene, timing: str) -> str:
    """当たった場面の、当たった辺りの抜き書き。"""
    texts = [scene]
    if timing in _TOOL_TIMINGS:
        tool_input = scene["input"]
        shown = tool_input.get("command") or json.dumps(tool_input, ensure_ascii=False)
        texts = [f"{scene['tool']}: {shown}", *([scene["error"]] if scene.get("error") else [])]
    start, picked = 0, texts[-1]
    for clause in condition["all"]:
        if clause["op"] != "regex":
            continue
        for text in texts:
            m = re.search(clause["value"], text)
            if m and m.group():
                start, picked = max(0, m.start() - 40), text
                break
        else:
            continue
        break
    body = " ".join(picked[start:start + SAMPLE_CHARS].split())
    return ("…" if start else "") + body + ("…" if start + SAMPLE_CHARS < len(picked) else "")


def scan_past(condition: dict, *, timing: str, root: Path, budget_sec: float = SCAN_BUDGET_SEC) -> dict:
    """手元の過去の会話に条件を当て、見た件数・当たった件数・当たった例を返す。"""
    scanned = 0
    hits: list[tuple[str, object]] = []
    since = ""
    for at, scene in _past_scenes(root, timing, time.monotonic() + budget_sec):
        scanned += 1
        if at and (not since or at < since):
            since = at
        if scene_hits(condition, scene, timing=timing, past=True):
            hits.append((at, scene))
    hits.sort(key=lambda h: h[0], reverse=True)
    return {
        "scanned": scanned, "hits": len(hits), "since": since[:10],
        "samples": [_sample(condition, scene, timing) for _, scene in hits[:SAMPLES_MAX]],
    }


def past_hint(past: dict) -> str | None:
    """当たった件数の読み方。直した方がよさそうなときだけ返す。"""
    if past["scanned"] < BROAD_MIN_SCANNED:
        return None
    if past["hits"] == 0:
        return (
            "過去の場面に一度も当たらない。同じ失敗が前にもあったなら、その時の言い方が入るよう条件を広げる"
            "(まだ起きていない場面ならこのままでよい)"
        )
    if past["hits"] > past["scanned"] * BROAD_RATE:
        return "過去の場面の1割を超えて当たる。samplesに関係ない場面が混ざっていれば条件を絞る"
    return None


# ---------------------------------------------------------------------------
# 別プロセス
# ---------------------------------------------------------------------------


def _handle(payload: dict):
    if "tools" in payload:
        return [t for t in payload["tools"] if tool_matches(t, payload["name"])]
    condition, timing = payload["condition"], payload["timing"]
    if "examples" in payload:
        return check_examples(condition, payload["examples"], timing=timing)
    return scan_past(condition, timing=timing, root=Path(payload["projects"]))


def _run(payload: dict, timeout_sec: float):
    """このモジュールを別プロセスで動かして結果を返す。時間切れは TimeoutExpired、ほかの失敗は OSError。"""
    done = subprocess.run(
        [sys.executable, "-m", __name__], cwd=_PROJECT_ROOT,
        input=json.dumps(payload).encode(), capture_output=True, timeout=timeout_sec, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if done.returncode != 0:
        raise OSError(done.stderr.decode(errors="replace")[-500:])
    return json.loads(done.stdout)


def run_examples(condition: dict, examples: dict, *, timing: str) -> list[dict]:
    """check_examples を時間を切って動かす。時間切れは ConditionError（重すぎる条件は書かせない）。"""
    try:
        return _run({"condition": condition, "timing": timing, "examples": examples}, EXAMPLES_TIMEOUT_SEC)
    except subprocess.TimeoutExpired as e:
        raise ConditionError(
            f"条件を例に当てるのが{EXAMPLES_TIMEOUT_SEC}秒で終わらない。"
            "正規表現の繰り返しの入れ子((a+)+ など)を無くす"
        ) from e


def run_tool_matches(tools: list[str], name: str) -> set[str]:
    """conditionのtoolのうち、ツール名nameに当たるもの。当てられなければ、文字どおりの一致だけ。"""
    literal = {t for t in tools if t == name}
    patterns = sorted({t for t in tools if re.escape(t) != t})
    if not patterns:
        return literal
    try:
        return literal | set(_run({"tools": patterns, "name": name}, EXAMPLES_TIMEOUT_SEC))
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        print(f"feedback_scenes.py: tool patterns not matched: {e}", file=sys.stderr)
        return literal


def run_scan(condition: dict, *, timing: str) -> dict | None:
    """この機械のClaude Codeの会話に当てた結果。会話が無い・読めないなら None。

    読むのは SCAN_BUDGET_SEC で切り上げるので、それでも終わらないのは1つの照合が重いとき。hint だけを返す。
    """
    projects = Path.home() / ".claude" / "projects"
    if not projects.is_dir():
        return None
    try:
        past = _run({"condition": condition, "timing": timing, "projects": str(projects)}, SCAN_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        return {
            "hint": f"過去の場面に当てるのが{SCAN_TIMEOUT_SEC}秒で終わらない。正規表現が重いと、当たるたびに窓が"
            "待たされる。繰り返しの入れ子((a+)+ など)があれば無くす"
        }
    except (OSError, ValueError) as e:
        print(f"feedback_scenes.py: past scenes not checked: {e}", file=sys.stderr)
        return None
    if not past["scanned"]:
        return None
    hint = past_hint(past)
    return {**past, "hint": hint} if hint else past


if __name__ == "__main__":
    json.dump(_handle(json.loads(sys.stdin.buffer.read())), sys.stdout)
