"""テスト用互換ヘルパー

add_logs / add_decisions のバッチAPIを単件呼び出し形式でラップする。
旧 add_log / add_decision と同じインターフェースを提供する。

検索 retriever / orchestrator のテストで使う SearchContext のファクトリも
ここに集約する。

hooks/session_start_hook.py をsubprocessで起動するテスト共通のヘルパーも
ここに集約する（run_session_start_hook 以下）。他のhookスクリプトを起動する
場合は run_hook_subprocess を使う。

打刻主セッションの生存確認（session_registry_service.is_session_alive）を
実ファイル経由で成立・不成立させるヘルパーもここに集約する
（register_alive_heartbeat_session / register_dead_heartbeat_session）。
session_start_hookをsubprocessで起動するe2eテストからも、in-processの
統合テストからも同じ実ファイルを読ませたいため。
"""
import asyncio
import contextlib
import functools
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import src.config as _config
from src.db import get_connection
from src.env_compat import CANONICAL_PREFIX, env_names
from src.services.decision_service import add_decisions
from src.services.discussion_log_service import add_logs
from src.services.retract_service import retract
from src.services.search_service import SearchContext
from src.services.tag_service import _TAG_NOTES_RATCHET_CEILING


def force_notes_over_ceiling(tag_id: int, notes: str | int) -> None:
    """tags.notesラチェット天井トリガー(migrations/0066)を一時的に外し、対象タグの
    notesを天井超過の内容へ強制する（テスト専用）。

    migration 0066のトリガーはINSERT/UPDATEの両方で「天井を超え、かつ増加する」
    書き込みを拒否するため、通常経路（update_tag等）ではテストDB上で天井超過状態を
    作れない。本番の天井超過タグは、この天井が導入される前から存在していたデータで
    ある（migration適用前のデータは遡って検査されない）。テストではその状況を、
    トリガーの一時削除で再現する。

    Args:
        tag_id: 対象タグID
        notes: 設定するnotes本文。intを渡した場合は"x"を指定桁数繰り返した文字列
            として扱う（天井超過の長さだけが要る単純なケース向けの簡略記法）
    """
    if isinstance(notes, int):
        notes = "x" * notes
    conn = get_connection()
    try:
        conn.execute("DROP TRIGGER IF EXISTS trg_tags_notes_ratchet_ceiling_upd")
        conn.execute(
            "UPDATE tags SET notes = ? WHERE id = ?", (notes, tag_id)
        )
        conn.commit()
    finally:
        conn.execute(
            f"""
            CREATE TRIGGER trg_tags_notes_ratchet_ceiling_upd
            BEFORE UPDATE OF notes ON tags
            FOR EACH ROW
            WHEN NEW.notes IS NOT NULL
                 AND LENGTH(NEW.notes) > {_TAG_NOTES_RATCHET_CEILING}
                 AND (OLD.notes IS NULL OR LENGTH(NEW.notes) > LENGTH(OLD.notes))
            BEGIN
                SELECT RAISE(ABORT, 'tag notes ratchet ceiling exceeded and increasing');
            END;
            """
        )
        conn.commit()
        conn.close()

_PROJECT_ROOT = Path(__file__).resolve().parent.parent

# config.HABITS_RULES_PATHが CALM_HABITS_RULES_PATH 未設定時に解決する既定値。
# src/config.pyのフォールバック式をここで再定義せず、pytest collection時点
# （このモジュールの初回import時。どのテストのmonkeypatchフィクスチャも
# まだ実行されていないタイミング）で src.config から直接読み取ることで、
# config.py側の既定値が変わってもここが追従するようにする。
REAL_HABITS_RULES_PATH = _config.HABITS_RULES_PATH


@functools.lru_cache(maxsize=1)
def all_tool_descriptions() -> dict[str, str]:
    """全 MCP ツールの name→description を一括取得しキャッシュする（list_tools を 1 回に抑える）。

    ToolSearch/エージェントから見える tool description 文面を検証するテストで共有する。
    """
    from src.main import mcp

    async def _fetch():
        return {t.name: t.description for t in await mcp.list_tools()}

    return asyncio.run(_fetch())


