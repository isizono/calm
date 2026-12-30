"""check_inのenv.dashboard / env.notices に出る内容の結合テスト

check_in応答に足す経路（attach_checkin_extras）をそのまま通し、実DBに仕込んだ
データがどう表示されるかを検証する。呼び出し元の識別だけを差し替える。
"""
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from src.db import get_connection
from src.services import checkin_notices_service
from tests.helpers import (
    register_alive_heartbeat_session,
    register_dead_heartbeat_session,
)


@pytest.fixture
def temp_db(_temp_db_template):
    """テスト用の一時的なデータベースを作成する"""
    import src.config
    from src.env_compat import env_pop, env_set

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
        src.config.DB_PATH = db_path
        yield db_path
        if "DISCUSSION_DB_PATH" in os.environ:
            del os.environ["DISCUSSION_DB_PATH"]
        env_pop("CALM_DB_PATH")
        src.config.DB_PATH = None


def _run_overview(session_id: str | None = None) -> str:
    """session_id（呼び出し元CLIのセッション）から見たdashboardとnoticesを連結して返す。"""
    caller = None if session_id is None else "bridge-test"
    checkin_notices_service._shown_callers.clear()
    result: dict = {}
    with (
        patch.object(checkin_notices_service.session_identity, "get_bridge_session_id", lambda: caller),
        patch.object(
            checkin_notices_service.session_identity,
            "resolve_cli_session",
            lambda bridge_id: {"cli_session_id": session_id},
        ),
    ):
        checkin_notices_service.attach_checkin_extras(result)
    env = result["env"]
    return "\n".join(env[key] for key in ("dashboard", "notices") if key in env)


def _seed_activity(title: str, status: str = "pending", domain: str = "test") -> int:
    """テスト用アクティビティを作成"""
    conn = get_connection()
    try:
        cursor = conn.execute(
            "INSERT INTO activities (title, description, status) VALUES (?, ?, ?)",
            (title, "desc", status),
        )
        activity_id = cursor.lastrowid

        # domain:タグを取得または作成
        tag_row = conn.execute(
            "SELECT id FROM tags WHERE namespace = 'domain' AND name = ?",
            (domain,),
        ).fetchone()
        if tag_row:
            tag_id = tag_row["id"]
        else:
            cursor = conn.execute(
                "INSERT INTO tags (namespace, name) VALUES ('domain', ?)",
                (domain,),
            )
            tag_id = cursor.lastrowid

        conn.execute(
            "INSERT INTO activity_tags (activity_id, tag_id) VALUES (?, ?)",
            (activity_id, tag_id),
        )
        conn.commit()
        return activity_id
    finally:
        conn.close()


def _seed_signal(kind: str, summary: str, source: str = "tool:test") -> int:
    """テスト用シグナル（status='new'）を作成する"""
    from src.services.signal_service import record_signal

    result = record_signal(kind, summary, source=source)
    return result["id"]


def _seed_topic(title: str) -> int:
    """テスト用トピックを作成"""
    conn = get_connection()
    try:
        cursor = conn.execute(
            "INSERT INTO discussion_topics (title, description) VALUES (?, ?)",
            (title, "desc"),
        )
        topic_id = cursor.lastrowid
        conn.commit()
        return topic_id
    finally:
        conn.close()


def _seed_habit(content: str, active: int = 1) -> int:
    """テスト用振る舞いを作成"""
    conn = get_connection()
    try:
        cursor = conn.execute(
            "INSERT INTO habits (content, active) VALUES (?, ?)",
            (content, active),
        )
        habit_id = cursor.lastrowid
        conn.commit()
        return habit_id
    finally:
        conn.close()


class TestOverviewBasic:
    """基本的な出力テスト"""

    def test_empty_db_returns_empty_context(self, temp_db):
        """データが空の場合、ヘッダを持つ動的な節（アクティビティ一覧見出し・
        振る舞い）は出力されない。アクティビティ一覧の固定ナビ（check_in導線）は
        activityが0件でも常に出力される"""
        # 初期データを削除
        conn = get_connection()
        try:
            conn.execute("DELETE FROM habits")
            conn.execute("DELETE FROM discussion_topics")
            conn.execute("DELETE FROM activities")
            conn.commit()
        finally:
            conn.close()

        result = _run_overview()

        context = result
        assert "check_in（なければ作成 — activity-start）" in context
        assert "# アクティビティ一覧" not in context
        assert "振る舞い" not in context


