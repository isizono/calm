# asks ダッシュボード向けHTTP API

## 概要

ask store（人間の判断待ちの問いのインボックス）に対して、MCPプロトコルを話さない外部Webアプリ（ダッシュボード等）からフリーテキストで回答するための、MCPプロトコル外の薄いプレーンHTTP APIである。

- 対象読者: calmのMCPクライアント（Claude Code等）を経由せず、ブラウザ等から直接askを閲覧・回答したい外部アプリ
- 認証: なし。calmはlocalhost（`127.0.0.1`）に他者がアクセスできる状況を脅威モデルに含めていないため、本APIも同じ前提を継承する。localhost以外からアクセス可能なネットワーク構成で運用する場合は、リバースプロキシ等で別途アクセス制御を行うこと
- ベースURL: `http://localhost:52837`
- 対象操作: askの一覧取得（`get_asks`相当）・回答（`resolve_ask(action="answer")`相当）・取り下げ（`resolve_ask(action="withdraw")`相当）・見送り（`resolve_ask(action="triage", verdict="dismiss")`相当）に限定される。decisionを書くpromoteや、他のMCPツール（`add_decisions`等）にあたる操作はこのAPIからは行えない
- 手元の端末から使うクライアントとして、TUI（`python -m src.cli`、[tui.md](tui.md)）がある

## Hostチェック / Originチェック / CORS

サーバー全体のASGIアプリに、`Host`ヘッダを`localhost`または`127.0.0.1`（いずれもポート番号を含めない完全一致）に限定するチェックを適用している。それ以外の`Host`を送るリクエストは`/api/asks`系を含む全エンドポイントで`400`（プレーンテキストの`Invalid host header`）を返す。これはDNS rebinding（攻撃者が自ドメインをブラウザに一時的に`127.0.0.1`へ解決させ、same-origin扱いのリクエストを送らせる手法）対策で、ブラウザのsame-origin GETは次段の`Origin`チェックを素通りしうるため、`Host`側で別途塞いでいる。

`/api/asks`系のエンドポイントはすべて、上記に加えて共通の`Origin`ヘッダチェックを行う。`Origin`ヘッダが送られてきた場合、その値が`http://localhost`または`http://127.0.0.1`（いずれも任意ポート）と完全一致しなければ`403`（`{"error": {"code": "FORBIDDEN", "message": "origin not allowed"}}`）で拒否する。`http://localhost.example.com`のような、許可ホスト名を含むが完全一致しないホストは通らない。`Origin`ヘッダが無いリクエスト（curl・Postman・サーバーサイドスクリプト等）は許可する。CSRFはブラウザが自動付与する`Origin`ヘッダを悪用する攻撃であり、ヘッダの無いリクエストはそもそも攻撃の対象外のため。セッションの登録・解除（`POST /session/register`・`POST /session/unregister`）も同じ`Origin`チェックを行う（launcherやTUIは`Origin`ヘッダを付けずに送るため影響しない）。

ダッシュボードが本APIと別オリジン（別ポート等）で動く構成を想定し、CORSも許可している。許可オリジンはOriginチェックと同じ`http://localhost:*`・`http://127.0.0.1:*`に限定しており、ワイルドカード（`*`）による全許可はしていない。許可メソッドは`GET`/`POST`/`OPTIONS`、許可ヘッダは`Content-Type`のみ、`Access-Control-Allow-Credentials`は付与しない（Cookie等の資格情報を伴うクロスオリジンリクエストは想定しない）。Host検証・CORS設定はいずれもfastmcpの`mcp.run(..., middleware=[...])`経由でStarletteのミドルウェアをサーバー全体のASGIアプリに適用する形で組み込まれており、`/api/asks`系以外のエンドポイントにも同じlocalhost限定の許可範囲が及ぶ。ミドルウェアの適用順はHost検証が外側（先）、CORSが内側（後）で、許可外Hostのリクエストはpreflightを含めCORS層に到達する前に拒否される。

## エンドポイント一覧

### GET /api/asks

open状態のask一覧を取得する。

**クエリパラメータ**

