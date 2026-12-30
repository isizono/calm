<!-- ccm-doc-sync
watch-tags: domain:calm, domain:cc-memory
watch-direction: true
watch-migrations: true
last-synced: 2026-12-03
last-synced-migration: 0098
-->

# CALM DBスキーマ v0

## 0. 読み方

本ドキュメントは CALM 本体（SQLite データベース）のスキーマについて、設計判断の背景・変遷・既知の課題をまとめた手書きの作業用ドキュメントである。凍結を目的としない。

**カラム名・型・NULL可否・デフォルト値・インデックスの現在値は本ドキュメントには書かない。** これらは `docs/spec/db-schema-tables.md`（`scripts/dump_db_schema.py` が `migrations/` 全適用後の実スキーマから自動生成、手動編集禁止）を正とする。本ドキュメントは「今どういう形か」ではなく「なぜこの形なのか」に集中する。§3 各テーブル節は用途・変遷（旧カラムの追加/削除履歴等）・設計判断の背景のみを記述し、正確なカラム一覧は都度 `db-schema-tables.md` の該当節へのリンクで参照する。

- 一次情報は `migrations/` 配下の yoyo マイグレーションファイル全体である
- 表面化していない（コード読み込みでも確認できない）事項は「未確認」と明記する
- 呼び出した本人の指定なしにサーバー・hook・保守スクリプトが行を書き換える箇所（自動の状態変更）は、`docs/architecture/invariants.md` の「自動で状態が変わるもの」に一覧がある。そうした書き込みを足す・変えるときは、そちらの表も直す
- 既知の課題は5次元統合レポートの T1（エンティティモデル & データアーキ）の指摘事実を §8 にまとめる。解消済みの項目は削除せず、取り消し線 + 解消日で残す（詳細は `docs/spec/doc-sync-convention.md` §6）

凡例:
- カラムごとの「関連 migration」は、最後にそのカラム形状を確定したファイル番号を示す
- 論理的なエンティティ名（topic / activity / decision / log / material / habit）と物理テーブル名（`discussion_topics` / `activities` / `decisions` / `discussion_logs` / `materials` / `habits`）の両方を併記する

---

## 1. 全体像

```mermaid
erDiagram
  discussion_topics ||--o{ topic_tags : ""
  activities ||--o{ activity_tags : ""
  decisions ||--o{ decision_tags : ""
  discussion_logs ||--o{ log_tags : ""
  materials ||--o{ material_tags : ""
  asks ||--o{ ask_tags : ""
  tags ||--o{ topic_tags : ""
  tags ||--o{ activity_tags : ""
  tags ||--o{ decision_tags : ""
  tags ||--o{ log_tags : ""
  tags ||--o{ material_tags : ""
  tags ||--o{ ask_tags : ""
  tags ||--o| tags : "canonical_id"

  activities ||--o{ activity_dependencies : "depends_on"
  decisions ||--o{ decision_supersedes : "supersedes"
  decisions ||--o{ decision_destabilization_resolutions : "resolves"

  discussion_topics ||--o{ relations : "polymorphic"
  activities ||--o{ relations : "polymorphic"
  decisions ||--o{ relations : "polymorphic"
  discussion_logs ||--o{ relations : "polymorphic"
  materials ||--o{ relations : "polymorphic"

  discussion_topics ||--o{ pins : "polymorphic"
  activities ||--o{ pins : "polymorphic"
  decisions ||--o{ pins : "polymorphic"
  discussion_logs ||--o{ pins : "polymorphic"
  materials ||--o{ pins : "polymorphic"
  tags ||--o{ pins : "polymorphic"

  discussion_topics ||--|| search_index : "trigger sync"
  activities ||--|| search_index : "trigger sync"
  decisions ||--|| search_index : "trigger sync"
  discussion_logs ||--|| search_index : "trigger sync"
  materials ||--|| search_index : "trigger sync"
  search_index ||--|| search_index_fts : "rowid"
  search_index ||--|| vec_index : "rowid (app layer)"
  tags ||--|| tag_vec : "rowid (app layer)"

  habits {
    int id
    text content
    int active
    text description
    text trigger_mode
    real importance_score
    timestamp last_recalled_at
    text status
  }
```

補足:
- `relations` / `pins` はポリモーフィックな多対多関係を1テーブルで束ねる。図上はエンティティ別の線で表現したが、物理的には `(source_type, source_id, target_type, target_id)` の文字列 + 整数の PK 組み合わせで識別する
- decision / log の親 topic 帰属も 0046 以降は `relations`（`relation_type='belongs_to'`）で表現する。旧 `decisions.topic_id` / `discussion_logs.topic_id` の直接 FK は 0047 で物理削除済みのため、図上に個別の辺としては描いていない（§3.3 / §3.4 / §4 参照）
- `tag_vec` / `vec_index` は sqlite-vec の仮想テーブルで、外部 FK を張れないためアプリ層で同期する
- `habits` は他エンティティ群とは独立しており、タグ・リレーション・検索インデックスのいずれにも接続していない
- 図には含めていないが、`search_telemetry`（0041）/ `citations`（0042）/ `citation_event_log`（0046）の3テーブルが 0040 以降に追加されている。いずれも既存5エンティティのライフサイクル（タグ・relations・search_index）には接続しない補助テーブルのため省略した。詳細は §2 / §3 を参照
- `session_identity` テーブルと5エンティティの `caller_session_id` カラムは 0048 で追加されたが、role-based capability gating 機構（呼び出し元の指揮層解体に伴い不要化）の撤去とあわせて 0057 で削除された

---

## 2. テーブル一覧

| 物理テーブル名 | 論理名 | 主用途 |
|---|---|---|
| `discussion_topics` | topic | 議論の器（関心事・問題・機能） |
| `activities` | activity | 作業の器（intent + status を持つ作業単位） |
| `decisions` | decision | 双方が合意した決定事項 |
| `discussion_logs` | log | 議論や作業の経緯を残す記録 |
| `materials` | material | 生成された成果物（ドラフト・分析・調査レポートなど） |
| `habits` | habit | 全セッション共通の行動ルール |
| `tags` | tag | namespace + name による分類タグ |
| `topic_tags` | — | topic ↔ tag junction |
| `activity_tags` | — | activity ↔ tag junction |
| `decision_tags` | — | decision ↔ tag junction |
| `log_tags` | — | log ↔ tag junction |
| `material_tags` | — | material ↔ tag junction |
| `relations` | — | 5エンティティ間の related 関係 + topic への belongs_to 帰属 + 記録と subject をつなぐ about（ポリモーフィック、about は relations_view に出さない） |
| `activity_dependencies` | — | activity 間の有向 depends_on |
| `decision_supersedes` | — | decision 間の有向 supersedes/destabilizes（kind列で区別） |
| `decision_scopes` | — | 人の指示が効く範囲（その作業・そのリポジトリ・どの作業でも） |
| `decision_destabilization_resolutions` | — | destabilizesエッジ単位の解消記録（reaffirmed/revised/retracted） |
| `pins` | — | 任意エンティティ間の有向 pin（注意フラグ） |
| `search_index` | — | 全エンティティ統一の検索インデックス中間テーブル |
| `search_index_fts` | — | search_index と rowid 連動する contentless FTS5 仮想テーブル |
| `vec_index` | — | search_index と rowid 連動する sqlite-vec 仮想テーブル（384次元） |
| `tag_vec` | — | tags と rowid 連動する sqlite-vec 仮想テーブル（384次元） |
| `relations_view` | — | relations / activity_dependencies / decision_supersedes を統合した VIEW |
| `search_telemetry` | — | search() 呼出ごとのquery/parameters/結果件数の記録（運用計測用） |
| `citations` | — | 本文中の `{{cite:X#NNN}}` 参照の構造化保存 |
| `citation_event_log` | — | write時sanitize等のテキスト変換イベントの逐次記録（旧 sanitize_log の後継） |
| `signal_events` | signal | CALM自身の故障・使用感不満・矛盾検出・運用計測イベントの記録先 |
| `asks` | ask | 人間の判断を待つ問いの記録先（判断委譲の受け皿） |
| `ask_blocks` | — | ask ↔ activity junction（このaskが答え待ちで止めているactivity） |
| `ask_requesters` | — | ask ↔ 要求元session_id junction（UNION蓄積） |
| `ask_tags` | — | ask ↔ tag junction |
| `ask_vec` | — | asks と rowid 連動する sqlite-vec 仮想テーブル（384次元、cosine距離） |
| `feedback_vec` | — | feedback_entries と rowid 連動する sqlite-vec 仮想テーブル（384次元、cosine距離） |
| `injection_telemetry` | — | 記録=クエリ添付（記録系ツールの関連既存記録top3提示）の追随カウンタ present側台帳 |
| `destination_telemetry` | — | 宛先候補（📮）を算出した呼び出しの台帳（呼び出したツール・経路・候補数・出さなかった理由） |
| `write_receipts` | — | 起動器が付けた番号ごとの、その書き込みで作った記録の控え（送り直しで二重に書かないため） |
| `instance_meta` | — | 自インスタンスを識別する識別子（export/importバンドルの複合キー発行の基盤）を保持する単一行テーブル |
| `import_provenance` | — | importしたエンティティの出自（出生インスタンス・出生ID・content_hash）を保持する台帳 |
| `unrecorded_writes` | — | 最後の記録の後にファイルを書き換えた回数と触ったファイル（会話とactivityの組ごと） |
| `subject_kinds` | — | subject の種別（machine / repo）。種別を足すときは行を足す |
| `subjects` | subject | 機械・repoなど記録の外にある対象（handle で一意） |
| `subject_aliases` | — | subject の別名（大文字小文字無視で一意、3文字以上は既定で自動リンク対象） |
| `subject_facts` | — | subject についての事実。key ごとに現行1件（superseded_by IS NULL）、置き換え履歴と確認日時を持つ |
| `research_runs` | — | 記録を残さずに続けた調べもの（Web検索・ページ取得）の回数と、促した時刻・残った時刻 |

行数感（規模）はランタイム情報のため本ドキュメントでは未記載とする。

---

## 3. 各テーブル詳細

カラム名・型・NULL可否・デフォルト値・インデックスの現在値は `docs/spec/db-schema-tables.md`（自動生成）を参照。以下は各テーブルの用途・変遷・設計判断の背景に絞った手書きメモである。

### 3.1 discussion_topics

議論トピック。1つの関心事・問題・機能を表す。

補足:
- 0001 で project_id / parent_topic_id を持つ階層構造として作成されたが、0010 で両カラムとも削除された
- 親子帰属は現状もたず、トピック間関連は `relations` テーブル（`source_type='topic'`）で表現する
- caller_session_id カラムは 0048 で追加されたが、0057 で削除された（§6）

関連 migration: 0001（新設）/ 0003（project→subject リネーム）/ 0010（subject_id, parent_topic_id 削除）/ 0048（caller_session_id 追加、のち0057で削除）

カラム一覧・インデックス: `db-schema-tables.md` の `discussion_topics` 節参照。

### 3.2 activities

作業の器。status を持つ。

補足:
- 0001 で tasks として作成され、0011 で activities にリネーム
- 0007 で `blocked` status 削除、0026 で `snoozed` 追加、0027 で `shelved` 追加
- topic_id は 0001 で存在 → 0010 で削除 → 0016 で復活 → 0021 で relations 化に伴い再削除、という往復履歴を持つ。現状は relations テーブル経由でトピックに紐づける
- last_heartbeat_session_id は 0040 で追加。自セッションのheartbeatを「別セッション扱い」と誤表示していた問題の解消用
- orch_managed カラムは 0045 で追加されたが、0080 で削除された。従来の素タグ `orch-managed` の存在/不在で表現していた属性を構造的カラムへ昇格したものだった（同migrationで既存タグ付きactivityへの一括反映も実施）。カラム化のもとになった複数 Claude Code セッション運用体系自体が解体され、新規に orch_managed=1 で作成される activity が出なくなった一方、hint抑制等の判定箇所には参照が残り続け「死んだカラム」と誤読されていたため撤去した
- caller_session_id カラムは 0048 で追加されたが、0057 で削除された（§6）
- closed_at・closed_by・closed_reason は 0077 で追加。goal機構（§3.28-3.30）の judge_goal・update_goal（差し戻し）・update_activity が、activityが最後にどう閉じたか（誰の意思で・なぜ）を記録するための列。3列とも NULL 許容の ADD COLUMN で、既存行は NULL のまま始まる。closed_by の CHECK が closed_at を参照するため、closed_at を先に追加する
- closed_by の値 auto は 0093 で追加。14日以上動きの無い一回きりの相談・調査、30日以上動きの無い止まった作業、60日以上動きの無い開発の作業、子がどれも完了せずに閉じた自動の束を、サーバーが check_in の応答を組むときに自動で閉じた場合に書く（サーバー専用、`update_activity` の引数では受けない）。テーブルの作り直しを避け、closed_by 列だけを足し直した（列の並びは closed_by が末尾に移る）
- stop_reason・stop_holder・stop_reason_source・stop_reason_at は 0102 で追加。止まっている作業について、作業者（`update_activity` の `stop_reason`・`stop_holder`、主体は worker）や見回り（patrol）が書く理由の一行・誰の手にあるか（human/claude/external）・誰が書いたか・書いた時刻。4列とも NULL 許容の ADD COLUMN で、消すときは4列とも NULL に戻す。書いても updated_at は進めない（理由を書き置くことは作業を進めたことにならないため）。作業ボード（get_work_board・/api/activities/board）は、導いた止まり方がただ触られていないだけのもの（stalled・idle・unstarted・resting）で、書いた後に触られていないときだけ使う
- stop_check_target・stop_check_done・stop_check_seen・stop_checked_at は 0131 で追加（§3.54）
- resumed_at は 0141 で追加。作業を始めた（in_progressにした）か、閉じた作業を動かし直した時刻。NULL 許容の ADD COLUMN で、前からある行は、自動で閉じた後に開いているものだけ updated_at を入れた。期限切れの snoozed が pending に戻るときは書かない（§3.55）
- idle_floor_at は 0141 で追加。自動クローズの日数を、これより前からは数えない時刻。0141 を当てたときに開いていた行に、その時点の updated_at を入れた（測り方を行の時刻から仕事の進みへ変えた直後に、まとめて閉じないため）。後から書く処理は無く、新しい行は NULL
- last_read_log_id は 0103 で追加。子を持つactivity（判定前のgoalに別のactivityへ結んだ条件があるもの）の check_in で、どこまで読んだか。読んだ時点の discussion_logs 全体の最大のidを入れ、次の check_in ではこのactivityに直接関連するtopicに属する、それより大きいidのログを「届いたログ」として出す。NULL 許容の ADD COLUMN で、NULL の間は次の check_in でその時点の最大のidから数え始める。check_in の応答を最後まで組み立てられたときだけ進め、戻さない。updated_at は変えない
- description_updated_at は 0125 で追加。説明を最後に書き換えた時刻（`update_activity`の`description`と取り込みで進む。題の変更で「前の題」の行が足されるだけでは進めない）。NULL 許容の ADD COLUMN で、NULL なら created_at で代える。check_in が、説明より後に増えた決定を数えるのに使う

関連 migration: 0001 / 0007 / 0010 / 0011 / 0016 / 0017 / 0021 / 0026 / 0027 / 0040（last_heartbeat_session_id）/ 0045（orch_managed追加、のち0080で削除）/ 0048（caller_session_id追加、のち0057で削除）/ 0077（closed_at・closed_by・closed_reason追加）/ 0093（closed_byの値autoを追加）/ 0102（stop_reason・stop_holder・stop_reason_source・stop_reason_at追加）/ 0103（last_read_log_id追加）/ 0131（stop_check_target・stop_check_done・stop_check_seen・stop_checked_at追加）/ 0141（resumed_at・idle_floor_at追加）

カラム一覧・インデックス: `db-schema-tables.md` の `activities` 節参照。

### 3.3 decisions

双方が合意した決定事項。