@functools.lru_cache(maxsize=1)
def all_tool_schemas() -> dict[str, dict]:
    """全 MCP ツールの name→input schema を一括取得しキャッシュする（list_tools を 1 回に抑える）。"""
    from src.main import mcp

    async def _fetch():
        return {t.name: t.parameters for t in await mcp.list_tools()}

    return asyncio.run(_fetch())


def make_search_context(**overrides) -> SearchContext:
    """テスト用のデフォルト SearchContext を生成する。

    overrides で必要なフィールドだけ上書きできる。検索 retriever / orchestrator の
    各テストで重複していた _make_ctx を集約したもの。
    """
    defaults = dict(
        keywords=("alpha",),
        fts_keywords=("alpha",),
        original_keyword_count=None,
        tag_ids=None,
        entity_type=None,
        limit=10,
        offset=0,
        fetch_limit=50,
        keyword_mode="and",
        include_details=False,
        date_after=None,
        date_before=None,
        domain=None,
    )
    defaults.update(overrides)
    return SearchContext(**defaults)


def add_log(
    topic_id: int,
    title: str | None = None,
    content: str = "",
    tags: list[str] | None = None,
) -> dict:
    """単件のログ追加（add_logsのラッパー）。旧add_logと同じ戻り値形式を返す。"""
    item = {"topic_id": topic_id, "content": content}
    if title is not None:
        item["title"] = title
    if tags is not None:
        item["tags"] = tags
    result = add_logs([item])
    # バッチAPIのトップレベルエラー（バリデーションエラー等）
    if "error" in result:
        return result
    # アイテムレベルのエラー
    if result["errors"]:
        err = result["errors"][0]["error"]
        return {"error": err}
    # 成功
    return result["created"][0]


def add_decision(
    decision: str,
    reason: str,
    topic_id: int,
    tags: list[str] | None = None,
) -> dict:
    """単件の決定事項追加（add_decisionsのラッパー）。旧add_decisionと同じ戻り値形式を返す。"""
    item = {"topic_id": topic_id, "decision": decision, "reason": reason}
    if tags is not None:
        item["tags"] = tags
    result = add_decisions([item])
    # バッチAPIのトップレベルエラー
    if "error" in result:
        return result
    # アイテムレベルのエラー
    if result["errors"]:
        err = result["errors"][0]["error"]
        return {"error": err}
    # 成功
    return result["created"][0]


def insert_legacy_open_question_decision(decision: str, topic_id: int) -> int:
    """「[議論中]」で始まる decision を、旧運用で書かれた既存データとして直接作る。

    add_decisions はこの印の decision を受け付けないので、既存の行に対する読み手の
    振る舞いを確かめるテストはこれで作る。
    """
    from src.services.relation_service import _add_relation_with_conn

    conn = get_connection()
    try:
        cursor = conn.execute(
            "INSERT INTO decisions (decision, reason) VALUES (?, ?)", (decision, "理由")
        )
        decision_id = cursor.lastrowid
        assert decision_id is not None
        _add_relation_with_conn(conn, "decision", decision_id, [{"type": "topic", "ids": [topic_id]}])
        conn.commit()
        return decision_id
    finally:
        conn.close()


def assert_no_write_errors(result: dict) -> None:
    """一括書き込みAPI(add_logs/add_decisions等)の戻り値にエラーが無いことを検証する。

    トップレベルの単数形 "error" キー(バリデーションエラー等、バッチ全体の失敗)と、
    アイテム単位の複数形 "errors" キー(ロック競合等でアイテムごとに積まれる)の
    両方を見る。片方だけを見て result["created"] を触ると、実際のエラー内容が
    握りつぶされ、以降のアサーションが本来の原因と無関係な失敗
    (例: assert 0 == 3, KeyError)になる。add_log/add_decision(単数形ラッパー)が
    正規化して返す {"error": ...} 形式にも .get("errors") で同じ1本で効く。
    """
    assert "error" not in result, result["error"]
    assert not result.get("errors"), result["errors"]


def retract_decision(decision_id: int) -> dict:
    """単件のdecision取り消し（retract_serviceのラッパー）。"""
    return retract("decision", [decision_id])


