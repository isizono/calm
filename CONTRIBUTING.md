# コントリビューションガイド

CALM への関心をありがとうございます。バグ報告・機能提案・PR を歓迎します。
参加にあたっては [行動規範](CODE_OF_CONDUCT.md) に従ってください。

プロダクトの概要・インストール・設定は [README](README.md) を参照してください。このドキュメントは開発に参加するための手順だけを扱います。

## 何から始めるか

- 最初の一本には、[`good first issue`](https://github.com/isizono/calm/labels/good%20first%20issue) か [`help wanted`](https://github.com/isizono/calm/labels/help%20wanted) の付いた issue を選んでください。触る範囲が狭く、方針が決まっているものに付けています
- ラベルの付いた issue が見つからないときは、使っていて気づいたバグやドキュメントの誤りから始めてください
- 取りかかる前に、その issue に「やります」とコメントしてください。担当が重ならないように assign します。issue なしで出す PR も含めて、同時に持つのは1本までにして、その PR がマージされてから次へ進んでください
- 使っていて気づいたバグ・ドキュメントの誤り・型や lint の指摘・遅いテストの高速化は、issue がなくてもそのまま PR にして構いません。ただしバグ修正でも、次の「事前に相談してほしい変更」に当たるものは先に issue で相談してください
- 進行中の作業と重ならないか、着手前に [open な PR](https://github.com/isizono/calm/pulls) で同じファイルを触っているものがないか見てください

## 事前に相談してほしい変更

CALM は記録の仕組み（データモデル）を見直している途中です。次のような変更は、実装を始める前に issue を立てて方針を相談してください。PR を書いてから方向が合わないと分かると、お互いの手間が大きくなるためです。

- DB のスキーマを変える（`migrations/` に追加する）
- MCP ツールの追加・削除、ツール名・引数・応答の形を変える
- hook の挙動、AI に注入する文言（`skills/`・サーバーの instructions 等）を変える
- 依存パッケージを増やす・入れ替える
- 新しい機能を足す

方針が決まったら、メンテナーがその内容を issue か PR のコメントに書き残します。決まったことが issue に書かれていなければ、遠慮なく聞いてください。

PR を開くと、CI の Gate ジョブが変更の影響範囲を機械的に `pre_go` / `gray` / `post_veto_candidate` の3つに分類し、結果をジョブの Summary に表示します。スキーマ・MCP ツールの定義（`src/main.py`）・データを消す処理などに触れると `pre_go`、依存の変更や大きい PR・テストを含まない PR は `gray` になります。どれもジョブを失敗させるものではなく、レビューで注意して読む目印です。上の相談リストと一対一には対応していません。

## Issue

- バグ報告・機能提案は [Issue テンプレート](https://github.com/isizono/calm/issues/new/choose) から起票してください
- 既存の issue に同じ内容がないか先に検索してください
- 使い方の疑問は、まずプラグインをインストールした Claude Code で `/calm:man` を実行すると解決することがあります。解決しなければ issue で聞いてください

## 開発環境

前提条件（uv、Python 3.12 の SQLite 拡張ロード対応ビルド等）は README の [前提条件](README.md#前提条件) と同じです。

```bash
git clone https://github.com/isizono/calm.git
cd calm
uv sync
```

`uv sync` は torch などを取得するため、初回は時間がかかります。`.venv` の大きさは macOS（Apple Silicon）で約 860MB、Linux では CUDA 版の torch が入るため約 6GB になります。下の worktree で作業すると worktree ごとに `.venv` が作られ、初回の同期もそのたびに走ります（uv のキャッシュが効くので2回目以降は速くなります）。

コミット前チェックに [pre-commit](https://pre-commit.com/) を使っています（`.pre-commit-config.yaml`）。`main` への直接コミットもこのフックで防止されます。lint には [ruff](https://docs.astral.sh/ruff/) を使っており、設定は `pyproject.toml` の `[tool.ruff]` にあります。CI の `pre-commit` ジョブでも同じフックを全ファイルに実行します。

```bash
# pre-commit は開発用の依存に入っていないので、ツールとして入れてからフックを登録する
# （pre-commit が見つからないと言われたら uv tool update-shell で PATH を通す）
uv tool install pre-commit
pre-commit install
# 手元で全ファイルを検査する場合
uv run ruff check .
```

型チェックには [mypy](https://mypy.readthedocs.io/) を使っており、設定は `pyproject.toml` の `[tool.mypy]` にあります。CI の `mypy` ジョブでも同じコマンドを実行します。

```bash
uv run mypy
```

## ブランチと worktree

- `main` への直接 push は禁止です。変更はすべて PR で行います
- ブランチは `origin/main` の最新から切ります
- 作業は git worktree で行い、`.trees/` 配下に作成します（プロジェクトルートでブランチを checkout しない）
- ブランチ名は `feature/<要約>` / `fix/<要約>` / `docs/<要約>`（英語ケバブケース）

```bash
git fetch origin
git worktree add .trees/<name> -b feature/<要約> origin/main
```

Claude Code で開発する場合の追加の作法は [CLAUDE.md](CLAUDE.md) にまとまっています。

## コミットメッセージ

[Conventional Commits](https://www.conventionalcommits.org/ja/) 形式（scope なし）で、type は英語、subject は日本語で書きます。

- type: `feat:` / `fix:` / `docs:` / `refactor:` / `test:` / `chore:`
- 例: `feat: searchにrecency boost追加`
- body は変更理由が自明でない場合のみ書きます

## テスト

```bash
uv run pytest
```

CI（`.github/workflows/test.yml`）はテストを `unit`（`tests/unit tests/test_migrations tests/services`）と `integration-e2e`（`tests/integration tests/e2e`）に分けて並列実行しています。手元で同じ範囲を回す場合は次のようにします。

```bash
uv run pytest -n auto tests/unit tests/test_migrations tests/services
uv run pytest -n auto tests/integration tests/e2e
```

テストを追加・変更する前に [テスト規約](docs/spec/test-convention.md) を読んでください。

テストは、手元で動いている CALM（既定の DB・ask の通知・セッションの状態ファイル等）に触れないように作っています。テストを流したあとにホームディレクトリ配下の CALM のファイルが変わっていたら、隔離漏れなので issue で知らせてください。新しく `~` 配下に書き込む処理を足すときは、`tests/conftest.py` の `_isolate_*` fixture と同じ形で、書き込み先をテストごとの一時パスへ差し替えてください。

## ドキュメントの同時更新

CI の `lint-docs` ジョブ（`scripts/lint_doc_cochange.py`）が、コードと外縁ドキュメントの同時更新を検査します。

- `migrations/*.sql` を変更したら `docs/spec/db-schema.md` も更新する（スキーマ形状が変わらない場合は PR 本文かコミットメッセージに `[no-schema-shape-change]`）
- README の「MCPツール」「スキル」表は、実装されたツール・`skills/*/SKILL.md` と一致させる

手元では次で確認できます。

```bash
uv run python scripts/lint_doc_cochange.py --base origin/main --head HEAD
```

このほか CI では、`docs/spec/openapi.yaml` と `docs/spec/db-schema-tables.md` の生成物ドリフト検査、migration の lint（適用済み migration の変更は禁止。新しい migration を追加してください）なども走ります。詳細は [外縁ドキュメント同期規約](docs/spec/doc-sync-convention.md) と `.github/workflows/` を参照してください。

## Pull Request

- リポジトリへの書き込み権限がない場合は、fork にブランチを push してから PR を作成してください
- PR 本文は [PR テンプレート](.github/PULL_REQUEST_TEMPLATE.md) の構成（概要・補足・呼ばれ方・テスト計画・Revert）に沿って書いてください。何を書き何を書かないかは [CLAUDE.md の「PRの書き方」](CLAUDE.md#prの書き方) に従います。要点は、マージを判断する人が読んで分かるように、変更前の振る舞い・何をどう変えたか・なぜ要るか・確かめ方を書くことです
- 1 PR は 1 つの目的に絞ってください。大きすぎる PR には CI（PR Size Check）がコメントで知らせます。fork からの PR ではこのコメントが付かないので、手元で `uv run python scripts/pr_size_check.py --local` を実行して確かめてください。途中で別の直したい点に気づいたら、同じ PR に入れずに issue に書いてください
- CI がすべて通っていることを確認してからレビューを依頼してください。初めて PR を出すときは、メンテナーが CI の実行を承認するまで CI が走りません
- テストを消すときは、PR 本文に `[test-removal: 理由]` で始まる行を入れてください。CI がテスト関数の消失を検査しています。本文を直すと CI が再実行されます
- MCP ツールか hook を足すときは、PR 本文の「呼ばれ方」の欄をすべて埋めてください。足しただけで誰にも呼ばれない道具を防ぐためのもので、増えているのに空の欄があると CI（`scripts/check_call_path.py`）が落ちます。CI が見るのは空かどうかだけなので、分からない欄は「分からない」と理由を添えて書いて構いません。足していなければ、この節は消してください
- 窓を起こす・仕事を渡す・終えるhookや起こし役、応答に知らせを足すmiddlewareを足す・変えるときは、先に `get_handling_table`（正は `src/handling_table.py`）で今の条件を読み、同じ PR で表の行も直してください。hook や middleware の登録と表が食い違うと `tests/unit/test_handling_table.py` が落ちます。待つ時間などの数は、表の `VALUES` だけに書きます
- 不具合を直す PR（題が `fix:` で、`src/`・`hooks/`・`skills/` を変えるもの）では、`src/fix_checks/<英語の名前>.yaml` を1つ足してください。直しは版に入っても、使っている人の手元で動いたとは限りません。CALM はこのファイルを版に同梱し、版が変わった後に作業を開いた Claude に渡して、動いた跡を確かめさせます。無いと CI（`scripts/check_fix_check.py`）が落ちます。手元の記録や応答では確かめられない直しなら、代わりに PR 本文へ `[no-fix-check: 理由]` の行を書いてください。書くのは次の3項目で、読むのはその PR を知らない Claude です

  ```yaml
  fixes: 何が直るか（使う人から見た振る舞いで1文）
  trace: どの記録・応答に何があれば動いたと言えるか（CALM の道具で引けるもの）
  try: 跡が無いときに1回だけ試す手順（消せない記録を残さない、人に聞かずにできるもの）
  ```

### レビューと返事

- 個人で開発しているため、返事に1週間ほどかかることがあります。2週間たっても反応がなければ、PR か issue にコメントして知らせてください
- fork からの PR では、AI によるレビュー（Claude Code Review）は自動では走りません。メンテナーが中身を確認してから手動で起動します
- レビューで直してほしい点があれば PR にコメントします。直したらコメントで知らせてください
- 方向が合わない PR は、理由を添えて閉じることがあります。あなたの作業を否定するものではありません

## Release

GitHub release は `.github/workflows/release.yml` が出します。前の release から13日以上たっていて変更があるとき、月曜の定期実行が E2E（`scripts/release_e2e.py`）を通し、通ったら版の minor を1つ上げて公開します。公開を止めたい不具合があるときは、その issue に `release-blocker` ラベルを付けてください。

## 依存の更新

Dependabot の更新PRは、patch と minor なら Test と E2E が通ったあと `.github/workflows/dependabot-merge.yml` が取り込みます。major は自動では取り込みません。取り込みたくない更新PRは閉じてください。

## AI エージェントと一緒に開発する場合

Claude Code などのエージェントを使っての開発を歓迎します。[CLAUDE.md](CLAUDE.md) にエージェント向けの規約があり、人間が書く場合もコミット・ブランチ・PR の書き方は同じです。

- PR の中身には、書いた人として責任を持ってください。エージェントが書いたコードも、自分で読んで説明できる状態で出してください
- CLAUDE.md の「開発フロー」にある「既存の記録から文脈を取る」は、メンテナーの手元の記録を前提にしています。コントリビューターの環境では、方針は該当する issue・PR に書かれたものを正としてください
- CLAUDE.md の「PRマージ後の反映手順」は、メンテナーが常用しているマシンでだけ行う手順です。コントリビューターの環境では実行しないでください。プラグインのキャッシュを消し、手元で動いている CALM のサーバーを止めて、作業中のブランチのコードで起動し直してしまいます

## ライセンス

コントリビューションは本リポジトリの [MIT License](LICENSE) の下で提供されるものとします。