補足:
- 0001 では topic_id が NULL 許容だったが、0005（重複番号片方）で NOT NULL 化された（`first_topic` への移行付き）。0006 で ON DELETE CASCADE 追加
- 0031 で retracted_at 導入、0037 で title 追加
- pinned カラムは 0029 で追加されたが、0034/0035 で pins テーブル化により削除された
- **`topic_id` カラムは現在存在しない**。0046 で NULLABLE 化 + FK 制約撤去、0047 で物理削除された。親 topic 帰属は `relations`（`source_type='decision', target_type='topic', relation_type='belongs_to'`）で表現する（§3.9 / §4 参照）。旧 `idx_decisions_topic_id` インデックスも 0046 で撤去済み
- caller_session_id カラムは 0048 で追加されたが、0057 で削除された（§6）

関連 migration: 0001 / 0005（topic_id NOT NULL、のち撤去）/ 0006 / 0029 / 0031 / 0035 / 0037 / 0046（topic_id NULLABLE化・belongs_to複製）/ 0047（topic_id 物理削除）/ 0048（caller_session_id追加、のち0057で削除）

カラム一覧・インデックス: `db-schema-tables.md` の `decisions` 節参照。

### 3.4 discussion_logs

議論や作業の経緯。

補足:
- 0001 では content のみ。0008 で title カラム追加 + 検索インデックス登録
- 0006 で ON DELETE CASCADE 追加
- 0031 で retracted_at 導入
- pinned カラムは 0029 で追加 → 0035 で削除
- **`topic_id` カラムは現在存在しない**（decisions と同じ経緯。0046 で NULLABLE化、0047 で物理削除）。親 topic 帰属は `relations`（`relation_type='belongs_to'`）で表現する。旧 `idx_logs_topic_id` インデックスも 0046 で撤去済み
- caller_session_id カラムは 0048 で追加されたが、0057 で削除された（§6）

関連 migration: 0001 / 0006 / 0008 / 0029 / 0031 / 0035 / 0046（topic_id NULLABLE化・belongs_to複製）/ 0047（topic_id 物理削除）/ 0048（caller_session_id追加、のち0057で削除）

カラム一覧・インデックス: `db-schema-tables.md` の `discussion_logs` 節参照。

### 3.5 materials

成果物（ドラフト・分析結果・調査レポート等）。

補足:
- 0013 で activity_id FK 直結エンティティとして新設 → 0023 で activity_id 削除し独立エンティティ化、relations 経由で activity に紐づく構成へ
- 0029 で pinned カラム追加 → 0034 で pins テーブルへ移行 → 0035 で pinned カラム削除
- 0032 で source カラム追加、0036 で updated_at カラム追加
- retracted_at は 0043 で追加された（decision/log の retract 機構（0031）に対称化）。§6 の記載（「decision/log にのみあり material には無い」）は 0043 時点で古くなっている
- caller_session_id カラムは 0048 で追加されたが、0057 で削除された（§6）

関連 migration: 0013 / 0018 / 0023 / 0029 / 0032 / 0034 / 0035 / 0036 / 0043（retracted_at）/ 0048（caller_session_id追加、のち0057で削除）

カラム一覧・インデックス: `db-schema-tables.md` の `materials` 節参照。

### 3.6 habits

全セッション共通の行動ルール（旧 reminders）。

補足:
- 0019 で reminders として新設、0025 で habits にリネーム
- タグ・リレーション・検索インデックス・embedding のいずれにも接続しない。事実上「設定/ポリシー」として独立
- 0058 で description / trigger_mode / importance_score / last_recalled_at を追加し、SessionStart全件全文注入からalways/intelligently分割注入に変更
- 0059 で status を追加し、intelligently層マニフェストのソートに importance_score（昇順、1が最優先）を使うよう変更
- 無効の印は `active` と `status` の2列ある。どちらを正にするかは未決のため、配信（always全文・
  intelligentlyマニフェスト）とアプリ層のalwaysプール合計は、`active=1` かつ `status='active'` だけを数える
- 0060 で、0058時点の既定値1.0が新しい意味づけ（1=critical）と衝突しないよう
  trigger_mode='intelligently'かつimportance_score=1.0（未設定）のhabitを3（default）に
  補正したうえで、importance_scoreにCHECK(IN (1, 2, 3))を追加（テーブル再構築）
- last_recalled_at はレンダー時decay述語（`is_decay_eligible`）の入力でもあり、trigger_mode='intelligently'の
  habitで作成から `HABIT_MANIFEST_DECAY_DAYS`（既定90日）を超え、かつこの値も同日数以内に更新されていない
  場合はマニフェスト表示から除外される
- 0065 で、`trigger_mode='always'` かつ `active=1` な habit の content 合計文字数が
  2000字を超えて増加する INSERT/UPDATE を `RAISE(ABORT)` で拒否するDBトリガー
  （ラチェット型天井、縮む変更は天井超過中でも常に許可）を追加。アプリ層
  （habit_service）が持つ1500字ゲートとは独立した、直接書き込み経路向けの保険。
- 0098 で、この2トリガーを `status='active'` のものだけで数えるよう差し替えた（アプリ層のゲート・配信と
  同じ集合。UPDATE トリガーの対象列に `status` を加え、archived→active の復帰も見張る）。
  archived の always habit は天井の合計に入らない

関連 migration: 0019 / 0022（初期データ追加）/ 0025 / 0058（description / trigger_mode / importance_score / last_recalled_at 追加）/ 0059（status 追加）/ 0060（importance_score データ補正 + CHECK制約追加）/ 0065（always プール合計ラチェット天井トリガー追加）/ 0098（天井トリガーを status='active' だけで数える）

カラム一覧・インデックス: `db-schema-tables.md` の `habits` 節参照。

### 3.7 tags

namespace + name による分類タグ。

補足:
- 0009 で新設。当初 namespace CHECK は `('', 'domain', 'scope', 'mode')`
- 0014 で `scope` を素タグに降格、`mode` → `intent` リネーム、CHECK = `('', 'domain', 'intent')`
- 0012 で notes、0015（重複番号片方）で canonical_id、0024 で description 追加
- canonical_id を設定する（別名に統合する）と、`tag_service.TAG_REFERENCES` に並ぶ列をすべて
  canonical 側へ付け替える。記録の5つの中間表・`ask_tags`・tag が起点か終点の `pins`・`subjects.tag_id`。
  主キーが重なる行は先に消し、tag 同士の pin が自分自身を指すようになったものも消す。
  `hint_cooldowns` は一時的な抑止の状態なので付け替えない
- 0039（重複番号片方 `extend_tag_namespace`）で namespace CHECK 制約自体を撤廃し、任意 TEXT を受け付ける形に再構築（妥当性は Python 層で検証）
- 0061 で archived_at / archived_reason 追加。tag notes の自動注入からは除外しつつ、
  search 等の取得系では削除せずラベル付きで下位表示するための退役フラグ
- 0064 で last_injected_at 追加。tag notes の遭遇時注入（`collect_tag_notes_for_injection`）が
  実際に notes を全文配信した実績を記録し、レンダー時decay述語（`is_decay_eligible`）の入力に使う。
  check_in では応答を返せたときだけ書く（失敗した check_in では書かない）。
  作成から `TAG_NOTES_DECAY_DAYS`（既定180日）を超え、かつこの値も同日数を超えて更新されていない
  タグは自動注入時に notes 全文の代わりに1行ポインタ文言へ縮退する
- 0066 で、notes が4000字を超えて増加する INSERT/UPDATE を `RAISE(ABORT)` で拒否する
  DBトリガー（1タグあたりのラチェット型天井、縮む変更は天井超過中でも常に許可）を追加
- 0088 で notes_updated_at 追加。`update_tag` の notes 書き込み・`demote_tag_notes`、
  import 経由の notes 書き込みでこの列を更新する（整理・取り込みしたタグは「いま手入れした」扱いで全文配信が戻る）。
  レンダー時decay述語（`is_decay_eligible`）の入力は
  last_injected_at と notes_updated_at のうち新しい方を使う

関連 migration: 0009 / 0012 / 0014 / 0015_tag_canonical / 0024 / 0039_extend_tag_namespace / 0061_add_tag_archived / 0064_add_tags_last_injected_at / 0066_add_tags_notes_ratchet_trigger / 0088_add_tags_notes_updated_at

カラム一覧・インデックス: `db-schema-tables.md` の `tags` 節参照。

### 3.8 topic_tags / activity_tags / decision_tags / log_tags / material_tags

各エンティティ ↔ tag の junction table。構造は全て同型。

補足:
- `task_tags` として 0009 で作成 → 0011 で `activity_tags` にリネーム（`task_id` → `activity_id`）
- `material_tags` は 0023 で追加

関連 migration: 0009 / 0011 / 0023 / 0049

カラム一覧・インデックス: `db-schema-tables.md` の `topic_tags` 節参照。

### 3.9 relations

5エンティティ（topic / activity / decision / log / material）間の対称な「related」関係を1テーブルに統合したポリモーフィック関係表。

正規化制約:
- `CHECK (source_type < target_type OR (source_type = target_type AND source_id < target_id))`
- これにより重複・逆順格納が物理的に排除される

補足:
- 0033 で5つの個別 relation テーブル（topic_relations / topic_activity_relations / activity_relations / topic_material_relations / activity_material_relations）を統合し新設
- ポリモーフィック FK のため DB 側 FK 制約は張れず、CASCADE は trigger（`trg_relations_cascade_delete_*` 5本）で実現
- 0033 時点では `relation_type` は CHECK で `'related'` 固定のデッドカラムだった（depends_on / supersedes は別テーブル）
- **0046 で `relation_type` の CHECK を `('related', 'belongs_to')` に緩和**。子→親（decision/log/material/activity → topic）の帰属を表す `belongs_to` を追加し、全5エンティティの親帰属をこの1系統に統一した（旧 `decisions.topic_id` / `discussion_logs.topic_id` FK・旧 material/activity の `related` 流用を置き換え）
- `belongs_to` クエリの hot path 用に partial index を2本追加（0046）: `idx_relations_belongs_to_tgt`（子→親方向）/ `idx_relations_belongs_to_src`（親→子方向）

関連 migration: 0020（旧個別テーブル新設）/ 0023（material 系追加）/ 0033（統合）/ 0046（belongs_to 追加・partial index 2本）

カラム一覧・インデックス: `db-schema-tables.md` の `relations` 節参照。

### 3.10 activity_dependencies

activity 間の有向 `depends_on` 関係。

制約:
- `CHECK (dependent_id != dependency_id)`
- 循環検出は relation_service（DFS）で実装される

関連 migration: 0028

カラム一覧・インデックス: `db-schema-tables.md` の `activity_dependencies` 節参照。

### 3.11 decision_supersedes

decision 間の有向関係。`kind`列で意味論を2つに分ける。`replaces`（結論の置き換え、旧`supersedes`と同義）と`destabilizes`（前提が変わったので要再検証、結論が変わるとは限らない）。

制約:
- `CHECK (source_id != target_id)`
- 同一`(source_id, target_id)`ペアに`replaces`/`destabilizes`両方が共存することはスキーマ上許容される（PKに`kind`を含むため）

関連 migration: 0033（新設）/ 0063（kind列追加、PK再構成）

カラム一覧・インデックス: `db-schema-tables.md` の `decision_supersedes` 節参照。

### 3.11a decision_destabilization_resolutions

`decision_supersedes`の`kind='destabilizes'`エッジ1本ごとの解消記録。エッジ自体は解消後も`decision_supersedes`から削除しない（履歴保存）。

`resolution='revised'`で解消すると、同じトランザクションで`revised_to_decision_id`が`target_id`を置き換える`decision_supersedes`の`kind='replaces'`の行を張る（既にあれば何もしない）。この行が「改訂の解消でサーバーが張った置き換え」であることは、`decision_supersedes`側には残らず、この解消記録（`target_id`・`revised_to_decision_id`の組）が主体の記録になる。`remove_relation(relation_type="supersedes")`で辺を外しても解消記録は残る。

関連 migration: 0063

カラム一覧・インデックス: `db-schema-tables.md` の `decision_destabilization_resolutions` 節参照。

### 3.12 pins

任意エンティティから任意エンティティへの有向 pin（注意フラグ）。

補足:
- 0034 で新設、従来の `discussion_logs.pinned` / `decisions.pinned` / `materials.pinned` カラム機構を置き換える
- 既存 `materials.pinned=1` 行は 0034 で `(source='activity', target='material')` の形で移行
- ポリモーフィック FK のため CASCADE は trigger（`trg_pins_cascade_delete_*` 6本：topic / activity / material / decision / log / tag）で実現
- 0035 で旧 pinned カラムをすべて DROP

関連 migration: 0034 / 0035 / 0038 / 0039_extend_tag_namespace（tag trigger 再作成）

カラム一覧・インデックス: `db-schema-tables.md` の `pins` 節参照。

### 3.13 search_index

5エンティティ（topic / activity / decision / log / material）の検索メタ情報を統一格納する中間テーブル。本文は持たず、対応する FTS5 / vec_index は rowid（= `search_index.id`）で連動する。

補足:
- 0002 で新設（当初は body を持たず、search_index_fts と分離）
- 0003 で `project_id`、0009 で `subject_id` を保持していたが 0010 で削除
- 0030 で created_at カラム追加（5エンティティ分バックフィル）
- 各エンティティ側に INSERT/UPDATE/DELETE トリガーがあり、本テーブルと FTS5 仮想テーブルへ同時に書き込まれる
- vec_index は trigger 連動ではなく、アプリ層（embedding_service）が rowid 整合性を保つ

関連 migration: 0002 / 0003 / 0008 / 0010 / 0018 / 0030 / 0037 / 0049

カラム一覧・インデックス: `db-schema-tables.md` の `search_index` 節参照。

### 3.14 search_index_fts

contentless FTS5 仮想テーブル。`search_index.id` を rowid に持ち、`title` と `body` を全文検索する。

| カラム | 説明 |
|---|---|
| title | 全文検索用 title |
| body | 全文検索用 body |

設定:
- `content=''`（contentless）
- `tokenize='trigram'`

補足:
- contentless のため `snippet()` は本文を保持しない（先頭 N 字を返すのみ、FTS マッチ位置から抽出されない）
- 全エンティティのトリガー（`trg_search_*_insert/update/delete`）が search_index と並行に FTS5 を更新する
- 0072 / 0097 で全量を作り直した（孤立行・rowid の衝突・削除値の食い違いの後始末。contentless のため `rebuild` が使えず、`delete-all` のあと search_index から入れ直す。0097 と保守スクリプトの作り直しは、元の行が無い search_index の行を入れない）

関連 migration: 0002（新設）/ 0003 / 0004 / 0005 / 0006 / 0007 / 0008 / 0010 / 0011 / 0018 / 0026 / 0027 / 0030 / 0037（全エンティティのトリガー再生成回）/ 0072 / 0096（UPDATE トリガーを本文の列に絞る）/ 0097

カラム一覧・インデックス: `db-schema-tables.md` の `search_index_fts` 節参照。

### 3.15 vec_index

sqlite-vec の vec0 仮想テーブル（384次元、`distance_metric=cosine`）。`search_index.id` を rowid に対応させてベクトル検索を行う。

| カラム | 説明 |
|---|---|
| embedding | float[384] |

補足:
- 仮想テーブルのため FK 制約不可。孤児削除はアプリ層（embedding_service）の責務
- 384次元はモデル依存（未確認: 利用モデル名はコード側に固定値）
- 0081でL2からcosineへ再構築した。embeddingモデルの想定距離はコサインだが格納embeddingは非正規化（ノルムが一定でない）のため、vec0既定のL2のままだとノルムの大小が距離に混入していた

関連 migration: 0005_add_vec_index, 0081_vec_cosine_rebuild

カラム一覧・インデックス: `db-schema-tables.md` の `vec_index` 節参照。

### 3.16 tag_vec

tags テーブル用の sqlite-vec 仮想テーブル（384次元、`distance_metric=cosine`）。tag embedding によるタグ KNN マージ判定で使われる。

| カラム | 説明 |
|---|---|
| embedding | float[384] |

