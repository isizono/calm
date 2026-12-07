#!/bin/bash
# リモートCALMサーバーをlaunchd等から常駐させる起動スクリプト。
#
# 毎回、Claude Codeが現在有効としているプラグインのインストール先
# （~/.claude/plugins/installed_plugins.json の installPath）を読み直し、
# そこで `uv sync --frozen` してからサーバーを起動する。サーバーはプラグイン
# 更新（installPathの付け替え）を検知すると自分で止まるので、落ちたら起こし
# 直す常駐設定（launchdなら KeepAlive）と組み合わせると新しい版に追従する。
#
# 設定は環境変数ファイル（既定 ~/.config/calm/remote.env、権限600必須）に書く。
#   GITHUB_CLIENT_ID / GITHUB_CLIENT_SECRET / CALM_BASE_URL / CALM_ALLOWED_USERS
#   CALM_REMOTE_PORT（任意、既定8001）
#   CALM_REMOTE_DIR（任意）: 起動元を固定する。固定するとプラグイン更新に追従しない
#   CALM_REMOTE_PLUGIN_KEY（任意、既定 calm@calm-marketplace）
#
# macOSのlaunchdはDesktop等の保護フォルダ配下のスクリプトを実行できないため、
# ~/.local/bin/ などにコピーして使う。
set -euo pipefail

ENV_FILE="${CALM_REMOTE_ENV_FILE:-$HOME/.config/calm/remote.env}"
CURRENT_FILE="${CALM_REMOTE_CURRENT_FILE:-$HOME/.calm-remote.current}"

[ -f "$ENV_FILE" ] || { echo "Error: env file not found: $ENV_FILE" >&2; exit 1; }
if [ "$(uname -s)" = "Darwin" ]; then
    mode="$(stat -L -f '%Lp' "$ENV_FILE")"
else
    mode="$(stat -L -c '%a' "$ENV_FILE")"
fi
[ "$mode" = "600" ] || { echo "Error: $ENV_FILE must have mode 600 (got $mode)" >&2; exit 1; }

set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

PLUGIN_KEY="${CALM_REMOTE_PLUGIN_KEY:-calm@calm-marketplace}"

# installed_plugins.json から現在のインストール先を読む（user スコープ優先）
resolve_install_path() {
    python3 -c '
import json, os, sys
key = sys.argv[1]
path = os.environ.get("CALM_INSTALLED_PLUGINS_PATH") or os.path.expanduser("~/.claude/plugins/installed_plugins.json")
with open(path, encoding="utf-8") as f:
    entries = json.load(f)["plugins"][key]
entry = next((e for e in entries if e.get("scope") == "user"), entries[0])
print(entry["installPath"])
' "$1"
}
CALM_DIR="${CALM_REMOTE_DIR:-}"

if [ -n "$CALM_DIR" ]; then
    echo "Warning: CALM_REMOTE_DIR is set; serving $CALM_DIR and not following plugin updates" >&2
else
    # 失敗理由をログに残すため標準エラーは捨てない
    CALM_DIR="$(resolve_install_path "$PLUGIN_KEY" || true)"
fi

[ -n "$CALM_DIR" ] && [ -d "$CALM_DIR" ] || {
    echo "Error: could not resolve the CALM directory (got '${CALM_DIR}')" >&2
    exit 1
}

echo "$CALM_DIR" > "$CURRENT_FILE"
echo "$(date '+%F %T') starting remote server from $CALM_DIR" >&2

uv sync --frozen --directory "$CALM_DIR"
cd "$CALM_DIR"
# uv runを挟まずexecする。launchdのSIGTERMがサーバーに直接届き、サーバーが
# 止まればこのジョブも終わってlaunchdが起こし直す。
exec "$CALM_DIR/.venv/bin/python" -m src.remote
