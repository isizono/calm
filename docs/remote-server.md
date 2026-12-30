# リモートサーバー（claude.aiから接続）

[← README](../README.md)

claude.ai（Web版）からcc-memoryに接続するためのリモートサーバー構成。Cloudflare TunnelでHTTPS公開し、GitHub OAuthで認証する。

### 1. cloudflaredのインストール

```bash
brew install cloudflared
```

### 2. GitHub OAuth App作成

1. [GitHub → Settings → Developer settings → OAuth Apps → New OAuth App](https://github.com/settings/applications/new)
2. 以下を設定:
   - **Application name**: `cc-memory`（任意）
   - **Homepage URL**: CF Tunnelの公開URL（例: `https://cc-memory.example.com`）
   - **Authorization callback URL**: `<公開URL>/auth/callback`
3. Client IDとClient Secretを控える

### 3. 環境変数の設定

```bash
export GITHUB_CLIENT_ID="your-client-id"
export GITHUB_CLIENT_SECRET="your-client-secret"
export CALM_BASE_URL="https://cc-memory.example.com"
export CALM_ALLOWED_USERS="your-github-username"  # カンマ区切りで複数指定可
# export CALM_REMOTE_PORT="8001"  # デフォルト: 8001
```

`CALM_ALLOWED_USERS`に含まれないGitHubユーザーはOAuth認証後にアクセスが拒否される。

サーバーが受け付けるのは、localhostと`CALM_BASE_URL`のホスト宛のリクエストだけである。それ以外のホスト名で届いたリクエストには421を返す。別のホスト名でも受けるときは`FASTMCP_HTTP_ALLOWED_HOSTS='["other.example.com"]'`で足す。

### 4. Cloudflare Tunnelのセットアップ

```bash
# 初回のみ: Cloudflareにログイン（ブラウザが開く）
cloudflared login

# トンネル作成
cloudflared tunnel create cc-memory
cloudflared tunnel route dns cc-memory cc-memory.example.com

# config.ymlに以下を追加
# tunnel: <tunnel-id>
# credentials-file: ~/.cloudflared/<tunnel-id>.json
# ingress:
#   - hostname: cc-memory.example.com
#     service: http://localhost:8001
#   - service: http_status:404
```

### 5. 起動

```bash
# リモートサーバー起動
uv run python -m src.remote

# 別ターミナルでCF Tunnel起動
cloudflared tunnel run cc-memory
```

### 6. claude.aiから接続

claude.ai → Settings → Integrations → Add Integration からリモートサーバーのURLを追加する。

## 新しい版への追従

リモートサーバーは手元のHTTPサーバーと同じ陳腐化検知（`src/infra/staleness_watchdog.py`）を回し、次のどちらかを検知すると、処理中の呼び出しが捌けてから自分で止まる。確認間隔は `CALM_STALENESS_CHECK_INTERVAL_SEC`（既定1時間、0で無効）。

- 起動元のディレクトリのファイル内容が変わった（gitチェックアウトを `git pull` した等）
- プラグインのインストール先（`~/.claude/plugins/installed_plugins.json` の `installPath`）から動いていて、プラグイン更新でそれが別の版へ付け替わった

止まったあとの起こし直しは常駐管理に任せる。`scripts/remote/calm-remote.sh` は起動のたびに `installPath` を読み直し、`uv sync --frozen` してからサーバーをexecする。落ちたら起こし直す常駐設定と組み合わせれば、`claude plugin update` だけでリモートも新しい版に切り替わる（最大で確認間隔ぶん遅れる）。`CALM_REMOTE_DIR` で起動元を固定すると、その場所の内容が変わらない限り新しい版には切り替わらない。

### macOSのlaunchdで常駐させる

1. `~/.config/calm/remote.env` に `GITHUB_CLIENT_ID`・`GITHUB_CLIENT_SECRET`・`CALM_BASE_URL`・`CALM_ALLOWED_USERS`（必要なら `CALM_REMOTE_PORT`）を `KEY="value"` の形で書き、`chmod 600` する
2. スクリプトを `~/.local/bin/` にコピーする（launchdはDesktop等の保護フォルダ配下を実行できない）

   ```bash
   cp scripts/remote/calm-remote.sh ~/.local/bin/calm-remote.sh && chmod +x ~/.local/bin/calm-remote.sh
   ```

3. `~/Library/LaunchAgents/com.example.calm-remote.plist` を置き、`launchctl bootstrap gui/$(id -u) <plist>` で登録する。cloudflaredは別のLaunchAgentで常駐させる

   ```xml
   <?xml version="1.0" encoding="UTF-8"?>
   <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
   <plist version="1.0">
   <dict>
     <key>Label</key><string>com.example.calm-remote</string>
     <key>ProgramArguments</key>
     <array><string>/bin/bash</string><string>/Users/YOU/.local/bin/calm-remote.sh</string></array>
     <key>EnvironmentVariables</key>
     <dict><key>PATH</key><string>/Users/YOU/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
     <key>RunAtLoad</key><true/>
     <key>KeepAlive</key><true/>
     <key>StandardOutPath</key><string>/Users/YOU/.calm-remote.log</string>
     <key>StandardErrorPath</key><string>/Users/YOU/.calm-remote.log</string>
   </dict>
   </plist>
   ```

起動中の版は `~/.calm-remote.current` に書かれる。

## 公開されるもの

リモートサーバーが外に出すのは、MCPの口（`/mcp`、GitHub OAuth必須）とOAuthのやりとりに使うルートだけ。ローカルサーバーにある `/api/asks`（askボード用）・`/session/register`・`/health` などのHTTPルートは、localhostから認証なしで使う前提のものなので、リモートには載せない。askボードやセッション登録はローカルサーバーに向けて使う。
