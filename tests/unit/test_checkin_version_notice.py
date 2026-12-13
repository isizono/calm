"""check_inのenv.noticesの版チェック節のユニットテスト。

インストール版の解決（resolve_installed_plugin_root）をmockし、自分が動いている
ディレクトリ名との一致・不一致・解決不能の分岐を検証する。
"""
from pathlib import Path

from src.services import checkin_notices_service
from src.services.checkin_notices_service import _build_version_check_section


def _set_versions(monkeypatch, *, own: str, installed: str | None) -> None:
    monkeypatch.setattr(checkin_notices_service, "_PROJECT_ROOT", Path("/plugins/cache/calm/calm") / own)
    monkeypatch.setattr(
        checkin_notices_service,
        "resolve_installed_plugin_root",
        lambda root: None if installed is None else root.parent / installed,
    )


def test_returns_empty_when_versions_match(monkeypatch):
    _set_versions(monkeypatch, own="abc123", installed="abc123")

    assert _build_version_check_section(conn=None) == ""


def test_warns_when_versions_differ(monkeypatch):
    _set_versions(monkeypatch, own="oldver", installed="newver")

    result = _build_version_check_section(conn=None)

    assert "/restart" in result
    assert result.endswith("\n")


def test_silent_when_installed_version_unresolvable(monkeypatch):
    _set_versions(monkeypatch, own="abc123", installed=None)

    assert _build_version_check_section(conn=None) == ""
