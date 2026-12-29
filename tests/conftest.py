"""pytest共通フィクスチャ。

ow workerセッション（OW_ROLE=worker）内でテストを実行すると、
hookやサービス層がworkerフロー扱いになり、通常セッション前提のテストが
非決定的に壊れる。テスト実行環境からow関連の環境変数を除去し、
どの環境で実行してもテストが決定論的に振る舞うようにする。
"""
import os
import shutil
import sqlite3
import tempfile

import pytest

_OW_ENV_KEYS = (
    "OW_ROLE",
    "OW_ALIAS",
    "OW_CHANNEL",
    "OW_TASK_N",
    "OW_ESCALATION",
)


@pytest.fixture(autouse=True)
def _isolate_habits_rules_projection(tmp_path, monkeypatch):
    """habits投影ファイルの書き込み先をテストごとの一時パスへ差し替える。

    add_habit / update_habit / add_decisions はDBコミット成功後に
    ~/.claude/rules 配下の投影ファイルへの書き出しを自動で試みる。これが無いと、
    これらを呼ぶ既存テストが軒並み実際の ~/.claude/rules/cc-memory-habits.md を
    上書きしてしまう。
    """
    import src.config as config

    monkeypatch.setattr(config, "HABITS_RULES_PATH", str(tmp_path / "cc-memory-habits.md"))


@pytest.fixture(autouse=True)
def _disable_unattended_pickup(monkeypatch):
    """テストが起動するサーバーから、実際の`claude -p`が起動しないようにする。

    サーバーの起動経路を通るテストがあると、以降のテストで回答を保存するたびに
    タイマーが走り、実行環境のclaudeを起動しうる。
    """
    monkeypatch.setenv("CALM_UNATTENDED_PICKUP", "0")


@pytest.fixture(autouse=True)
def _isolate_relay_state_dir(tmp_path, monkeypatch):
    """relay の状態ディレクトリをテストごとの一時パスへ強制する。

    declaration / inbox / sessions への書込が本番 ~/.cc-memory/relay に
    到達すると、稼働中の全セッションの relay 受信を巻き込む。ファイル単位の
    opt-in fixture は書き忘れると本番を汚しうるため、全テストで無条件に
    分離する。
    """
    monkeypatch.setenv("RELAY_STATE_DIR", str(tmp_path / "relay-state"))


@pytest.fixture(autouse=True)
def _isolate_session_registry_files(tmp_path, monkeypatch):
    """セッション別名レジストリ・CLIセッションファイルの参照先をテストごとに隔離する。

    session_start_hookの打刻生存確認（session_registry_service.is_session_alive）が
    無隔離だと実行環境の~/.cc-memory/session_aliases.jsonや~/.claude/sessionsを
    読みにいき、テストがホストマシンの実セッション状態に依存し非決定的になる。
    """
    from src.infra.cli_session import CLAUDE_SESSIONS_DIR_ENV
    from src.services.session_registry_service import REGISTRY_PATH_ENV

    monkeypatch.setenv(REGISTRY_PATH_ENV, str(tmp_path / "session_aliases.json"))
    monkeypatch.setenv(CLAUDE_SESSIONS_DIR_ENV, str(tmp_path / "claude-sessions"))


@pytest.fixture(autouse=True)
def _isolate_claude_config(tmp_path, monkeypatch):
    """記録役の起動が信頼確認を登録する~/.claude.jsonをテストごとの一時パスへ向ける。

    recorder_launcher_service.startを通るテスト（autostart hook・見張りの
    restart経路を含む）が、実行環境の~/.claude.jsonにtmpパスのエントリを
    書き足してしまうのを防ぐ。
    """
    from src.services import recorder_launcher_service

    monkeypatch.setattr(
        recorder_launcher_service, "CLAUDE_CONFIG_PATH", tmp_path / "claude.json"
    )


@pytest.fixture(autouse=True)
def _isolate_ask_notify_dir(tmp_path, monkeypatch):
    """askの通知ファイルの置き場をテストごとの一時パスへ強制する。

    askを回答・見送り・取り下げするテストは<置き場>/<ask_id>.notifyに追記する。
    既定の置き場は~/.cc-memory/asksで、稼働中のセッションのrewake hookが見張っている。
    隔離しないと、手元でテストを流すだけで同じ番号の実askに「回答された」という
    偽の通知が届き、そのaskを待つセッションが起こされうる。
    """
    monkeypatch.setenv("CALM_ASK_NOTIFY_DIR", str(tmp_path / "ask-notify"))


