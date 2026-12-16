"""廃止した設定が設定されていたら、起動時に知らせるための判定のテスト。"""
from src import config


def test_removed_setting_in_use_is_reported(monkeypatch):
    monkeypatch.setenv("CALM_CHECKIN_PINNED_SLOT_CHARS", "1000")
    names = [name for name, _ in config.removed_settings_in_use()]
    assert names == ["CALM_CHECKIN_PINNED_SLOT_CHARS"]


def test_falsification_nothing_reported_when_unset(monkeypatch):
    from src.env_compat import env_names

    for name in env_names("CALM_CHECKIN_PINNED_SLOT_CHARS"):
        monkeypatch.delenv(name, raising=False)
    assert config.removed_settings_in_use() == []


def test_removed_peer_nudge_flag_in_use_is_reported(monkeypatch):
    """他セッションへの声かけ誘導の旗は廃止した。立てたままの環境では起動時に知らせる。"""
    monkeypatch.setenv("CALM_PEER_NUDGE_ENABLED", "1")
    names = [name for name, _ in config.removed_settings_in_use()]
    assert "CALM_PEER_NUDGE_ENABLED" in names
