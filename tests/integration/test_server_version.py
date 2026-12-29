"""check_inの応答に、動いているサーバーの版が出る。"""
import src.main as main
from src.infra.server_version import running_version
from src.services import checkin_notices_service
from src.services.activity_service import add_activity


def test_check_in_shows_the_running_server_version(temp_db, disable_embedding, monkeypatch):
    monkeypatch.setattr(checkin_notices_service, "server_version", "9.9.9")
    activity = add_activity(
        title="棚卸し", description="d", tags=["domain:fruit", "intent:investigate"], check_in=False)["activity_id"]
    assert main.check_in(activity)["env"]["server_version"] == "9.9.9"


def test_running_version_is_the_plugin_dir_name_or_the_commit(tmp_path):
    plugin = tmp_path / "1.2.3"
    plugin.mkdir()
    assert running_version(plugin) == "1.2.3"
    (plugin / ".git").mkdir()
    assert running_version(plugin) == "git（番号は不明）"
    assert running_version(main._SERVER_ROOT).startswith("git ")