補足:
- 仮想テーブルのため FK 制約不可。`tags.id` を rowid として運用するが整合性はアプリ層任せ
- 0081でL2からcosineへ再構築した（vec_indexと同じ理由）。同migrationで`backfill_tag_embeddings`を起動時バックフィル経路に接続し、実DBで長らく空だったこのテーブルへの埋め直しが初めて配線された
- 記録の書き込み（topic / decision / log / activity / material）で新しく作られたタグは、記録本文の埋め込みを保存した直後に名前の埋め込みを入れる（`embedding_service._embed_missing_entity_tags`）。`update_tag` の rename は旧名の行を消し、新しい名前で入れ直す。embeddingサーバー停止中に入れられなかった行は、サーバーへ再び繋がったときに走るバックフィルが埋める（バックフィルはプロセス起動後の初回接続に加え、接続できなかったことがあった後の再接続でも走る）

関連 migration: 0009, 0081_vec_cosine_rebuild

カラム一覧・インデックス: `db-schema-tables.md` の `tag_vec` 節参照。

### 3.17 relations_view

`relations` / `activity_dependencies` / `decision_supersedes` を統合した読み取り専用 VIEW。

カラム:
| カラム | 説明 |
|---|---|
| source_type | 起点種別 |
| source_id | 起点ID |
| target_type | 終点種別 |
| target_id | 終点ID |
| relation_type | `'related'` / `'belongs_to'` / `'depends_on'` / `'supersedes'` / `'destabilizes'` のいずれか |
| created_at | 作成時刻 |

構成:
- `related` / `belongs_to`: `relations` テーブルを正方向 + 逆方向の UNION ALL で展開し、`relation_type` カラムをそのまま返す（0046 以前は `'related'` リテラル固定で返していたが、`belongs_to` 追加に伴い直接返す形に再構築された）
- `depends_on`: `activity_dependencies` をそのまま（非対称）
- `supersedes` / `destabilizes`: `decision_supersedes` の`kind`列を`CASE`で`relation_type`に出し分け（非対称）

関連 migration: 0020（初版）/ 0023（material 系拡張）/ 0028（depends_on 追加）/ 0033（relations 統合 + supersedes 追加）/ 0046（belongs_to 対応・relation_type を直接返す形に再構築）/ 0063（destabilizes 出し分け追加）

カラム一覧・インデックス: `db-schema-tables.md` の `relations_view` 節参照。

### 3.18 search_telemetry

search() 呼出ごとのquery/parameters/結果件数を記録する運用計測テーブル。書込は別スレッドで非同期に行い、失敗時は`logger.warning`のみでsearch本体には影響させない。

関連 migration: 0041（新設）

カラム一覧・インデックス: `db-schema-tables.md` の `search_telemetry` 節参照。

### 3.19 citations

本文中の `{{cite:X#NNN}}`（X = M/D/L/A/T、material/decision/log/activity/topic に対応）テンプレ参照を構造化保存するテーブル。

補足:
- owner削除時はtriggerでcascade削除（`trg_citations_cascade_delete_*` 5本）
- target側のretract/物理削除時はcitations行を残置する（監査トレース要件）。展開時にdangling判定を動的に行う

関連 migration: 0042（新設）

カラム一覧・インデックス: `db-schema-tables.md` の `citations` 節参照。

### 3.20 citation_event_log

テキスト変換イベント（write時sanitize / bulk migration / transcript hookでのsanitize等）を1イベント1行で逐次記録するテーブル。0044で作られた集計カウンタ型`sanitize_log`（INSERT経路未実装のまま据え置き）を0046で作り直したもの。

source ENUM値: `write_auto_convert` / `bulk_migration` / `transcript_post_tool_use` / `transcript_session_start_backfill` / `external_doc_sanitize`

VIEW 3本（同migrationで新設）:
- `sanitize_event_log`: transcript系 + external_doc_sanitize由来（純粋なサニタイズ系）
- `auto_convert_event_log`: write_auto_convert / bulk_migration由来（自動変換系）
- `citation_event_log_by_entity`: target単位の集約（event_count, last_occurred_at）

関連 migration: 0044（sanitize_log として新設、forward-onlyでDROP済み）/ 0046（citation_event_logとして作り直し）

カラム一覧・インデックス: `db-schema-tables.md` の `citation_event_log` 節参照。

### 3.21 signal_events

CALM自身の故障報告・使用感不満・矛盾検出・運用計測イベントの統一記録先。decision / log とは異なり「双方の合意」も文脈タグ体系も要らない生の観測データであり、量が多く状態遷移（トリアージ）を持つ。他コンポーネント（運用計測の集計、境界判定の突合ミラー）もこのテーブルを共有し、独自テーブルは作らない。

補足:
- 同一 `fingerprint` を持つ `status='new'` 行が既存の場合、部分 UNIQUE インデックス（`fingerprint WHERE status='new'`）が競合を検知し、アプリ層は新規行を作らず `occurrence_count` を加算する。トリアージ済み（status が new 以外）の同型イベント再発は新規行になる
- タグ・リレーション・検索インデックス（search_index）・embeddingのいずれにも接続しない。habits と同様、事実上「観測ログ」として独立している
- `status` はライフサイクル列（§6）の `activities.status`（pending/in_progress/completed/snoozed/shelved）とは別の値集合（new/triaged/promoted/dismissed）を持つ

関連 migration: 0049_add_signal_events

カラム一覧・インデックス: `db-schema-tables.md` の `signal_events` 節参照。

### 3.22 asks

人間の判断を待つ問いの記録先。signal_events と同様「双方の合意」が要らない受け皿だが、状態遷移（open→answered→promoted/dismissed、open→withdrawn、withdrawn→open の開き直し）を持つため専用テーブルとして独立している。answer 時点ではトリアージ（promote/dismiss）を行わず、次の check_in で配達されるまで遅延する。

補足:
- `status='open'` の行に限り `fingerprint` を UNIQUE とする部分インデックスを張る。同一 fingerprint の open 行が既存なら INSERT は競合し、アプリ層は occurrence_count を加算する（signal_events と同じ dedup パターン、helperは `dedup_helpers` として共有）。トリアージ済み（answered/promoted/dismissed）・取り下げ済み（withdrawn）の同型問い再発は新規行になる
- CHECK制約で「open/withdrawn 以外は answer_body/answered_at 必須」「triage 設定は answered_at 必須」「promoted は promoted_decision_id 必須・それ以外は NULL 必須」「withdrawn は withdrawn_at 必須・それ以外は NULL 必須」を強制する
- `kind`（0068 追加）は `'ask'`（通常ask、既定）/`'meta'`（メタask）の2値のみ CHECK制約で固定する。メタaskは、同型の問いが繰り返され裁定が一貫していると判断されたときに `ask-distill` skill 経由で起票される「この型の問いを今後判例に従って自己裁定してよいか」を問う一段上のask。一般化ルールの発効は人間のメタask裁定でのみ行われる
- `choices`（0069 追加）はJSON配列文字列（例: `'["A案", "B案", "C案"]'`）で保存する選択肢テンプレート。nullable、既存行への遡及適用なし。AskUserQuestion風の「最大4択+フリーテキスト」UIをダッシュボード等で組み立てるための添え物で、回答（`resolve_ask`の`answer_body`）のスキーマは変えず引き続き自由文字列のまま。件数上限（最大4件）・文字数上限（1件100字）はDB制約ではなくサービス層で強制する。`add_ask`ツールで同じ問いを積み直すか`same_as`で合流すると、問いの文・`recommended`と一緒に今回の値に替わる。自動の問いとメタaskのdedupでは初回投入時の値を保持する
- リレーション（related/belongs_to）には接続しない（v1では非対応）。タグは 0068 で `ask_tags` 経由の接続に対応した（§3.23 参照）が、topic からの継承（`get_effective_tags` 相当のUNION）はない点で decision/log とは異なる。近傍検索は ask_vec を経由する
- 文字列長上限（question 500字、context/answer_body 8000字）は DB 制約ではなくサービス層（`ask_service`）で強制する
- `notify_wanted`（0073 追加、既定1）は、同一セッションが生きている間に人間の回答を低遅延で受け取りたいユースケース向けのフラグ。`resolve_ask`のanswer/triage（dismiss経路のみ、promoteは対象外）実行時、trueのaskだけがファイルベースの通知（`<CALM_ASK_NOTIFY_DIR>/<ask_id>.notify`、既定 `~/.cc-memory/asks/`）を受け取る。pull（`check_in`/`get_asks`）は notify_wanted の値に関わらず常に機能する（push は低遅延化のためのヒントに過ぎず、正は pull）。`resolve_ask(action="unsubscribe")` で明示的にfalseへ倒せる。dedup時（同一fingerprintのopen ask再post）は `kind`/`choices` と同じく初回投入時の値を保持し、今回渡された値では上書きしない
- 判断の履歴の列（0101 追加）: `origin` は `'inbox'`（受け箱に積んだ問い、既定）/`'inline'`（その場で聞いて決め、`add_decisions` の item の `ask` で残した判断）の2値を CHECK制約で固定する。inline の行は作った時点で振り分け済み（`status='promoted'`・`triage='promote'`・`promoted_decision_id` にその decision）で、既存の CHECK制約をそのまま満たす。`recommended`（選ぶ前に勧めた答え）・`chosen`（選ばれた答え）は TEXT で、ask に `choices` があればそのどれかと一致することをサービス層で強制する（推奨を覆したかを等値で比べるため）。`decided_by` は `'human'`/`'claude'`（人に委ねられて Claude が選んだ）または NULL（分からない）を CHECK制約で固定する。inline の行のタグは、作った時点の decision の有効タグ（topic の継承込み）を `ask_tags` に写したもので、その後 topic のタグが変わっても追随しない（ask のタグに継承が無いのは inbox と同じ）。既存行は `origin='inbox'`、ほかは NULL のまま（遡って埋めない）
- 取り下げの印と開き直しの跡の列（0105 追加、すべて NULL 可）: `withdraw_kind` は `'obsolete'`（人の答えがもう要らないと Claude が判断して閉じた）だけを CHECK制約で許し、印の無い取り下げは NULL のまま。`withdrawn_blocks` は取り下げた時点で `ask_blocks` にあった activity id の JSON 配列で、withdraw が `ask_blocks` の行を消しても、開き直すときにどの作業を止めていたかへ戻せるように残す。開き直し（`resolve_ask(action="reopen")`）は status を open に戻して withdrawn_* の列を空にし、打ち消した取り下げの理由を `reopened_from`（印があれば `[obsolete] 理由`）、日時を `reopened_at`、操作したセッションを `reopened_session_id` に残す。開き直すたびに上書きするので、残るのは直近の1回分だけ。0105 適用前に取り下げた行は `withdrawn_blocks` が NULL で、開き直しても作業との結びは戻らない
- 問いの型と答え方の列（0130 追加）: `ask_type`・`risks`・`answer_signal`・`signal_at`・`settled_by_line`。§3.53 参照
- `due_on`（0138 追加）は、いつまでに決めたいか（`YYYY-MM-DD`）。NULL可で、既存行は埋めない。形の検査はサービス層で行う。人の番を並べるのに使う（`mcp-tools.md` §4.1z）。dedup時に渡されれば上書きする

関連 migration: 0062_add_asks（本体）、0068_add_asks_kind_and_tags（kind列 + ask_tags）、0069_add_asks_choices（choices列）、0073_add_asks_notify_wanted（notify_wanted列）、0101_add_asks_judgment（origin/recommended/chosen/decided_by列）、0105_asks_withdraw_kind（withdraw_kind/withdrawn_blocks/reopened_at/reopened_session_id/reopened_from列）、0130_add_ask_type_lines（ask_type/risks/answer_signal/signal_at/settled_by_line列）、0138_add_ask_due_on（due_on列）

カラム一覧・インデックス: `db-schema-tables.md` の `asks` 節参照。

### 3.23 ask_blocks / ask_requesters / ask_tags

- `ask_blocks`: ask ↔ activity の junction（`PRIMARY KEY (ask_id, activity_id)`、両方 `ON DELETE CASCADE`）。このaskが答え待ちで止めているactivityを表す。withdrawでのみ該当askの行は削除される（blockの解除。削除前の activity id は asks.withdrawn_blocks に控え、開き直しでまだ在る activity の分だけ戻す）。answer/triage（promote・dismiss）では残り、決着後も「どの作業を止めていたaskか」を辿れる。「待ち」の判定はaskのstatus（open）で行う
- `ask_requesters`: ask ↔ 要求元 `session_id` の junction（`PRIMARY KEY (ask_id, requester_session_id)`）。同じaskへの複数セッションからの要求をUNIONで蓄積する。withdraw時も削除しない（参照ログとして残す）
- `ask_tags`（0068 追加）: ask ↔ tag の junction。`decision_tags`/`material_tags`（§3.8）と全く同型（`PRIMARY KEY (ask_id, tag_id)`、両方 `ON DELETE CASCADE`）。`add_ask` はタグを必須（`domain:` タグを最低1つ含む）とし、`tag_service.resolve_tags` の完全一致・KNN統合を経て解決したタグIDをここに紐付ける。dedup時（同一fingerprintのopen ask再post）は今回渡されたタグを無視し、初回投入時の紐付けを保持する。既存31件（0068適用前のask）への遡及的タグ付与は行っていない

関連 migration: 0062_add_asks（ask_blocks / ask_requesters）、0068_add_asks_kind_and_tags（ask_tags）

カラム一覧・インデックス: `db-schema-tables.md` の `ask_blocks` 節・`ask_requesters` 節・`ask_tags` 節参照。

### 3.24 ask_vec

asks 専用の sqlite-vec 仮想テーブル（384次元、`distance_metric=cosine`）。topic_vec と同型で、rowid に `asks.id` を直接使う（vec_index のように search_index 経由の rowid 共有はしない）。asks は search_index/vec_index に参加しない（v1では検索対象外）ため、`add_ask` 時に生成した embedding をここにのみ格納する。embeddingサーバー未起動時は格納されない（近傍askサジェストが空配列になるだけで、ask自体の記録は成立する）。

関連 migration: 0062_add_asks

カラム一覧・インデックス: `db-schema-tables.md` の `ask_vec` 節参照。

### 3.25 injection_telemetry

記録系ツール（add_logs / add_decisions / add_material、検索の前の最初の書き込みではadd_activity / add_topicも）が返す関連既存記録top3（記録=クエリ添付）について、「提示された記録が同セッションで実際に読まれたか」を機械記録する追随カウンタの present側（添付を返した瞬間）の台帳。取得側（fetch）は既存 `search_telemetry.results_json` / `fetch_telemetry.items_json` を再利用し、post-hoc の SQL 集計で `caller_session_id` を突合キーとして追随率を算出する（専用の集計ツールは持たない）。

補足:
- FK・UNIQUE制約は張らない（既存telemetryテーブル群と同じ、生データ台帳としての性質を優先）。同一セッションで同じ`(attached_type, attached_id)`が複数回提示されるのは正常挙動で、集計側で`GROUP BY MIN(timestamp)`して縮約する
- 書込は既存telemetryと同じdaemon thread + 失敗握りつぶし規約に従う
- present側の書込呼出しは`add_logs`（`discussion_log_service.py`）/`add_decisions`（`decision_service.py`）/`add_material`（`material_service.py`）と、検索の前の最初の書き込みに近い記録を添える`first_write_service.py`（`trigger_tool`は`add_activity` / `add_decisions` / `add_topic`）から`search_service.build_related_records_manifest`経由で行う。同関数内で採用した添付候補ごとに`_record_injection_telemetry_async`を呼び、present行を非同期書込する

関連 migration: 0067_add_injection_telemetry

カラム一覧・インデックス: `db-schema-tables.md` の `injection_telemetry` 節参照。

### 3.26 instance_meta

複数のCALMインスタンス間でtopic/decision/log/material/activityを交換するexport/import機能において、自インスタンス自身を識別する識別子（instance_id）を保持する単一行テーブル。エンティティの複合キー（`<instance_id>:<型コード><ローカルID>`、例: `team-a:M12`）発行の基盤になる。