class TestOverviewActivities:
    """アクティビティ一覧の注入テスト"""

    def test_activities_section_present(self, temp_db):
        """アクティブなアクティビティがあればアクティビティ一覧セクションが含まれる"""
        _seed_activity( "[作業] テスト実装", status="in_progress")

        result = _run_overview()
        context = result

        assert "# アクティビティ一覧" in context
        assert "テスト実装" in context

    def test_pending_pinned_activity_shown(self, temp_db):
        """pinned な pending アクティビティは階層2条件を満たし個別表示される"""
        activity_id = _seed_activity("[設計] 設計作業", status="pending")
        topic_id = _seed_topic("pin source")
        _add_pin_activity("topic", topic_id, activity_id)

        result = _run_overview()
        context = result

        assert "設計作業" in context

    def test_pending_non_pinned_activity_hidden_and_counted_in_nav(self, temp_db):
        """pinnedでもin_progressでもないpendingアクティビティは階層2に入らず、
        末尾『未表示』節のdomain内訳としてのみ反映される（階層1・2とも0件でも
        未表示があればヘッダは出る）"""
        _seed_activity("[設計] 設計作業", status="pending")

        result = _run_overview()
        context = result

        assert "# アクティビティ一覧" in context
        assert "## 優先" not in context
        assert "## 未表示 1件" in context
        assert "test 1件：[設計] 設計作業" in context

    def test_completed_activity_not_shown(self, temp_db):
        """completedアクティビティは表示されない"""
        _seed_activity( "[作業] 完了済み", status="completed")

        # 初期振る舞いデータ削除
        conn = get_connection()
        try:
            conn.execute("DELETE FROM habits")
            conn.commit()
        finally:
            conn.close()

        result = _run_overview()
        context = result

        assert "完了済み" not in context


class TestOverviewTopicsRemoved:
    """トピック一覧が廃止されていることのテスト"""

    def test_topics_section_not_present(self, temp_db):
        """トピックがあってもトピック一覧セクションは表示されない"""
        _seed_topic("テストトピック")

        result = _run_overview()
        context = result

        assert "# トピック一覧" not in context
        assert "テストトピック" not in context


class TestOverviewDuplicateActivities:
    """複数domainに属するアクティビティの重複排除テスト"""

    def _seed_activity_multi_domain(self, title: str, domains: list[str], status: str = "in_progress") -> int:
        """複数domainに属するアクティビティを作成"""
        conn = get_connection()
        try:
            cursor = conn.execute(
                "INSERT INTO activities (title, description, status) VALUES (?, ?, ?)",
                (title, "desc", status),
            )
            activity_id = cursor.lastrowid

            for domain in domains:
                tag_row = conn.execute(
                    "SELECT id FROM tags WHERE namespace = 'domain' AND name = ?",
                    (domain,),
                ).fetchone()
                if tag_row:
                    tag_id = tag_row["id"]
                else:
                    cursor = conn.execute(
                        "INSERT INTO tags (namespace, name) VALUES ('domain', ?)",
                        (domain,),
                    )
                    tag_id = cursor.lastrowid

                conn.execute(
                    "INSERT INTO activity_tags (activity_id, tag_id) VALUES (?, ?)",
                    (activity_id, tag_id),
                )
            conn.commit()
            return activity_id
        finally:
            conn.close()

    def test_multi_domain_activity_shown_once(self, temp_db):
        """複数domainに属するアクティビティは1回だけ表示される"""
        activity_id = self._seed_activity_multi_domain(
            "[作業] 重複テスト", ["alpha", "beta"]
        )

        result = _run_overview()
        context = result

        # アクティビティIDが1回だけ出現する
        assert context.count(f"#{activity_id} ") == 1


