"""http_config のポートを環境変数で変えられることの検証。"""
import importlib

import pytest

from src import http_config


@pytest.fixture
def reload_config(monkeypatch):
    monkeypatch.delenv("CALM_HTTP_PORT", raising=False)
    monkeypatch.delenv("CALM_EMBEDDING_PORT", raising=False)
    yield lambda: importlib.reload(http_config)
    monkeypatch.undo()
    importlib.reload(http_config)


def test_defaults_when_unset(reload_config):
    cfg = reload_config()
    assert cfg.HTTP_PORT == 52837
    assert cfg.EMBEDDING_PORT == 52836


def test_env_overrides_both_ports(monkeypatch, reload_config):
    monkeypatch.setenv("CALM_HTTP_PORT", "52937")
    monkeypatch.setenv("CALM_EMBEDDING_PORT", "52936")
    cfg = reload_config()
    assert cfg.HTTP_PORT == 52937
    assert cfg.EMBEDDING_PORT == 52936


def test_empty_value_falls_back_to_default(monkeypatch, reload_config):
    monkeypatch.setenv("CALM_HTTP_PORT", "")
    assert reload_config().HTTP_PORT == 52837


def test_out_of_range_is_rejected(monkeypatch, reload_config):
    monkeypatch.setenv("CALM_HTTP_PORT", "70000")
    with pytest.raises(ValueError):
        reload_config()