補足:
- `id INTEGER PRIMARY KEY CHECK (id = 1)` により物理的に1行しか持てない（2行目のINSERTはPRIMARY KEY重複でIntegrityErrorになる）
- 環境変数ではなくDBに置く設計判断: 識別子はエンティティ同一性の根であり、DBファイルと運命を共にすべきという考え方による（envはDBを別マシンへ移した瞬間に剥がれる）
- 一度設定したinstance_idは、サービス層（`instance_service.set_instance_identity`）が`force`引数なしでは上書きを拒否する（DB制約ではなくアプリ層のガード）。複合キーは出生インスタンスの識別子を基準に発行され続けるため、変更は既発行キーの意味を壊す破壊的操作にあたる
- instance_id自体の形式バリデーション（DNSラベル風 `^[a-z][a-z0-9-]{2,31}$`）もDB制約ではなくサービス層で強制する（他テーブルの文字数上限等と同じ方針）

関連 migration: 0070_add_instance_meta

カラム一覧・インデックス: `db-schema-tables.md` の `instance_meta` 節参照。

### 3.27 import_provenance

他インスタンスから取り込んだ（`import_bundle`でimportした）エンティティの出自を記録する台帳。1テーブルで再importの冪等性判定・上流変更検知・増分importでの参照自己解決・チェーンexportでの正準キー維持を兼ねる。

補足:
- `PRIMARY KEY (entity_type, entity_id)`: ローカルエンティティ1件につき出自情報は1つに定まる
- `UNIQUE (origin_instance, entity_type, origin_id)`: 同一出自エンティティの重複importを防ぐ制約。`import_bundle(mode="dry_run")`はこの複合キーで既存行を逆引きし、再importかどうかを判定する
- `content_hash`はimport時点のプロトコル対象フィールド（本文・タグ・関係エッジ等、`export_bundle`側のcontent_hash計算と同じ対象）のハッシュ。次回import時にバンドル側のcontent_hashと比較し、origin側で内容が変わっていないかを判定する
- `entity_type`はCHECK制約で5型（topic/activity/material/decision/log）に限定される

関連 migration: 0071_add_import_provenance

カラム一覧・インデックス: `db-schema-tables.md` の `import_provenance` 節参照。

### 3.28 goals

goal機構（activityが目指す終わりを、真偽の付く条件の集合として表現する仕組み）の本体。handleとstatementのみを持ち、判定記録（verdict/judged_by/judged_at/judge_note）は最後の1回分を、差し戻し（closed=0への書き戻し）でも消さずに残す。

補足:
- `handle`は英小文字・数字・ハイフンのみでUNIQUE。40字以内の検査はDB制約ではなくアプリ層で行う（40字は調整しうる値であり、変えるのにテーブル再作成が要るCHECKには置かない）
- `closed`はboolean相当のINTEGER。判定（verdict/judged_by/judged_at）の有無と`closed`の整合、failed判定でのjudge_note必須はCHECK制約で強制する
- 条件表（goal_conditions）・紐づけ表（goal_activities）は別テーブルで、goalsは本体のみを持つ。5型（topic/activity/material/decision/log）のいずれにも属さない独立したテーブル群であり、relations/pins/citationsのCHECK・検索索引（search_index等）には接続しない

関連 migration: 0077_add_goals

カラム一覧・インデックス: `db-schema-tables.md` の `goals` 節参照。

### 3.29 goal_conditions

goalの終わりを判定する材料の1行。真偽が付く文、担い手（claude/human/external）、状態（open/satisfied/waived）、束縛（activity/decision/ask/log/materialのいずれか1件への多相参照）、待ちの最終確認（checked_at/checked_by）を持つ。

補足:
- `statement`は作成後に変えない。書き換えは「waivedにして新規追加」で表す（旧行を消さない）
- `bound_type`/`bound_id`はactivity/decision/ask/log/materialへの多相参照で、FKは張らない（束縛先の実在はアプリ層で確認する。削除経路が無いため、束縛先の消失はretract・置き換え・ask取り下げの書き込み経路でのみ起こる）
- 束縛は条件が指す記録の唯一のポインタで、「何がこの待ちを閉じたか」も束縛で表す（閉じた記録を指す別の列は持たない。2本のポインタが食い違いうるため）。add_logs/add_decisionsの`resolves`は条件をsatisfiedにすると同時に束縛を新しいlog/decisionへ向ける。log/material束縛は、記録が実在し取り消されていなければ済、消えた・取り消されたら崩れと読み出し時に導出する（decisionと同じく、充足済み条件の崩れはjudge_goalのachievedを拒む）。人の条件は、記録のretractと同じ書き込みでopenに戻して束縛を外すので、崩れとしては残らない
- check_target・check_done・check_seen・check_passed_at は、済んだと分かる確かめ方と見た結果（§3.54）。check_targetのある条件は、担い手を問わず、見て確かめるまで未確認と導く
- 確かめ方の無い人の条件が`satisfied`でも、答えの入ったaskか記録（decision/log/material）に束縛されていなければ「人の答え未確認」と読み出し時に導く（列は持たない）。judge_goalのachievedを拒む
- `checked_at`/`checked_by`は、誰かが待ちを最後に確認した（まだ待ちと確かめた、または状態を変えた）時刻と主体（claude=セッション自身、human=人間本人の確認をセッションが代わりに記録）。両方を一緒に書くことはサービス層で守る。judge_goalが判定時に残りのopenの条件をwaivedにするときも、状態を変えた確認として判定の時刻と判定者（session→claude、human→human）を書く。要確認（recheck）は`updated_at`と`checked_at`の遅い方から数える。待ち始めからの経過日数（get_overview・audit_workflow）は従来どおり`updated_at`から数える
- `state='satisfied'`は`last_satisfied_at`必須、`state='waived'`は`note`必須をCHECK制約で強制する
- `goal_id`はON DELETE CASCADE（goalsが消えれば条件も消える。ただしgoalsを削除する経路は今のコードに無い）

関連 migration: 0077_add_goals / 0095_goal_conditions_bound_records_checked（bound_typeにlog/materialを追加、checked_at/checked_byを追加。CHECK変更のためテーブル再作成） / 0131_add_done_checks（check_target・check_done・check_seen・check_passed_at追加）

カラム一覧・インデックス: `db-schema-tables.md` の `goal_conditions` 節参照。

### 3.30 goal_activities

activityとgoalの紐づけ、または不要印（このactivityには終了条件を置かないという印と理由）を表す。activityごとに高々1行。

補足:
- `activity_id`を単独主キーにしたWITHOUT ROWIDの表。rowidの別名にすると、activity_idを省いたINSERTが自動採番で通ってしまうため、意図的にWITHOUT ROWIDを選んだ（calmのmigrationsで初めてのWITHOUT ROWID）
- `goal_id`と`waiver_reason`は排他（CHECK `(goal_id IS NULL) <> (waiver_reason IS NULL)`）。行が無い＝未定義、goal_idあり＝紐づけ、waiver_reasonあり＝不要印の3状態を1行の有無と2列で表す
- `activity_id`はON DELETE CASCADE、`goal_id`もON DELETE CASCADE

関連 migration: 0077_add_goals

カラム一覧・インデックス: `db-schema-tables.md` の `goal_activities` 節参照。

### 3.31 sessions

起動器(launcher)プロセスごとに1行を持つセッション台帳。主キーは起動器の識別子(`session_id`)で、会話識別子(`cli_session_id`)は解決関数(`session_identity.resolve_cli_session`)が別途充填する。

補足:
- 行は削除しない。unregister・TTL失効(心拍300秒途絶)・世代交代(起動器プロセス再起動)のいずれも`ended_at`/`ended_reason`を立てるだけで残す。`CHECK ((ended_at IS NULL) = (ended_reason IS NULL))`により片方だけの状態は作れない
- `(harness, cli_session_id)`の一意性は「`cli_session_id`がNULLでなく、かつ終了していない」行に限定した部分一意索引(`idx_sessions_cli_live`)で担保する。会話識別子が解決できない行、およびharnessが異なる行同士は複数存在してよい。一意性をharnessでも区切るのは、会話識別子の番号体系がharnessごとに異なり、異なるharness間で同じ`cli_session_id`値が偶然一致しても別の会話として扱う必要があるため
- 世代交代(同じharness・同じ`cli_session_id`を持つ新しい`session_id`の登録)は、新しい行を立てる前に旧行を`ended_reason='superseded'`で閉じ、閉じる処理と新行の挿入を同一トランザクションで行うことで部分一意索引違反を避ける。この順序はDB制約ではなくサービス層(`session_ledger_service.register`)が保証する
- 既にended済みの行はheartbeat再送等で復活させない(`ON CONFLICT DO UPDATE ... WHERE ended_at IS NULL`によりno-opにする)。復活を許すと、supersededで閉じた旧世代の行に遅延したheartbeatが届いた際、新世代の生存行と`cli_session_id`が重複して部分一意索引違反になるため
- `id_kind`は起動器の識別子が取れたか(`bridge`)/取れず揮発識別子で代替したか(`ephemeral`)の2値。`/session/register`は起動器が自身のUUIDを送る前提のため常に`bridge`。ツール呼び出しでも行を作る(`session_ledger_service.touch_tool_calls`、起動器の登録が届かない接続のため): 起動器のヘッダ(`X-Calm-Bridge-Session-Id`)があればその値で`bridge`、無くて従来の初期化で張った接続の`Mcp-Session-Id`があればその値をそのまま`session_id`にして`ephemeral`(リモートサーバーの再起動で変わる)。どちらも無い呼び出しは行を作らない。ツール呼び出しで作った行の`harness`・`host`・`cwd`はNULLで、後から起動器の登録が届けばそれが埋める。登録の届かない別の機械の起動器も、ツール呼び出しに添える目印のヘッダー(`X-Calm-Marks`、§3.41)で`harness`・`host`を送り、空いていれば埋める。サブエージェントの呼び出しは親の行として扱う。`/session/register`に`"ledger": false`を付けた登録（askボード等、エージェントでないクライアントがサーバーを起こしておくためのもの）は、サーバーの生存管理にだけ数えて台帳には行を作らない
- `mode`列は無人実行かどうかを表す想定だが、判定条件を持つ既存コードが無いため現状は常に`interactive`を書き込む
- `last_heartbeat_at`は起動器の心拍(60秒間隔)、`last_tool_call_at`は全ツール呼び出しのtouch(セッションごとにプロセス内で60秒に1回まで間引き、応答の外の別スレッドでまとめて書く)をそれぞれ別経路で更新する。ツール呼び出しは`ttl`・`stale_on_startup`で閉じた行を生き返らせる(同じharness・同じ`cli_session_id`の別の行が生きているときを除く)。`unregister`・`superseded`の行は戻さない（プロセスの生存を確かめる下の`repair_alive_sessions`だけが戻す）
- `last_human_prompt_at`は人の最後の発話の時刻。UserPromptSubmit hookが会話識別子で生きている行に書く（サブエージェント・機械の発話・記録係の窓では書かない）。人がいる窓を見分ける目安に使う。Codexの行は会話識別子を持たないので、同じhookが起動器の識別子で書く。hookが動いた跡としても見る（`src/services/handling_table_service.py`）
- 生きている判定は「閉じておらず、`last_heartbeat_at`と`last_tool_call_at`の新しい方が1時間(`session_ledger_service.IDLE_TIMEOUT_SEC`)以内」。どちらも1時間無い行は、ツール呼び出しの書き込みのついでに5分に1回まで走る掃除(`close_idle_sessions`)が`ended_reason='ttl'`で閉じ、返していない警告を窓が閉じたときと同じく数える(心拍を送らない接続の行はin-memoryのliveness reaperが見ないため)
- `ended_reason='stale_on_startup'`: サーバー起動時(`session_ledger_service.close_stale_sessions`)に、前のサーバープロセスの時代からheartbeatがliveness TTLを超えて途絶したまま`ended_at IS NULL`で残っていた行を閉じる。ただし最後のツール呼び出しが1時間以内の行は閉じない(心拍を送らないリモートの行を誤って閉じないため)。旧サーバーが生きている間はin-memoryのliveness reaperが同じ基準で処理するが、reaperが処理しきれないうちにサーバー自体が終了すると行が永久に残るため、新サーバーの起動時に同じ基準で1回だけ掃除する
- `activity_entered_at`は`last_checkin_activity_id`の作業に入った時刻（ミリ秒まで）。同じ作業に入り直しても進めず、つなぎ直しで替わった行は同じ会話の前の行から引き継ぐ（`last_checkin_at`は入り直すたびに進むので、どちらの窓が先に入ったかを決められない）。NULLの行は`last_checkin_at`で代える
- 作業を作る・入る応答に相手の窓を載せるとき(`session_ledger_service.repair_alive_sessions`)は、終わり扱いの行でも、このマシンのCLIのプロセスが生きていて会話識別子が同じなら、`ended_at`/`ended_reason`を外して`last_heartbeat_at`を今にする。推測でなくプロセスを確かめた結果なので、`unregister`・`superseded`の行も戻す。同じ会話の別の行が生きていれば戻さず、その行に作業が無いときだけ`last_checkin_*`と`activity_entered_at`を写す

関連 migration: 0078_add_sessions, 0086_sessions_add_stale_on_startup_reason, 0106_sessions_last_human_prompt_at, 0125_overlap_entered_at

カラム一覧・インデックス: `db-schema-tables.md` の `sessions` 節参照。

### 3.32 feedback_entries

フィードバック機構（Claudeが躓きを踏まえて自分に知見を配達する仕組み）のエントリ本体。名前（`name`、英小文字・数字・ハイフンのみでUNIQUE）で引く。

補足:
- `strength`（notify/block）と`timing`（utterance/tool_fail/pre_tool/output）はCHECKで双方向対応させる（`strength='block'`は必ず`timing='pre_tool'`）。block強度は実行直前ブロック以外に配達経路を持たないため
- `condition_json`は`{"tool": str|null, "all": [{"field","op","value"}, ...]}`形状のJSON文字列。評価規則（フィールドの予約名・ドットパス解決・正規表現/長さ比較）はDB制約では持たず`src/services/feedback_rules.py`で検証・評価する
- `examples_json`は、当たる場面と当たらない場面の例（`{"hit": [...], "miss": [...]}`）のJSON文字列。形と照合は`src/services/feedback_scenes.py`。NULLは、例を求める前に書かれたまま条件を直していない教訓
- `deleted_at`は論理削除。物理削除しないため`feedback_notes`・カウンタ（delivered_count/overridden_count）は削除後も保持される
- `read_mark`（変更前に必ず最新ノートを読ませる仕組み）はDBカラムではなく、`get_feedback_entries`が返す`MAX(feedback_notes.id)`をアプリ層で都度計算する形で実現している

- `timing='output'`はClaude自身の直前の出力文（前回照合した位置以降にtranscriptへ追記されたassistantのtextブロック）への照合で、次のUserPromptSubmitで届く。`body`のDB上限は100字だが、新規作成と本文を変える更新にはサービス層が50字の上限を掛ける（上限導入前の既存エントリは本文を書き換えるまでそのまま通る）
- `feedback_output_cursor`（セッションごとのtranscript既読位置byte_offsetとUserPromptSubmitの通し番号。本文は保存しない。transcriptをまだ見ていない間のbyte_offsetは-1）と`feedback_output_cooldowns`（セッション×エントリごとの直近配達時の通し番号）で、`output`と`utterance`の同じエントリを再配達するまでの間隔（5ターン）を空ける。サブエージェントのターンは`session_id`に`:<agent_id>`を付けて親と別に数える。Codexでは、ツールの失敗をtranscriptのどこまで読んだかも`feedback_output_cursor`の別の行（キーの末尾に`#tool_fail`、turn_seqは0のまま）に持つ

