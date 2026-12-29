# シーケンス: check-in v0

## 0. 読み方

本書はcalmのcheck-inユースケースの動きを写し取ったシーケンス仕様である。実装の凍結を目的とするものではなく、コードが一次情報であり、本書はその時点の実装を読みやすく整理したスナップショットである。差異を見つけたらコードを正とする。

check_inの本体実装は`checkin_tier_service.py`（応答をanchor/control/context/catalog/envの5枠に分ける）であり、以下の図の`CheckinSvc`はこのモジュールを指す。`checkin_queries.py`は`checkin_tier_service`と差分通知middlewareが共有するクエリヘルパー（pinned/decisions/logs等の収集関数）と`checkin_scope`のみを持つ。

## 1. 概要

check-inは、特定のアクティビティに紐づいた文脈（関連トピック、決定事項、ログ、資材、pin、タグ、tag_notes、recomposeナッジ）を一括取得し、エージェントが「すぐ作業・議論を開始できる状態」になるためのユースケースである。

- 入口: MCPツール `check_in(activity_id)`（`src/main.py`）
- 呼び出し元: `check-in` スキル、または明示的なエージェント呼び出し
- 主な責務: 関連エンティティの集約取得、status自動更新（in_progress化）、tag_notes注入、coverage算出、recomposeナッジ生成、summary文字列生成
- 副作用: アクティビティのstatusがin_progress以外であればin_progressへ更新される
- 応答の最終化（flavor適用と全体予算）の後で、`checkin_notices_service` が `env.alerts`（DB異常減少）と、最初の呼び出しに限り `env.dashboard`（アクティビティ一覧）・`env.notices`（ask・シグナル等）を足す。定期スナップショットもこのとき取る

## 2. 主要シーケンス

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant Skill as check-in skill
    participant Tool as MCP tool (check_in)
    participant CheckinSvc as checkin_tier_service
    participant TagSvc as tag_service
    participant ActSvc as activity_service
    participant MatSvc as material_service
    participant RelSvc as relation_service
    participant DB as SQLite (activities / decisions / logs / materials / pins / relations_view / tags)

    User->>Skill: check-inしたい
    Skill->>Tool: check_in(activity_id)
    Tool->>CheckinSvc: check_in(activity_id, session_id)

    CheckinSvc->>DB: SELECT activities WHERE id=?
    DB-->>CheckinSvc: activity row（無ければNOT_FOUND）

    CheckinSvc->>TagSvc: get_entity_tags(activity)
    TagSvc->>DB: activity_tags JOIN tags
    DB-->>TagSvc: tags[]
    TagSvc-->>CheckinSvc: tags[]

    CheckinSvc->>TagSvc: collect_tag_notes_for_injection(tags, session_id, always=["intent"])
    Note over TagSvc: セッション内初回タグのみ注入<br/>intent: は毎回注入
    TagSvc->>DB: tag_notes取得
    DB-->>TagSvc: notes[]
    TagSvc-->>CheckinSvc: tag_notes

    CheckinSvc->>DB: relations_view WHERE source=(activity,id) (1次関連)
    DB-->>CheckinSvc: related topic_ids / activity_ids

    CheckinSvc->>DB: discussion_topics + count_decisions/materials_per_topic
    DB-->>CheckinSvc: related_topics（decisions_count/materials_count付き）

    CheckinSvc->>DB: activities WHERE id IN (...)
    DB-->>CheckinSvc: related_activities概要

    CheckinSvc->>DB: activity_dependencies JOIN activities
    DB-->>CheckinSvc: dependencies[]

    CheckinSvc->>DB: pinsテーブル（source=tag(自タグ) OR source=activity(自身)）
    Note over CheckinSvc,DB: (target_type,target_id)でDISTINCT<br/>created_at降順<br/>retracted除外（decision/log）
    DB-->>CheckinSvc: pinned targets (decisions/logs/materials/topics/activities)

    CheckinSvc->>MatSvc: get_materials_by_relation_with_conn(activity_id)
    MatSvc->>DB: relations(activity→material) JOIN materials
    DB-->>MatSvc: materials カタログ
    MatSvc-->>CheckinSvc: materials[]

    CheckinSvc->>DB: decisions WHERE topic_id IN (...) AND retracted IS NULL ORDER BY id DESC LIMIT 15
    DB-->>CheckinSvc: recent_decisions（フラット15件）

    CheckinSvc->>DB: discussion_logs（最新1件はcontent付き / 残りはid+title）
    DB-->>CheckinSvc: latest_log + logs_catalog

    CheckinSvc->>DB: COUNT decisions / COUNT relations(materials)
    DB-->>CheckinSvc: 分母（coverage算出用）

    CheckinSvc->>RelSvc: _get_map_with_conn(activity, id, depth=1-2)
    RelSvc->>DB: relations_view 再帰CTE
    DB-->>RelSvc: 隣接エンティティ（topic/activity/material）
    RelSvc-->>CheckinSvc: catalog

    alt status != in_progress
        CheckinSvc->>ActSvc: update_activity(id, status="in_progress")
        Note over ActSvc: 別connで独立commit<br/>失敗してもwarningのみ
        ActSvc->>DB: UPDATE activities
        DB-->>ActSvc: ok / error
        ActSvc-->>CheckinSvc: 結果
    end

    CheckinSvc->>DB: tag毎にpin対象materialのMAX(updated_at)とtagスコープdecision件数
    DB-->>CheckinSvc: hint判定用カウント
    Note over CheckinSvc: 増分>=30 or 総数>=15 で発火

    CheckinSvc-->>Tool: result(anchor: {activity, pinned}, control: {goal, asks, dependencies}, context: {topics, activities, decisions, latest_log, materials}, catalog: {logs, map}, env: {tag_notes, hints, coverage, session, flow_guide})
    Tool-->>Skill: result
    Skill-->>User: 概要 + 進捗 を整形表示
