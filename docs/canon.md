# canonとつなぐ

canonはチームの公式文書を置く場所（別のサーバー）。CALMは、手元の一覧ファイルに入れた記録だけをcanonに上げ、canonの文書を写しとして取り寄せ、canonに来た質問や修正依頼に返す。やりとりの形は `packages/canon-protocol`（CANON/1）にまとまっていて、canonサーバーも同じ部品を使う。

## 設定

CALMのサーバーを起動する環境に次を設定する。`CALM_CANON_URL` が無いときは、canonのツールは出ず、何も上げない。

| 環境変数 | 中身 |
|----------|------|
| `CALM_CANON_URL` | canonサーバーのURL |
| `CALM_CANON_TOKEN` | canonの画面でログインして発行したトークン |
| `CALM_CANON_PUBLISH_LIST` | 一覧ファイルのパス。既定はDBと同じフォルダの `canon-publish.txt` |
| `CALM_CANON_SYNC_INTERVAL` | 自動の上げ直しの間隔（秒）。既定300、0で止める |

最後に上げた版はDBと同じフォルダの `canon-state.json` に残る。消すと次の上げ直しで全部を上げ直す。

## 一覧ファイル（載せていいもの）

```
# 以降の行の既定のスペース
space: team
calm:material:<番号>    designs/canon.md
calm:decision:<番号>    decisions/header.md
file:notes/onboarding.md                 # 一覧ファイルのあるフォルダからの相対パス
```

- 1列目が出どころ、2列目が載せ先（`<パス>` か `<スペース>:<パス>`）。`file:` は載せ先を省くと同じパスに載る
- 一覧から行を消すと、次の上げ直しでcanonからも下ろす
- 誰が読めるかは一覧ではなく、canonのスペースとフォルダの権限で決まる
- 本文中のCALMの内部参照は、題名に置き換えてから上げる

## ツール（設定があるときだけ出る）

| ツール | すること |
|--------|----------|
| `canon_publish` | 今すぐ上げ直す。`dry_run=True` で上がるもの・下ろすものだけ見る |
| `canon_ask` | 文書を探し、当たりが無ければスペースの受け箱に質問を積む |
| `canon_my_questions` | 自分の質問と付いた答え |
| `canon_pull` | 文書の今の版を、読むだけの写しとして資材に残す（出どころに版が入る） |
| `canon_request_edit` | 文書への修正依頼（直したあとの全文）を出す |
| `canon_inbox` | 自分が担当するスペースに来た質問と修正依頼 |
| `canon_reply` | 質問に答える / 修正依頼を手元に取り込む / 断る |

修正依頼を取り込めるのは、出どころが資材かmdファイルのものだけ。決定・トピック・ログは書き換えず、新しく記録する。手元が依頼のもとにした版から変わっていれば取り込まずに止まる。