| 名前 | 必須 | デフォルト | 説明 |
| --- | --- | --- | --- |
| status | no | `open` | `open`/`answered`/`promoted`/`dismissed`/`withdrawn`のいずれか。文字列`null`で全状態 |
| triage_pending_only | no | `false` | `true`で回答済みかつ振り分け前（promote/dismiss前）のaskだけを返す。`true`/`false`（`1`/`0`・`yes`/`no`も可）以外は400 |
| kind | no | なし | `ask`か`meta`で種類を絞る |
| origin | no | なし | `inbox`（受け箱に積んだ問い）か`inline`（その場で決めて決定と一緒に残した判断）で絞る。それ以外は400 |
| with_human_waiting | no | `false` | `true`で、応答に本人が答える件数`human_waiting`（`{total, asks, conditions}`。`total`はaskにしていない人の条件も含む）を付ける。真偽値でなければ400 |
| order | no | `recent` | `recent`（最後に積まれた順）か`importance`（人に見せる順。上の3件に`order_reason`が付く）。それ以外は400 |
| limit | no | 20 | 取得件数上限（最大100件）。省略時はサービス層のデフォルト値がそのまま適用される |
| offset | no | 0 | 取得開始位置（ページネーション用） |

`limit`はデフォルト20件で打ち切られるため、`total_count`が返却件数より多い場合は`offset`を進めて追加取得すること。`limit`/`offset`が整数として解釈できない値のときは400（`VALIDATION_ERROR`）を返す。

**レスポンス（200）**

```json
{
  "asks": [
    {
      "id_raw": 42,
      "question": "案A・案Bどちらで進める？",
      "context": "...",
      "status": "open",
      "kind": "ask",
      "choices": ["案A", "案B"],
      "occurrence_count": 1,
      "first_seen_at": "2026-08-16 09:00:00",
      "last_seen_at": "2026-08-16 09:00:00",
      "blocks": [{"id_raw": 7, "title": "...", "status": "in_progress"}],
      "requesters": ["session-abc"],
      "tags": ["domain:calm"],
      "goal_conditions": [{"condition_id_raw": 12, "goal_handle": "...", "state": "open"}]
    }
  ],
  "total_count": 1,
  "not_in_inbox": {"open": 0, "found_30d": 3, "recorded_later_30d": 3}
}
```

`not_in_inbox`は、受け箱に入らなかったとサーバーが気づいた問いの数（いま残っている数・直近30日に気づいた数・そのうち後から積まれた数）。絞り込みには関わらない。数え方は[mcp-tools.md](spec/mcp-tools.md)の4.1y。

`choices`はaskにテンプレートが設定されていれば文字列配列、未設定であれば`null`。各askには判断の履歴として`origin`・`recommended`（推奨）・`chosen`（選ばれた答え）・`decided_by`（`human`/`claude`/`null`）・`overrode_recommendation`（`choices`があり、推奨と選ばれた答えの両方があるときだけ真偽、ほかは`null`）も付く。`due_on`（期限）も付く。`goal_conditions`はこのaskに結んだgoalの条件（状態を問わない。結んだ条件が無ければ空配列）。

**レスポンス（400 / 403 / 500）**

```json
{"error": {"code": "VALIDATION_ERROR", "message": "..."}}
```

`status`・`origin`・`order`・`with_human_waiting`が不正な値のとき・`limit`/`offset`が整数として解釈できない値のときは400（`VALIDATION_ERROR`）、`Origin`ヘッダが許可外のときは403（`FORBIDDEN`、詳細は上記「Hostチェック / Originチェック / CORS」参照）、DB起因のエラーは500（`DATABASE_ERROR`）。`DATABASE_ERROR`の`message`は内部情報を含まない一般化された文言（`"internal error"`）を返す。詳細はサーバー側のログにのみ出力される。`Host`ヘッダが許可外のときは400（プレーンテキストの`Invalid host header`。JSON形式ではない）を返し、他の400系と区別できる。

### POST /api/asks/{ask_id}/answer

open状態のaskに1回だけ回答する。

**パスパラメータ**

| 名前 | 型 | 説明 |
| --- | --- | --- |
| ask_id | int | 対象askのID |

**リクエストボディ**

```json
{"answer_body": "案Aで進めてください", "expected_question": "案A・案Bどちらで進める？", "expected_version": "3f2a9c0d1e4b5a67"}
```

`expected_question`・`expected_version`は省略できる。答える人が読んだ問いの文と版（`GET /api/board`のaskに付く`version`。問い・背景・選択肢から作る）を渡すと、読んだ後にどれかが書き換わっていれば書き込まずに409（`CONFLICT`）を返す。同じ問いが積み直されると背景が書き換わるので、古い背景を読んで書いた答えが届かないようにするためのもの。