class TestOverviewTier2AndFixedNav:
    """階層3・4廃止後のダッシュボード（階層1・2の個別表示 + 末尾固定ナビ）のテスト"""

    def test_legacy_sections_removed(self, temp_db):
        """旧『直近作成(24h以内)』『スコアリング対象』のフラット2分割は出力されない"""
        _seed_activity("[作業] 普通の作業", status="in_progress")

        result = _run_overview()
        context = result

        assert "## \U0001f195 直近作成（24h以内）" not in context
        assert "## スコアリング対象" not in context

    def test_stats_line_no_longer_emitted(self, temp_db):
        """旧統計行（他: ... → check_in・get_activitiesで確認）は出力されない"""
        _seed_activity("[作業] 優先タスク", status="in_progress")
        stale_id = _seed_activity("[作業] 古いpending", status="pending")
        old_iso = (datetime.now(UTC) - timedelta(days=45)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        _set_updated_at(stale_id, old_iso)

        result = _run_overview()
        context = result

        assert "→ check_in・get_activitiesで確認" not in context
        assert "直近24h" not in context
        assert "30日以内" not in context

    def test_stale_non_pinned_pending_hidden_and_counted_in_nav(self, temp_db):
        """in_progressでもpinnedでもないpending（7日超はもちろん7日以内でも）
        は階層2に入らず、末尾『未表示』節のdomain内訳にのみ反映される"""
        excluded_id = _seed_activity("[作業] 古すぎタスク", status="pending")
        old_iso = (datetime.now(UTC) - timedelta(days=45)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        _set_updated_at(excluded_id, old_iso)

        result = _run_overview()
        context = result

        assert f"#{excluded_id} " not in context
        assert "## 未表示 1件" in context
        assert "test 1件：[作業] 古すぎタスク" in context

    def test_heartbeat_section_unaffected_by_tier3_4_removal(self, temp_db):
        """heartbeat (別セッション) セクションは階層3・4廃止の影響を受けない"""
        activity_id = _seed_activity("[作業] heartbeat作業", status="in_progress")
        _set_heartbeat(activity_id, session_id="sess-hb-unaffected")
        register_alive_heartbeat_session("sess-hb-unaffected")

        result = _run_overview()
        context = result

        assert "## 作業中（別セッション）" in context
        heartbeat_idx = context.index("## 作業中（別セッション）")
        assert f"#{activity_id} " in context[heartbeat_idx:]
        assert context.count(f"#{activity_id} ") == 1

    def test_priority_tier_lists_all_entries_flat(self, temp_db):
        """階層 2『優先』は flat リストで、全件が `#id title` の行として出る
        （通し番号・状態マーカーは廃止済み）"""
        a1 = _seed_activity("[作業] A-1", status="in_progress")
        a2 = _seed_activity("[作業] A-2", status="in_progress")
        b1 = _seed_activity("[作業] B-1", status="in_progress")

        result = _run_overview()
        context = result

        for activity_id in (a1, a2, b1):
            assert f"- #{activity_id} " in context

    def test_deterministic_render_notice_present(self, temp_db):
        """通常アクティビティが1件以上あれば末尾固定文が付く"""
        _seed_activity("[作業] 通常タスク", status="in_progress")

        result = _run_overview()
        context = result

        assert "決定論的に組み立てた表示用 markdown" in context
        assert "再フォーマットや優先順の再評価をせず" in context

    def test_scoring_instructions_absent(self, temp_db):
        """旧スコアリング指示文は出力されない"""
        _seed_activity("[作業] タスク", status="in_progress")

        result = _run_overview()
        context = result

        assert "# スコアリング指示" not in context
        assert "優先度の高い上位5件を選び" not in context

    def test_fixed_nav_present_when_tier2_populated(self, temp_db):
        """階層2に表示があっても、固定ナビ（check_in導線）は末尾に出続ける"""
        _seed_activity("[作業] 優先タスク", status="in_progress")

        result = _run_overview()
        context = result

        assert "check_in（なければ作成 — activity-start）" in context


def _set_heartbeat(activity_id: int, session_id: str | None) -> None:
    """activity の heartbeat を「今」に更新し session_id を同梱する"""
    now_iso = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE activities SET last_heartbeat_at = ?, last_heartbeat_session_id = ? WHERE id = ?",
            (now_iso, session_id, activity_id),
        )
        conn.commit()
    finally:
        conn.close()


class TestOverviewSelfSessionHeartbeat:
    """P1-7: 自セッション自身の heartbeat を「別セッション扱い」しない"""

    def test_self_session_heartbeat_not_in_other_session_block(self, temp_db):
        """呼び出し元のsession_id と一致する heartbeat は「## 作業中（別セッション）」に出ない"""
        activity_id = _seed_activity("[作業] 自セッション中", status="in_progress")
        _set_heartbeat(activity_id, session_id="sess-self")
        register_alive_heartbeat_session("sess-self")  # 自セッション判定単体で弾かれることを見る

        result = _run_overview(session_id="sess-self")
        context = result

        # 「別セッション」ブロック自体が出ないか、出ても対象 activity が含まれない
        if "## 作業中（別セッション）" in context:
            other_block_start = context.index("## 作業中（別セッション）")
            # 直後セクションまでで切り出す
            tail = context[other_block_start:]
            next_section = tail.find("\n## ", 1)
            other_block = tail if next_section == -1 else tail[:next_section]
            assert f"#{activity_id} " not in other_block, (
                "自セッションの heartbeat が「作業中（別セッション）」に出てしまっている"
            )

    def test_other_session_heartbeat_in_other_session_block(self, temp_db):
        """別 session_id かつ打刻主が生存中の heartbeat は「## 作業中（別セッション）」に出る"""
        activity_id = _seed_activity("[作業] 別セッション中", status="in_progress")
        _set_heartbeat(activity_id, session_id="sess-other")
        register_alive_heartbeat_session("sess-other")

        result = _run_overview(session_id="sess-self")
        context = result

        assert "## 作業中（別セッション）" in context
        heartbeat_idx = context.index("## 作業中（別セッション）")
        assert f"#{activity_id} " in context[heartbeat_idx:], (
            "他セッション heartbeat が「作業中（別セッション）」に出ていない"
        )

    def test_null_session_id_is_undeterminable_and_hidden(self, temp_db):
        """last_heartbeat_session_id=NULL（カラム導入前データ）は生存確認不能として
        別セッション扱いにしない（判定不能は死亡側に倒す）。activity自体は
        in_progressなので階層2『優先』には残る"""
        activity_id = _seed_activity("[作業] 旧データ", status="in_progress")
        _set_heartbeat(activity_id, session_id=None)

        result = _run_overview(session_id="sess-self")
        context = result

        assert "## 作業中（別セッション）" not in context
        assert f"#{activity_id} " in context

    def test_no_stdin_session_id_keeps_other_session_block(self, temp_db):
        """呼び出し元のsession_id が分からない場合は自セッション照合不能 → 生存中なら
        従来通り別セッション扱い"""
        activity_id = _seed_activity("[作業] sid不明", status="in_progress")
        _set_heartbeat(activity_id, session_id="sess-anything")
        register_alive_heartbeat_session("sess-anything")

        result = _run_overview()
        context = result

        assert "## 作業中（別セッション）" in context
        heartbeat_idx = context.index("## 作業中（別セッション）")
        assert f"#{activity_id} " in context[heartbeat_idx:]

    def test_dead_other_session_heartbeat_hidden(self, temp_db):
        """別 session_id でも打刻主プロセスが死亡していれば別セッション扱いにしない"""
        activity_id = _seed_activity("[作業] 死んだ別セッション", status="in_progress")
        _set_heartbeat(activity_id, session_id="sess-dead")
        register_dead_heartbeat_session("sess-dead")

        result = _run_overview(session_id="sess-self")
        context = result

        assert "## 作業中（別セッション）" not in context
        assert f"#{activity_id} " in context

    def test_unregistered_other_session_heartbeat_hidden(self, temp_db):
        """別名ファイルにエントリが無い session_id（判定不能）は別セッション扱いにしない"""
        activity_id = _seed_activity("[作業] 未登録の別セッション", status="in_progress")
        _set_heartbeat(activity_id, session_id="sess-unregistered")
        # register_alive/dead のいずれも呼ばない = session_aliases.json にエントリが無い

        result = _run_overview(session_id="sess-self")
        context = result

        assert "## 作業中（別セッション）" not in context
        assert f"#{activity_id} " in context


def _set_updated_at(activity_id: int, updated_at_iso: str) -> None:
    """アクティビティのupdated_atを指定値に上書きする"""
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE activities SET updated_at = ? WHERE id = ?",
            (updated_at_iso, activity_id),
        )
        conn.commit()
    finally:
        conn.close()