- いつ・どのセッションに届いたかの履歴は持たず、回数と最後の時刻（`last_delivered_at`）だけを持つ。`delivered_human`・`delivered_automatic`は届いた回数のうち、人と話した窓の分と、サブエージェント・無人実行の分（どちらとも言えない分はどちらにも足さない）
- `reviewed_delivered`・`reviewed_overridden`は、最後に手入れしたとき（エントリの更新・復活、`kind='note'`のノート）の通算の回数。今の回数との差が、手入れの後の回数になる
- `outcome_stopped`・`outcome_fixed`・`outcome_unchanged`は、最後の手入れの後の結末の回数。手入れで0に戻す（決め方は`mcp-tools.md` §2.45）

- `attached_count`・`last_attached_at`は、起動器を通らない窓が作業を開いた応答に添えた回数と最後の時刻（`mcp-tools.md` §4.1ac）。添えた後の結末は見られないので`delivered_count`には混ぜない

関連 migration: 0079_add_feedback_entries, 0092_feedback_output_timing, 0121_add_mechanism_status, 0143_add_feedback_vec, 0147_feedback_entry_examples

カラム一覧・インデックス: `db-schema-tables.md` の `feedback_entries`・`feedback_output_cursor`・`feedback_output_cooldowns` 節参照。

### 3.33 feedback_notes

エントリごとの追記専用ノート（躓きの観測・経緯）。UPDATE/DELETEはトリガー（`trg_feedback_notes_no_update`/`trg_feedback_notes_no_delete`）で拒否する。

補足:
- `entry_id`はFKのみでON DELETE CASCADEは無い（エントリは論理削除のため、ノートは残す）
- `kind`はstumble（躓いた事実）/note（それ以外の経緯）の2値

関連 migration: 0079_add_feedback_entries

カラム一覧・インデックス: `db-schema-tables.md` の `feedback_notes` 節参照。

### 3.34 feedback_holds

strength='block'のエントリに一度当たったあとの1回止め保留。session_id×entry_idにつき最新1件のみを持つ（PRIMARY KEYそのもの）。

補足:
- `fingerprint`はtool_inputをキー順ソートJSON化したもののsha256。次回同じ指紋の呼び出しが来たらブロックせず押し切りを許す
- 別の指紋で再度当たった場合はアプリ層でUPSERTし、古い指紋を新しい指紋で置き換える（複数指紋の同時保持はしない）
- セッション終了時の掃除は行わない。session_idでスコープされるため、古い保留行は将来のどのセッションの呼び出しとも一致せず実害が無い

関連 migration: 0079_add_feedback_entries

カラム一覧・インデックス: `db-schema-tables.md` の `feedback_holds` 節参照。

### 3.35 feedback_turn_marks

「同じエントリは区切り（prompt_id）ごとに1回だけ配達する」ための重複配達防止マーカー。

補足:
- `prompt_id`はhook入力に含まれない場合を想定し`NOT NULL DEFAULT ''`。含まれない場合、同一session_id・entry_idの組は常に`prompt_id=''`で一致するため、そのエントリは実質セッションを通じて1回しか配達されなくなる（区切りごとに1回、より強い抑制に縮退する）

関連 migration: 0079_add_feedback_entries

カラム一覧・インデックス: `db-schema-tables.md` の `feedback_turn_marks` 節参照。

### 3.36 feedback_bootstrap_seen

「ツール失敗で当たるエントリが1件も無かった」ときの、セッション1回だけのリマインドmarker。

関連 migration: 0079_add_feedback_entries

カラム一覧・インデックス: `db-schema-tables.md` の `feedback_bootstrap_seen` 節参照。

### 3.37 feedback_switch

フィードバック機構全体の配達停止スイッチ。id=1固定の単一行。

補足:
- `mode`はoff/onの2値（器が持っていたobserve状態は採用していない。最小形には採点や様子見期間の概念が無いため）
- DB接続失敗・本テーブル未作成・mode値が不正のいずれも、呼び出し側はoff相当としてfail-openする

関連 migration: 0079_add_feedback_entries

カラム一覧・インデックス: `db-schema-tables.md` の `feedback_switch` 節参照。

### 3.38 hint_cooldowns

hint_serviceが自動で発火に伴い付与する日次クールダウンの保存先。`(tag_id, marker)`単位でPKを持ち、1件のUPSERTで最新の`until_date`に置き換わる。

補足:
- 対象は`recompose_bootstrap` / `recompose_delta` / `activity_cleanup`の3種のみ（他のhint種別は自動クールダウンの対象外）
- check_inでは、応答の`env.hints`に実際に載せたhintの分だけ、応答を返せたときに書く（件数の上限で落としたhint・失敗したcheck_inでは書かない）
- 導入前は同じ役割をtags.notes本文への追記で担っていたが、notesはmigration 0066のラチェット天井(4000字)を持つため、既に天井を超えているタグでは追記がIntegrityErrorで拒否され、hintが判定のたびに再発火し続ける不具合があった。本テーブルはnotesとは別の保存先に持つことでこの天井の影響を受けない
- 人間やAIがtags.notesへ手で書く抑制マーカー（`<marker>` / `<marker>-until:YYYY-MM-DD`）は従来どおりnotes本文で読む。本テーブルは自動クールダウン専用で、手書きマーカーとは独立に判定しOR条件で合算する
- 導入前からnotes本文に残っている自動マーカーは本テーブルへ移行しない（読み取りは従来のnotes経路のまま機能するため）

関連 migration: 0084_add_hint_cooldowns

カラム一覧・インデックス: `db-schema-tables.md` の `hint_cooldowns` 節参照。

### 3.39 destination_telemetry

宛先候補（他セッションへ話しかける候補）を算出した呼び出しを1行ずつ残す台帳。「何回算出し、なぜ出なかったか」を事後に数えるためのもので、`path`は`goal`（判定待ち）、`reason`は`injected`または出さなかった理由（`no_candidates` / `no_caller_session`）。廃止した経路の行（`path`が`board`（掲示板投稿）・`nearby`（check_inの近傍）、`reason`が`no_topics` / `no_activity` / `not_board_topic`）は過去の分だけ残る。

補足:
- FK・UNIQUE制約は張らない（既存telemetryテーブル群と同じ生データ台帳の方針）
- 算出に入る前の安価な早期return（対象外ツール・judge_readyでないgoal系応答等）は、DBを触らない設計を保つため記録しない
- 書込は応答を組み立てる同じ処理内で同期の1 INSERTとし、失敗は握りつぶして本来のツール応答に影響させない

関連 migration: 0091_add_destination_telemetry

カラム一覧・インデックス: `db-schema-tables.md` の `destination_telemetry` 節参照。

---

### 3.40 skill_cards

手順カード（手順・ワークフロー・長めのルール）の配達条件・状態・使われ方の数。本文とタイトルは`material_id`の資材に置き、検索・埋め込み・取り消しは資材の仕組みに任せる。名前（`name`）で引く。発話への配達は`hooks/skill_card_hook.py`（ベータ機能`skill-cards`）。

補足:
- `triggers_json`は`{"keywords": [...], "exclude": [...], "repos": [...], "paths": [...]}`。`keywords`は1つ以上必須（常時配達のカードを作らせない）。検証と照合スコアは`src/services/skill_card_rules.py`
- `status='archived'`は配達しない（`archived_at`の有無とCHECKで対応させる）。`restore`で戻る
- ファイル由来（`origin='file'`）のカードは`source_path`に元の場所を持つ。アーカイブ（または取り込み時の`retire_file`）で元のファイルをDBのあるディレクトリの下の`archived-files/<name>/`へ移し、`archived_path`に移した先を持つ。gitの作業ツリーの中などで移せないときは、ファイルを元の場所に残したままカードだけアーカイブする。`source_path`はNULLでない行どうしで一意（同じファイルから2枚のカードを作らない）
- `delivered_count`は見出しだけ届けた回数、`inlined_count`は本文ごと届けた回数、`opened_count`は`get_skill_cards(name=...)`で開いた回数。照合スコアの「使われ方の重み」は`delivered_count`と`opened_count`だけで決める
- `skill_card_deliveries`（配達の記録）と`skill_card_sessions`（セッションごとの発話の通し番号）が、同じセッションでの再配達間隔の判定に使われる。30日より古い行はhookが消す

関連 migration: 0099_add_skill_cards, 0100_skill_cards_unique_source_path

カラム一覧・インデックス: `db-schema-tables.md` の `skill_cards`・`skill_card_deliveries`・`skill_card_sessions` 節参照。

### 3.41 warnings

食い違いの警告と返事の欄。決定1件 × 宛先1件で1行。`decision_service.add_decisions`が決定を書いたとき、食い違うかもしれない作業（同じ線の終わっていない作業、置き換える決定のトピックの作業、線の外で記録が近い作業3件まで、人の声の決定なら近い決定を読んだ生きている窓の作業3件まで）が見つかれば、書いた窓への欄（`role='writer'`、`session_id`は書いた窓）と相手の作業ごとの欄（`role='partner'`）を置く。

補足:
- 宛先は窓ではなく作業にする。窓が死んでも警告は作業に残り、その作業に次にcheck_inした窓が受け取る
- 相手の欄を相手の窓へ届けて数えるのは、人の声の印（`ask.decided_by="human"`）のある決定（`human_voice=1`）だけ。印の無い決定の相手の欄は、書いた窓に相手を見せるためだけに置く
- 「確かめ中」は列に持たず、返事の無い行があることから導く
- `delivered_*`は返事待ちを応答の先頭に初めて置いた時刻と窓。`missed_*`は返らなかったと数えた時刻と原因（`received_no_reply`・`ended_before_delivery`・`writer_no_reply`・`window_closed`。数えたときは`signal_events`に`custom:unanswered_warning`を1件積む）と、置いた時点で宛先の作業に生きた窓がいなかった印（`no_live_window`。台帳には積まない）。数えたあとに返事が来ても`missed_*`は残す
- `asked_human_*`は、返事の無いままターンを終えた窓が最後の出力で人に頼みを出していた時刻と頼みの本文（届いていた警告だけ）。頼みが警告の中身に触れていれば（文字の並びの重なりで見る）`missed_*`を付けず台帳にも積まない。触れていなければ`missed_cause='asked_unrelated'`で数える。台帳の行の`context.fault`は、届いていた警告なら`silent`、届く前なら`undelivered`
- 人が前の決定を置き換えると書いた決定（人の声＋`supersedes`）では、書いた窓の欄を最初から`verdict='supersede'`で置く

- `woken_*`は、この警告で待機中の窓を起こした時刻と窓（1件につき1回）。起こした結果は同じ行で分かる（`replied_at`があれば返事が来た、`answered_in_conversation_at`があれば会話で答えた、`asked_human_at`があれば人に問うた、`missed_at`が`woken_at`以後なら返さずに終えた）。起こした数と結果は`SELECT COUNT(*), COUNT(replied_at), COUNT(answered_in_conversation_at), COUNT(asked_human_at) FROM warnings WHERE woken_at IS NOT NULL`で数える
- `unreachable_reason`は、人の声の決定を書いた時点で、相手の作業に止まっていても起こせる窓が無かった理由: `no_window`（入った窓が無い）・`window_closed`（閉じた）・`headless`（無人実行の窓）・`no_hook`（hookの無いつなぎ方かCodexの窓）・`waiter_expired`（待機の上限を過ぎて使われていない窓）・`not_waiting`（待機しておらず、10分以上使われていない窓。中断で止まったか、長い処理の途中）。起こせる窓が1つでもあればNULL。生きた窓がいない3つの場合は`missed_cause='no_live_window'`も付く
- `answered_in_conversation_at`は、返事の道具を使わずに人との会話で答えた窓が、後の呼び出しで付けた印。付けられるのは警告が届いた窓だけ。`verdict`・`replied_at`は空のままで、伝えたことは`reason`、付けた窓は`replied_session_id`に持つ。以後は返事待ちに出さない

- `off_target`は、返事が「当たっていない」（関係ない作業に当たった警告）の印。`verdict`は`compatible`のまま持つので、両立するかだけを見る読み手は変えなくてよい
- `match_kind`は、相手の欄を見つけた条件: `line`（同じ線の作業）・`superseded`（置き換える決定の作業）・`near`（記録の近さ）。人の指示で止めた行と、この列を足す前の行はNULL
- 人の止める知らせ（`human_words`のある行）では、書いた窓の欄は止めた窓の欄で、返事の代わりに止める範囲を求める。範囲・続き・返事を見せた印は`stop_notices`（3.57節）に持つ。知らせが取り下げられるか人が再開すると、届いていて返事の無い行にサーバーが`answered_in_conversation_at`を付ける（このとき`replied_session_id`はNULL）
- `window_kind`は、書いた・届いた・返した・閉じた窓のうち最後に分かったものの種類: `claude_code`・`headless`・`codex`・`remote`（リモートサーバーに起動器でつないだ窓）・`unlisted`（`sessions`に無い窓）・`unidentified`（窓の識別が無い呼び出し）・`other`。まだ誰にも届いていない相手の欄はNULL
- `last_shown_at`は返事待ちを最後に見せた時刻（1分に1回まで書く）。`read_at`は、届いた後にその窓が始めたCALMの呼び出しがあった時刻（読まれた印）。どちらも無返事の結末を分けるために使う
- `missed_cause`には、返事不明の`unknown_no_identity`・`unknown_unlisted`・`unknown_codex_closed`（台帳には積まない）と、読まれた印の無いまま閉じた`no_read_mark`もある。返事不明と`no_live_window`の行は、後から窓に届いてその窓がターンを終えれば、その結末に書き換える
- `obsolete_*`は、返事の無いまま元の決定が取り下げられた（`retracted`）・置き換えられた（`superseded`）時刻と理由。`missed_*`は残す。取り下げや置き換えが戻ればNULLに戻す。人の止める指示の行（`human_words`）は、置き換えでは付けず、取り下げでだけ付ける

- `rechecked`は、あとから照らし直して（§3.56）置いた、書いた窓の欄の印。1つの決定に書いた窓の欄が2行あることがあり、外れの率は新しい方で見る
- `near_decision_id`は、書いた窓の欄（`role='writer'`）のうち、近い決定1件との関係を返してもらう欄が指す決定（`mcp-tools.md` 4.1t節）。新しい決定1件に近い決定の数だけ行を置く。`verdict`は`supersede`か`compatible`だけで、「関係ない」は`off_target`の印で分ける。`match_kind`はNULL。`obsolete_*`は、2つの決定のどちらかが取り下げか置き換えになれば付く。NULLの行が、食い違うかもしれない作業の欄

関連 migration: 0107_add_warnings, 0108_warnings_asked_human, 0109_stop_notice, 0114_warnings_wake, 0123_warning_outcomes, 0132_warnings_near_decision, 0134_conflict_pairs

カラム一覧・インデックス: `db-schema-tables.md` の `warnings` 節参照。

### 3.42 board_questions / board_replies

掲示板（素タグ`board`のトピック）の投稿に付ける印。投稿の実体は`discussion_logs`のログで、`board_questions`は問いとして投稿したログ1件につき1行、`board_replies`は返事として投稿したログと返事先の問いを持つ。印の無いログはふつうの投稿。

補足:
- `asked_to`は問いを出したときに呼んだ相手の名前で、誰も呼んでいなければ`なし`。誰も呼べなかった問いの数は`asked_to = 'なし'`で数える
- `session_id`は問いを出したセッション、`activity_id`はそのとき最後にcheck_inしていた作業（どちらも分からなければNULL）
- 閉じた記録は`closed_by_type`（`log` / `decision`）と`closed_by_id`。その記録が取り下げられている間、問いは開いているものとして扱う（もう一度閉じられる）。取り下げられた問いは、返事先にも閉じる対象にもできない
- 持つのは最後に閉じた記録だけ。取り下げと閉じ直しを重ねた後に古い閉じた記録を戻しても、閉じた状態には戻らない（開いている側に倒れる）
- エクスポート/インポートでは印を運ばない（取り込んだ先ではふつうのログになる）
- `reply_by`は返事を待つ期限（0129より前の問いはNULLで、期限も答えの頼みも無い）。`reply_by_told_at`は期限を過ぎたと知らせた時刻
- `routed_activity_id`・`routed_match`・`routed_at`は、返事の無い問いの答えを頼む作業と、選んだ理由・時刻。近い作業が無ければ`routed_at`だけが入る。頼みを届けた時刻と窓は`request_delivered_at`・`request_delivered_session_id`
- `board_replies`の`session_id`は返事を書いたセッション、`delivered_at`・`delivered_session_id`は問いの側に届けた時刻と窓（窓を見分けられない接続なら空文字。0129より前の返事は時刻だけを埋めてあり、応答には載せないが、待っている窓を起こす・記録役が引き取る対象には残る）。知らせの中身は`mcp-tools.md` §4.1q
- 誰が閉じてよいかはDBでもツールでも縛らない（問いを出した側か作業を引き継いだ側が閉じるという決まりは`skills/board`）。閉じたセッションは`closed_session_id`に残る

