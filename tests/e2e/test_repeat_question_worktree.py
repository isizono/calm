"""直していない二度聞きが、同じリポジトリの別の worktree の窓に届き、別のリポジトリには届かないテスト（実際の git で見る）"""
import contextlib
import subprocess

from src.db import get_connection
from src.services import breach_service, repeat_question_service
from src.services.activity_service import add_activity


def _activity(title: str, domain: str) -> int:
    return add_activity(title, "d", [f"domain:{domain}", "intent:discuss"], check_in=False)["activity_id"]


def test_unfixed_repeat_reaches_other_worktree_but_not_other_repo(temp_db, tmp_path):
    repo, tree, other = tmp_path / "repo", tmp_path / "tree", tmp_path / "other"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for path in (repo, other):
        subprocess.run([*git, "init", "-q", str(path)], check=True)
    subprocess.run([*git, "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run([*git, "-C", str(repo), "worktree", "add", "-q", str(tree)], check=True)

    first, later = _activity("書き出し", "todo"), _activity("別の作業", "todo")
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        for session_id, cwd, act in (("s-a", repo, first), ("s-b", tree, None), ("s-c", other, None)):
            conn.execute(
                "INSERT INTO sessions (session_id, id_kind, cwd, last_checkin_activity_id) VALUES (?, 'bridge', ?, ?)",
                (session_id, str(cwd), act),
            )
        repeat_question_service.queue(
            conn, "precedent_miss", "二度聞き: CSVの区切り文字", detail="セミコロン", context={"route": "A"}, session_id="s-a"
        )
        # 前の窓の知らせも、別の worktree に届く
        assert len(breach_service.recent_unreturned(conn, str(tree))) == 1
        assert breach_service.recent_unreturned(conn, str(other)) == []

        # 何日たっても、直すまで出る。リポジトリが分かっていれば、分野のタグが同じでも別のリポジトリには出さない
        conn.execute("UPDATE signal_events SET first_seen_at = datetime('now', '-9 days')")
        assert len(repeat_question_service.unfixed_for_activity(conn, later, "s-b")["items"]) == 1
        assert repeat_question_service.unfixed_for_activity(conn, later, "s-c") is None