```

## 3. ステップ詳細

1. ユーザーがcheck-inを依頼する。スキルがアクティビティ選択を仲介する場合もある。
2-3. スキルが `check_in(activity_id)` MCPツールを呼び、ツールは `checkin_tier_service.collect_and_assemble` に委譲する。session_idは `get_caller_session_id()`（起動器が発行する恒久識別子を優先し、無ければMCPコンテキストの `ctx.session_id` にフォールバック）で解決する。
4-5. activityをSELECTする。存在しなければ `NOT_FOUND` を返して終了する。
6-8. アクティビティのタグを取得する（`activity_tags` JOIN `tags`）。
9-12. tagsをもとに `collect_tag_notes_for_injection` を呼びtag_notesを集める。セッション内初回タグのみ注入されるが、`intent:` namespaceは毎回注入される。
13-14. `relations_view` から直接関連の `topic_ids` / `activity_ids` を取得する。
15-16. 関連topicの基本情報（title）に `count_decisions_per_topic` と `count_materials_per_topic` の結果を結合し、`related_topics` を作る。
17-18. 関連activityの概要（title, status）をバッチ取得する。
19-20. `activity_dependencies` を引いて、依存しているactivityを `dependencies` として返す。
21-23. pinsテーブルを引く。source=tag（このactivityの自タグ）と source=activity（自身）の和を取り、(target_type, target_id) でDISTINCT、created_at降順で並べる。decision/logは `retracted_at IS NULL` でフィルタする。target_type別に `decisions / logs / materials / topics / activities` のキーへ振り分ける（0件キーは省略）。
24-26. `material_service.get_materials_by_relation_with_conn` がactivity直接関連のmaterialカタログを新しい順に最大20件返す（件数上限・予算の切り詰めはどちらも末尾＝古い側から落とす）。
27-28. 関連topic横断の `recent_decisions` を取得する（retracted除外、ID降順、上限15件）。title優先・decision本文fallback。
29-30. `discussion_logs` から最新1件を content付きで取得し、残りはid+titleの `logs_catalog` にする（retracted除外）。
31-32. coverage算出用に「topic横断の全decision件数」と「activity直接関連のmaterial件数（retracted除外）」をCOUNTする。logsは取得済み件数から組み立てる。coverageは `"N/M"` 文字列でレスポンス先頭キーとして返る。
33-35. `relation_service._get_map_with_conn` が depth=1〜2 の再帰CTEで隣接カタログを取得する。返却フィルタは topic/activity/material（decision/log は経由のみ）。
36-40. activityのstatusがin_progress以外ならupdate_activityで自動更新する。`update_activity` は別connで独立コミットされ、失敗してもwarningだけ出してチェックインは継続する（fail-soft）。
41-42. activityに紐づく`domain:`タグを対象に、`_get_hints_for_activity`/`_get_hints_for_tag` がpinされたmaterialの最終更新時刻Tを基準に「Tより後に追加されたdecisionが閾値以上か（メンテナッジ）」または「materialが無くてもdecision総数が閾値以上か（ブートストラップナッジ）」を判定し、`env.hints` として返す。
43. 収集した情報をanchor/control/context/catalog/envの5枠に組み立てる（summary文字列は生成しない。スキル側が`anchor.activity.title`とintentタグから同じ内容を自前で組む）。
44-46. 結果がツール経由でスキルに返り、スキルは概要セクションと進捗セクションに整形してユーザーに伝える。

## 4. 入力・出力

### 入力

| 名前 | 型 | 必須 | 説明 |
|---|---|---|---|
| activity_id | int | 必須 | check-in対象アクティビティのID |
| session_id | str | 暗黙 | `get_caller_session_id()`で自動解決（起動器の恒久識別子を優先）。tag_notes・flow_guideの「初回注入」判定に使う。サブエージェントからの呼び出しは、hookが足す識別子引数を使い、`delivery_key()`で親と別のキーになる |

### 出力（成功時）

5つの枠（anchor/control/context/catalog/env）に分けて返す。中身が空の枠・キーは省く（`anchor.activity`・`control.goal`・`env.coverage`・`env.session`は常に置く）。

| キー | 型 | 説明 |
|---|---|---|
| anchor.activity | object | id, title, description, status, tags |
| anchor.pinned | object | pin経由で注入されたdecisions/logs/materials/topics/activities（0件キーは省略） |
| control.goal | object | そのactivityの終了条件の現在状態と次の一手 |
| control.previous_windows | object | このactivityに前に入ったセッションの生死と、最後の記録の後に書き換えた分（あるときだけ） |
| control.asks | object | このactivityをblockしているaskをawaiting_answer/awaiting_triageに分けて最大5件 |
| control.dependencies | array | depends_on先のactivity一覧 |
| context.topics | array | 関連topic情報（id, title, decisions_count, materials_count） |
| context.activities | array | 関連activity概要（id, title, status）。新しい順に最大20件 |
| context.decisions | array | 関連topic横断の決定事項上位15件（新しい順、retracted除外） |
| context.latest_log | object \| null | 関連topic横断の最新ログ1件（content付き） |
| context.materials | array | activity直接関連のmaterialカタログ。新しい順に最大20件（retracted除外） |
| catalog.logs | array | latest_log以外のログカタログ |
| catalog.map | object | 2次カタログ（隣接エンティティ） |
| env.tag_notes | array | セッション内初回タグまたはintent:タグの教訓 |
| env.hints | array | recomposeナッジ。発火条件を満たすtagがあるときのみ |
| env.coverage | object | `decisions / materials / logs` を `"取得済/全体"` 形式で返す |
| env.session | object | セッション別名レジストリの登録結果 |
| env.flow_guide | str | セッション内で最初のcheck_inのときのみ |
| near_activities | object | 応答の最初のキー。題と説明の近い作業（最大2件）と、そこや同じ作業にいる別の窓。サブエージェントには付かない |
| env.nearby_sessions | array | セッション台帳で生きている他のセッション（最大5件、同じ作業→近いトピック→最後に動いた順、掲示板で呼ぶときの別名付き）。サブエージェントには付かない |

応答全体が10,000字を超えるときはtruncatedキーが付く（切り詰めの詳細はresponse_budgetモジュール、mcp-tools.md 2.18参照）。旧フラット形にあった`topic`（related_topicsが1件のときの重複キー）と`summary`（2行サマリー）は削除された。

### 出力（エラー時）

`{"error": {"code": "NOT_FOUND" | "DATABASE_ERROR", "message": "..."}}`

## 5. エッジケース・例外

- activity_idが存在しない: `NOT_FOUND` を即返す。副作用なし。
- 関連topicが0件: `context.topics` / `context.decisions` / `context.latest_log` は省略される（tier形は中身が空のキーを省く）。coverageの分母も0になる。
- session_id取得失敗（get_caller_session_id()がNoneを返す）: 既出管理の記録を読み書きしない。tag_notesは毎回全文を返し、flow_guideも毎回付く（共有キーへの相乗りはしない）。ツール自体は動作する。
- pinsが0件: `anchor.pinned` キーごと省略する。
- pinned対象がretracted済み: decision/logのみ `retracted_at IS NULL` でフィルタするため落ちる（material/topic/activityにはretracted_atカラムが無く落ちない）。
- statusがcompletedのアクティビティ: 自動的にin_progressに「再オープン」される。追加作業発生に対応するための意図的仕様。このactivityをblockしているaskがある場合、再オープンをaskの配達より必ず先に行う。
- update_activityが失敗: warningログに出すのみで、check-inの戻り値には影響しない（fail-soft）。
- intent:タグが無い: スキルが組む出力の `intent:` 行は `(未設定)` と表示される（summaryフィールド自体は無い）。
- recompose hintsの閾値未達: `env.hints` キーごと省略される。
- pinsテーブルの `source_type='tag'` は注入対象を5種に限定（decision/log/material/topic/activity）。`target_type='tag'` は処理しない。
- goalブロックの組み立てで例外が起きる: `control.goal` にerror形が入るだけで他のキーは失われない。machine_errorのsignalが同じ接続で記録される。

## 6. 関連

- 関連スキル: `check-in`, `activity-start`, `activity-finish`, `recompose-context`
- 関連tool: `get_activities`, `get_logs`, `get_decisions`, `search`, `update_activity`
- 主要service: `checkin_tier_service`, `response_budget`, `goal_service`, `ask_service`, `tag_service`, `activity_service`, `material_service`, `relation_service`, `hint_service`
- DB: `activities`, `activity_tags`, `activity_dependencies`, `relations`, `relations_view`, `pins`, `discussion_topics`, `decisions`, `discussion_logs`, `materials`, `tags`

## 7. 既知の課題

5次元統合レポートT2（Read Path分析）で次の課題が指摘されている。

- **coverage の materials 分母が pin注入分を含まない**（P9）。`coverage.materials` は `relations(source=activity)` の件数しか分母に含まないため、pinで寄せた重要materialを「カバーし切ったか」の判断指標として片手落ちになる。Pr9で `pinned_materials: "K"` をcoverageに足す案あり。
- **coverageを先頭キーに置く設計は強み**（S6）の一方で、coverageが「3呼び」（search → get_by_ids → get_material）のループを誘発する一因になっているという指摘がP4にあった。本変更で `get_by_ids` の material レスポンスに `content` / `source` を同梱し、2呼びに短縮済み。
- **hint生成は`hint_service`に統一済み**（P8は解消）。recompose系のhintは`_get_hints_for_tag`/`_get_hints_for_activity`（tag単位、domain:限定、初回30/増分100）に一本化されており、並走する別実装は存在しない（`docs/architecture/components.md` §3.6参照）。
- **update_activityが別コネクション**で独立コミットされる（既存APIの制約）。check_inのトランザクションとは独立しており、片方だけ成功するケースがあり得る。
- **recompose hintsの閾値**（初回30 / 増分100）は暫定値であり、運用フィードバックで調整する前提。テレメトリ基盤（Pr7）がないため定量根拠を得る手段が現状ない。