関連 migration: 0111_add_board_questions, 0129_board_deliveries

カラム一覧・インデックス: `db-schema-tables.md` の `board_questions`・`board_replies` 節参照。

### 3.43 rule_versions / session_rules

配っている決まり（利用ガイド・常時の振る舞い・タグの注意書き・起こす/渡す/終える条件の表）の版と、各セッションに最後に渡した版。開いたままのセッションに、書き換わった行だけを一度届けるために使う（`src/services/rule_update_service.py`）。

補足:
- `rule_versions`は文をそのまま持つ。ハッシュだけでは、サーバーが替わった後に変わった行を出せない
- 版は文が変わるたびに1つ上がる。前の文に戻しても上がる
- `name`は、利用ガイドなら配り先の種類（`local`・`local-codex`・`remote`と、起動器を通らない接続の`local-hookless`・`remote-hookless`）。1つのDBを手元とリモートのサーバーが一緒に使っても、互いの文の違いを書き換えと取り違えないため。タグの注意書きならタグ、常時の振る舞いなら空文字
- 注意書きの版は、いずれかのセッションに全文を渡した文だけが残る
- `session_rules`には`sessions`への外部キーを張らない。台帳への登録ができなかったセッションにも渡した版を残すため
- サーバーの起動時に、渡してから30日を過ぎ、台帳で終わって30日たった（または台帳に無い）セッションの行と、どのセッションからも引かれない版を消す。最新と1つ前の版は残す
- `kind='handling'`は`get_handling_table`の表で、読んだセッションにだけ`session_rules`の行がある。`kind='limits'`は、つなぎ方で動かない働きの1行を出した印（`name`はつなぎ方、文は出した1行。出す物が無かったら空文字）。この2つは、つなぎ直しても消さない

関連 migration: 0112_add_rule_versions / 0144_rule_versions_handling_table（kindの値handling・limitsを追加）

カラム一覧・インデックス: `db-schema-tables.md` の `rule_versions`・`session_rules` 節参照。

### 3.44 close_answers

hookの無い接続が作業を閉じたときの、人の答えの欄（`human_answer`）の使われ方。閉じる呼び出し1回につき1行で、いつも「無し」と書かれる・閉じられなくなる、といった形で欄が働かなくなっていないかを数えるために持つ（数え方は`mcp-tools.md` §4.1j）。

補足:
- `outcome`は`answered`（答えを書いて閉じた）・`none`（「無し」と書いて閉じた）・`refused`（欄が空で断った）
- 答えの中身は持たない（人の決定か、作業の説明に残す）。`activity_id`は答えを残した作業、断ったときは残すはずだった作業
- launcherを通る接続の呼び出しは数えない
- エクスポート/インポートでは運ばない

関連 migration: 0115_add_close_answers

カラム一覧・インデックス: `db-schema-tables.md` の `close_answers` 節参照。

### 3.45 session_handovers

会話で最初の呼び出しの応答に引き継ぎ（`mcp-tools.md` §4.1k）を渡したセッション。サーバーが替わった後も、同じ会話に二度出さないために使う（`src/services/session_handover_service.py`）。

補足:
- 起動器と会話の組ごとに1行。`cli_session_id`は渡したときの会話の識別子（分からなければ空文字）。今の識別子がどの行にも無ければ、同じ起動器で会話が替わった（`/clear`）とみなして渡し直す。どちらかが分からなければ替わっていないとみなす
- 同じ会話に別の起動器を通して6時間以内に渡していれば、つなぎ直しとみなして行だけを足し、中身は出さない
- `sessions`への外部キーは張らない。台帳への登録ができなかったセッションにも残すため
- 渡すものが無かったときも行を作る（会話の途中で急に出さないため）
- サーバーの起動時に、渡してから30日を過ぎ、台帳で終わって30日たった（または台帳に無い）セッションの行を消す
- エクスポート/インポートでは運ばない

関連 migration: 0119_add_session_handovers

カラム一覧・インデックス: `db-schema-tables.md` の `session_handovers` 節参照。

### 3.46 feedback_outcome_waits / mechanism_notices

`feedback_outcome_waits`は、配った教訓のうち結末がまだ決まっていないもの（セッション×エントリで最新の1件）。決まったら`feedback_entries`の回数に足して行を消す。`mechanism_notices`は、手入れの知らせを出した項目と時刻。1週間に1行だけに抑えるために持つ。

補足:
- `fingerprint`（引数全体）と`target`（ツール名と、ファイルのパスかコマンドの最初の2語）はSHA-256で、同じ操作かを比べるためだけに使う。コマンド・引数の本文は持たない
- `session_id`は会話の識別子。サブエージェントの分は`:<agent_id>`を付けて親と別に数える
- `later_calls`は、配った後に続いた狙いの違うツール呼び出しの数
- 発話・出力文に届く教訓は、後を見られないので行を作らない。決まらないまま1日過ぎた行は、次に教訓を配るときに消す
- `mechanism_notices.item`は「種類:名前」の形（例: `lesson-overridden:<教訓の名前>`）
- どちらもエクスポート/インポートでは運ばない

関連 migration: 0121_add_mechanism_status

カラム一覧・インデックス: `db-schema-tables.md` の `feedback_outcome_waits`・`mechanism_notices` 節参照。

### 3.47 server_versions / fix_checks

動いた版の切り替わりと、版に入った直しがこの利用者の手元で動いたかの確かめ（`src/services/fix_check_service.py`、`mcp-tools.md` §2.41）。

補足:
- `server_versions`は、起動したサーバーの版が最後の行と違うときだけ1行足す。`version`はcheck_inの`env.server_version`と同じ文字列
- `fix_checks.name`は、版に同梱された`src/fix_checks/<name>.yaml`の名前か、見直し日を過ぎた試しの機能（`beta:<機能名>:<日付>`）。直しの中身は同梱ファイルが持ち、DBには写さない
- `version`・`first_seen_at`は、その直しが初めて動いた版と時刻
- `status`は`open`（まだ確かめていない）・`worked`・`not_working`・`not_applicable`（この利用者には関係ない）・`baseline`（入れたばかりの利用者の、初めから入っていた直し。対象にしない）
- `notify_at`は次にcheck_inで知らせる時刻。知らせるたびに先へ送る
- エクスポート/インポートでは運ばない（機械ごとの状態）

関連 migration: 0120_add_fix_checks

カラム一覧・インデックス: `db-schema-tables.md` の `server_versions`・`fix_checks` 節参照。

### 3.48 session_marks / session_mark_counters

セッションが今触っているものの目印。同じものを触っている別のセッションに気づくための土台で、自己申告させず（ツールの引数は増やさない）launcherとログから自動で取る。`(session_id, kind, fingerprint)`で一意。

| kind | 書き手 | fingerprint（照合キー） | label（表示名） | 書き方 |
|---|---|---|---|---|
| `repo` | launcher | 小文字の`owner/name` | `owner/name` | そのセッションの今の集合で置き換える |
| `branch` | launcher | `owner/name:ブランチ` | ブランチ名 | 同上 |
| `file` | launcher | `owner/name:相対パス` | 相対パス | 同上（変更が無くなったファイルは消す） |
| `error` | サーバー（`add_logs`の本文） | 正規化した文のハッシュ（16桁） | 正規化した文を短く切ったもの | 追記 |
| `resource` | サーバー（`add_logs`の本文とタグ） | `aws:<種類>:<名前>` / `gh:owner/repo#N` / `res:<タグの名前>` | `AWS <種類> <名前>` / `owner/repo#N` / タグの名前 | 追記 |

補足:
- launcherが見る場所は、起動元のエージェントCLI（Claude Code・Codex）の作業フォルダ（psutilで読む）と、その会話が直近24時間に書き換えたgitの作業ツリー（新しい順に4つまで）。後者は、書き換えの道具の前のhook（`hooks/touched_folders.py`）が会話ごとに手元の状態ファイルへ控える（gitの外で開いた窓や、開いた場所と違う作業ツリーで書き換える窓のため。読んだだけの場所は控えない）。Codexは、ツール呼び出しに添えられた作業フォルダのリポジトリをプロセスの作業フォルダの代わりに使う。それぞれのgitから origin の owner/name・ブランチ・変更中のファイル（未コミットの変更と、`origin/HEAD`（無ければ`origin/main`）との merge-base 以降にコミットした分。最大50件）を集めて、ツール呼び出しの`X-Calm-Marks`ヘッダー（JSONをbase64urlにしたもの、8192字まで）で送る。送るのは中身が変わったとき・接続し直したとき・10分ごとだけ。形と判定は`src/infra/marks_protocol.py`
- 秘密と個人情報は入れない。ローカルのパス・ファイルの中身・エラーの元の文は保存しない。`.env`・`secret`・`credential`・`.pem`・`.key`をパスのどこかに含むファイルとロックファイルは、launcherでもサーバーでも除く（サーバーは届いた値を信用せず検査し直す）。エラーは数字・16進・UUID・パス・URL・メール・引用符の中身・長いトークン・パスワード等の値を置き換えてから指紋にする（`src/services/mark_extraction.py`）。ARNはアカウント番号・リージョン・ID類を落として種類と名前だけにする
- `CALM_SHARED_AWARENESS_EXCLUDE_REPOS`に挙げたリポジトリでは、repo・branch・fileの目印を出さない（launcherは送らず、サーバーは届いても消す）
- `session_id`は台帳（`sessions`）の識別子。サブエージェントの分は親の行に付く。台帳の行より先に書かれることがあるので外部キーは張らない。`activity_id`は書いたときのそのセッションの`last_checkin_activity_id`
- 書き込みは応答の外。ツール呼び出しの経路ではヘッダーを読んで前回と同じかをメモリで比べるだけで、解読・書き込み・ログからの抜き出しは台帳の別スレッド（`session_touch_middleware`の recorder）が後から行う（`src/middleware/session_marks_middleware.py`）
- 同じヘッダーにある harness・host で、台帳の行の空いている列を埋める（別の機械のlauncherは登録が届かず、ツール呼び出しで作った行が空のままになるため。会話識別子のある行の harness は部分一意索引に使うので触らない）
- 掃除（`session_marks_service.cleanup_stale_marks`、書き込みのついでに1時間に1回まで）: `error`・`resource`は7日書かれていないもの、`repo`・`branch`・`file`は終わった（または台帳に無い）セッションの7日書かれていないものを消す
- `session_mark_counters`はランタイム（harness、分からなければ`unknown`）・日（UTC）ごとの数え上げで、黙って壊れていないかを見回り（`scripts/patrol.py`が`/api/shared-awareness/health`を呼び、`src/services/shared_awareness_health.py`が判定する）が読む。日ごとなので「直近24時間」は今日と昨日の行で見る。`marks_written`は書いた目印の数、`cwd_unavailable`はlauncherが作業フォルダを読めなかった回数（ヘッダーで送られる）、`cwd_read`は作業フォルダを読めたと報告した（`cwd_miss`が0の）ヘッダーの数（読めなかった回の割合を見る分母）、`header_rejected`は壊れた・大きすぎるヘッダー、`write_failed`は書き込みの失敗。突き合わせと知らせ（3.49）の分は、`matched_strong`・`matched_medium`（突き合わせのたびに、強い／中くらいの一致があった相手の数）、`notes_queued`（積んだ知らせ）、`notes_delivered`（届けた知らせ）、`match_failed`（突き合わせの失敗）、`deliver_failed`（届ける読み書きの失敗。応答はそのまま返す）。`jobs_dropped`は応答の外の仕事の列があふれて捨てた数。ランタイムは知らせの宛先の側

関連 migration: 0116_add_session_marks, 0117_add_session_notes, 0118_session_mark_counters_add_cwd_read

カラム一覧・インデックス: `db-schema-tables.md` の `session_marks`・`session_mark_counters` 節参照。

### 3.49 session_notes

同じものを触っている別のセッションの知らせ。セッションの目印（3.48）を生きている他のセッションの目印と突き合わせ、強い一致だけを宛先のセッションの知らせとして積み、宛先の次のツール呼び出しの応答の末尾で届ける（応答の形は`docs/spec/mcp-tools.md`の「共有意識の知らせ」）。ローカルとリモートのサーバーは別プロセスでDBだけを共有するので、積む側と届ける側が別のプロセスでも届くよう表に置く。

一致の強さ（`src/services/peer_matching.py`）:

| 強さ | 条件 | 扱い |
|---|---|---|
| 強 | 同じエラーの指紋（ありふれたものを除く）/ 同じ外部リソース / 同じリポジトリのファイル2件以上の重なり（よく触るファイルは数えない）/ 同じ作業にcheck_inしている | 知らせを積む |
| 中 | 同じブランチ / 同じトピックか1段relatedなトピックの作業 / ファイルの重なりが1件だけ / ありふれたエラーの指紋 | check_inの名簿（`env.nearby_sessions`）の`reasons`・`relation`に出すだけ |
| 弱 | 同じリポジトリだけ / 同じドメインタグだけ | 何もしない |