@contextlib.contextmanager
def session_start_hook_env(
    db_path: str,
    *,
    extra_env: dict | None = None,
    env_remove: list | None = None,
    habits_rules_path: str | None = None,
):
    """hooks/session_start_hook.py をsubprocess起動する際のenvを組み立てるcontext manager。

    conftestのautouse fixture（_isolate_habits_rules_projection）はテストプロセス内の
    `config.HABITS_RULES_PATH` しかpatchできず、hookは別プロセスで起動するため
    isolationが伝播しない。ここでCALM_HABITS_RULES_PATHを常に明示注入することで、
    呼び出し側が何も指定しなくても実ファイル（~/.claude/rules/cc-memory-habits.md）へ
    書き込まれない構造にする。hookを起動する経路（[sys.executable, ...]直接起動・
    uv run経由の起動等）によらず、subprocess env を組む箇所はこの関数を必ず通すこと。
    生のsubprocess.run向けにenvを自前組み立てしない。

    habits_rules_path 未指定時は呼び出しごとの使い捨てディレクトリを生成し、with
    blockを抜けるときに削除する。ファイル修復の検証等で複数呼び出しにまたがって
    パスを固定したいテストは明示的に渡すこと（実ファイルパスと一致する場合は
    ValueErrorで拒否する）。
    """
    if habits_rules_path is not None and habits_rules_path == REAL_HABITS_RULES_PATH:
        raise ValueError(
            "habits_rules_path が実ファイルパス（REAL_HABITS_RULES_PATH）と一致しています。"
            "tmp_path配下の使い捨てパスを指定してください。"
        )

    env = {**os.environ, "DISCUSSION_DB_PATH": db_path}
    # runnerのOW_ROLEを継承しない（テストの決定性確保。残存env検証テストはextra_envで明示設定する）
    env.pop("OW_ROLE", None)

    cleanup_dirs: list[str] = []
    if habits_rules_path is None:
        cleanup_dir = tempfile.mkdtemp(prefix="ccm-habits-rules-")
        cleanup_dirs.append(cleanup_dir)
        habits_rules_path = str(Path(cleanup_dir) / "cc-memory-habits.md")
    env["CALM_HABITS_RULES_PATH"] = habits_rules_path

    # session_start_hook.pyはaskの通知セクション（HookState経由）を持つため、
    # 他hook（stop_hook.py等）と同じくHOOK_STATE_DIRの隔離が必要。呼び出し側が
    # extra_envで明示していない限り、使い捨てdirを既定で注入し、本番既定パス
    # （~/.claude/.claude-code-memory/state）への書き込みをテストから防ぐ。
    if not (extra_env and "HOOK_STATE_DIR" in extra_env):
        hook_state_dir = tempfile.mkdtemp(prefix="ccm-hook-state-")
        cleanup_dirs.append(hook_state_dir)
        env["HOOK_STATE_DIR"] = hook_state_dir

    if extra_env:
        env.update(extra_env)
    if env_remove:
        for key in env_remove:
            # CALM_ 系は旧名フォールバックが効くため、CALM_ 名だけ消しても
            # 呼び出し元の環境に残った CCM_ / CC_MEMORY_ 名から値が復活する。
            # 新旧まとめて落とす。それ以外の環境変数はその名前だけ落とす。
            names = env_names(key) if key.startswith(CANONICAL_PREFIX) else (key,)
            for name in names:
                env.pop(name, None)

    try:
        yield env
    finally:
        for cleanup_dir in cleanup_dirs:
            shutil.rmtree(cleanup_dir, ignore_errors=True)


def run_session_start_hook(
    db_path: str,
    *,
    extra_env: dict | None = None,
    env_remove: list | None = None,
    stdin_payload: dict | None = None,
    habits_rules_path: str | None = None,
) -> dict:
    """session_start_hook.pyを`[sys.executable, ...]`で実行しstdoutのJSONを返す。

    引数の意味はsession_start_hook_envを参照。stdoutが空の場合はstderrを含めて
    assertion messageに出す。
    """
    with session_start_hook_env(
        db_path,
        extra_env=extra_env,
        env_remove=env_remove,
        habits_rules_path=habits_rules_path,
    ) as env:
        payload_str = "{}" if stdin_payload is None else json.dumps(stdin_payload)
        result = subprocess.run(
            [sys.executable, "hooks/session_start_hook.py"],
            input=payload_str,
            capture_output=True,
            text=True,
            cwd=str(_PROJECT_ROOT),
            env=env,
        )
    stdout = result.stdout.strip()
    assert stdout, f"session_start_hook.py produced no output. stderr: {result.stderr}"
    return json.loads(stdout)


