# 見回りの定期ジョブ（雛形）

`scripts/patrol.py` を30分ごとに動かすための定義の雛形です。リポジトリに置いてあるだけで、どこにも登録されません。

ジョブは、その機械で動いているローカルのCALMサーバーの止まり方の一覧を読み、理由がまだ書かれていない「ただ触られていない」作業（止まってる・振ったが未着手・orchが振るのを待つ未着手）を、OpenAI互換のチャットAPIで分類して理由と誰の手かを書き置きます。書くのはその2つだけで、ステータスの変更・askの作成・作業の振り直しはしません。

- CALMサーバーが動いていない機械では終了コード2で終わり、何も書きません
- LLMの宛先（`CALM_PATROL_LLM_URL`）につながらないと分かった時点でその回の分類をやめます。それまでに書いた分は残り、残りは次の回で拾われます。ボードは記録から導いた理由で人待ちを出し続けます
- 作業者が書いた理由がまだ使われている作業と、読んだ後に動いた作業には書きません
- 書いた理由は、その作業が後で触られるか止まり方が変われば使われなくなり、また止まっていれば次の回で分類し直されます
- 1回に分類するのは20件まで（`--limit`）。分類を待っている件数は毎回ログの先頭に出ます
- 同じ回に、共有意識（セッションの目印・突き合わせ・知らせ）が黙って壊れていないかも確かめます（LLMは使いません）。異常があればログに書き、CALMのシグナル（`machine_error`）にも書きます。何を異常とするかは `docs/work-board.md` の「見回り」

`@CALM_ROOT@`（`.venv` のあるcalmのチェックアウト）、`@HOME@`、`@LLM_URL@`（例: `http://192.0.2.10:8080`。`/v1/chat/completions` を受けるサーバー）を置き換えて使います。モデル名を渡す必要があるサーバーでは `EnvironmentVariables` に `CALM_PATROL_LLM_MODEL` を足します。登録は人が行います。

登録の前に、手で一度分類だけ試します（理由もシグナルも書きません。共有意識の異常は、書く代わりにログに出ます）:

```sh
CALM_PATROL_LLM_URL=http://192.0.2.10:8080 .venv/bin/python scripts/patrol.py --dry-run
```

macOS（launchd）:

```sh
sed -e "s#@CALM_ROOT@#$PWD#g" -e "s#@HOME@#$HOME#g" -e "s#@LLM_URL@#http://192.0.2.10:8080#g" \
  ops/patrol/com.calm.patrol.plist > ~/Library/LaunchAgents/com.calm.patrol.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.calm.patrol.plist
```
