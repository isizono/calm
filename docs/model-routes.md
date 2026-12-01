# 層ごとのモデルと接続先

CALMがclaudeを起動するとき、作業の層（ルート）ごとに、使うモデルと接続先を設定ファイルで切り替えられる。ローカルのモデルや別の提供元のAPIへ一部の層だけを向け、判断の重い層はClaudeのままにする、といった組み合わせを、コードを変えずに試すための仕組みである。

設定ファイルが無ければ、すべて従来どおりに動く。

## 層

| 層 | 使う場面 | 既定のモデル |
| --- | --- | --- |
| `recorder` | 記録役（`scripts/recorder.py`、`CALM_RECORDER=1`の自動起動を含む） | `sonnet` |
| `simple` | 単純・機械的な作業（走査、一覧の収集、決まった形への書き換え） | `haiku` |
| `normal` | 普通の作業（実装、調査、レビュー、文書） | 指定しない（その環境の既定） |
| `hard` | よほど難しい作業 | `fable` |

`simple`・`normal`・`hard`の既定は、orch skillのモデルの選び方の表と揃えている。表を変えたら`src/infra/model_routes.py`の`DEFAULT_MODELS`も揃える。設定ファイルには、これ以外の名前の層も書ける（例: 画面読み取り用の`vision`）。

## 設定ファイル

場所は`~/.config/calm/model-routes.json`。環境変数`CALM_MODEL_ROUTES`で別の場所を指せる。マシンごとの設定なので、リポジトリには置かない。

```json
{
  "routes": {
    "recorder": {
      "model": "qwen3.6:35b-a3b",
      "env": {
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:11434",
        "ANTHROPIC_AUTH_TOKEN": "ollama",
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "64000"
      }
    },
    "simple": { "model": "haiku" }
  }
}
```

- `model`: `claude --model`に渡す名前。省くとその層の既定のモデルのまま（記録役なら`sonnet`）で、`env`だけを足せる。`null`と書くと`--model`を付けず、その環境の既定に任せる。
- `env`: claudeを起動するときに入れる環境変数。接続先（`ANTHROPIC_BASE_URL`）、認証（`ANTHROPIC_AUTH_TOKEN`）、Claude以外のモデルの文脈長（`CLAUDE_CODE_AUTO_COMPACT_WINDOW`）など。
- 欄が無い層は既定で動く。
- `env`を書くなら、ファイルは本人だけが読める権限にする（`chmod 600`）。本人以外も読める権限のままだと、その層は起動しない。Windowsでは権限を検査しない。
- ファイルが壊れている、知らない項目がある、といった場合は起動を止めてエラーにする。黙って既定に戻すと、ローカルへ向けたつもりの層がClaudeで動き続けても気づけないため。

Claude以外のモデルにつなぐと、Remote Control・claude.aiのコネクタ・プロンプトキャッシュは使えない。hook・skill・MCP（CALM）は動く。

## 記録役

記録役は起動のたびに`recorder`の層を読む。モデルは起動コマンドの`--model`に、`env`は記録役の実行ディレクトリに作る`settings.json`の`env`に入る（このファイルは本人だけが読める権限で書かれる）。`scripts/recorder.py start`の結果の`model`と`route_source`で、どの設定で起動したかが分かる。

設定を変えたら、記録役を付け直すと反映される。

## 層を指定して起動する

`scripts/claude_route.py`に層の名前と、claudeへ渡す引数を並べる。

```sh
uv run --directory <calmのパス> python scripts/claude_route.py simple -- --bg "依頼文"
```

層のモデルを`--model`で、`env`を`--settings`（`~/.claude/.claude-code-memory/model_routes/<層>.settings.json`、本人だけが読める権限）で足してから、claudeに置き換わる。認証トークンはコマンドラインに載らない。claudeへの引数に`--model`か`--settings`があると、層の指定と食い違うので起動しない。

- `--show`: 層がどう決まったか（モデル、`env`の変数名、出どころ）をJSONで出す。変数の値は出さない。
- `--print`: 起動せず、組み立てたコマンドを出す。

Windowsでは`os.execvp`がプロセスを置き換えないため、入口のプロセスはclaudeの終了を待たずに戻る。記録役はtmux前提でWindowsに未対応なので、Windowsで使うのはこの入口だけになる。

## 確かめていないこと

- `claude --bg`で起動したセッションに、`--settings`の`env`（特に`ANTHROPIC_BASE_URL`）が届くか。届かなければ、bgでは層の切り替えが効かない。最初にローカルのモデルで確かめる。