@pytest.fixture(autouse=True)
def _isolate_default_db_path(tmp_path, monkeypatch):
    """temp_dbを使わないテストがsrc.db経由でDBを開いても、実行環境の既定DBに届かないようにする。

    DBのパスの環境変数が無いとsrc.db.get_db_path()は既定の
    ~/.claude/.claude-code-memory/discussion.dbを返すため、temp_dbを要求しないまま
    DB接続まで進むテストが、手元の本物のDBを読んだり、無い環境では空のDBファイルを
    作ったりする。temp_dbはこの値を自分の一時DBで上書きするので、temp_dbを使う
    テストの挙動は変わらない。

    hooks/配下はCALM_DB_PATHだけを読み、DISCUSSION_DB_PATHを見ないので、この
    fixtureの対象外。hookのテストはtemp_dbかCALM_DB_PATHを自分で設定すること。
    また、テスト本体でmonkeypatch.undo()を呼ぶとこのfixtureの差し替えも外れる。
    """
    from src.env_compat import env_names

    for key in env_names("CALM_DB_PATH"):
        monkeypatch.delenv(key, raising=False)
    # 優先度の低いDISCUSSION_DB_PATHで既定を差し替える。DBのパスを自分で
    # 設定するテストは、どちらの変数で設定してもこの値より優先される。
    monkeypatch.setenv("DISCUSSION_DB_PATH", str(tmp_path / "isolated-default.db"))


@pytest.fixture(autouse=True)
def _isolate_embedding_stderr_log(tmp_path, monkeypatch):
    """embeddingサーバー起動時のstderrログの書き先をテストごとの一時パスへ向ける。

    起動処理そのものを検証するテストはPopenを差し替えても、ログファイルは
    実際に開いて見出しを書く。既定の~/.cache/cc-memory配下に書かせない。
    """
    import src.services.embedding_service as emb

    monkeypatch.setattr(
        emb, "_SERVER_STDERR_LOG_PATH", tmp_path / "embedding-server.stderr.log"
    )


@pytest.fixture(autouse=True)
def _clear_ow_env(monkeypatch):
    """ow関連の環境変数をテストごとに除去する。

    OW_ROLE=worker等が実行環境にリークしていても、テストは通常セッション
    として振る舞う。worker挙動を検証するテストは個別にenvを設定すること。
    """
    for key in _OW_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _quiet_checkin_housekeeping(monkeypatch):
    """check_inの自動クローズ（止まった作業・開発の作業）と自動の束ねを、テスト中は止める。

    どちらも既定で有効で、check_inの通知を組むたびにDBを書き換える。日付をずらした作業や
    同じタグの作業を並べる既存テストが巻き込まれないよう既定では止め、確かめるテストが
    個別に戻す。一回きりの相談・調査の自動クローズはそのまま動かす。
    """
    import src.config as config

    monkeypatch.setattr(config, "STALE_AUTOCLOSE_DAYS", 0)
    monkeypatch.setattr(config, "PROJECT_STALE_DAYS", 0)
    monkeypatch.setattr(config, "AUTO_BUNDLE", False)


@pytest.fixture(autouse=True)
def _reset_server_version(monkeypatch):
    """起動の処理を通るテストが入れたサーバーの版を、後のテストのcheck_inの応答に残さない。"""
    from src.services import checkin_notices_service, fix_check_service

    monkeypatch.setattr(checkin_notices_service, "server_version", None)
    monkeypatch.setattr(fix_check_service, "_bundled", {})


@pytest.fixture(autouse=True)
def _enable_telemetry(monkeypatch):
    """利用の記録は既定で無効なので、テスト中は有効にする。既定値を検証するテストは個別に外す。"""
    monkeypatch.setenv("CALM_TELEMETRY", "1")


@pytest.fixture(autouse=True)
def _synchronous_telemetry(monkeypatch):
    """search_telemetry 書込を同期実行に切り替える。

    本番は daemon thread で非同期書込するが、テストで daemon thread が
    生きているうちに TemporaryDirectory cleanup が走ると DB ファイルへの
    書込と rmtree が race して `OSError: Directory not empty` が出る。
    テスト中は書込スレッドを join してから search() を返すラッパに置き換え、
    レース無しで cleanup できるようにする。書込挙動自体 (Thread 生成 / daemon=True)
    は本番と同じ実装を通る (ラッパ内で original を呼ぶ) ため、
    本番の非同期性を検証するテストは join 後でも is_alive=False を assert できる。

    注意: 個別テストファイルの `capture_telemetry_threads` フィクスチャは、
    pytest のフィクスチャ適用順序上この `synchronous_wrapper` を更にラップする
    形になる。すなわち capture 側に渡ってくる thread は既にここで join() 済みで
    あり、`_wait_for_telemetry()` 側の join は実質 no-op になる。
    現状のテスト同期化はこの fixture (autouse) に依存しており、将来 autouse を
    解除する場合は capture 側でも join() を保証する必要がある。

    precedent_telemetry（pull_precedents）も同じ daemon thread 非同期書込パターンを
    踏襲しているため、同じ race を避けるために同様に同期化する。
    """
    from src.services import precedent_pull_service, search_service

    def _make_synchronous_wrapper(original):
        def synchronous_wrapper(*args, **kwargs):
            thread = original(*args, **kwargs)
            if thread is not None:
                thread.join(timeout=5.0)
            return thread

        return synchronous_wrapper

    monkeypatch.setattr(
        search_service, "_record_search_telemetry_async",
        _make_synchronous_wrapper(search_service._record_search_telemetry_async),
    )
    monkeypatch.setattr(
        precedent_pull_service, "_record_precedent_telemetry_async",
        _make_synchronous_wrapper(precedent_pull_service._record_precedent_telemetry_async),
    )


