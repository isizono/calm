# Signal機能仕様: report_signal / get_signals / update_signal

## 0. 読み方

本ドキュメントは、calm 自身への故障報告・使用感不満・矛盾検出・運用計測イベントを扱う Signal 機能（`report_signal` / `get_signals` / `update_signal` の3ツール）の仕様を、`src/main.py` の各ツール docstring から抽出してまとめたものである。ツール定義が正であり、本ドキュメントはその写しである。

## 1. report_signal — 記録

calm 自身への故障報告・使用感不満・矛盾検出・運用計測イベントの統一入口。

### 1.1 kind（予約9種、いずれか必須。または `custom:<名前>` で独自区分を追加できる）

- `machine_error`: ツールエラー・hook 失敗・サーバー異常を観察した
- `friction`: calm の使い勝手への不満・違和感（ユーザー発話由来を含む）
- `contradiction`: 既存記録（decision/material/log）と矛盾する結論を出した/検出した。
  - `refs` に矛盾の両側の id を必ず含めること
  - `summary` は「`<新しい結論の要旨>` ↔ `<矛盾する既存記録の title>`」形式
  - `detail` にはどちらの検証アンカー（コミット・日付・検証手段）が強いかの観察を書く
  - `context.resolution` に `existing_correct` / `new_correct` / `unresolved` を書く
- `precedent_miss`（人に同じことを二度言わせた）/ `custom:human_found_conflict`（食い違いを人が先に見つけた）: 直すまで残る。原因と前の答えの記録が無いと積めない
  - `context.route` に原因を書く。`A`=記録に無かった / `B`=記録はあったが届いていなかった / `C`=届く所にあったのに見なかった
  - `refs` に前の答えの記録（食い違いなら両側）を入れる。`A` で記録が無いときは `detail` に人の答えを書く
  - 似た件がまだ直っていなければそこへまとまる。直して閉じてあれば、前の直し方（`previous_fixes`）を付けて開き直る
  - 原因の見立てを直すときは `context.signal_id` に対象の id を入れて報告し直す（回数は増えない）
  - 直していないものは `check_in` の `control.repeat_questions` に、原因ごとの直し方と閉じ方と一緒に出る
- `precedent_misapplied`: 判例の誤類推の事後発覚。`context` に `cited_id` を書く
- `boundary_case` / `rollback`: 運用上の案件記録。`summary` に PR 番号等の案件識別子を含める（dedup の集約単位を案件ごとに分けるため）
- `goal_rollback`: `update_goal` の `reopen_reason`（goal 判定の差し戻し）が書く専用の kind。手で `report_signal` を呼んで報告するものではない
- `guard_block`: PreToolUse hook（内部IDリークブロック・bg入れ子起動ブロック）がdeny判定を下したときにそのhookが書く専用の kind。手で `report_signal` を呼んで報告するものではない。fingerprintはhook名と規則の種類だけで決まり、拒否した具体的な値（リテラル・コマンド文字列等）には依存しないため、同じ規則の再発は1行に畳まれる
- `custom:<名前>`: 予約9種のどれにも当てはまらない観測を記録する（例: `custom:external_rule_conflict`）。既存 kind への流用は、その kind を数える集計を汚すため避けること。名前は `[a-z0-9][a-z0-9_-]{0,39}`（英小文字・数字・`_`・`-`、1〜40字）

### 1.2 引数

| 引数 | 必須 | 内容 |
|---|---|---|
| `kind` | 必須 | 上記9種のいずれか、または `custom:<名前>` |
| `summary` | 必須 | 1行要約（空文字不可） |
| `detail` | 任意 | traceback・引数ダイジェスト・自由記述 |
| `refs` | 任意 | `[{"type": "decision", "id": 123}, ...]` 形式の参照リスト |
| `context` | 任意 | kind ごとの構造化ペイロード |

### 1.3 返り値

- 成功時: `{"id": int, "deduped": bool, "occurrence_count": int}`。二度聞き・人が先に見つけた食い違いを開き直したときは `reopened` と `previous_fixes` が加わる
- 失敗時: `{"error": {"code": "VALIDATION_ERROR", "message": ...}}`

## 2. dedup（occurrence_count）