- よく触るファイル: サーバーはリポジトリの中身を持たないので、直近30日にそのリポジトリの目印を持った別々のセッション（突き合わせている2つを除く）の2割以上でfileの目印に出たファイルで近似する。そのセッションが5未満なら近似しない。終わったセッションの目印は7日で消える（3.48）ので、実際に数えられるのは直近7日と生きているセッションの分
- ありふれたエラー: 直近7日に3つ以上の作業（`session_marks.activity_id`）で出た指紋
- 突き合わせない相手: 自分（サブエージェントは親の行にまとまる）、goalの条件の束縛でつながるorchの親子（名簿と同じ判定）、リモートのつなぎ直しで残った自分の古い行（自分も相手も接続IDの行で、同じ作業・ランタイム・機械）、終わった行、1時間以上動いて（ツール呼び出しもcheck_inも）いない行
- いつ突き合わせるか: 目印が変わった（launcherのヘッダーが変わった・ログから目印を書いた）とき、check_in（`add_activity`のcheck_inも）の後だけ。どちらも応答の外で、セッション台帳の別スレッド（`session_touch_middleware`のrecorder）が走らせる。ツール呼び出しの経路では突き合わせない
- 宛先は突き合わせたセッション（後から来た方）。急ぎの一致だけは、相手（言及される側）にも積む
- 同じ2者の同じ目印では1回だけ: 2者は、作業・セッション・CLIの会話のどれかが同じなら同じとみなす。どちらの向きで積んだ知らせも数えるので、片方に知らせた重なりを、後からもう片方に知らせることはない（急ぎは両方に1回ずつ）。窓を開き直しても、check_inの前と後でも、別の作業へ移っても鳴り直さない。会話の識別子が台帳に無いランタイム（Codex）で開き直した窓は、check_inするまで前の行とつながらないので、同じ機械・同じランタイムの閉じた行をその窓の前の姿とみなす。fileの一致はリポジトリ単位（`fingerprint`はリポジトリ、`label`は件数と代表のファイル）なので、窓が同じというだけで黙るのは24時間まで（作業も同じ2者なら時間を問わない）。同じ作業へのcheck_inは`kind='activity'`。`pair_key`（自分側, 相手側, 目印の種類と指紋。それぞれ作業、無ければセッション）は、同時に積んだときに二重にしないための一意制約
- 届け方（`src/middleware/session_notes_middleware.py`）: 宛先が次にCALMのツールを呼んだとき、急ぎ→古い順に、1回の応答に2件まで、1セッション1日（UTC）5件まで（急ぎは数の上限で捨てない）届けて`delivered_at`を書く。あふれた分は次の呼び出しへ回す。日の上限を超えた分と、24時間届かなかった分は`capped_at`を書いて届けない（その一致は名簿の`reasons`に出る）。相手が積んだ後に止まった・終わったときは「さっきまで動いていた」と書く。足すと応答の実用上限（`CALM_CHECKIN_HARD_MAX_CHARS`）を超えるときは次の応答へ回す。サブエージェントの呼び出しには載せない
- ツール呼び出しの経路でするのは、未配達の知らせがある宛先の集合（プロセス内のメモリ）を見ることだけ。DBを読むのは宛先に積まれているときだけ。別のプロセスが積んだ知らせに気づくため、集合を持つ接続で`PRAGMA data_version`を最大1秒に1回だけ確かめ、変わっていれば集合を作り直す（起動後の最初の呼び出しでも作り直す）
- 急ぎ: どちらかの作業、または目印のもとになったログ（突き合わせのきっかけになった、いま書いたログ）に`incident`・`outage`・`障害`のタグ（名前空間を問わない）がある強い一致は`urgent=1`にし、両方のセッションに1件ずつ積む。知らせの2行目で、どちらが対応を続けるかを相手のセッションと決める（`get_sessions`で見つけて直接か、相手の別名を宛先にした`board`のトピックで）・決めたことをログに残す、と伝える。サーバーは人の受け箱（ask）には積まない。人に聞くのは方針や人の望みが要るときだけで、知らせを受けたセッションが判断する。一度急ぎでなく知らせた組は、後からタグが付いても積み直さない。接続IDの無いリモートとの一致では、相手側には積めない（名指す行が無いため）。同じ作業に3つ目以降のセッションが加わったときは積まず、`check_in`の名簿（`env.nearby_sessions`）で気づく
- 接続IDの無いリモート（`Mcp-Session-Id`もlauncherのヘッダーも無い呼び出し元）: 受け手を区別できず台帳に行も無いので、作業・日付ごとに1回だけ、その作業への`check_in`の応答で、その作業にcheck_inしていたセッションの目印と、同じ作業への同時check_inで決まる強い一致を最大2件渡す。渡した分は`recipient_session_id`がNULLの届けた行として残る（`pair_key`は`anon|a<作業>|<日付>|<n>`）
- 接続IDの変わったリモート: 古い接続IDの行（`id_kind='ephemeral'`）が生きている判定から外れたら、同じ作業にcheck_inした新しい行へ、その作業宛ての未配達の知らせを引き継ぐ（`recipient_session_id`を書き換える）
- 掃除: 積んでから30日を過ぎた行を、突き合わせのついでに1時間に1回まで消す（消えた組は積み直せる）

関連 migration: 0117_add_session_notes

カラム一覧・インデックス: `db-schema-tables.md` の `session_notes` 節参照。

### 3.50 unrecorded_writes

最後の記録の後にファイルを書き換えた回数と触ったファイル。記録と記録の間の書き換えを1行で持つ。手元のhook（`hooks/write_tally.py`）が書き、`check_in`の応答の`control.previous_windows`が読む。

補足:
- `closed_at`がNULLの行が「まだ記録の無い分」で、会話（`cli_session_id`）とactivityの組に1行まで（部分一意索引）。閉じるのはサーバーで、hookは行が閉じていれば次の書き換えから新しい行を作る
- 会話の識別子で持つのは、hookが起動器の識別子（`sessions.session_id`）を知らず、再開で起動器が替わっても同じ会話の分を続けて数えるため
- hookは、数え始めの1回と、5回たまるか60秒たったときと、ターンの終わりにだけ書く（毎回書くと、サーバーの書き込みとロックを取り合う）。落ちたセッションの行は、最後の数回分だけ少ないことがある。閉じた後に残りが届けば、閉じた行の回数に足す
- `closed_by`は、書き換えた会話の記録で閉じた（`self`）か、終わった会話の後に入ったセッションの記録で閉じた（`successor`）か
- 最後の書き換えから30日たった行は、別の行を閉じるときに消す

関連 migration: 0127_add_unrecorded_writes

カラム一覧・インデックス: `db-schema-tables.md` の `unrecorded_writes` 節参照。

### 3.53 asks の問いの型と答え方の列

聞く・聞かないの線（`src/services/ask_lines.py`、`mcp-tools.md` §4.1r）のために`asks`に足した列。線そのものは保存せず、読むたびにこの列から数える。

補足:
- `ask_type`: 積むClaudeが選んだ型。9つの値をCHECK制約で固定する。NULLは型の無い問い（自動で積んだ問い・メタask・その場の問い・0130より前の行）
- `risks`: `irreversible`・`external`・`cost`のうち当てはまるもののJSON配列。`[]`は「どれも当てはまらない」と書かれた印、NULLは書かれていない。値の検査はサービス層で行う
- `answer_signal`・`signal_at`: 人の答え方（5つの値をCHECK制約で固定）と、それが出た時刻。NULLは数えない。取り下げを開き直す（reopen）と両方NULLに戻す
- `settled_by_line`: 1なら、人に聞かずおすすめで答え済みにした問い。人が直したら`answer_signal`が`overrode`になる（印は残る）
- 0130より前の行は埋めない

関連 migration: 0130_add_ask_type_lines

カラム一覧・インデックス: `db-schema-tables.md` の `asks` 節参照。

### 3.54 待ちの確かめ方の列（goal_conditions / activities）

待ちに「何を見れば済んだと分かるか」と見た結果を持たせる列。表は足さず、待ちの正本であるgoal_conditionsと、activitiesの止まっている理由に置く（使い方は`mcp-tools.md` §4.1s）。

| 意味 | goal_conditions | activities（止まっている理由） |
|---|---|---|
| 見る対象 | check_target | stop_check_target |
| 済んだ印 | check_done | stop_check_done |
| 最後に見て分かったこと | check_seen | stop_check_seen |
| 最後に見た時刻 | checked_at（既存） | stop_checked_at |
| 見て済みと確かめた時刻 | check_passed_at | —（消すので持たない） |

補足:
- どれもNULL許容のADD COLUMNで、既存行はNULLのまま始まる。対象と印を両方書くことはサービス層で守る
- `check_passed_at`が`last_satisfied_at`より前か無い条件は、済みでも未確認と読み出し時に導く。見ずに済みにする経路がどれだけ増えても、`last_satisfied_at`が進むので確かめ直しになる
- 確かめ方を替えると、前の対象について見た結果（`check_seen`・`check_passed_at`）は消す。止まっている理由を消す・替えると4列ともNULLに戻す

関連 migration: 0131_add_done_checks

カラム一覧・インデックス: `db-schema-tables.md` の `goal_conditions`・`activities` 節参照。

### 3.55 human_words / human_word_links

人の発言の控えと、記録がどの言葉を引用したか（`src/services/human_words_service.py`、`mcp-tools.md` §4.1u）。

補足:
- `human_words`は人の発言1件につき1行。書くのは手元のhook（ベータ機能`human-words`を有効にした窓だけ）。`cli_session_id`は会話の識別子
- `body`は原文の先頭4,000字。鍵やパスワードらしい部分は伏せてある。`settled_at`（記録に結ばれた時刻）から1日たつと空文字にする
- `asked`は直前にClaudeが聞いていたこと。問いへの答えでなければNULL。`has_fact`は名前・値・状態を言っているか
- `activity_id`は控えたときにcheck_inしていた作業。まだ無ければNULLで、読むときに台帳の`last_checkin_activity_id`で補う
- `human_word_links.owner_id`は`owner_type`が指す表（`decisions`・`subject_facts`）の行。控えの行が消えると`word_id`はNULLになり、`quote`は残る
- `sessions.last_human_prompt`（最後の1件だけ）は、別の窓へ届ける止める指示のためのもので、これとは別に残る
- どちらもエクスポート/インポートでは運ばない

関連 migration: 0133_add_human_words

カラム一覧・インデックス: `db-schema-tables.md` の `human_words`・`human_word_links` 節参照。

### 3.58 lost_asks

受け箱に入らなかった問いの控え（`mcp-tools.md` §4.1y）。`kind`は`refused`（断られた`add_ask`）か`unasked_wait`（問いの無い人待ち）。

- `activity_ids`は問いが止める作業のidのJSON配列。`refused`では渡された`blocks`のうち実在するもの、無ければ窓が開いていた作業、それも分からなければ空
- `fingerprint`は`refused`では`asks.fingerprint`と同じ作り方、`unasked_wait`では`activity:<id>`。片づいていない行は`(kind, fingerprint)`ごとに1件
- `payload`は`question`以外の引数のJSON。片づいたら消す。行そのものは件数を数えるために残す
- `session_id`・`shown_session_id`は窓の識別子（サブエージェントは`<親>#<識別子>`）。見分けられない接続ではNULL
- `settled_how`は`recorded`・`cleared`・`dropped`・`expired`のどれかで、`settled_at`と必ず一緒に入る

関連 migration: 0137_add_lost_asks

カラム一覧・インデックス: `db-schema-tables.md` の `lost_asks` 節参照。

### 3.56 conflict_pairs / conflict_replies / conflict_rechecks

食い違う（か置き換える）と返った決定の組と、その返事、照らし直しの待ち（`src/services/conflict_service.py`・`conflict_recheck_service.py`、`mcp-tools.md` §4.1v）。

補足:
- `conflict_pairs`は1組1行で、番号の小さい決定（先に書いた側）を`earlier_*`、大きい決定を`later_*`に置く。`*_activity_id`はそれぞれの側の作業で、分からなければNULL
- `ask_id`は受け箱に積んだ人への問い。両方とも人が決めた組にだけ付く
- 決着したかは列に持たず、決定の取り下げ・置き換えと問いの状態から導く。`aligned_at`だけは、決定も問いも動かさずに「食い違わない」と返し直して決着した印で、また食い違うと返ればNULLに戻す
- `notice_*`は、先に書いた側の作業へ届ける結果の1行（判定・理由・置いた時刻）と、届いた時刻・窓
- `turn_ended_at`は直す側の窓が直さずにターンを終えた時刻で、促したら（`nudged_at`・`nudged_session_id`）NULLに戻す
- `conflict_replies`は組 × 警告で1行。`decision_id`は返した窓の側の決定、`linked`はこの返事で置き換えの印を張ったこと（書き直せば外す）
- `conflict_rechecks`は相手を探し切れなかった決定。`cause`は`unsearched`（探せなかった）か`cut`（上限で見ていない作業が残る）。照らし終えた・決定が取り下げか置き換えになった・5回試した・14日過ぎた行は消す
- エクスポート/インポートでは運ばない（窓のやり取りなので）

関連 migration: 0134_conflict_pairs

カラム一覧・インデックス: `db-schema-tables.md` の `conflict_pairs`・`conflict_replies`・`conflict_rechecks` 節参照。

### 3.57 stop_notices

人の止める知らせの行（`warnings`の`human_words`のある行）1件につき1行の付け足し。止めた窓の欄（`role='writer'`）と、宛先の作業ごとの欄（`role='partner'`）の両方に置く。動きは`mcp-tools.md`の4.1w節。

補足:
- `remote`は、人の発言の控えが無い窓が伝えた言葉の印。そのとき`warnings.human_words`は発言の全文ではなく、その窓が返した一節
- `spread`は、下の作業と手伝い役にも届ける知らせか。0なら止めた作業に入っている別の窓だけに届けていて、範囲が返ると1になる
- `quote`・`scope`は止めた窓が返した一節と範囲。両方NULLならまだ返っていない（全部が止まる）。同じ決定の行はすべて同じ値を持つ
- `update_*`は、知らせを読んだ窓に伝える続き: `narrowed`（範囲を絞った）・`changed`（前に読んだ範囲が別の範囲か全部に変わった。止める指示として見せる）・`withdrawn`（取り下げた）・`resumed`（人が再開した。`update_words`に人の言葉）。1行に1つだけ持ち、新しい続きが前の続きを上書きする。`update_seen_at`は相手の窓に見せた時刻。止めた窓の欄の`update_kind`は、知らせがもう効いていない印として使う
- `reply_seen_at`は、相手の返事（`warnings.reason`）を止めた窓に見せた時刻。返事を書き直すとNULLに戻る
- 取り下げ・再開のとき、まだ誰も読んでいない相手の欄は`warnings`ごと消す。読まれた後で返事の無い欄には`answered_in_conversation_at`を付け、以後は返事を求めず、返さなかったとも数えない。取り下げでは、サーバーが残した決定も取り消す
- 手伝い役（サブエージェント）に見せた印はここに持たない（hookの状態ファイルに、手伝い役ごとに持つ）
- この表を足す前からある止める知らせには行が無い。範囲も続きも運ばない

関連 migration: 0135_stop_notices

カラム一覧・インデックス: `db-schema-tables.md` の `stop_notices` 節参照。
### 3.60 research_runs

手元のClaude Codeの窓が、記録を残さずに続けたWeb検索とページ取得の1続き。hook（`hooks/research_nudge_hook.py`）が数え、サーバーが記録の書き込みで閉じる。最後の呼び出しから60分空いた行は閉じずに置き、次の行を立てる。

- `cli_session_id`: Claude Codeの会話の識別子
- `calls`・`started_at`・`last_call_at`: 呼び出しの回数と、最初・最後の時刻
- `nudged_at`: 要点を残すよう促した時刻。NULLは促していない
- `saved_at`: 記録が残った時刻。NULLは残っていない
- 最後の呼び出しから180日過ぎた行は、次の行を立てるときに消す

関連 migration: 0140_add_research_runs

カラム一覧・インデックス: `db-schema-tables.md` の `research_runs` 節参照。

### 3.65 record_validity

資材・決定・ログの1件ごとに、いつ時点の話か・終わりの日・前提の版を持つ（`src/services/validity_service.py`、使い方は`mcp-tools.md` §4.1ab）。欄を付けた記録にだけ行がある。

補足:
- `record_type`・`record_id`の組が主キーで、記録1件に高々1行。記録の種類をまたぐのでFKは張らない（記録は取り下げるだけで消えない）
- `as_of`・`valid_until`は`YYYY-MM-DD`。`valid_until`の日まで有効で、過ぎたかはサーバーのある機械の日付で見る
- `versions`は`{道具の名前: 版}`のJSON。CALM自身の名前は`calm`に揃え、`current`と書かれた版は書いたときに動いていた版（`server_versions.version`と同じ文字列）に置き換えて残す
- `told_by`は外の人の話を写したときの、その人や場所。`session_id`は最後に書いた窓
- 欄が全部空になったら行を消す
- バンドルのエクスポート/インポートでは運ばない（`export_material`のfrontmatterには載る）

関連 migration: 0142_add_record_validity

カラム一覧・インデックス: `db-schema-tables.md` の `record_validity` 節参照。

### 3.63 feedback_vec

教訓を意味の近さで引くための仮想テーブル（rowid = `feedback_entries.id`）。埋め込む文は名前（ハイフンを空白に替えたもの）・本文・`ref`で、ノートは入れない。

補足:
- 仮想テーブルは外部キーを持てない。教訓の作成・文の変更・削除・復活のたびに、サービス層が古い行を消して作り直す（削除済みの教訓の行は持たない）
- 埋め込みを作れなかった教訓と、0143より前からある教訓の分は、サーバーが埋め込みサーバーに繋がったときのバックフィルが埋める

関連 migration: 0143_add_feedback_vec

カラム一覧・インデックス: `db-schema-tables.md` の `feedback_vec` 節参照。

### 3.66 auto_closes / tidy_handouts

