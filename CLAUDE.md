## 開発フロー

- 実装前に関連トピックのget_decisionsを取得し、ユーザーに仕様確認を取ってから着手する
- calmプラグインがある場合、コードベース調査の前にまず既存記録で文脈を取得すること
- 上の2つはメンテナーの手元の記録を前提にしている。メンテナー以外の環境（forkからのコントリビュート）では、方針は該当するissue・PRに書かれたものを正とする

## コミット規約

Conventional Commits形式（scopeなし）。typeは英語、subjectは日本語。

- `feat:` / `fix:` / `docs:` / `refactor:` / `test:` / `chore:`
- 例: `feat: searchにrecency boost追加`
- bodyは変更理由が自明でない場合のみ

## ブランチ戦略

- main直push禁止（mainへの直接コミットはpre-commitのno-commit-to-branchで防止）
- mainの作業ディレクトリ（プロジェクトルート）でコード変更を行わないこと。ファイル編集は必ずworktree内で行う
- ブランチ作業は必ずgit worktreeで行うこと（作業ディレクトリで直接checkoutしない）
- worktreeは`.trees/`配下に作成する
- ブランチは必ずorigin/mainの最新から切る
- 命名: `feature/<要約>`, `fix/<要約>`, `docs/<要約>`（英語ケバブケース）

## PRの書き方

PRのタイトルと本文（`[test-removal: ...]` の行を含む）は、変更を読んでマージを判断する人のために書く。見出しは `.github/PULL_REQUEST_TEMPLATE.md` に沿う。何を書き何を書かないかはこの節が正で、テンプレートのコメントと食い違ったらこの節に従う。

- 書く: これまでどう振る舞っていたか（何が壊れていたか）、何をどう変えたか、なぜ要るのか、影響、確かめ方、マージ後の反映手順、マージ後も残る制約（今どう振る舞うかを書く）
- 書かない: 作業の段取り（作業名、記録システムの内部の番号、「第N段」「フェーズN」などの段階名、何回目のレビューか）、レビューで何件見つけて直したかといった作業の経緯、「次の段階で直す」のような予定。方針の中身は「なぜ要るのか」として自分の言葉で書いてよいが、方針文書の題や言い回しを引き写さない
- タイトルは変更内容そのものにする（例: 「askを閉じたら結んだgoalの条件も閉じる」）。作業名や段階名にしない

## PRマージ後の反映手順

この節はメンテナーが常用しているマシンでだけ行う。コントリビューターの環境では実行しない（プラグインキャッシュを消し、手元で動いているCALMのサーバーを止めて、作業中のブランチのコードで起動し直してしまう）。

calmはローカルディレクトリをmarketplaceとして登録しており、mainブランチからプラグインキャッシュが生成される。PRマージ後は以下を実行する:

1. **メインディレクトリが main ブランチをホールドしていることを確認**: プロジェクトルートで `git branch --show-current` が `main` を返すこと。別ブランチに居る・別 worktree が main を握っている場合は以下で復旧してから手順 2 へ:
   - 未コミット変更があれば `git stash push -u -m "wip"` で退避
   - 別 worktree が main を握っていれば `git worktree remove <path>` で開放（対象 worktree に未コミット変更が残っているとコマンドが失敗するため、先に stash / commit してから実行する）
   - その上で `git checkout main`
   - 理由: 手順 7 のサーバー起動は cwd 配下のコードで動くため、メインディレクトリが main 以外だとプラグインキャッシュ（main 由来）とサーバー本体（別ブランチ由来）のミスマッチで動作不整合が起きる
2. `git pull origin main` の後、`uv sync` で依存を同期する
   - 理由: マージで依存が増えていた場合、同期しないまま手順7で起動するとサーバーが `ModuleNotFoundError` で起動直後に落ちる（例: #820 で追加された `psutil`）