同一内容の再報告は自動で集約される。集約されると `occurrence_count` が加算され、`deduped: true` が返る。集約単位は kind によって異なり、`boundary_case` / `rollback` は `summary` に含めた案件識別子（PR番号等）で案件ごとに分けられる。

## 3. get_signals — 一覧・集計

`report_signal` で記録されたシグナルを一覧・集計する。

### 3.1 引数

| 引数 | デフォルト | 内容 |
|---|---|---|
| `status` | `"new"` | フィルタ対象の status（`"new"` \| `"triaged"` \| `"promoted"` \| `"dismissed"`）。null 指定で全 status 横断 |
| `kind` | null | フィルタ対象の kind。null 指定で全 kind 横断 |
| `ids` | null | 指定時はこの signal id の集合だけに絞る（他のフィルタとAND条件）。`get_asks` の `ids` と同じ規約で空配列は条件なし扱い。指定時は下記の detail 切り詰めを行わない |
| `limit` | 20 | 取得件数上限（最大100件） |
| `offset` | 0 | 取得開始位置（ページネーション用） |
| `include_stats` | false | true のとき kind×status のクロス集計と直近30日サマリを付与。食い違いの警告があれば `warning_outcomes` に結末の内訳も付く。`by_window` の `miss_rate` が高い窓の種類は警告の届け方を、`off_target_by_match` の `rate` が高い条件は相手の探し方を直す |

### 3.2 返り値

- 成功時: `{"signals": [...], "total_count": int, "stats": {...}(include_stats時のみ), "next": [...](下記切り詰め発生時のみ)}`
- 失敗時: `{"error": {"code": ..., "message": ...}}`

`ids` を指定しない一覧では、各行の `detail` が300字を超える場合は300字に切り詰め `detail_truncated: true` を付与する（DB上の値は変わらない）。切り詰めが発生した行がある場合、`next` に `{"tool": "get_signals", "args": {"ids": [...], "status": null}}` という全文取得用の呼び出しを示す（この経路は切り詰めない）。

各 signal の id は他の get 系ツールと同様 `id_raw` として返る（`id` キー自体は含まない）。`refs` 内の各要素の `id`・`promoted_id`・`context` 内にネストした参照（`missed_ids` 等）も同じ変換で対応する `{id_key}_raw` に退避される。`session_id`/`fingerprint` は記録側の内部相関・dedup専用フィールドのため含まない。

## 4. update_signal — トリアージ状態遷移

シグナルのトリアージ状態を遷移する。

### 4.1 status遷移

`"new"` → `"triaged"` → `"promoted"` / `"dismissed"`

### 4.2 引数

| 引数 | 必須 | 内容 |
|---|---|---|
| `signal_id` | 必須 | 対象シグナルID |
| `status` | 必須 | 遷移先status（`"new"` \| `"triaged"` \| `"promoted"` \| `"dismissed"`） |
| `promoted_type` | 任意 | 昇格先エンティティ種別（`"topic"` \| `"activity"` \| `"decision"` \| `"log"` \| `"material"`）。省略時は既存の紐付けを変更しない |
| `promoted_id` | 任意 | 昇格先エンティティID。`promoted_type` と同時に指定する |
| `fix` | 任意 | 二度聞き・人が先に見つけた食い違いを直して閉じるとき、何をどう直したか。原因が `B`・`C` の行では必須。`A` の行は人の決定（`ask.decided_by="human"`）への `promoted` で閉じる |

`promoted_type`/`promoted_id` は既存エンティティ（topic/activity/decision/log/material）への参照であり、両方指定時のみ実在チェックの上でリンクする。実体の作成は行わない（昇格実体は既存の add 系ツールで別途作成する）。

### 4.3 返り値

- 成功時: `{"signal": {...}}`（更新後の行。id は `id_raw` として返り、`session_id`/`fingerprint` は含まない。`refs`/`promoted_id`/`context` 内参照の `id_raw` 化も含め、`get_signals` と同じ整形）
- 失敗時: `{"error": {"code": ..., "message": ...}}`。`new` へ戻す行と同じ内容の `new` 行が別にある（再発で新しく記録された）場合は `CONFLICT` で、その行の id を `message` に含める（そちらをトリアージする）
