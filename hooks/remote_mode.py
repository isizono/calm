"""hook共通: リモート接続（CALM_URL）のときに、ローカルのDBを触らないための判定。

CALM_URL が設定されていると、launcher はローカルのサーバーではなくそのリモート
サーバーにつなぐ。記録はリモートのDBにあり、この機械のローカルDB（あれば）とは
番号の空間が別になる。hook がローカルDBを開くと、リモートで check_in した
activity の番号でローカルの無関係な行を書き換えたり（生存印・自動クローズ）、
ローカルの記録を起動時に注入したりしてしまう。

hook をサーバー経由にするまでの当座の手当てとして、リモート接続のときは
DBを読み書きする処理を飛ばす。判定は launcher と同じ環境変数を見る（hook と
launcher は同じセッションの環境を受け継ぐ）。そのため CALM_URL は Claude Code
（Codex）を起動するシェルの環境に置く必要がある。MCPサーバー個別の env にだけ
書いた構成では hook から見えず、この判定は効かない。
"""
from __future__ import annotations

from src.env_compat import env_get


def is_remote_connection() -> bool:
    """CALM_URL（旧名を含む）が空でない値で設定されていればTrue。"""
    return bool((env_get("CALM_URL") or "").strip())
