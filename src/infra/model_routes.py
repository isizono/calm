"""作業の層ごとに、claudeを起動するときのモデルと接続先を引く。

層（ルート）は、記録役と、作業を振るときの難しさの段（単純・普通・難しい）を
指す名前である。マシンごとの設定ファイルに、層ごとの「モデル名」と「接続先の
環境変数」（`ANTHROPIC_BASE_URL` など）を書くと、記録役の起動
（src/services/recorder_launcher_service.py）と層を指定した起動の入口
（scripts/claude_route.py）がそれを使う。ローカルのモデルや別の提供元へ一部の
層だけを向け、残りはClaudeのままにするための配線で、設定の書き方と確かめ方は
docs/model-routes.md にある。

設定ファイルが無ければ、記録役は従来どおり`sonnet`で、他の層は下の既定で動く。
層の欄で`model`を省くと既定のモデルのまま（`env`だけ足せる）、`"model": null`と
書くと`--model`を付けずその環境の既定に任せる。

依存は標準ライブラリと、同じく標準ライブラリだけで書かれた`src.env_compat`のみ
（scriptsからもhookからもimportできるようにする）。
"""
from __future__ import annotations

import json
import re
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path

from src.env_compat import env_get

# 設定ファイルの場所を差し替える環境変数。
ROUTES_PATH_ENV = "CALM_MODEL_ROUTES"

# 設定ファイルが無い、または層の欄が無いときの既定モデル。Noneは`--model`を
# 付けない（その環境の既定に任せる）。単純・普通・難しいの3段は、orch skillの
# 「モデルの選び方」の表と揃える。記録役はdecision「記録役の使用モデルはsonnet」。
DEFAULT_MODELS: dict[str, str | None] = {
    "recorder": "sonnet",
    "simple": "haiku",
    "normal": None,
    "hard": "fable",
}

_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_ALLOWED_ENTRY_KEYS = frozenset({"model", "env"})


class ModelRouteError(Exception):
    """設定ファイルが読めない・形が違う・権限が緩い、または層の名前が無い。"""


@dataclass(frozen=True)
class Route:
    name: str
    model: str | None
    env: dict[str, str] = field(default_factory=dict)
    # どこから決まったか（"default" か設定ファイルのパス）。報告用。
    source: str = "default"


def default_routes_path() -> Path:
    return Path.home() / ".config" / "calm" / "model-routes.json"


def routes_path() -> Path:
    override = env_get(ROUTES_PATH_ENV)
    if override:
        return Path(override).expanduser()
    return default_routes_path()


def _check_permissions(path: Path) -> None:
    """接続先の環境変数には認証トークンが入りうるので、本人以外が読めるファイルを拒む。"""
    if sys.platform == "win32":
        return
    mode = path.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ModelRouteError(
            f"{path} は本人以外も読める権限になっている（{stat.filemode(mode)}）。"
            f"接続先の設定には認証トークンが入りうるため、`chmod 600 {path}` してから使う"
        )


def _parse_entry(name: str, raw: object, path: Path) -> Route:
    if not isinstance(raw, dict):
        raise ModelRouteError(f"{path} の routes.{name} はオブジェクトで書く")
    unknown = sorted(set(raw) - _ALLOWED_ENTRY_KEYS)
    if unknown:
        raise ModelRouteError(
            f"{path} の routes.{name} に知らない項目がある: {unknown}（書けるのは model と env）"
        )
    # 省略は既定のまま、明示のnullは`--model`を付けない
    model = raw["model"] if "model" in raw else DEFAULT_MODELS.get(name)
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ModelRouteError(f"{path} の routes.{name}.model は空でない文字列で書く")
    env_raw = raw.get("env", {})
    if not isinstance(env_raw, dict):
        raise ModelRouteError(f"{path} の routes.{name}.env はオブジェクトで書く")
    env: dict[str, str] = {}
    for key, value in env_raw.items():
        if not isinstance(key, str) or not _ENV_NAME_RE.match(key):
            raise ModelRouteError(f"{path} の routes.{name}.env に環境変数名でないキーがある: {key!r}")
        if not isinstance(value, str):
            raise ModelRouteError(f"{path} の routes.{name}.env.{key} は文字列で書く")
        env[key] = value
    if env:
        _check_permissions(path)
    return Route(name=name, model=model, env=env, source=str(path))


def load_route(name: str, path: Path | None = None) -> Route:
    """層の名前から、起動に使うモデルと接続先を返す。

    - 設定ファイルが無い: 既定（DEFAULT_MODELS）。既定に無い名前はエラー
    - ファイルがあり、その層の欄がある: 欄の内容で決める（modelの省略は既定のまま）
    - ファイルがあり、その層の欄が無い: 既定。既定にも無い名前はエラー
    - ファイルが壊れている・形が違う: エラー（黙って既定に戻すと、ローカルへ
      向けたつもりの層がClaudeで動き続けても気づけないため）
    """
    target = path or routes_path()
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        data: dict = {}
    except OSError as e:
        raise ModelRouteError(f"{target} を読めない: {e}") from e
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ModelRouteError(f"{target} がJSONとして読めない: {e}") from e
        if not isinstance(data, dict):
            raise ModelRouteError(f"{target} の最上位はオブジェクトで書く")

    routes = data.get("routes", {})
    if not isinstance(routes, dict):
        raise ModelRouteError(f"{target} の routes はオブジェクトで書く")
    if name in routes:
        return _parse_entry(name, routes[name], target)
    if name in DEFAULT_MODELS:
        return Route(name=name, model=DEFAULT_MODELS[name])
    known = sorted(set(DEFAULT_MODELS) | set(routes))
    raise ModelRouteError(f"層 {name!r} は設定にも既定にも無い。使える名前: {known}")


def settings_with_env(settings: dict, route: Route) -> dict:
    """settings.jsonの中身に、層の接続先をenvとして足したものを返す（元は変えない）。

    claudeはsettingsのenvを起動時に自分の環境へ入れるため、`--settings`で渡せば
    tmux越しの記録役にも接続先が届く想定である。`claude --bg`に届くかは未確認
    （docs/model-routes.md）。envが空なら何も足さない。
    """
    if not route.env:
        return settings
    merged = dict(settings)
    merged["env"] = {**settings.get("env", {}), **route.env}
    return merged


def model_args(route: Route) -> list[str]:
    return ["--model", route.model] if route.model else []