@pytest.fixture(autouse=True)
def _synchronous_fetch_telemetry(monkeypatch):
    """fetch_telemetry (get_by_ids 計装) 書込を同期実行に切り替える。

    `_synchronous_telemetry` と同じ理由（daemon thread と TemporaryDirectory cleanup
    のレース回避）で、get_by_ids を呼ぶ既存テスト全般に波及するため autouse にする。
    """
    from src.services import search_service

    original = search_service._record_fetch_telemetry_async

    def synchronous_wrapper(*args, **kwargs):
        thread = original(*args, **kwargs)
        if thread is not None:
            thread.join(timeout=5.0)
        return thread

    monkeypatch.setattr(search_service, "_record_fetch_telemetry_async", synchronous_wrapper)


@pytest.fixture(autouse=True)
def _no_background_session_touch(monkeypatch):
    """ツール呼び出しの台帳への書き込みを、別スレッドで走らせない。

    別スレッドの書き込みがテストの終わりより遅れると、片付け中の一時DBに -wal を作って
    片付けを失敗させたり、次のテストのDBに行を書いたりする。書かれた行を見るテストは
    自分で recorder を差し替えて flush() する。
    """
    from src.middleware import session_touch_middleware

    monkeypatch.setattr(
        session_touch_middleware, "_recorder", session_touch_middleware.ToolCallTouchRecorder(background=False)
    )


@pytest.fixture(autouse=True)
def _synchronous_periodic_snapshot(monkeypatch):
    """定期スナップショットの別スレッドを、呼び出し内でjoinしてから返すようにする。

    スレッドがテスト終了後も生きていると、一時ディレクトリの削除や次のテストの
    DBと競合する（`_synchronous_telemetry` と同じ理由）。
    """
    from src.services import backup_service

    original = backup_service.start_snapshot_if_due

    def synchronous_wrapper(*args, **kwargs):
        thread = original(*args, **kwargs)
        if thread is not None:
            thread.join(timeout=10.0)
        return thread

    monkeypatch.setattr(backup_service, "start_snapshot_if_due", synchronous_wrapper)


@pytest.fixture(autouse=True)
def _no_implicit_embedding_backfill(monkeypatch):
    """embeddingサーバー接続成立時に自動起動するバックフィルスレッドをテストでは起動させない。

    このスレッドはプロセスで1回だけ起動されてjoinされず、DBパスを接続のたびに
    環境変数から解決する。起動したテストの終了後も生き残り、temp_dbが切り替えた
    次のテストのDBへ書き込むため、そのテストの書き込みが database is locked で
    失敗する。バックフィル自体を検証するテストは _backfill_done=False を
    monkeypatchで明示して起動させる。
    """
    import src.services.embedding_service as emb
    monkeypatch.setattr(emb, "_backfill_done", True)
    # サーバーに繋がらなかった記録はモジュール変数に残り、次に繋がったときにバックフィルを
    # 走らせ直す。前のテストの停止状態を持ち越して起動させないよう、テストごとに下ろす
    monkeypatch.setattr(emb, "_backfill_rearm", False)


@pytest.fixture(autouse=True)
def _no_real_embedding_server(monkeypatch):
    """テストから実embeddingサーバーへ接続・spawnさせない。

    embeddingサーバーは外部境界であり、テストは mock するか未起動状態で検証する
    (docs/spec/test-convention.md §1)。境界を切らないと、add_topic/add_decisions
    等を呼ぶだけのテストが1件ごとに実モデル推論のHTTP往復を行い(ローカルでは
    開発者が起動中のサーバーに接続し、CIではワーカー初回encodeでサーバーをspawn
    してモデルロード完了まで最大30秒待つ)、件数の多いテストほど極端に遅くなる。

    ヘルスチェック(HTTP)とプロセス起動(subprocess)の2境界だけを差し替え、
    `_ensure_server_running` 自体のロジック(spawn直列化・クールダウン)は素通しする。
    embeddingありの経路を検証するテストは `_encode_batch` を mock し
    `_server_initialized=True` を立てる(test_embedding_service.py の
    mock_embedding_server fixture)か、これら境界関数を個別に monkeypatch し直す。
    """
    import src.services.embedding_service as emb
    monkeypatch.setattr(emb, "_server_initialized", False)
    monkeypatch.setattr(emb, "_last_spawn_failed_at", None)
    monkeypatch.setattr(emb, "_is_server_running", lambda: False)
    monkeypatch.setattr(emb, "_start_server", lambda: None)
    # 裏のスレッドはテストの終了後まで残りうるので、差し替えの外れた本物の起動へ進ませない
    monkeypatch.setattr(emb, "start_in_background", lambda: None)