def _set_created_at(activity_id: int, created_at_iso: str) -> None:
    """アクティビティのcreated_atを指定値に上書きする"""
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE activities SET created_at = ? WHERE id = ?",
            (created_at_iso, activity_id),
        )
        conn.commit()
    finally:
        conn.close()


def _add_pin_activity(source_type: str, source_id, target_activity_id: int) -> None:
    """pins テーブルに source → target_activity のpinを挿入する"""
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO pins (source_type, source_id, target_type, target_id) "
            "VALUES (?, ?, 'activity', ?)",
            (source_type, source_id, target_activity_id),
        )
        conn.commit()
    finally:
        conn.close()


def _add_activity_dependency(dependent_id: int, dependency_id: int) -> None:
    """activity_dependencies テーブルに依存関係を挿入する"""
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO activity_dependencies (dependent_id, dependency_id) "
            "VALUES (?, ?)",
            (dependent_id, dependency_id),
        )
        conn.commit()
    finally:
        conn.close()


class TestOverviewTier1And2:
    """階層1（作業中別セッション）・階層2（優先）の個別表示 + 末尾固定ナビのテスト"""

    def _seed_old_activity(
        self,
        title: str,
        status: str = "pending",
        days_ago: int = 3,
    ) -> int:
        """created_at / updated_at を N 日前に設定した activity を作成する"""
        activity_id = _seed_activity(title, status=status)
        iso = (datetime.now(UTC) - timedelta(days=days_ago)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        _set_created_at(activity_id, iso)
        _set_updated_at(activity_id, iso)
        return activity_id

    def test_tier_sections_in_expected_order(self, temp_db):
        """階層 1（別セッション）→ 階層 2（優先）→ 末尾固定文・固定ナビの順で出る"""
        heartbeat_id = _seed_activity("[作業] heartbeat別", status="in_progress")
        _set_heartbeat(heartbeat_id, session_id="sess-other")
        register_alive_heartbeat_session("sess-other")

        priority_id = _seed_activity("[作業] 優先タスク", status="in_progress")

        recent_id = _seed_activity("[作業] 新着タスク", status="pending")
        other_id = self._seed_old_activity("[作業] 過去タスク")

        result = _run_overview(session_id="sess-self")
        context = result

        idx_tier1 = context.index("## 作業中（別セッション）")
        idx_tier2 = context.index("## 優先")
        idx_nav = context.index("check_in（なければ作成 — activity-start）")

        assert idx_tier1 < idx_tier2 < idx_nav
        assert f"#{heartbeat_id} " in context[idx_tier1:idx_tier2]
        assert f"#{priority_id} " in context[idx_tier2:idx_nav]
        # recent_id・other_id はいずれも in_progress でも pinned でもない
        # pending のため階層2に入らず、末尾『未表示』節のdomain内訳にのみ反映される
        assert f"#{recent_id} " not in context
        assert f"#{other_id} " not in context
        assert "## 未表示 2件" in context
        assert "新着タスク" in context
        assert "過去タスク" in context

    def test_pinned_pending_activity_in_priority_tier(self, temp_db):
        """pinned な pending activity は階層 2『優先』に入る。📌 マーカー付き"""
        pinned_id = self._seed_old_activity("[作業] 保留中の優先", status="pending")
        source_topic_id = _seed_topic("pin source topic")
        _add_pin_activity("topic", source_topic_id, pinned_id)

        result = _run_overview()
        context = result

        assert "## 優先" in context
        idx_tier2 = context.index("## 優先")
        idx_next = context.find("\n## ", idx_tier2 + 1)
        tier2_block = context[idx_tier2:] if idx_next == -1 else context[idx_tier2:idx_next]

        assert f"#{pinned_id} " in tier2_block, "pinned pending が階層 2 に入っていない"
        assert "\U0001f4cc" in tier2_block, "📌 マーカーが階層 2 に出ていない"

        for line in tier2_block.splitlines():
            if f"#{pinned_id} " in line:
                assert "\U0001f4cc" in line, "対象 pinned 行に 📌 が付いていない"
                break

    def test_tier2_pinned_precedes_newer_in_progress(self, temp_db):
        """階層 2 内で pinned は updated_at が古くても新しい in_progress より上位に来る"""
        old_pinned_id = self._seed_old_activity(
            "[作業] 古い pinned", status="pending", days_ago=3
        )
        source_topic_id = _seed_topic("pin source topic")
        _add_pin_activity("topic", source_topic_id, old_pinned_id)

        new_ip_id = _seed_activity("[作業] 新しい進行中", status="in_progress")

        result = _run_overview()
        context = result

        idx_tier2 = context.index("## 優先")
        idx_next = context.find("\n## ", idx_tier2 + 1)
        tier2_block = context[idx_tier2:] if idx_next == -1 else context[idx_tier2:idx_next]

        old_pos = tier2_block.index(f"#{old_pinned_id} ")
        new_pos = tier2_block.index(f"#{new_ip_id} ")
        assert old_pos < new_pos, (
            "pinned が新しい in_progress より下位に出ている（pinned-first 順序違反）"
        )

    def test_meta_line_shown_only_when_blocked_by_present(self, temp_db):
        """階層 2 で blocked_by 未解決の依存があるときのみ meta 行が出る"""
        blocker_id = _seed_activity("[作業] blocker", status="pending")
        blocked_id = _seed_activity("[作業] blocked", status="in_progress")
        _add_activity_dependency(blocked_id, blocker_id)

        plain_id = _seed_activity("[作業] plain", status="in_progress")

        result = _run_overview()
        context = result

        lines = context.splitlines()
        blocked_line_idx = None
        plain_line_idx = None
        for i, line in enumerate(lines):
            if f"#{blocked_id} " in line and line.lstrip().startswith("- "):
                blocked_line_idx = i
            if f"#{plain_id} " in line and line.lstrip().startswith("- "):
                plain_line_idx = i
        assert blocked_line_idx is not None, "blocked activity の行が見つからない"
        assert plain_line_idx is not None, "plain activity の行が見つからない"

        assert lines[blocked_line_idx + 1].strip().startswith("blocked_by:")
        assert "blocker" in lines[blocked_line_idx + 1]

        next_after_plain = lines[plain_line_idx + 1] if plain_line_idx + 1 < len(lines) else ""
        assert not next_after_plain.strip().startswith("blocked_by:"), (
            "blocked_by 無しの activity に meta 行が出てしまっている"
        )

    def test_pinned_overflow_appears_in_fixed_nav(self, temp_db):
        """pinned が階層 2 の上限(5)を溢れると、60日decay圏内でも階層2からは外れ、
        固定ナビの未表示件数句（pinned内訳）に計上される"""
        source_topic_id = _seed_topic("pin source topic")

        # 階層 2 の上限 5 件を埋める pinned（updated_at は新しめ）
        for i in range(5):
            filler_id = self._seed_old_activity(
                f"[作業] pinned filler {i}", status="pending", days_ago=2
            )
            _add_pin_activity("topic", source_topic_id, filler_id)

        # updated_at が最も古く（45日前、60日decay圏内）階層 2 上位 5 件から溢れる pinned
        stale_id = self._seed_old_activity(
            "[作業] 溢れたpinned", status="pending", days_ago=45
        )
        _add_pin_activity("topic", source_topic_id, stale_id)

        result = _run_overview()
        context = result

        # 階層 2『優先』には上位 5 件のみ入り、最古の pinned は溢れている
        idx_tier2 = context.index("## 優先")
        idx_next = context.find("\n## ", idx_tier2 + 1)
        tier2_block = (
            context[idx_tier2:] if idx_next == -1 else context[idx_tier2:idx_next]
        )
        assert f"#{stale_id} " not in tier2_block, (
            "溢れた pinned が階層 2 の上限を無視して入っている"
        )

        # 溢れた pinned はどの階層にも個別出現せず、末尾『未表示』節のdomain内訳
        # として脱落せずに残っている（脱落バグ回帰）
        assert f"#{stale_id} " not in context
        assert "## 未表示 1件" in context
        assert "test 1件：[作業] 溢れたpinned" in context

    def test_pinned_heartbeat_activity_shows_pin_marker_in_tier1(self, temp_db):
        """pinned かつ別セッション heartbeat の activity は階層 1 で 📌 付きで出る"""
        heartbeat_id = _seed_activity("[作業] pinned heartbeat", status="in_progress")
        _set_heartbeat(heartbeat_id, session_id="sess-other")
        register_alive_heartbeat_session("sess-other")
        source_topic_id = _seed_topic("pin source topic")
        _add_pin_activity("topic", source_topic_id, heartbeat_id)

        result = _run_overview(session_id="sess-self")
        context = result

        assert "## 作業中（別セッション）" in context
        idx_tier1 = context.index("## 作業中（別セッション）")
        idx_next = context.find("\n## ", idx_tier1 + 1)
        tier1_block = (
            context[idx_tier1:] if idx_next == -1 else context[idx_tier1:idx_next]
        )

        target_line = None
        for line in tier1_block.splitlines():
            if f"#{heartbeat_id} " in line:
                target_line = line
                break
        assert target_line is not None, "pinned heartbeat が階層 1 に出ていない"
        assert "\U0001f4cc" in target_line, "階層 1 の pinned 行に 📌 が付いていない"


class TestOverviewOrchChildTree:
    """goal_conditions（bound_type='activity'）から組み立てる親子ツリーのE2Eテスト

    ユニットテスト（tests/unit/test_active_context.py）が判定ロジックの
    詳細を担うため、ここではcheck_in応答に足す経路の配線の疎通のみ確認する。
    """

    def test_open_child_rendered_under_parent_via_subprocess(self, temp_db):
        """check_in応答のdashboardでも、未完了の子が親の下にツリーで出る"""
        from src.services import goal_service
        from src.services.dashboard_service import _LEGEND_LINE

        parent_id = _seed_activity("[統合] 親orch", status="in_progress")
        child_id = _seed_activity("[作業] 未着手の子", status="in_progress")

        set_result = goal_service.set_goal(
            parent_id,
            {
                "new": {
                    "handle": "e2e-orch-child-tree",
                    "statement": "子が終わる",
                    "conditions": [
                        {
                            "statement": "子が終わる", "actor": "claude",
                            "bound": {"type": "activity", "id": child_id},
                        }
                    ],
                }
            },
        )
        assert "error" not in set_result

        result = _run_overview()
        context = result

        assert "## 優先" in context
        assert f"- #{child_id} " not in context, "子が親から独立した行として出ている"
        assert f"  └- ▷ #{child_id} [作業] 未着手の子" in context
        assert "▷1" in context
        assert _LEGEND_LINE in context


class TestOverviewSignals:
    """未トリアージシグナルの1行表示テスト"""

    def test_no_signals_section_absent(self, temp_db):
        """新規シグナルが0件のときセクション自体が出ない"""
        result = _run_overview()
        context = result

        assert "未トリアージのシグナル" not in context

    def test_new_signal_shown_with_count(self, temp_db):
        """新規シグナルが1件以上あるとき件数付きで1行表示される"""
        _seed_signal("machine_error", "boom")

        result = _run_overview()
        context = result

        assert "未トリアージのシグナル: 1件 (machine_error 1) → get_signals で確認" in context

    def test_signal_breakdown_by_kind(self, temp_db):
        """複数kindのシグナルが件数内訳付きで表示される"""
        _seed_signal("machine_error", "boom 1")
        _seed_signal("machine_error", "boom 2")
        _seed_signal("friction", "使いにくい")

        result = _run_overview()
        context = result

        assert "未トリアージのシグナル: 3件" in context
        assert "machine_error 2" in context
        assert "friction 1" in context

    def test_triaged_signal_not_counted(self, temp_db):
        """status='new'以外のシグナルは件数に含まれない"""
        from src.services.signal_service import update_signal

        signal_id = _seed_signal("machine_error", "boom")
        update_signal(signal_id, status="dismissed")

        result = _run_overview()
        context = result

        assert "未トリアージのシグナル" not in context

    def test_custom_kind_folded_in_breakdown(self, temp_db):
        """custom:プレフィックスのkindは個別名を出さず「custom N」の1項目に畳まれる"""
        _seed_signal("machine_error", "boom")
        _seed_signal("custom:rule_conflict", "外部ルール衝突")
        _seed_signal("custom:other_thing", "別のカスタム観測")

        result = _run_overview()
        context = result

        assert "未トリアージのシグナル: 3件 (machine_error 1 / custom 2) → get_signals で確認" in context
        assert "custom:rule_conflict" not in context
        assert "custom:other_thing" not in context

    def test_custom_only_breakdown(self, temp_db):
        """custom以外のkindが無いときもbreakdownは「custom N」だけになる"""
        _seed_signal("custom:rule_conflict", "外部ルール衝突")

        result = _run_overview()
        context = result

        assert "未トリアージのシグナル: 1件 (custom 1) → get_signals で確認" in context

    def test_argument_mistakes_are_not_counted(self, temp_db):
        """ツール引数の渡し間違い（検証エラーと案内つきエラー）は、件数にも内訳にも入らない"""
        _seed_signal("machine_error", "ValidationError: 1 validation error for call[get_logs]\noffset")
        _seed_signal("machine_error", "ToolError: get_by_ids: 必須引数 items がありません。正しい呼び方: ...")
        assert "未トリアージのシグナル" not in _run_overview()

        _seed_signal("machine_error", "ValueError: 検索索引の不整合")
        _seed_signal("friction", "ValidationError: 1 validation error for call[get_logs] が分かりにくい")
        # audit_workflowが数えるのはツール呼び出しの行だけなので、それ以外の行はここに残す
        _seed_signal("machine_error", "ValidationError: 1 validation error for call[get_map]", source="hook:preblock")
        assert "未トリアージのシグナル: 3件 (friction 1 / machine_error 2)" in _run_overview()


class TestOverviewContextBudget:
    """dashboard + notices全体の字数回帰テスト

    構造部分（一覧・固定ナビ・末尾固定文等）の膨張を検知することが目的。
    本番相当のデータ量（habitsの大量投入等）による超過は別途の運用課題であり、
    ここでは標準的な小規模fixtureでの構造コストのみを検査する。
    """

    def test_standard_fixture_context_within_budget(self, temp_db):
        """habits数件・activity数件+pinned1件程度の標準fixtureで
        dashboard + noticesの合計が1,900字以下である"""
        for i in range(3):
            _seed_activity(f"[作業] 通常タスク{i}", status="in_progress")

        pinned_id = _seed_activity("[設計] pinned設計作業", status="pending")
        topic_id = _seed_topic("pin source")
        _add_pin_activity("topic", topic_id, pinned_id)

        for i in range(2):
            _seed_habit(f"標準的な長さの振る舞い内容その{i}")

        result = _run_overview()
        context = result

        assert len(context) <= 1900, (
            f"出力が1,900字を超えている（実測{len(context)}字）"
        )


class TestOverviewNoGoalInjection:
    """一覧はgoalの本体を出さない。goal付きのactivityが存在していても、その
    終了条件・次の一手はdashboardに出ない（goalブロックの配達はcontrol.goalが担う）。
    """

    def test_goal_block_not_injected_at_session_start(self, temp_db):
        """goal付きactivityがあってもdashboardにgoalの本体・次の一手が出ない"""
        from src.services import goal_service

        activity_id = _seed_activity("[作業] goal付きタスク", status="in_progress")
        set_result = goal_service.set_goal(
            activity_id,
            {
                "new": {
                    "handle": "overview-no-inject",
                    "statement": "この一文は一覧には出てはならない",
                    "conditions": [
                        {"statement": "Claudeが自力で進められる条件", "actor": "claude"}
                    ],
                }
            },
        )
        assert "error" not in set_result

        result = _run_overview()
        context = result

        assert "overview-no-inject" not in context
        assert "この一文は一覧には出てはならない" not in context
        assert "Claudeが自力で進められる条件" not in context
        assert "goal_id_raw" not in context


@pytest.mark.parametrize(("days", "status"), [(None, "shelved"), ("0", "in_progress"), ("30", "in_progress")])
def test_oneoff_autoclose_follows_env_var(temp_db, days, status):
    """CALM_ONEOFF_AUTOCLOSE_DAYSが未設定なら20日止まった一回きりの相談を閉じ、0と30なら閉じない。"""
    from src.services.activity_service import add_activity, update_activity

    activity_id = add_activity(
        "観葉植物の相談", "d", ["domain:chat", "intent:discuss"], check_in=False
    )["activity_id"]
    update_activity(activity_id, status="in_progress")
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE activities SET updated_at = datetime('now', '-20 days'), "
            "created_at = datetime('now', '-20 days'), resumed_at = NULL WHERE id = ?",
            (activity_id,),
        )
        conn.commit()
        env = dict(os.environ, DISCUSSION_DB_PATH=temp_db)
        env.pop("CALM_ONEOFF_AUTOCLOSE_DAYS", None)
        if days is not None:
            env["CALM_ONEOFF_AUTOCLOSE_DAYS"] = days
        script = (
            "from src.services import checkin_notices_service as s\n"
            "r = {}\n"
            "s.attach_checkin_extras(r)\n"
            "print(r['env'].get('notices', ''))"
        )
        context = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", script],
            cwd=Path(__file__).resolve().parents[2],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout
        row = conn.execute("SELECT status FROM activities WHERE id = ?", (activity_id,)).fetchone()
    finally:
        conn.close()

    assert row["status"] == status
    assert ("観葉植物の相談（shelved）" in context) == (status == "shelved")