3. マージ済みworktreeを削除: `git worktree remove .trees/<name>`（対象 worktree に未コミット変更が残っているとコマンドが失敗するため、先に stash / commit してから実行する）
4. ローカルブランチを削除: `git branch -D <branch>`
5. プラグインキャッシュを削除: `rm -rf ~/.claude/plugins/cache/calm-marketplace/`
6. `__pycache__` を削除: `find . -type d -name __pycache__ -exec rm -rf {} +`
7. 既存のhttpサーバーを停止・再起動:

   ```sh
   lsof -ti tcp:52837 -sTCP:LISTEN | xargs kill
   lsof -ti tcp:52836 -sTCP:LISTEN | xargs kill
   nohup .venv/bin/python -m src.main --transport http > /tmp/calm_http_server.log 2>&1 &
   ```

   - `-sTCP:LISTEN` を付けないと :52837 に接続中のブリッジプロセスまで巻き添えで kill され、生存セッションの再接続競争を誘発する。多数のセッションが同時接続している状態でkillすると、再接続待ちのブリッジ全部が同時に起動リトライを行い、起動が失敗することがある
   - 起動するのはブリッジ（`src.launcher`）ではなくサーバー本体（`src.main --transport http`）。launcherはstdio MCPブリッジで、stdinが`/dev/null`になる非対話シェル（エージェントのツール実行・スクリプト等）から起動すると即EOFでサイレント終了し、HTTPサーバーが再起動されないままになる。各セッションのブリッジは既存の再接続機構で新サーバーへ自動的に繋ぎ直すため、launcher自体の再起動は不要
   - embeddingサーバー（:52836）は旧httpサーバーを止めた直後・新httpサーバーを起動する前に止める。旧サーバーが生きている間に止めると他セッションの記録・検索で旧サーバーが古いコードのまま再起動してしまい、新サーバーの起動後に止めるとバックフィルを途中で切る。止めたあとは再起動不要で、新サーバーの起動直後に自動で立ち上がって温まる
   - 起動後、`lsof -i tcp:52837 -sTCP:LISTEN` でLISTENしていることを確認する（LISTENが無ければ `/tmp/calm_http_server.log` を確認する）
8. 既存のセッションは自動でつながり直すので、再接続の操作は不要。呼び出しが固まったセッションだけ、`/mcp` からreconnectするか、そのセッションを再起動する

### Windows版（PowerShell）

手順1〜4（mainブランチの確認・pull・worktree削除・ブランチ削除）はOS非依存のためそのまま行う。手順5以降はWindowsでは稼働中のプロセスが`.venv`配下のファイルを開いたままにするため、**サーバーを先に止めてからキャッシュを消す**順序に入れ替える。

手順5〜8は、このmainブランチの作業を進めているセッション自身を含め、このマシンのClaude Codeセッションを全て閉じてから、人間が直接PowerShellで実行する。1つでもセッションを残したまま進めると、そのセッションのlauncherが数秒以内に新しいサーバーを自動起動し直し、手順6・7のファイル削除が使用中のファイルで失敗する。

5. サーバーとembeddingサーバーを停止する: リポジトリ直下で `uv run --no-sync --directory . python scripts/restart_server.py --stop`（MCPサーバーとembeddingサーバーの両方が止まる）
6. プラグインキャッシュを削除: `Remove-Item -Recurse -Force "$env:USERPROFILE\.claude\plugins\cache\calm-marketplace"`
7. `__pycache__` を削除（`.venv`配下は対象外。含めて消すと手順8の起動時に依存パッケージのバイトコードを再コンパイルする羽目になり遅くなる）: `Get-ChildItem -Recurse -Directory -Filter __pycache__ | Where-Object FullName -notmatch '\\\.venv\\' | Remove-Item -Recurse -Force`
8. サーバーを起動し直す: `uv run --no-sync --directory . python scripts/restart_server.py`（embeddingサーバーはhttpサーバーの起動直後に自動で立ち上がって温まる）
9. 閉じていたセッションを開き直す（新規セッションは起動時に自動でMCP接続するため、`/mcp`からのreconnectは不要）
