"""HTTP transport 共通設定

launcher.py と main.py の両方から参照される定数を集約する。

ポートは環境変数 CALM_HTTP_PORT / CALM_EMBEDDING_PORT で変えられる。本番と同じ
マシンで、別DB・別ポートのお試し環境（scripts/fresh_agent_trial）を並べて動かす
ためのもので、普段は既定値のまま使う。値はモジュール初回import時に一度だけ読む。
"""
from src.env_compat import env_get


def _port(name: str, default: int) -> int:
    raw = env_get(name)
    if raw is None or raw == "":
        return default
    port = int(raw)
    if not 1 <= port <= 65535:
        raise ValueError(f"{name} must be 1-65535, got {raw}")
    return port


HTTP_HOST = "localhost"
HTTP_PORT = _port("CALM_HTTP_PORT", 52837)
EMBEDDING_PORT = _port("CALM_EMBEDDING_PORT", 52836)