- `auto_closes`: 動きの無さで作業を自動で閉じた1回につき1行。`kind` は閉じた判定（oneoff / stale / project、0141 より前に閉じた分で見分けられないものは unknown）、`idle_days` は閉じたときの、仕事が進んでいなかった日数。誰かが入り直すと、その作業の最後の行の `reopened_at` に時刻が入る（check_in が失敗したら戻す）。自動の束を閉じた分は入らない
- 0141 より前の分は、作業の行に残っていた最後の1回だけを写した。`idle_days` は NULL、開き直した時刻は残っていないので `updated_at` を入れた。自動で閉じた後に別の理由で閉じ直した作業は数に入らない
- `tidy_handouts`: 作業を開いた窓に渡した片付け1件につき1行（使い方は `mcp-tools.md` §4.1ad）。`target_id` は `kind` ごとに、goal（judge・confirm）・ask（ask）・activity（stop・close）・警告（unsettled）・揺らがせた側の決定（conflict、`other_id` が揺らいだ側）の id。相手が消えても渡した記録は残すので、外部キーは張らない
- `outcome` は、結果待ちが NULL、`done`・`shelved`・`kept` なら `done_at` に時刻が入る。`unhandled` は7日動かなかったもので、`done_at` は NULL のまま

関連 migration: 0141_tidy_handouts

カラム一覧・インデックス: `db-schema-tables.md` の `auto_closes`・`tidy_handouts` 節参照。

### 3.67 decision_scopes

人の指示が効く範囲（`src/services/instruction_scope_service.py`、`mcp-tools.md` §4.1ae）。

補足:
- 決定1件につき1行まで。範囲を選ばずに残した決定には行が無く、範囲の無いものとして今までどおり扱う
- `scope`は`activity`（その作業だけ）・`repo`（そのリポジトリだけ）・`all`（どの作業でも）
- `activity_id`は`scope='activity'`のときの作業。NULLは、書いた窓が作業を開いていなかったもので、どの作業の範囲にも入らない。FKは張らない（作業が消えても、言われた範囲の外へ広がらないよう行を残す）
- `repo`は`scope='repo'`のときだけ入る。`origin`の`owner/name`、`origin`が無ければ本体のフォルダ、または書いた窓が渡した名前
- エクスポート/インポートでは運ばない（誰が決めたかを持つ`asks`も運ばないため）

関連 migration: 0145_add_decision_scopes

カラム一覧・インデックス: `db-schema-tables.md` の `decision_scopes` 節参照。

### 3.68 write_receipts

接続が切れて返事の無かった書き込みを送り直すとき、もう入っているかを確かめる控え（使い方は`mcp-tools.md` §4.1af）。`src/launcher.py`が書き込み1回ごとに付けた番号`write_id`と、その呼び出しで作った記録を、記録と同じトランザクションで残す。記録が取り消されれば控えも残らず、控えがあれば記録も必ずある。

補足:
- 1回の呼び出しで複数の記録を作ったら、作った順に`seq`を振って1行ずつ置く
- 同じ番号で2度目に書こうとすると主キーの違反になり、記録ごと取り消される。普段はその前に`write_receipt_service.run_once`が控えを見て、書かずに前の記録を返す
- 番号の無い呼び出し（起動器を通らない接続）では何も置かない
- `entity_type`は記録の種別のほかに`ask`・`habit`・`feedback_note`を取る。記録を後で消しても控えは残す
- 本文は持たない。行は消さない

関連 migration: 0148_add_write_receipts

カラム一覧: `db-schema-tables.md` の `write_receipts` 節参照。

## 4. 関係メカニズム

エンティティ間関係は5系統に分散している。それぞれ表現方法が異なる。

| # | 系統 | 物理表現 | 対称性 | 種別 | 備考 |
|---|---|---|---|---|---|
| 1 | related | `relations`（ポリモーフィック、`relation_type='related'`） | 対称（CHECK で正規化） | エンティティ間の弱い関連 | 5エンティティ全組み合わせ可 |
| 2 | belongs_to（topic 帰属） | `relations`（ポリモーフィック、`relation_type='belongs_to'`） | 親→子（子が source） | 5エンティティ全て → topic | 0046 で decision/log の旧 `topic_id` FK も含めこの1系統に統一。partial index 2本あり（§3.9） |
| 3 | depends_on | `activity_dependencies` | 非対称（dependent → dependency） | activity 間のみ | 循環検出はアプリ層 |
| 4 | supersedes / destabilizes | `decision_supersedes`（`kind`列で区別） | 非対称（新 → 旧、または destabilize する側 → される側） | decision 間のみ | 循環検出は`kind`問わず合算判定（アプリ層）。destabilizesの解消記録は`decision_destabilization_resolutions`（§3.11a） |
| 5 | pin | `pins`（ポリモーフィック） | 非対称（source → target） | 任意エンティティ＋tag | 注意喚起・カタログ用 |

補足:
- 「トピックへの所属」は 0046（belongs_to 追加）/ 0047（旧 FK 物理削除）以前は (decision, log) と (activity, material) で異なる物理表現を取る非対称があったが、現在は全5エンティティが `relations.belongs_to` に統一されている（§8 の既知の課題3は解消済みとして記載更新）
- 関係系統が複数並走することは外部 API (`add_relation(relation_type=...)`) では隠蔽されているが、内部実装は系統ごとに別テーブルへ書き分ける

---

## 5. 検索インフラ

CALM の検索は以下3層の組み合わせで構成される。

### 5.1 search_index（中間テーブル）

5エンティティ（topic / activity / decision / log / material）を `(source_type, source_id)` で一意に識別する単一の中間テーブル。`id` カラムが FTS5 と vec_index の rowid を兼ねる。

### 5.2 search_index_fts（FTS5 全文検索）

contentless FTS5 仮想テーブル、trigram トークナイザ。`title` と `body` を全文検索する。

### 5.3 vec_index（ベクトル検索）

sqlite-vec の vec0 仮想テーブル、384次元の埋め込みを保持する。`search_index.id` と同じ rowid を共有する。0081で`distance_metric=cosine`へ再構築済み（§3.15）。

### 5.4 同期トリガー

各エンティティテーブルに INSERT / UPDATE / DELETE トリガーが定義され、search_index と search_index_fts へ同時書き込みする。テーブル定義変更（カラム追加・CHECK 制約変更）のたびにトリガーは DROP → 再 CREATE される（migration を遡ると 0002 / 0003 / 0005 / 0006 / 0007 / 0010 / 0011 / 0026 / 0027 / 0030 / 0037 / 0046（decisions/discussion_logs のtopic_id NULLABLE化に伴う再作成）と多数回再出現）。

UPDATE トリガーは 0096 から、FTS に入れる列と search_index.title を作る列（topic・activity は title / description、decision は title / decision / reason、log・material は title / content）の UPDATE でだけ、しかも search_index に行があるときだけ発火する（`AFTER UPDATE OF ... WHEN EXISTS (...)`）。それまでは列を問わず発火し、取り下げで search_index の行が消えた記録に UPDATE が走ると rowid=NULL で FTS5 に書き込み、後から作られる別の記録と rowid が衝突する孤立行を作っていた。

FTS5 の行は contentless なので、消すときは挿入時と同じ値を渡す。decision は FTS の title に本文（`decision`）を入れ、search_index.title には表示用の `COALESCE(title, decision)` を入れるので、削除では search_index.title でなく本文を渡す（`retract_service._FTS_TITLE_QUERY`）。

索引の不整合のうち安く数えられる2種を、check_in の通知に添える検索の健全性チェック（`search_health_service.count_search_index_inconsistencies`）が数える。search_index に対応行の無い FTS5 の行と、取り下げ済みなのに search_index に残る行が1件でもあれば注意を出す。照合は FTS5 の全件走査なので通知を組むたびには行わず、スナップショットと同じ間隔（`CALM_SNAPSHOT_INTERVAL`）で1回にする。前回の結果は DB と同じ階層の `search_index_check.json` に残し、前回不整合があった間は直ったかを見るため毎回照合する。数えられない壊れ方もある。contentless FTS5 の全件走査は行の長さ表（docsize）にある rowid しか返さないので、孤立行の rowid を後から別の記録が使った行（2つの記録の語が混ざる）は対応行ありに見え、挿入時と違う値で消された行の残り（語だけが残る）は走査に現れない。0件は整合の保証ではなく、0097 以前に壊れた分は 0097 の全量作り直しで一度消えている。注意はどちらの種類も保守スクリプト `scripts/rebuild_search_index_fts.py` に案内する（取り下げ済みで残る行は、対象の記録を最大3件添える）。スクリプトは、取り下げ済みで残る search_index の行を vec_index の行ごと消し（`search_health_service.purge_retracted_from_search_index_with_conn`）、続けて 0097 と同じ全量の作り直しをする（`rebuild_search_index_fts_with_conn`）。どちらも1つのトランザクションで行い、その前に manual のスナップショットを取る。取り下げ済みで残る行は、その記録をもう一度 retract しても消える（retract は取り下げ済みの記録でも索引に残った行を消す）。検索は取り下げを索引から消えていることで除くので、残った行の記録は取り下げ済みのまま検索結果に出る。

retract 時は search_index / search_index_fts / vec_index（embedding_service経由）から該当エントリを同一SAVEPOINT内で物理削除する（`retract_service._delete_search_index_entry` + `embedding_service.delete_embedding_with_conn`）。§8 課題6(b) の「retractしてもsearch_indexの物理削除がない」という記述は古く、現在は物理削除される。

### 5.5 vec_index の整合性

vec_index は仮想テーブルのため FK 制約・トリガー連動が不可。embedding 生成・削除はアプリ層（embedding_service）でアトミックに行う規約となっている。

### 5.6 tag_vec（タグ専用 KNN）

tags テーブル用の独立 vec0 仮想テーブル。新規タグ作成時の表記ゆれ判定（KNN + 閾値）に使われる。0081で`distance_metric=cosine`へ再構築し、同migrationで`backfill_tag_embeddings`の起動時配線も追加した（§3.16）。

---

## 6. ライフサイクル列

| カラム | あるテーブル | ないテーブル | 意味 |
|---|---|---|---|
| `created_at` | 全テーブル | — | 作成時刻 |
| `updated_at` | activities / materials | topic / decision / log / habit | 更新時刻 |
| `retracted_at` | decisions / discussion_logs / materials | activities / discussion_topics / habits | 論理削除（取消し）時刻、NULL=有効 |
| `last_heartbeat_at` | activities | 他全テーブル | 最終ハートビート時刻 |
| `status` | activities | 他全テーブル | pending / in_progress / completed / snoozed / shelved |
| `closed_at`/`closed_by`/`closed_reason` | activities | 他全テーブル | activityが最後にどう閉じたか（誰の意思で・なぜ）。closed_byはgoal_judge/user/claude/external/auto、不明ならNULL。completedでないactivityをcompletedにする書き込みと、自動クローズ（auto。completedまたはshelvedにする）でだけ更新し、既にcompletedのactivityでは書き換えない（0077・0093、goal機構§3.28-3.30） |
| `active` | habits | 他全テーブル | 有効/無効フラグ（数値） |
| `caller_session_id`（廃止） | — | 全テーブル | 0048 で decisions/discussion_logs/discussion_topics/activities/materials に追加 → 0057 でcapability gating機構撤去に伴い削除済み |
| `pinned`（廃止） | — | 全テーブル | 0029 で decisions/logs/materials に追加 → 0035 で pins テーブル化により撤去済み |

補足:
- retracted_at は decision / log（0031）に加え material（0043）にもあり、topic / activity には存在しない
- retract 時は search_index / search_index_fts / vec_index を物理削除する（§5.4）ため `search()` はretract済みを自然に除外する。一方 `get_decisions` / `get_logs` 等、decisions/discussion_logs/materials テーブルを直接読む経路は search_index を経由しないため、引き続き `retracted_at IS NULL` によるフィルタが必要

---

## 7. （欠番）

旧「マイグレーション履歴」。`migrations/` のファイル名が正本であり、番号は他文書からの参照を保つため繰り上げない。

---

## 8. 既知の課題

5次元統合レポート（material 312 / 239）の T1 エンティティモデル & データアーキ次元で指摘された事実の書き起こし。設計議論用のチェックリストとして残す。

1. **FTS5 同期トリガーの手書き重複**: 5エンティティ × 3トリガーが、スキーマ変更（CHECK 制約変更・カラム追加）のたびに DROP → 再 CREATE され、同じロジックが migration 0002 / 0003 / 0005 / 0006 / 0007 / 0010 / 0011 / 0026 / 0027 / 0030 / 0037 で10回以上重複再出現する。0004 はそのトリガーの NULL ケース漏れバグの修正であり、手書き重複がバグの温床となった事例である。

2. **decision と log の構造同型コピペ**: 両テーブルは「2テキストフィールド + retracted_at + タグ + FTS 登録」と構造同型（旧 `topic_id FK(NOT NULL)` は0046/0047で撤去され、現在は両テーブルとも relations.belongs_to 経由）。サービス層の集約取得も逐語コピペで実装されており、改修時に2箇所を同期する必要がある。

3. **〔0046/0047 で解消済み〕親子帰属表現の FK / relation 分裂**: 「トピックへの所属」という同じ意味論を、decision / log は `topic_id` FK で、activity / material は `relations` テーブルで表現する非対称がかつて存在した。0046 で `relations.relation_type` に `belongs_to` を追加し、decision/log の `topic_id` を belongs_to へ複製したうえで NULLABLE 化、0047 でカラム自体を物理削除した。現在は5エンティティ全てが `relations.belongs_to` に統一されている（§4）。

4. **関係メカニズムの5系統並走**: `relations`（related）/ `relations`（belongs_to）/ `activity_dependencies` / `decision_supersedes` / `pins` の5系統が並走する（§4）。`relations.relation_type` は0046以降 `('related', 'belongs_to')` の2値を持ち、もはやデッドカラムではない。

5. **ポリモーフィック FK 制約不可**: `relations` / `pins` / `vec_index` はポリモーフィックまたは仮想テーブルのため DB の FK 制約が張れない。CASCADE 削除は親テーブルの AFTER DELETE トリガー（relations 5本 + pins 6本）で手動実装。vec_index の孤児削除はアプリ層（embedding_service）が担う。

6. **retract / supersedes ライフサイクルの未閉鎖**: (a) supersedes（新→旧）を張っても旧 decision は自動 retract されない。(b) 〔0043 以前の記述、解消済み〕retract 時は search_index / search_index_fts / vec_index を物理削除するようになった（§5.4）。ただし decisions/discussion_logs/materials 本体の行は残るため、これらを直接読む経路（get_decisions等）は引き続き `retracted_at IS NULL` フィルタが必要。(c) 〔一部解消〕retracted_at は decision / log（0031）に加え material（0043）にもあるが、topic / activity には存在しない。

7. **habit エンティティの孤立**: habits は `content + active + created_at + description + trigger_mode + importance_score + last_recalled_at` を持つが、タグ・embedding・relation・search_index のいずれにも接続しない。他5エンティティと並べる位置づけにはなっていない。

8. **タグ解決 `resolve_tags()` のアトミック性欠如**: tag_service の `resolve_tags()` はループ内で中間 commit を行うため、複数タグ処理途中のエラーで前半 INSERT がロールバックされず中途半端な状態が残る。

9. **スキーマ進化のデザインデット**: migration 番号の重複（0005×2 / 0015×2 / 0039×2 / 0046×2。yoyo は depends 宣言で順序を解決するため運用上は機能するが、ファイル名上の連番ユニーク性が崩れている）と、materials の高頻度改修（0013 / 0018 / 0023 / 0029 / 0032 / 0034 / 0035 / 0036 / 0043 / 0048 / 0057 で計11回）。

10. **`update_tag()` の単一関数4操作**: tag_service の `update_tag()` は rename / notes / canonical / description の4種を1関数に集約し if 分岐している。

---

## 9. 未確認事項

本ドキュメント作成時点でコード・migration から確証が取れなかった項目。

- 各テーブルの実 row 数感（DB 実体の統計）
- vec_index / tag_vec の384次元値が使う embedding モデル名（コード側 embedding_service に固定されている想定だが本ドキュメントでは未確認）
- 0021 で activity の topic_id を relations 化したが、relations 側に旧 topic_id 由来データが残っているかの実データ確認（コード上は INSERT OR IGNORE で移行）