@pytest.fixture
def disable_embedding(monkeypatch):
    """embeddingサービスを無効化する共通フィクスチャ。

    DBクエリだけで完結するロジックの検証で、embeddingサーバー未起動状態を
    決定論的に再現するために使う。ファイル側で `autouse` ラップしたい場合は
    各テストファイルでこのfixtureに依存する薄いautouse fixtureを定義する。
    """
    import src.services.embedding_service as emb
    monkeypatch.setattr(emb, "_server_initialized", False)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)


@pytest.fixture(scope="session")
def _temp_db_template(tmp_path_factory):
    """migration適用済みDBをテストセッション内で1回だけ構築するテンプレート。

    xdist使用時はワーカープロセスごとに1回構築される。init_database()は
    WALモードで接続するため、構築後に明示チェックポイントでWALをメイン
    ファイルへマージしてから返す(コピー先で-wal/-shmを気にしなくてよくする)。
    """
    from src.db import init_database
    from src.env_compat import env_restore, env_set, env_snapshot

    template_dir = tmp_path_factory.mktemp("temp_db_template")
    db_path = str(template_dir / "template.db")
    prev_path = os.environ.get("DISCUSSION_DB_PATH")
    # CALM_DB_PATH（旧名含む）が実行環境に設定されていると
    # DISCUSSION_DB_PATHより優先されるため、同じ隔離パスで上書きする。
    calm_db_path_snapshot = env_snapshot("CALM_DB_PATH")
    os.environ["DISCUSSION_DB_PATH"] = db_path
    env_set("CALM_DB_PATH", db_path)
    try:
        init_database()
    finally:
        if prev_path is None:
            os.environ.pop("DISCUSSION_DB_PATH", None)
        else:
            os.environ["DISCUSSION_DB_PATH"] = prev_path
        env_restore(calm_db_path_snapshot)

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return db_path


@pytest.fixture
def temp_db(_temp_db_template):
    """テスト用の一時SQLite DBを作成する共通フィクスチャ。

    migration適用済みのテンプレートDB(session scope、_temp_db_template)を
    コピーして構築コストを避ける。DISCUSSION_DB_PATH 環境変数を一時パスに
    切り替える。テスト終了時にtmpdirごと破棄される。
    """
    from src.env_compat import env_pop, env_set
    from src.services.checkin_tier_service import _greeted_sessions
    from src.services.tag_service import _fold_pointer_shown, _injected_tags
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        shutil.copyfile(_temp_db_template, db_path)
        for suffix in ("-wal", "-shm"):
            aux_src = _temp_db_template + suffix
            if os.path.exists(aux_src):
                shutil.copyfile(aux_src, db_path + suffix)
        os.environ["DISCUSSION_DB_PATH"] = db_path
        # CALM_DB_PATH（旧名含む）が実行環境に設定されていると
        # DISCUSSION_DB_PATHより優先されるため、同じ隔離パスで上書きする。
        env_set("CALM_DB_PATH", db_path)
        _injected_tags.clear()
        _fold_pointer_shown.clear()
        _greeted_sessions.clear()
        # 突き合わせの一致数はメモリに溜めてから書くので、前のテストの分を次のDBへ持ち越さない
        from src.services.session_notes_service import (
            _pending_counts,
            close_matcher_connection,
        )
        _pending_counts.clear()
        yield db_path
        close_matcher_connection()
        if "DISCUSSION_DB_PATH" in os.environ:
            del os.environ["DISCUSSION_DB_PATH"]
        env_pop("CALM_DB_PATH")


@pytest.fixture
def lessons_without_examples(monkeypatch):
    """教訓の例を求めずに書けるようにする。例の検査が主題でないテストで、任意の条件の教訓を用意するためのもの。

    例の検査そのものは tests/unit/test_feedback_scenes.py で確かめる。
    """
    from src.services import feedback_service

    monkeypatch.setattr(feedback_service, "_examples_json", lambda *_: None)