`answer_body`は空文字列不可・8000字以内の自由文字列。`choices`で選択肢が提示されていても、このエンドポイントが受け取るのは常にフリーテキストであり、選択肢の値をそのまま送るかどうかはクライアント側の判断に委ねられる。ここで答えたaskは、選んだのは人（`decided_by`=`human`）として記録され、`answer_body`が`choices`のどれかと完全に一致すればそれが`chosen`になる。MCPツールの`resolve_ask`で答えたaskは、選んだ人が分からない（`null`）まま残る。

**レスポンス（200）**

```json
{
  "id": 42,
  "status": "answered",
  "triage_pending": true,
  "blocked_activities": [7],
  "next_step": "質問したセッションには回答が届いたことが自動で知らされる。振り分けは回答を読んで作業を続けるセッションが行う: …"
}
```

**レスポンス（400 / 403 / 500）**

```json
{"error": {"code": "VALIDATION_ERROR", "message": "..."}}
```

`ask_id`が整数でない・リクエストボディが不正なJSON・`answer_body`が文字列でない・対象がopen状態でない、はいずれも400（`VALIDATION_ERROR`）。`Origin`ヘッダが許可外のときは403（`FORBIDDEN`、詳細は上記「Hostチェック / Originチェック / CORS」参照）。DB起因のエラーは500（`DATABASE_ERROR`、`message`は一般化された文言。詳細はサーバー側のログにのみ出力される）。`Host`ヘッダが許可外のときは400（プレーンテキストの`Invalid host header`。JSON形式ではない）を返し、この場合askの状態は変化しない。

### POST /api/asks/{ask_id}/withdraw

open状態のaskを取り下げる（問いそのものが要らなくなったとき）。止めていた作業との紐づけは外れる。

**リクエストボディ**

```json
{"reason": "別の方法で解決したので不要"}
```

`reason`は空文字列不可の文字列。

**レスポンス（200）**

```json
{"id": 42, "status": "withdrawn"}
```

`ask_id`が整数でない・ボディが不正なJSON・`reason`が文字列でないか空・対象がopenでない、はいずれも400（`VALIDATION_ERROR`）。403・500・Host不一致の扱いは`/answer`と同じ。記録上の取り下げセッションは`"dashboard"`になる。

### POST /api/asks/{ask_id}/dismiss

回答済みで振り分け前のaskを見送り（dismiss）にする。decisionは作らない（decisionにするpromoteはMCPの`resolve_ask(action="triage", verdict="promote")`で行う）。

**リクエストボディ**

```json
{"dismiss_reason": "一度きりの確認で、記録に残す決定は無い"}
```

`dismiss_reason`は空文字列不可の文字列。

**レスポンス（200）**

見送りの結果をそのまま返す（`status`は`"dismissed"`）。

`ask_id`が整数でない・ボディが不正・`dismiss_reason`が文字列でないか空・対象が回答済み振り分け前でない、はいずれも400（`VALIDATION_ERROR`）。403・500・Host不一致の扱いは`/answer`と同じ。

## サンプル

### curl

PowerShellでは`curl`がInvoke-WebRequestの別名になり`\`による行継続もできないため、`curl.exe`または`Invoke-RestMethod`を使う。

```bash
# open askを一覧取得
curl http://localhost:52837/api/asks?status=open

# ask id=42 に回答
curl -X POST http://localhost:52837/api/asks/42/answer \
  -H "Content-Type: application/json" \
  -d '{"answer_body": "案Aで進めてください"}'
```

### PowerShell

PowerShell 5.1・7.0〜7.3の`Invoke-RestMethod`は、文字列で渡したボディをUTF-8で
送信しない（環境既定のコードページに依存する）。日本語の回答を化けさせずに送るには、
`-ContentType`でcharsetを明示したうえで、ボディ自体もUTF-8のバイト列として渡す。

```powershell
# open askを一覧取得
Invoke-RestMethod http://localhost:52837/api/asks?status=open

# ask id=42 に回答
$json = @{ answer_body = "案Aで進めてください" } | ConvertTo-Json
Invoke-RestMethod -Method Post `
  -Uri http://localhost:52837/api/asks/42/answer `
  -ContentType 'application/json; charset=utf-8' `
  -Body ([System.Text.Encoding]::UTF8.GetBytes($json))
```

### fetch()

```js
// open askを一覧取得
const asks = await fetch("http://localhost:52837/api/asks?status=open")
  .then((r) => r.json());

// ask id=42 に回答
const result = await fetch("http://localhost:52837/api/asks/42/answer", {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ answer_body: "案Aで進めてください" }),
}).then((r) => r.json());
```
