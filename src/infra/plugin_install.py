"""Claude Codeが現在有効としているプラグインのインストール先を解決する。

プラグインキャッシュ配置では、自分がバンドルされているディレクトリ
（`.../plugins/cache/<marketplace>/<plugin>/<version>/`）は起動時点のスナップ
ショットであり、`claude plugin update`等で別バージョンに切り替わっていても
そのプロセスの生存中は古いバージョンを指し続ける。本モジュールは
`~/.claude/plugins/installed_plugins.json`を都度読み直すことで、呼び出し時点の
「現在有効なバージョン」を得る手段を提供する。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from src.env_compat import env_get

INSTALLED_PLUGINS_PATH_ENV = "CALM_INSTALLED_PLUGINS_PATH"


def venv_python(root: Path) -> Path:
    """`root`の`uv sync`が作るvenvのPython。置き場所はOSで違う。"""
    if sys.platform == "win32":
        return root / ".venv" / "Scripts" / "python.exe"
    return root / ".venv" / "bin" / "python"


def installed_plugins_path() -> Path:
    """`installed_plugins.json`のパス（既定 `~/.claude/plugins/installed_plugins.json`）。"""
    raw = env_get(INSTALLED_PLUGINS_PATH_ENV)
    return Path(raw).expanduser() if raw else Path.home() / ".claude" / "plugins" / "installed_plugins.json"


def _plugin_key(bundled_root: Path) -> str | None:
    """`bundled_root`から`installed_plugins.json`のキー（`<plugin>@<marketplace>`）を導出する。

    プラグインキャッシュの配置規則`.../plugins/cache/<marketplace>/<plugin>/<version>/`を
    前提に、bundled_root自身をversionディレクトリとみなして2階層上をたどる。
    この規則に合致しない場合（gitチェックアウトからの直接実行等）はNoneを返す
    （呼び出し側はバンドル自身へフォールバックする）。
    """
    version_dir = bundled_root.resolve()
    plugin_dir = version_dir.parent
    marketplace_dir = plugin_dir.parent
    cache_dir = marketplace_dir.parent
    if cache_dir.name != "cache" or cache_dir.parent.name != "plugins":
        return None
    return f"{plugin_dir.name}@{marketplace_dir.name}"


def resolve_installed_plugin_root(bundled_root: Path) -> Path | None:
    """`bundled_root`から導出したプラグインエントリの、現在のインストール先を返す。

    解決できない場合（キー導出不能・ファイル欠落・デコードやパースの失敗・
    想定外の構造・エントリ無し・installPathが存在しない）はNoneを返す。エントリが複数（マルチスコープ）の
    場合はscope=="user"を優先し、無ければ先頭を使う。
    """
    key = _plugin_key(bundled_root)
    if key is None:
        return None
    return resolve_installed_root_for_key(key)


def checkout_plugin_key(repo_root: Path) -> str | None:
    """gitチェックアウト等、キャッシュ配置でないrepo_rootから`<plugin>@<marketplace>`を導く。

    `.claude-plugin/plugin.json`の`name`と`.claude-plugin/marketplace.json`の`name`を
    使う。どちらかが読めなければNone。
    """
    try:
        plugin = json.loads((repo_root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        marketplace = json.loads((repo_root / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    plugin_name = plugin.get("name") if isinstance(plugin, dict) else None
    marketplace_name = marketplace.get("name") if isinstance(marketplace, dict) else None
    if not isinstance(plugin_name, str) or not isinstance(marketplace_name, str):
        return None
    return f"{plugin_name}@{marketplace_name}"


def resolve_installed_root_for_key(key: str) -> Path | None:
    """`installed_plugins.json`で`key`（`<plugin>@<marketplace>`）の現在のインストール先を返す。

    解決できない場合はNone（条件は`resolve_installed_plugin_root`と同じ）。
    """
    try:
        data = json.loads(installed_plugins_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None

    plugins = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins, dict):
        return None
    entries = plugins.get(key)
    if not isinstance(entries, list) or not entries:
        return None

    entry = next((e for e in entries if isinstance(e, dict) and e.get("scope") == "user"), entries[0])
    if not isinstance(entry, dict):
        return None
    install_path = entry.get("installPath")
    if not isinstance(install_path, str) or not install_path:
        return None

    resolved = Path(install_path)
    return resolved if resolved.is_dir() else None