def run_hook_subprocess(
    hook_relpath: str,
    stdin_text: str,
    *,
    extra_env: dict | None = None,
) -> subprocess.CompletedProcess:
    """任意のhookスクリプトを`[sys.executable, <hook_relpath>]`でsubprocess起動する。

    session_start_hook_env/run_session_start_hook系はhooks/session_start_hook.py
    に固定でCALM_HABITS_RULES_PATH等の既定isolationを注入するが、本関数は
    起動対象を汎用化する代わりに既定値を一切注入しない（呼び出し側が渡した
    extra_envだけをos.environにマージする）。呼び出し側が既にHOOK_STATE_DIR等
    を明示している場合にそれを上書きしないための挙動である。
    """
    env = {**os.environ, **(extra_env or {})}
    return subprocess.run(
        [sys.executable, hook_relpath],
        input=stdin_text,
        capture_output=True,
        text=True,
        cwd=str(_PROJECT_ROOT),
        env=env,
    )


def run_session_start_hook_process(
    db_path: str,
    *,
    extra_env: dict | None = None,
    env_remove: list | None = None,
    stdin_payload: dict | None = None,
    habits_rules_path: str | None = None,
) -> subprocess.CompletedProcess:
    """session_start_hook.pyを実行し、生のCompletedProcess（stdout/stderr/returncode）を返す。

    stderrの内容自体を検証したいテスト（クラッシュしないことの確認等）向け。
    JSON化された結果だけで足りる場合はrun_session_start_hookを使うこと。
    """
    with session_start_hook_env(
        db_path,
        extra_env=extra_env,
        env_remove=env_remove,
        habits_rules_path=habits_rules_path,
    ) as env:
        payload_str = "{}" if stdin_payload is None else json.dumps(stdin_payload)
        return subprocess.run(
            [sys.executable, "hooks/session_start_hook.py"],
            input=payload_str,
            capture_output=True,
            text=True,
            cwd=str(_PROJECT_ROOT),
            env=env,
        )


def _write_registry_entry(session_id: str, pid: int) -> None:
    """session_aliases.json（隔離済みパス）に {cli_pid, updated_at} 行を1つ書く。

    is_session_alive が検査するフィールドのみの最小形（register_checkinが
    実際に書くフィールドの部分集合）。既存の他行は温存する。
    """
    from src.services.session_registry_service import registry_path

    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"version": 1, "sessions": {}}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    data["sessions"][session_id] = {
        "cli_pid": pid,
        "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def register_alive_heartbeat_session(session_id: str, pid: int | None = None) -> int:
    """session_id を「生存中の打刻主」として扱わせる実ファイルを書く。

    is_session_alive はCLIセッションファイル（~/.claude/sessions/<pid>.json
    相当、隔離済み）とsession_aliases.json（隔離済み）の両方を実際に読むため、
    別プロセス（subprocess起動するsession_start_hook）からも到達できるよう
    実ファイルとして書く。pid省略時は呼び出し元プロセス自身のpidを使う
    （このテストプロセスが生きている間は確実に生存しているため）。

    Returns:
        使用したpid
    """
    from src.infra.cli_session import sessions_dir

    pid = pid if pid is not None else os.getpid()
    sdir = sessions_dir()
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / f"{pid}.json").write_text(
        json.dumps({"pid": pid, "name": "test-cli", "sessionId": session_id}),
        encoding="utf-8",
    )
    _write_registry_entry(session_id, pid)
    return pid


def register_dead_heartbeat_session(session_id: str) -> int:
    """session_id の打刻主プロセスが死亡している状態にする。

    registryエントリのcli_pidが既に終了したpidを指す状態だけを作る
    （is_session_aliveはis_process_alive不成立で短絡するため、CLIセッション
    ファイルは書く必要がない）。子プロセスをwaitで刈り取ることで、
    テスト実行中に他プロセスに再利用される可能性が極小のdead pidを得る。

    Returns:
        使用した（既に死亡している）pid
    """
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    _write_registry_entry(session_id, proc.pid)
    return proc.pid
