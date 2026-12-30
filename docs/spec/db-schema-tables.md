# CALM DB スキーマ自動ダンプ

<!-- 自動生成ファイル。手動編集しないこと。 -->
<!-- 生成元: scripts/dump_db_schema.py（migrations/ 全適用後の実スキーマから生成） -->
<!-- 再生成: uv run python scripts/dump_db_schema.py -->

`migrations/` を通し番号順に全適用した結果として得られる、現在のテーブル/ビュー構造の機械的な写しである。
カラム名・型・NULL可否・デフォルト値・インデックスは常に本ファイルが最新（生成時点で最新migrationは 0148）。

「なぜこの形なのか」（設計判断の背景・変遷・既知の課題）は `docs/spec/db-schema.md` を参照。
本ファイルは現在値のみを扱い、変遷の経緯（旧カラムの削除理由等）は記載しない。

---

### activities

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| title | VARCHAR(255) | NO | — | — |
| description | TEXT | NO | — | — |
| status | VARCHAR(20) | NO | `'pending'` | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| updated_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| last_heartbeat_at | TEXT | YES | — | — |
| last_heartbeat_session_id | TEXT | YES | — | — |
| closed_at | TIMESTAMP | YES | `NULL` | — |
| closed_reason | TEXT | YES | `NULL` | — |
| closed_by | TEXT | YES | `NULL` | — |
| stop_reason | TEXT | YES | `NULL` | — |
| stop_holder | TEXT | YES | `NULL` | — |
| stop_reason_source | TEXT | YES | `NULL` | — |
| stop_reason_at | TEXT | YES | `NULL` | — |
| last_read_log_id | INTEGER | YES | `NULL` | — |
| description_updated_at | TIMESTAMP | YES | `NULL` | — |
| stop_check_target | TEXT | YES | `NULL` | — |
| stop_check_done | TEXT | YES | `NULL` | — |
| stop_check_seen | TEXT | YES | `NULL` | — |
| stop_checked_at | TIMESTAMP | YES | `NULL` | — |
| resumed_at | TIMESTAMP | YES | `NULL` | — |
| idle_floor_at | TIMESTAMP | YES | `NULL` | — |

インデックス:
- `idx_activities_status` ON `activities`(status)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "activities" (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title VARCHAR(255) NOT NULL,
  description TEXT NOT NULL,
  status VARCHAR(20) NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'in_progress', 'completed', 'snoozed', 'shelved')),
  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  last_heartbeat_at TEXT
, last_heartbeat_session_id TEXT, closed_at TIMESTAMP DEFAULT NULL, closed_reason TEXT DEFAULT NULL, closed_by TEXT DEFAULT NULL
    CHECK (closed_by IS NULL
           OR (closed_by IN ('goal_judge', 'user', 'claude', 'external', 'auto') AND closed_at IS NOT NULL)), stop_reason TEXT DEFAULT NULL, stop_holder TEXT DEFAULT NULL
    CHECK (stop_holder IS NULL OR stop_holder IN ('human', 'claude', 'external')), stop_reason_source TEXT DEFAULT NULL
    CHECK (stop_reason_source IS NULL OR stop_reason_source IN ('worker', 'patrol')), stop_reason_at TEXT DEFAULT NULL, last_read_log_id INTEGER DEFAULT NULL, description_updated_at TIMESTAMP DEFAULT NULL, stop_check_target TEXT DEFAULT NULL, stop_check_done TEXT DEFAULT NULL, stop_check_seen TEXT DEFAULT NULL, stop_checked_at TIMESTAMP DEFAULT NULL, resumed_at TIMESTAMP DEFAULT NULL, idle_floor_at TIMESTAMP DEFAULT NULL)
```

</details>

### activity_dependencies

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| dependent_id | INTEGER | NO | — | PK |
| dependency_id | INTEGER | NO | — | PK |
| created_at | TEXT | YES | `datetime('now')` | — |

インデックス:
- `idx_activity_dependencies_dependency` ON `activity_dependencies`(dependency_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE activity_dependencies (
    dependent_id  INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
    dependency_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
    created_at    TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (dependent_id, dependency_id),
    CHECK (dependent_id != dependency_id)
)
```

</details>

### activity_tags

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| activity_id | INTEGER | NO | — | PK |
| tag_id | INTEGER | NO | — | PK |

インデックス:
- `idx_activity_tags_tag` ON `activity_tags`(tag_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "activity_tags" (
  activity_id INTEGER NOT NULL REFERENCES "activities"(id) ON DELETE CASCADE,
  tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
  PRIMARY KEY (activity_id, tag_id)
)
```

</details>

### ask_blocks

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| ask_id | INTEGER | NO | — | PK |
| activity_id | INTEGER | NO | — | PK |
| added_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_ask_blocks_activity` ON `ask_blocks`(activity_id, ask_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE ask_blocks (
    ask_id      INTEGER NOT NULL,
    activity_id INTEGER NOT NULL,
    added_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (ask_id, activity_id),
    FOREIGN KEY (ask_id) REFERENCES asks(id) ON DELETE CASCADE,
    FOREIGN KEY (activity_id) REFERENCES activities(id) ON DELETE CASCADE
)
```

</details>

### ask_requesters

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| ask_id | INTEGER | NO | — | PK |
| requester_session_id | TEXT | NO | — | PK |
| added_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE ask_requesters (
    ask_id                INTEGER NOT NULL,
    requester_session_id  TEXT NOT NULL,
    added_at              TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (ask_id, requester_session_id),
    FOREIGN KEY (ask_id) REFERENCES asks(id) ON DELETE CASCADE
)
```

</details>

### ask_tags

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| ask_id | INTEGER | NO | — | PK |
| tag_id | INTEGER | NO | — | PK |

インデックス:
- `idx_ask_tags_tag` ON `ask_tags`(tag_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE ask_tags (
    ask_id  INTEGER NOT NULL,
    tag_id  INTEGER NOT NULL,
    PRIMARY KEY (ask_id, tag_id),
    FOREIGN KEY (ask_id) REFERENCES asks(id) ON DELETE CASCADE,
    FOREIGN KEY (tag_id) REFERENCES tags(id) ON DELETE CASCADE
)
```

</details>

### ask_vec

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| rowid | — | YES | — | — |
| embedding | — | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE VIRTUAL TABLE ask_vec USING vec0(
  embedding float[384] distance_metric=cosine
)
```

</details>

### ask_vec_chunks

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| chunk_id | INTEGER | NO | — | PK |
| size | INTEGER | NO | — | — |
| validity | BLOB | NO | — | — |
| rowids | BLOB | NO | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "ask_vec_chunks"(chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,size INTEGER NOT NULL,validity BLOB NOT NULL,rowids BLOB NOT NULL)
```

</details>

### ask_vec_info

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| key | TEXT | NO | — | PK |
| value | ANY | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "ask_vec_info" (key text primary key, value any)
```

</details>

### ask_vec_rowids

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| rowid | INTEGER | NO | — | PK |
| id | — | YES | — | — |
| chunk_id | INTEGER | YES | — | — |
| chunk_offset | INTEGER | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "ask_vec_rowids"(rowid INTEGER PRIMARY KEY AUTOINCREMENT,id,chunk_id INTEGER,chunk_offset INTEGER)
```

</details>

### ask_vec_vector_chunks00

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| rowid | — | NO | — | PK |
| vectors | BLOB | NO | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "ask_vec_vector_chunks00"(rowid PRIMARY KEY,vectors BLOB NOT NULL)
```

</details>

### asks

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| question | TEXT | NO | — | — |
| context | TEXT | YES | — | — |
| fingerprint | TEXT | NO | — | — |
| status | TEXT | NO | `'open'` | — |
| answer_body | TEXT | YES | — | — |
| answered_at | TIMESTAMP | YES | — | — |
| answered_session_id | TEXT | YES | — | — |
| triage | TEXT | YES | — | — |
| triaged_at | TIMESTAMP | YES | — | — |
| triaged_session_id | TEXT | YES | — | — |
| triage_reason | TEXT | YES | — | — |
| promoted_decision_id | INTEGER | YES | — | — |
| withdrawn_at | TIMESTAMP | YES | — | — |
| withdrawn_session_id | TEXT | YES | — | — |
| withdraw_reason | TEXT | YES | — | — |
| occurrence_count | INTEGER | NO | `1` | — |
| first_seen_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| last_seen_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| first_seen_session_id | TEXT | YES | — | — |
| last_seen_session_id | TEXT | YES | — | — |
| kind | TEXT | NO | `'ask'` | — |
| choices | TEXT | YES | — | — |
| notify_wanted | INTEGER | NO | `1` | — |
| origin | TEXT | NO | `'inbox'` | — |
| recommended | TEXT | YES | — | — |
| chosen | TEXT | YES | — | — |
| decided_by | TEXT | YES | — | — |
| withdraw_kind | TEXT | YES | — | — |
| withdrawn_blocks | TEXT | YES | — | — |
| reopened_at | TIMESTAMP | YES | — | — |
| reopened_session_id | TEXT | YES | — | — |
| reopened_from | TEXT | YES | — | — |
| ask_type | TEXT | YES | — | — |
| risks | TEXT | YES | — | — |
| answer_signal | TEXT | YES | — | — |
| signal_at | TIMESTAMP | YES | — | — |
| settled_by_line | INTEGER | NO | `0` | — |
| due_on | TEXT | YES | — | — |

インデックス:
- `idx_asks_triage_pending` ON `asks`(last_seen_at)
- `idx_asks_status_last_seen` ON `asks`(status, last_seen_at)
- `idx_asks_fingerprint_open` UNIQUE ON `asks`(fingerprint)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE asks (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    question               TEXT NOT NULL,
    context                TEXT,
    fingerprint            TEXT NOT NULL,
    status                 TEXT NOT NULL DEFAULT 'open'
                           CHECK (status IN ('open','answered','promoted','dismissed','withdrawn')),

    answer_body            TEXT,
    answered_at            TIMESTAMP NULL,
    answered_session_id    TEXT,

    triage                 TEXT
                           CHECK (triage IS NULL OR triage IN ('promote','dismiss')),
    triaged_at             TIMESTAMP NULL,
    triaged_session_id     TEXT,
    triage_reason          TEXT,
    promoted_decision_id   INTEGER,

    withdrawn_at           TIMESTAMP NULL,
    withdrawn_session_id   TEXT,
    withdraw_reason        TEXT,

    occurrence_count       INTEGER NOT NULL DEFAULT 1,
    first_seen_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen_at           TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    first_seen_session_id  TEXT,
    last_seen_session_id   TEXT, kind TEXT NOT NULL DEFAULT 'ask'
    CHECK (kind IN ('ask', 'meta')), choices TEXT, notify_wanted INTEGER NOT NULL DEFAULT 1
  CHECK (notify_wanted IN (0, 1)), origin TEXT NOT NULL DEFAULT 'inbox'
  CHECK (origin IN ('inbox', 'inline')), recommended TEXT, chosen TEXT, decided_by TEXT
  CHECK (decided_by IS NULL OR decided_by IN ('human', 'claude')), withdraw_kind TEXT CHECK (withdraw_kind IN ('obsolete')), withdrawn_blocks TEXT, reopened_at TIMESTAMP NULL, reopened_session_id TEXT, reopened_from TEXT, ask_type TEXT CHECK (ask_type IS NULL OR ask_type IN (
  'merge', 'cleanup', 'proceed', 'naming', 'design_detail', 'design_core', 'taste', 'outside', 'fact')), risks TEXT, answer_signal TEXT CHECK (answer_signal IS NULL OR answer_signal IN (
  'entrusted', 'as_recommended', 'already_done', 'needless', 'overrode')), signal_at TIMESTAMP, settled_by_line INTEGER NOT NULL DEFAULT 0 CHECK (settled_by_line IN (0, 1)), due_on TEXT,

    CHECK (
        (status IN ('open','withdrawn'))
        OR (answer_body IS NOT NULL AND answered_at IS NOT NULL)
    ),
    CHECK (
        (triage IS NULL) OR (answered_at IS NOT NULL)
    ),
    CHECK (
        (status = 'promoted' AND promoted_decision_id IS NOT NULL)
        OR (status <> 'promoted' AND promoted_decision_id IS NULL)
    ),
    CHECK (
        (status = 'withdrawn' AND withdrawn_at IS NOT NULL)
        OR (status <> 'withdrawn' AND withdrawn_at IS NULL)
    ),

    FOREIGN KEY (promoted_decision_id) REFERENCES decisions(id)
)
```

</details>

### auto_closes

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| activity_id | INTEGER | NO | — | — |
| kind | TEXT | NO | — | — |
| status | TEXT | NO | — | — |
| idle_days | INTEGER | YES | — | — |
| closed_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| reopened_at | TIMESTAMP | YES | — | — |

インデックス:
- `idx_auto_closes_activity` ON `auto_closes`(activity_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE auto_closes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL CHECK (kind IN ('oneoff', 'stale', 'project', 'unknown')),
    status      TEXT NOT NULL,
    idle_days   INTEGER,
    closed_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    reopened_at TIMESTAMP
)
```

</details>

### auto_convert_event_log

VIEW。定義SQL:

```sql
CREATE VIEW auto_convert_event_log AS
SELECT *
FROM citation_event_log
WHERE source IN ('write_auto_convert', 'bulk_migration')
```

### board_questions

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| log_id | INTEGER | NO | — | PK |
| asked_to | TEXT | NO | — | — |
| session_id | TEXT | YES | — | — |
| activity_id | INTEGER | YES | — | — |
| closed_at | TIMESTAMP | YES | — | — |
| closed_by_type | TEXT | YES | — | — |
| closed_by_id | INTEGER | YES | — | — |
| closed_session_id | TEXT | YES | — | — |
| reply_by | TIMESTAMP | YES | — | — |
| reply_by_told_at | TIMESTAMP | YES | — | — |
| routed_activity_id | INTEGER | YES | — | — |
| routed_match | TEXT | YES | — | — |
| routed_at | TIMESTAMP | YES | — | — |
| request_delivered_at | TIMESTAMP | YES | — | — |
| request_delivered_session_id | TEXT | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE board_questions (
    log_id INTEGER PRIMARY KEY REFERENCES discussion_logs(id) ON DELETE CASCADE,
    asked_to TEXT NOT NULL,
    session_id TEXT,
    activity_id INTEGER REFERENCES activities(id) ON DELETE SET NULL,
    closed_at TIMESTAMP,
    closed_by_type TEXT CHECK (closed_by_type IN ('log', 'decision')),
    closed_by_id INTEGER,
    closed_session_id TEXT, reply_by TIMESTAMP, reply_by_told_at TIMESTAMP, routed_activity_id INTEGER REFERENCES activities(id) ON DELETE SET NULL, routed_match TEXT, routed_at TIMESTAMP, request_delivered_at TIMESTAMP, request_delivered_session_id TEXT,
    CHECK ((closed_at IS NULL) = (closed_by_type IS NULL)),
    CHECK ((closed_at IS NULL) = (closed_by_id IS NULL))
)
```

</details>

### board_replies

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| log_id | INTEGER | NO | — | PK |
| question_log_id | INTEGER | NO | — | — |
| session_id | TEXT | YES | — | — |
| delivered_at | TIMESTAMP | YES | — | — |
| delivered_session_id | TEXT | YES | — | — |

インデックス:
- `idx_board_replies_undelivered` ON `board_replies`(question_log_id)
- `idx_board_replies_question` ON `board_replies`(question_log_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE board_replies (
    log_id INTEGER PRIMARY KEY REFERENCES discussion_logs(id) ON DELETE CASCADE,
    question_log_id INTEGER NOT NULL REFERENCES board_questions(log_id) ON DELETE CASCADE
, session_id TEXT, delivered_at TIMESTAMP, delivered_session_id TEXT)
```

</details>

### citation_event_log

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| occurred_at | TEXT | NO | `datetime('now')` | — |
| source | TEXT | NO | — | — |
| tool_name | TEXT | YES | — | — |
| target_entity_type | TEXT | YES | — | — |
| target_entity_id | INTEGER | YES | — | — |
| target_field | TEXT | YES | — | — |
| before_text | TEXT | NO | — | — |
| after_text | TEXT | NO | — | — |
| verified_at | TEXT | YES | — | — |
| verification_result | TEXT | YES | — | — |
| extra_json | TEXT | YES | — | — |

インデックス:
- `idx_citation_event_log_occurred_at` ON `citation_event_log`(occurred_at)
- `idx_citation_event_log_source` ON `citation_event_log`(source)
- `idx_citation_event_log_target` ON `citation_event_log`(target_entity_type, target_entity_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE citation_event_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL DEFAULT (datetime('now')),
    source TEXT NOT NULL CHECK (source IN (
        'write_auto_convert',
        'bulk_migration',
        'transcript_post_tool_use',
        'transcript_session_start_backfill',
        'external_doc_sanitize'
    )),
    tool_name TEXT,
    target_entity_type TEXT CHECK (target_entity_type IS NULL OR target_entity_type IN (
        'decision', 'activity', 'log', 'material', 'topic'
    )),
    target_entity_id INTEGER,
    target_field TEXT,
    before_text TEXT NOT NULL,
    after_text TEXT NOT NULL,
    verified_at TEXT,
    verification_result TEXT CHECK (verification_result IS NULL OR verification_result IN (
        'exists', 'dangling', 'skip'
    )),
    extra_json TEXT
)
```

</details>

### citation_event_log_by_entity

VIEW。定義SQL:

```sql
CREATE VIEW citation_event_log_by_entity AS
SELECT
    target_entity_type,
    target_entity_id,
    COUNT(*) AS event_count,
    MAX(occurred_at) AS last_occurred_at
FROM citation_event_log
WHERE target_entity_type IS NOT NULL
  AND target_entity_id IS NOT NULL
GROUP BY target_entity_type, target_entity_id
```

### citations

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| owner_type | TEXT | NO | — | — |
| owner_id | INTEGER | NO | — | — |
| target_type | TEXT | NO | — | — |
| target_id | INTEGER | NO | — | — |
| occurrence | INTEGER | NO | — | — |
| created_at | TEXT | YES | `datetime('now')` | — |

インデックス:
- `idx_citations_owner` ON `citations`(owner_type, owner_id)
- `idx_citations_target` ON `citations`(target_type, target_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE citations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_type TEXT NOT NULL CHECK(owner_type IN ('material', 'decision', 'log', 'activity', 'topic')),
    owner_id INTEGER NOT NULL,
    target_type TEXT NOT NULL CHECK(target_type IN ('material', 'decision', 'log', 'activity', 'topic')),
    target_id INTEGER NOT NULL,
    occurrence INTEGER NOT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE(owner_type, owner_id, occurrence)
)
```

</details>

### close_answers

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| activity_id | INTEGER | YES | — | — |
| session_id | TEXT | YES | — | — |
| outcome | TEXT | NO | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE close_answers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    activity_id INTEGER REFERENCES activities(id) ON DELETE SET NULL,
    session_id TEXT,
    outcome TEXT NOT NULL CHECK (outcome IN ('answered', 'none', 'refused')),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### conflict_pairs

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| earlier_decision_id | INTEGER | NO | — | — |
| later_decision_id | INTEGER | NO | — | — |
| earlier_activity_id | INTEGER | YES | — | — |
| later_activity_id | INTEGER | YES | — | — |
| ask_id | INTEGER | YES | — | — |
| aligned_at | TIMESTAMP | YES | — | — |
| notice_verdict | TEXT | YES | — | — |
| notice_reason | TEXT | YES | — | — |
| notice_at | TIMESTAMP | YES | — | — |
| notice_delivered_at | TIMESTAMP | YES | — | — |
| notice_session_id | TEXT | YES | — | — |
| turn_ended_at | TIMESTAMP | YES | — | — |
| nudged_at | TIMESTAMP | YES | — | — |
| nudged_session_id | TEXT | YES | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_conflict_pairs_ask` ON `conflict_pairs`(ask_id)
- `idx_conflict_pairs_later_activity` ON `conflict_pairs`(later_activity_id)
- `idx_conflict_pairs_earlier_activity` ON `conflict_pairs`(earlier_activity_id)
- `idx_conflict_pairs_later` ON `conflict_pairs`(later_decision_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE conflict_pairs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    earlier_decision_id INTEGER NOT NULL REFERENCES decisions(id),
    later_decision_id   INTEGER NOT NULL REFERENCES decisions(id),
    earlier_activity_id INTEGER REFERENCES activities(id) ON DELETE SET NULL,
    later_activity_id   INTEGER REFERENCES activities(id) ON DELETE SET NULL,
    ask_id              INTEGER REFERENCES asks(id) ON DELETE SET NULL,
    aligned_at          TIMESTAMP,
    notice_verdict      TEXT CHECK (notice_verdict IS NULL OR notice_verdict IN ('conflict', 'supersede')),
    notice_reason       TEXT,
    notice_at           TIMESTAMP,
    notice_delivered_at TIMESTAMP,
    notice_session_id   TEXT,
    turn_ended_at       TIMESTAMP,
    nudged_at           TIMESTAMP,
    nudged_session_id   TEXT,
    created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (earlier_decision_id, later_decision_id),
    CHECK (earlier_decision_id < later_decision_id)
)
```

</details>

### conflict_rechecks

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| decision_id | INTEGER | NO | — | PK |
| cause | TEXT | NO | — | — |
| writer_session_id | TEXT | YES | — | — |
| human_voice | INTEGER | NO | — | — |
| tries | INTEGER | NO | `0` | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE conflict_rechecks (
    decision_id       INTEGER PRIMARY KEY REFERENCES decisions(id) ON DELETE CASCADE,
    cause             TEXT NOT NULL CHECK (cause IN ('unsearched', 'cut')),
    writer_session_id TEXT,
    human_voice       INTEGER NOT NULL CHECK (human_voice IN (0, 1)),
    tries             INTEGER NOT NULL DEFAULT 0,
    created_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### conflict_replies

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| pair_id | INTEGER | NO | — | PK |
| warning_id | INTEGER | NO | — | PK |
| decision_id | INTEGER | NO | — | — |
| activity_id | INTEGER | YES | — | — |
| session_id | TEXT | YES | — | — |
| verdict | TEXT | NO | — | — |
| reason | TEXT | NO | — | — |
| linked | INTEGER | NO | `0` | — |
| replied_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_conflict_replies_session` ON `conflict_replies`(session_id)
- `idx_conflict_replies_warning` ON `conflict_replies`(warning_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE conflict_replies (
    pair_id     INTEGER NOT NULL REFERENCES conflict_pairs(id) ON DELETE CASCADE,
    warning_id  INTEGER NOT NULL REFERENCES warnings(id) ON DELETE CASCADE,
    decision_id INTEGER NOT NULL REFERENCES decisions(id),
    activity_id INTEGER REFERENCES activities(id) ON DELETE SET NULL,
    session_id  TEXT,
    verdict     TEXT NOT NULL,
    reason      TEXT NOT NULL,
    linked      INTEGER NOT NULL DEFAULT 0 CHECK (linked IN (0, 1)),
    replied_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (pair_id, warning_id)
)
```

</details>

### decision_destabilization_resolutions

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| source_id | INTEGER | NO | — | PK |
| target_id | INTEGER | NO | — | PK |
| resolution | TEXT | NO | — | — |
| revised_to_decision_id | INTEGER | YES | — | — |
| note | TEXT | NO | `''` | — |
| resolved_at | TEXT | NO | `datetime('now')` | — |

インデックス:
- `idx_destab_resolutions_target` ON `decision_destabilization_resolutions`(target_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE decision_destabilization_resolutions (
    source_id INTEGER NOT NULL REFERENCES decisions(id) ON DELETE CASCADE,
    target_id INTEGER NOT NULL REFERENCES decisions(id) ON DELETE CASCADE,
    resolution TEXT NOT NULL
        CHECK (resolution IN ('reaffirmed', 'revised', 'retracted')),
    revised_to_decision_id INTEGER NULL REFERENCES decisions(id) ON DELETE SET NULL,
    note TEXT NOT NULL DEFAULT '',
    resolved_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (source_id, target_id)
)
```

</details>

### decision_scopes

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| decision_id | INTEGER | NO | — | PK |
| scope | TEXT | NO | — | — |
| activity_id | INTEGER | YES | `NULL` | — |
| repo | TEXT | YES | `NULL` | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_decision_scopes_repo` ON `decision_scopes`(decision_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE decision_scopes (
    decision_id INTEGER PRIMARY KEY REFERENCES decisions (id) ON DELETE CASCADE,
    scope TEXT NOT NULL CHECK (scope IN ('activity', 'repo', 'all')),
    activity_id INTEGER DEFAULT NULL,
    repo TEXT DEFAULT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((scope = 'repo') = (repo IS NOT NULL)),
    CHECK (scope = 'activity' OR activity_id IS NULL)
)
```

</details>

### decision_supersedes

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| source_id | INTEGER | NO | — | PK |
| target_id | INTEGER | NO | — | PK |
| kind | TEXT | NO | `'replaces'` | PK |
| created_at | TEXT | YES | `datetime('now')` | — |

インデックス:
- `idx_decision_supersedes_target` ON `decision_supersedes`(target_id, kind)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE decision_supersedes (
    source_id INTEGER NOT NULL REFERENCES decisions(id) ON DELETE CASCADE,
    target_id INTEGER NOT NULL REFERENCES decisions(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'replaces'
        CHECK (kind IN ('replaces', 'destabilizes')),
    created_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (source_id, target_id, kind),
    CHECK (source_id != target_id)
)
```

</details>

### decision_tags

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| decision_id | INTEGER | NO | — | PK |
| tag_id | INTEGER | NO | — | PK |

インデックス:
- `idx_decision_tags_tag` ON `decision_tags`(tag_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE decision_tags (
  decision_id INTEGER NOT NULL REFERENCES decisions(id) ON DELETE CASCADE,
  tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
  PRIMARY KEY (decision_id, tag_id)
)
```

</details>

### decisions

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| decision | TEXT | NO | — | — |
| reason | TEXT | NO | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| retracted_at | TIMESTAMP | YES | — | — |
| title | TEXT | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  -- topic_id は 0047 で物理削除予定。当面は NULL 許容で残置 (旧 INSERT パスの後方互換ではなく、
  -- migration 適用直後の中間状態で SELECT 互換性を維持するための残置)
  decision TEXT NOT NULL,
  reason TEXT NOT NULL,
  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  retracted_at TIMESTAMP NULL,
  title TEXT
)
```

</details>

### destination_telemetry

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| caller_session_id | TEXT | YES | — | — |
| trigger_tool | TEXT | NO | — | — |
| path | TEXT | NO | — | — |
| candidate_count | INTEGER | NO | — | — |
| reason | TEXT | NO | — | — |
| timestamp | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_destination_telemetry_timestamp` ON `destination_telemetry`(timestamp)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE destination_telemetry (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    caller_session_id  TEXT,
    trigger_tool       TEXT NOT NULL,
    path               TEXT NOT NULL,
    candidate_count    INTEGER NOT NULL,
    reason             TEXT NOT NULL,
    timestamp          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### discussion_logs

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| content | TEXT | NO | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| title | TEXT | NO | `''` | — |
| retracted_at | TIMESTAMP | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE discussion_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  content TEXT NOT NULL,
  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  title TEXT NOT NULL DEFAULT '',
  retracted_at TIMESTAMP NULL
)
```

</details>

### discussion_topics

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| title | VARCHAR(255) | NO | — | — |
| description | TEXT | NO | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE discussion_topics (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title VARCHAR(255) NOT NULL,
  description TEXT NOT NULL,
  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### feedback_bootstrap_seen

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| session_id | TEXT | NO | — | PK |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE feedback_bootstrap_seen (
    session_id  TEXT PRIMARY KEY,
    created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### feedback_entries

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| name | TEXT | NO | — | — |
| body | TEXT | NO | — | — |
| ref | TEXT | YES | — | — |
| strength | TEXT | NO | — | — |
| timing | TEXT | NO | — | — |
| condition_json | TEXT | NO | — | — |
| delivered_count | INTEGER | NO | `0` | — |
| overridden_count | INTEGER | NO | `0` | — |
| deleted_at | TIMESTAMP | YES | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| updated_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| last_delivered_at | TIMESTAMP | YES | — | — |
| delivered_human | INTEGER | NO | `0` | — |
| delivered_automatic | INTEGER | NO | `0` | — |
| outcome_stopped | INTEGER | NO | `0` | — |
| outcome_fixed | INTEGER | NO | `0` | — |
| outcome_unchanged | INTEGER | NO | `0` | — |
| reviewed_delivered | INTEGER | NO | `0` | — |
| reviewed_overridden | INTEGER | NO | `0` | — |
| attached_count | INTEGER | NO | `0` | — |
| last_attached_at | TIMESTAMP | YES | — | — |
| examples_json | TEXT | YES | `NULL` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "feedback_entries" (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL UNIQUE
                      CHECK (LENGTH(name) > 0 AND name NOT GLOB '*[^a-z0-9-]*'),
    body              TEXT NOT NULL CHECK (LENGTH(body) <= 100 AND LENGTH(TRIM(body)) > 0),
    ref               TEXT CHECK (ref IS NULL OR LENGTH(ref) <= 500),
    strength          TEXT NOT NULL CHECK (strength IN ('notify', 'block')),
    timing            TEXT NOT NULL CHECK (timing IN ('utterance', 'tool_fail', 'pre_tool', 'output')),
    -- {"tool": str|null, "all": [{"field","op","value"}, ...]}（all は0〜3要素）。
    -- 実行時の評価規則は src/services/feedback_rules.py 参照
    condition_json    TEXT NOT NULL,
    delivered_count   INTEGER NOT NULL DEFAULT 0,
    overridden_count  INTEGER NOT NULL DEFAULT 0,
    deleted_at        TIMESTAMP,
    created_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, last_delivered_at TIMESTAMP, delivered_human INTEGER NOT NULL DEFAULT 0, delivered_automatic INTEGER NOT NULL DEFAULT 0, outcome_stopped INTEGER NOT NULL DEFAULT 0, outcome_fixed INTEGER NOT NULL DEFAULT 0, outcome_unchanged INTEGER NOT NULL DEFAULT 0, reviewed_delivered INTEGER NOT NULL DEFAULT 0, reviewed_overridden INTEGER NOT NULL DEFAULT 0, attached_count INTEGER NOT NULL DEFAULT 0, last_attached_at TIMESTAMP, examples_json TEXT DEFAULT NULL,
    -- strength='block' は実行直前ブロック以外に配達経路を持たないため、
    -- timing='pre_tool' と常に対応させる（0079と同じ）
    CHECK ((strength = 'block') = (timing = 'pre_tool'))
)
```

</details>

### feedback_holds

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| session_id | TEXT | NO | — | PK |
| entry_id | INTEGER | NO | — | PK |
| fingerprint | TEXT | NO | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE feedback_holds (
    session_id   TEXT NOT NULL,
    entry_id     INTEGER NOT NULL REFERENCES feedback_entries(id),
    fingerprint  TEXT NOT NULL,  -- sha256(キー順ソートJSON化したtool_input)
    created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (session_id, entry_id)
)
```

</details>

### feedback_notes

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| entry_id | INTEGER | NO | — | — |
| kind | TEXT | NO | — | — |
| body | TEXT | NO | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_feedback_notes_entry` ON `feedback_notes`(entry_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE feedback_notes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id    INTEGER NOT NULL REFERENCES feedback_entries(id),
    kind        TEXT NOT NULL CHECK (kind IN ('stumble', 'note')),
    body        TEXT NOT NULL CHECK (LENGTH(body) <= 500 AND LENGTH(TRIM(body)) > 0),
    created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### feedback_outcome_waits

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| session_id | TEXT | NO | — | PK |
| entry_id | INTEGER | NO | — | PK |
| fingerprint | TEXT | NO | — | — |
| target | TEXT | NO | — | — |
| later_calls | INTEGER | NO | `0` | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE feedback_outcome_waits (
    session_id    TEXT NOT NULL,
    entry_id      INTEGER NOT NULL REFERENCES feedback_entries(id),
    fingerprint   TEXT NOT NULL,
    target        TEXT NOT NULL,
    later_calls   INTEGER NOT NULL DEFAULT 0,
    created_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (session_id, entry_id)
)
```

</details>

### feedback_output_cooldowns

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| session_id | TEXT | NO | — | PK |
| entry_id | INTEGER | NO | — | PK |
| last_turn_seq | INTEGER | NO | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE feedback_output_cooldowns (
    session_id     TEXT NOT NULL,
    entry_id       INTEGER NOT NULL REFERENCES feedback_entries(id),
    last_turn_seq  INTEGER NOT NULL,
    PRIMARY KEY (session_id, entry_id)
)
```

</details>

### feedback_output_cursor

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| session_id | TEXT | NO | — | PK |
| byte_offset | INTEGER | NO | `0` | — |
| turn_seq | INTEGER | NO | `0` | — |
| updated_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE feedback_output_cursor (
    session_id   TEXT PRIMARY KEY,
    byte_offset  INTEGER NOT NULL DEFAULT 0,
    turn_seq     INTEGER NOT NULL DEFAULT 0,
    updated_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### feedback_switch

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| mode | TEXT | NO | `'on'` | — |
| updated_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE feedback_switch (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    mode        TEXT NOT NULL DEFAULT 'on' CHECK (mode IN ('off', 'on')),
    updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### feedback_turn_marks

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| session_id | TEXT | NO | — | PK |
| prompt_id | TEXT | NO | `''` | PK |
| entry_id | INTEGER | NO | — | PK |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE feedback_turn_marks (
    session_id  TEXT NOT NULL,
    prompt_id   TEXT NOT NULL DEFAULT '',
    entry_id    INTEGER NOT NULL REFERENCES feedback_entries(id),
    created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (session_id, prompt_id, entry_id)
)
```

</details>

### feedback_vec

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| rowid | — | YES | — | — |
| embedding | — | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE VIRTUAL TABLE feedback_vec USING vec0(
  embedding float[384] distance_metric=cosine
)
```

</details>

### feedback_vec_chunks

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| chunk_id | INTEGER | NO | — | PK |
| size | INTEGER | NO | — | — |
| validity | BLOB | NO | — | — |
| rowids | BLOB | NO | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "feedback_vec_chunks"(chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,size INTEGER NOT NULL,validity BLOB NOT NULL,rowids BLOB NOT NULL)
```

</details>

### feedback_vec_info

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| key | TEXT | NO | — | PK |
| value | ANY | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "feedback_vec_info" (key text primary key, value any)
```

</details>

### feedback_vec_rowids

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| rowid | INTEGER | NO | — | PK |
| id | — | YES | — | — |
| chunk_id | INTEGER | YES | — | — |
| chunk_offset | INTEGER | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "feedback_vec_rowids"(rowid INTEGER PRIMARY KEY AUTOINCREMENT,id,chunk_id INTEGER,chunk_offset INTEGER)
```

</details>

### feedback_vec_vector_chunks00

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| rowid | — | NO | — | PK |
| vectors | BLOB | NO | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "feedback_vec_vector_chunks00"(rowid PRIMARY KEY,vectors BLOB NOT NULL)
```

</details>

### fetch_telemetry

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| tool | TEXT | NO | — | — |
| items_json | TEXT | NO | — | — |
| caller_session_id | TEXT | YES | — | — |
| timestamp | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_fetch_telemetry_timestamp` ON `fetch_telemetry`(timestamp)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE fetch_telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tool TEXT NOT NULL,
    items_json TEXT NOT NULL,
    caller_session_id TEXT,
    timestamp TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### fix_checks

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| name | TEXT | NO | — | PK |
| version | TEXT | NO | — | — |
| first_seen_at | TIMESTAMP | NO | — | — |
| status | TEXT | NO | `'open'` | — |
| notify_at | TIMESTAMP | NO | — | — |
| note | TEXT | YES | — | — |
| checked_at | TIMESTAMP | YES | — | — |
| checked_by | TEXT | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE fix_checks (
    name TEXT PRIMARY KEY,
    version TEXT NOT NULL,
    first_seen_at TIMESTAMP NOT NULL,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'worked', 'not_working', 'not_applicable', 'baseline')),
    notify_at TIMESTAMP NOT NULL,
    note TEXT,
    checked_at TIMESTAMP,
    checked_by TEXT
)
```

</details>

### goal_activities

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| activity_id | INTEGER | NO | — | PK |
| goal_id | INTEGER | YES | — | — |
| waiver_reason | TEXT | YES | — | — |
| added_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_goal_activities_goal` ON `goal_activities`(goal_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE goal_activities (
    activity_id    INTEGER NOT NULL PRIMARY KEY REFERENCES activities(id) ON DELETE CASCADE,
    goal_id        INTEGER REFERENCES goals(id) ON DELETE CASCADE,
    waiver_reason  TEXT,
    added_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((goal_id IS NULL) <> (waiver_reason IS NULL)),
    CHECK (waiver_reason IS NULL OR LENGTH(TRIM(waiver_reason)) > 0)
) WITHOUT ROWID
```

</details>

### goal_conditions

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| goal_id | INTEGER | NO | — | — |
| statement | TEXT | NO | — | — |
| actor | TEXT | NO | — | — |
| state | TEXT | NO | `'open'` | — |
| note | TEXT | YES | — | — |
| last_satisfied_at | TIMESTAMP | YES | — | — |
| bound_type | TEXT | YES | — | — |
| bound_id | INTEGER | YES | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| updated_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| checked_at | TIMESTAMP | YES | — | — |
| checked_by | TEXT | YES | — | — |
| check_target | TEXT | YES | `NULL` | — |
| check_done | TEXT | YES | `NULL` | — |
| check_seen | TEXT | YES | `NULL` | — |
| check_passed_at | TIMESTAMP | YES | `NULL` | — |

インデックス:
- `idx_goal_conditions_goal` ON `goal_conditions`(goal_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "goal_conditions" (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_id           INTEGER NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
    statement         TEXT NOT NULL CHECK (LENGTH(TRIM(statement)) > 0),
    actor             TEXT NOT NULL CHECK (actor IN ('claude', 'human', 'external')),
    state             TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'satisfied', 'waived')),
    note              TEXT,
    last_satisfied_at TIMESTAMP,
    bound_type        TEXT CHECK (bound_type IS NULL OR bound_type IN ('activity', 'decision', 'ask', 'log', 'material')),
    bound_id          INTEGER,
    created_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    checked_at        TIMESTAMP,
    checked_by        TEXT CHECK (checked_by IS NULL OR checked_by IN ('claude', 'human')), check_target TEXT DEFAULT NULL, check_done TEXT DEFAULT NULL, check_seen TEXT DEFAULT NULL, check_passed_at TIMESTAMP DEFAULT NULL,
    CHECK (state <> 'satisfied' OR last_satisfied_at IS NOT NULL),
    CHECK (state <> 'waived' OR LENGTH(TRIM(COALESCE(note, ''))) > 0),
    CHECK ((bound_type IS NULL) = (bound_id IS NULL))
)
```

</details>

### goals

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| handle | TEXT | NO | — | — |
| statement | TEXT | NO | — | — |
| closed | INTEGER | NO | `0` | — |
| verdict | TEXT | YES | — | — |
| judged_by | TEXT | YES | — | — |
| judged_at | TIMESTAMP | YES | — | — |
| judge_note | TEXT | YES | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE goals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    handle      TEXT NOT NULL UNIQUE
                CHECK (LENGTH(handle) > 0 AND handle NOT GLOB '*[^a-z0-9-]*'),
    statement   TEXT NOT NULL CHECK (LENGTH(TRIM(statement)) > 0),
    closed      INTEGER NOT NULL DEFAULT 0 CHECK (closed IN (0, 1)),
    verdict     TEXT CHECK (verdict IS NULL OR verdict IN ('achieved', 'failed')),
    judged_by   TEXT CHECK (judged_by IS NULL OR judged_by IN ('session', 'human')),
    judged_at   TIMESTAMP,
    judge_note  TEXT,
    created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((verdict IS NULL) = (judged_at IS NULL) AND (verdict IS NULL) = (judged_by IS NULL)),
    CHECK (verdict IS NULL OR verdict <> 'failed' OR LENGTH(TRIM(COALESCE(judge_note, ''))) > 0),
    CHECK (closed = 0 OR verdict IS NOT NULL)
)
```

</details>

### habits

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| content | TEXT | NO | — | — |
| active | INTEGER | NO | `1` | — |
| created_at | TEXT | YES | `datetime('now')` | — |
| description | TEXT | NO | `''` | — |
| trigger_mode | TEXT | NO | `'always'` | — |
| importance_score | REAL | NO | `1.0` | — |
| last_recalled_at | TIMESTAMP | YES | — | — |
| status | TEXT | NO | `'active'` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "habits" (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT DEFAULT (datetime('now')),
    description TEXT NOT NULL DEFAULT '',
    trigger_mode TEXT NOT NULL DEFAULT 'always' CHECK(trigger_mode IN ('always', 'intelligently')),
    importance_score REAL NOT NULL DEFAULT 1.0 CHECK(importance_score IN (1, 2, 3)),
    last_recalled_at TIMESTAMP NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'archived'))
)
```

</details>

### hint_cooldowns

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| tag_id | INTEGER | NO | — | PK |
| marker | TEXT | NO | — | PK |
| until_date | TEXT | NO | — | — |
| updated_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE hint_cooldowns (
    tag_id      INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    marker      TEXT NOT NULL,
    until_date  TEXT NOT NULL,
    updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tag_id, marker)
)
```

</details>

### human_word_links

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| word_id | INTEGER | YES | `NULL` | — |
| owner_type | TEXT | NO | — | — |
| owner_id | INTEGER | NO | — | — |
| quote | TEXT | NO | — | — |
| state | TEXT | NO | — | — |
| bulk | INTEGER | NO | `0` | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_human_word_links_word` ON `human_word_links`(word_id)
- `idx_human_word_links_owner` ON `human_word_links`(owner_type, owner_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE human_word_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    word_id INTEGER DEFAULT NULL REFERENCES human_words (id) ON DELETE SET NULL,
    owner_type TEXT NOT NULL CHECK (owner_type IN ('decision', 'subject_fact')),
    owner_id INTEGER NOT NULL,
    quote TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('verified', 'not_found', 'unverified')),
    bulk INTEGER NOT NULL DEFAULT 0 CHECK (bulk IN (0, 1)),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### human_words

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| cli_session_id | TEXT | NO | — | — |
| activity_id | INTEGER | YES | `NULL` | — |
| cwd | TEXT | YES | `NULL` | — |
| said_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| body | TEXT | NO | — | — |
| asked | TEXT | YES | `NULL` | — |
| has_fact | INTEGER | NO | `0` | — |
| nudged_at | TIMESTAMP | YES | `NULL` | — |
| shown_count | INTEGER | NO | `0` | — |
| settled_at | TIMESTAMP | YES | `NULL` | — |

インデックス:
- `idx_human_words_open` ON `human_words`(said_at)
- `idx_human_words_session` ON `human_words`(cli_session_id, id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE human_words (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cli_session_id TEXT NOT NULL,
    activity_id INTEGER DEFAULT NULL,
    cwd TEXT DEFAULT NULL,
    said_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    body TEXT NOT NULL,
    asked TEXT DEFAULT NULL,
    has_fact INTEGER NOT NULL DEFAULT 0 CHECK (has_fact IN (0, 1)),
    nudged_at TIMESTAMP DEFAULT NULL,
    shown_count INTEGER NOT NULL DEFAULT 0,
    settled_at TIMESTAMP DEFAULT NULL
)
```

</details>

### import_provenance

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| entity_type | TEXT | NO | — | PK |
| entity_id | INTEGER | NO | — | PK |
| origin_instance | TEXT | NO | — | — |
| origin_id | INTEGER | NO | — | — |
| content_hash | TEXT | NO | — | — |
| origin_created_at | TEXT | YES | — | — |
| bundle_id | TEXT | NO | — | — |
| imported_at | TEXT | NO | `datetime('now')` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE import_provenance (
    entity_type         TEXT NOT NULL CHECK (entity_type IN ('topic', 'activity', 'material', 'decision', 'log')),
    entity_id           INTEGER NOT NULL,
    origin_instance     TEXT NOT NULL,
    origin_id           INTEGER NOT NULL,
    content_hash        TEXT NOT NULL,
    origin_created_at   TEXT,
    bundle_id           TEXT NOT NULL,
    imported_at         TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (entity_type, entity_id),
    UNIQUE (origin_instance, entity_type, origin_id)
)
```

</details>

### injection_telemetry

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| caller_session_id | TEXT | YES | — | — |
| trigger_tool | TEXT | NO | — | — |
| source_type | TEXT | NO | — | — |
| source_id | INTEGER | NO | — | — |
| attached_type | TEXT | NO | — | — |
| attached_id | INTEGER | NO | — | — |
| rank | INTEGER | NO | — | — |
| similarity | REAL | YES | — | — |
| diagnostics_json | TEXT | YES | — | — |
| timestamp | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_injection_telemetry_attached` ON `injection_telemetry`(attached_type, attached_id)
- `idx_injection_telemetry_session_ts` ON `injection_telemetry`(caller_session_id, timestamp)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE injection_telemetry (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    caller_session_id  TEXT,
    trigger_tool       TEXT NOT NULL,
    source_type        TEXT NOT NULL,
    source_id          INTEGER NOT NULL,
    attached_type      TEXT NOT NULL,
    attached_id        INTEGER NOT NULL,
    rank               INTEGER NOT NULL,
    similarity         REAL,
    diagnostics_json   TEXT,
    timestamp          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### instance_meta

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| instance_id | TEXT | NO | — | — |
| created_at | TEXT | NO | `datetime('now')` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE instance_meta (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    instance_id TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
)
```

</details>

### log_tags

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| log_id | INTEGER | NO | — | PK |
| tag_id | INTEGER | NO | — | PK |

インデックス:
- `idx_log_tags_tag` ON `log_tags`(tag_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE log_tags (
  log_id INTEGER NOT NULL REFERENCES discussion_logs(id) ON DELETE CASCADE,
  tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
  PRIMARY KEY (log_id, tag_id)
)
```

</details>

### lost_asks

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| kind | TEXT | NO | — | — |
| session_id | TEXT | YES | — | — |
| activity_ids | TEXT | NO | `'[]'` | — |
| question | TEXT | NO | — | — |
| fingerprint | TEXT | NO | — | — |
| payload | TEXT | YES | — | — |
| refusal | TEXT | YES | — | — |
| retry_at | TIMESTAMP | YES | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| shown_at | TIMESTAMP | YES | — | — |
| shown_session_id | TEXT | YES | — | — |
| shown_count | INTEGER | NO | `0` | — |
| settled_at | TIMESTAMP | YES | — | — |
| settled_how | TEXT | YES | — | — |

インデックス:
- `idx_lost_asks_created_at` ON `lost_asks`(created_at)
- `idx_lost_asks_open` UNIQUE ON `lost_asks`(kind, fingerprint)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE lost_asks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('refused', 'unasked_wait')),
    session_id TEXT,
    activity_ids TEXT NOT NULL DEFAULT '[]',
    question TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    payload TEXT,
    refusal TEXT,
    retry_at TIMESTAMP,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    shown_at TIMESTAMP,
    shown_session_id TEXT,
    shown_count INTEGER NOT NULL DEFAULT 0,
    settled_at TIMESTAMP,
    settled_how TEXT CHECK (settled_how IS NULL OR settled_how IN ('recorded', 'cleared', 'dropped', 'expired')),
    CHECK ((settled_at IS NULL) = (settled_how IS NULL))
)
```

</details>

### material_tags

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| material_id | INTEGER | NO | — | PK |
| tag_id | INTEGER | NO | — | PK |

インデックス:
- `idx_material_tags_tag` ON `material_tags`(tag_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE material_tags (
    material_id INTEGER NOT NULL REFERENCES materials(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (material_id, tag_id)
)
```

</details>

### materials

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| title | TEXT | NO | — | — |
| content | TEXT | NO | — | — |
| created_at | TEXT | NO | `strftime('%Y-%m-%d %H:%M:%S', 'now')` | — |
| source | TEXT | NO | `'unknown'` | — |
| updated_at | TIMESTAMP | YES | — | — |
| retracted_at | TIMESTAMP | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE materials (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
, source TEXT NOT NULL DEFAULT 'unknown', updated_at TIMESTAMP, retracted_at TIMESTAMP NULL)
```

</details>

### mechanism_notices

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| item | TEXT | NO | — | PK |
| shown_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE mechanism_notices (
    item      TEXT PRIMARY KEY,
    shown_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### migration_ledger

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| migration_id | TEXT | NO | — | PK |
| content_sha256 | TEXT | NO | — | — |
| applied_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE migration_ledger (
    migration_id   TEXT PRIMARY KEY,
    content_sha256 TEXT NOT NULL,
    applied_at     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### pins

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| source_type | TEXT | NO | — | PK |
| source_id | INTEGER | NO | — | PK |
| target_type | TEXT | NO | — | PK |
| target_id | INTEGER | NO | — | PK |
| created_at | TEXT | YES | `datetime('now')` | — |

インデックス:
- `idx_pins_target` ON `pins`(target_type, target_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE pins (
    source_type TEXT NOT NULL CHECK(source_type IN ('tag','activity','topic','decision','log','material')),
    source_id   INTEGER NOT NULL,
    target_type TEXT NOT NULL CHECK(target_type IN ('tag','activity','topic','decision','log','material')),
    target_id   INTEGER NOT NULL,
    created_at  TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (source_type, source_id, target_type, target_id)
)
```

</details>

### precedent_telemetry

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| context | TEXT | NO | — | — |
| parameters | TEXT | NO | — | — |
| guarantee | TEXT | NO | — | — |
| routing_json | TEXT | NO | — | — |
| decisions_total | INTEGER | NO | — | — |
| full_count | INTEGER | NO | — | — |
| timestamp | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_precedent_telemetry_timestamp` ON `precedent_telemetry`(timestamp)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE precedent_telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    context TEXT NOT NULL,
    parameters TEXT NOT NULL,
    guarantee TEXT NOT NULL,
    routing_json TEXT NOT NULL,
    decisions_total INTEGER NOT NULL,
    full_count INTEGER NOT NULL,
    timestamp TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### record_validity

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| record_type | TEXT | NO | — | PK |
| record_id | INTEGER | NO | — | PK |
| as_of | TEXT | YES | `NULL` | — |
| valid_until | TEXT | YES | `NULL` | — |
| versions | TEXT | YES | `NULL` | — |
| told_by | TEXT | YES | `NULL` | — |
| session_id | TEXT | YES | `NULL` | — |
| created_at | TEXT | NO | `strftime('%Y-%m-%d %H:%M:%S', 'now')` | — |
| updated_at | TEXT | NO | `strftime('%Y-%m-%d %H:%M:%S', 'now')` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE record_validity (
    record_type TEXT NOT NULL CHECK (record_type IN ('decision', 'log', 'material')),
    record_id   INTEGER NOT NULL,
    as_of       TEXT DEFAULT NULL,
    valid_until TEXT DEFAULT NULL,
    versions    TEXT DEFAULT NULL,
    told_by     TEXT DEFAULT NULL,
    session_id  TEXT DEFAULT NULL,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    PRIMARY KEY (record_type, record_id)
)
```

</details>

### relations

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| source_type | TEXT | NO | — | PK |
| source_id | INTEGER | NO | — | PK |
| target_type | TEXT | NO | — | PK |
| target_id | INTEGER | NO | — | PK |
| relation_type | TEXT | NO | `'related'` | — |
| created_at | TEXT | YES | `datetime('now')` | — |

インデックス:
- `idx_relations_belongs_to_src` ON `relations`(source_type, source_id, target_id)
- `idx_relations_belongs_to_tgt` ON `relations`(target_type, target_id, source_type, source_id)
- `idx_relations_target` ON `relations`(target_type, target_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE relations (
    source_type TEXT NOT NULL CHECK(source_type IN ('topic', 'activity', 'material', 'decision', 'log', 'subject')),
    source_id INTEGER NOT NULL,
    target_type TEXT NOT NULL CHECK(target_type IN ('topic', 'activity', 'material', 'decision', 'log', 'subject')),
    target_id INTEGER NOT NULL,
    -- 'related' は対称関係、'belongs_to' は子→親 (decision/log/material/activity → topic)、
    -- 'about' は記録→対象（記録がその対象について書かれている）
    relation_type TEXT NOT NULL DEFAULT 'related' CHECK(relation_type IN ('related', 'belongs_to', 'about')),
    created_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (source_type, source_id, target_type, target_id),
    CHECK (source_type < target_type OR (source_type = target_type AND source_id < target_id)),
    -- 片側が subject なら必ず 'about'、'about' なら片側が subject（subject 同士は結ばない）
    CHECK ((relation_type = 'about') = (source_type = 'subject' OR target_type = 'subject')),
    CHECK (NOT (source_type = 'subject' AND target_type = 'subject')),
    -- 'about' の相手は記録（activity/decision/log/material）に限る。型名の並びで subject は常に target になる
    CHECK (relation_type <> 'about' OR (target_type = 'subject' AND source_type IN ('activity', 'decision', 'log', 'material')))
)
```

</details>

### relations_view

VIEW。定義SQL:

```sql
CREATE VIEW relations_view AS
  SELECT source_type, source_id, target_type, target_id, relation_type, created_at
  FROM relations
  WHERE relation_type <> 'about'
  UNION ALL
  SELECT target_type, target_id, source_type, source_id, relation_type, created_at
  FROM relations
  WHERE relation_type <> 'about'
  UNION ALL
  SELECT 'activity' AS source_type, dependent_id AS source_id,
         'activity' AS target_type, dependency_id AS target_id,
         'depends_on' AS relation_type, created_at
  FROM activity_dependencies
  UNION ALL
  SELECT 'decision' AS source_type, source_id,
         'decision' AS target_type, target_id,
         CASE kind
              WHEN 'replaces' THEN 'supersedes'
              WHEN 'destabilizes' THEN 'destabilizes'
         END AS relation_type,
         created_at
  FROM decision_supersedes
```

### research_runs

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| cli_session_id | TEXT | NO | — | — |
| calls | INTEGER | NO | `1` | — |
| started_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| last_call_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| nudged_at | TIMESTAMP | YES | — | — |
| saved_at | TIMESTAMP | YES | — | — |

インデックス:
- `idx_research_runs_open` ON `research_runs`(cli_session_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE research_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cli_session_id TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 1,
    started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_call_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    nudged_at TIMESTAMP,
    saved_at TIMESTAMP
)
```

</details>

### rule_versions

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| kind | TEXT | NO | — | PK |
| name | TEXT | NO | — | PK |
| version | INTEGER | NO | — | PK |
| body | TEXT | NO | — | — |
| changed_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE rule_versions (
    kind TEXT NOT NULL CHECK (kind IN ('guide', 'habits', 'tag_notes', 'handling', 'limits')),
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    body TEXT NOT NULL,
    changed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (kind, name, version)
)
```

</details>

### sanitize_event_log

VIEW。定義SQL:

```sql
CREATE VIEW sanitize_event_log AS
SELECT *
FROM citation_event_log
WHERE source IN (
    'transcript_post_tool_use',
    'transcript_session_start_backfill',
    'external_doc_sanitize'
)
```

### search_index

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| source_type | TEXT | NO | — | — |
| source_id | INTEGER | NO | — | — |
| title | TEXT | NO | `''` | — |
| created_at | TEXT | NO | `''` | — |

インデックス:
- `idx_search_index_created_at` ON `search_index`(created_at)
- `idx_search_index_source` ON `search_index`(source_type, source_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE search_index (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_type TEXT NOT NULL,
  source_id INTEGER NOT NULL,
  title TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT '',
  UNIQUE(source_type, source_id)
)
```

</details>

### search_index_fts

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| title | — | YES | — | — |
| body | — | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE VIRTUAL TABLE search_index_fts USING fts5(
  title,
  body,
  content='',
  tokenize='trigram'
)
```

</details>

### search_index_fts_config

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| k | — | NO | — | PK |
| v | — | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE 'search_index_fts_config'(k PRIMARY KEY, v) WITHOUT ROWID
```

</details>

### search_index_fts_data

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| block | BLOB | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE 'search_index_fts_data'(id INTEGER PRIMARY KEY, block BLOB)
```

</details>

### search_index_fts_docsize

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| sz | BLOB | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE 'search_index_fts_docsize'(id INTEGER PRIMARY KEY, sz BLOB)
```

</details>

### search_index_fts_idx

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| segid | — | NO | — | PK |
| term | — | NO | — | PK |
| pgno | — | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE 'search_index_fts_idx'(segid, term, pgno, PRIMARY KEY(segid, term)) WITHOUT ROWID
```

</details>

### search_telemetry

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| query | TEXT | NO | — | — |
| parameters | TEXT | NO | — | — |
| result_count | INTEGER | NO | — | — |
| timestamp | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| results_json | TEXT | YES | — | — |
| diagnostics_json | TEXT | YES | — | — |
| caller_session_id | TEXT | YES | — | — |

インデックス:
- `idx_search_telemetry_timestamp` ON `search_telemetry`(timestamp)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE search_telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    query TEXT NOT NULL,
    parameters TEXT NOT NULL,
    result_count INTEGER NOT NULL,
    timestamp TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
, results_json TEXT, diagnostics_json TEXT, caller_session_id TEXT)
```

</details>

### server_versions

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| version | TEXT | NO | — | — |
| started_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE server_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version TEXT NOT NULL,
    started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### session_handovers

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| session_id | TEXT | NO | — | PK |
| cli_session_id | TEXT | NO | `''` | PK |
| given_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE session_handovers (
    session_id TEXT NOT NULL,
    cli_session_id TEXT NOT NULL DEFAULT '',
    given_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (session_id, cli_session_id)
)
```

</details>

### session_mark_counters

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| day | TEXT | NO | — | PK |
| harness | TEXT | NO | — | PK |
| name | TEXT | NO | — | PK |
| count | INTEGER | NO | `0` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "session_mark_counters" (
  day TEXT NOT NULL,
  harness TEXT NOT NULL,
  name TEXT NOT NULL CHECK (name IN (
    'marks_written', 'cwd_unavailable', 'cwd_read', 'header_rejected', 'write_failed',
    'matched_strong', 'matched_medium', 'notes_queued', 'notes_delivered',
    'match_failed', 'deliver_failed', 'jobs_dropped')),
  count INTEGER NOT NULL DEFAULT 0 CHECK (count >= 0),
  PRIMARY KEY (day, harness, name)
)
```

</details>

### session_marks

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| session_id | TEXT | NO | — | — |
| activity_id | INTEGER | YES | — | — |
| kind | TEXT | NO | — | — |
| fingerprint | TEXT | NO | — | — |
| label | TEXT | NO | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| updated_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_session_marks_updated` ON `session_marks`(kind, updated_at)
- `idx_session_marks_match` ON `session_marks`(kind, fingerprint)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE session_marks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  activity_id INTEGER,
  kind TEXT NOT NULL CHECK (kind IN ('repo', 'branch', 'file', 'error', 'resource')),
  fingerprint TEXT NOT NULL CHECK (length(fingerprint) BETWEEN 1 AND 600),
  label TEXT NOT NULL CHECK (length(label) BETWEEN 1 AND 300),
  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE (session_id, kind, fingerprint)
)
```

</details>

### session_notes

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| recipient_session_id | TEXT | YES | — | — |
| recipient_activity_id | INTEGER | YES | — | — |
| peer_session_id | TEXT | NO | — | — |
| peer_activity_id | INTEGER | YES | — | — |
| strength | TEXT | NO | — | — |
| kind | TEXT | NO | — | — |
| fingerprint | TEXT | NO | — | — |
| label | TEXT | NO | — | — |
| pair_key | TEXT | NO | — | — |
| urgent | INTEGER | NO | `0` | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| delivered_at | TIMESTAMP | YES | — | — |
| capped_at | TIMESTAMP | YES | — | — |

インデックス:
- `idx_session_notes_delivered` ON `session_notes`(recipient_session_id, delivered_at)
- `idx_session_notes_pending` ON `session_notes`(recipient_session_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE session_notes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  recipient_session_id TEXT,
  recipient_activity_id INTEGER,
  peer_session_id TEXT NOT NULL,
  peer_activity_id INTEGER,
  strength TEXT NOT NULL CHECK (strength IN ('strong')),
  kind TEXT NOT NULL CHECK (kind IN ('file', 'error', 'resource', 'activity')),
  fingerprint TEXT NOT NULL CHECK (length(fingerprint) BETWEEN 1 AND 600),
  label TEXT NOT NULL CHECK (length(label) BETWEEN 1 AND 300),
  pair_key TEXT NOT NULL UNIQUE,
  urgent INTEGER NOT NULL DEFAULT 0 CHECK (urgent IN (0, 1)),
  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  delivered_at TIMESTAMP,
  capped_at TIMESTAMP,
  CHECK (delivered_at IS NULL OR capped_at IS NULL)
)
```

</details>

### session_rules

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| session_id | TEXT | NO | — | PK |
| kind | TEXT | NO | — | PK |
| name | TEXT | NO | — | PK |
| version | INTEGER | NO | — | — |
| given_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_session_rules_version` ON `session_rules`(kind, name, version)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE session_rules (
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    given_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (session_id, kind, name),
    FOREIGN KEY (kind, name, version) REFERENCES rule_versions(kind, name, version)
)
```

</details>

### sessions

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| session_id | TEXT | NO | — | PK |
| id_kind | TEXT | NO | — | — |
| harness | TEXT | YES | — | — |
| host | TEXT | YES | — | — |
| cwd | TEXT | YES | — | — |
| cli_session_id | TEXT | YES | — | — |
| cli_pid | INTEGER | YES | — | — |
| cli_resolve_status | TEXT | YES | — | — |
| mode | TEXT | NO | `'interactive'` | — |
| last_heartbeat_at | TIMESTAMP | YES | — | — |
| last_tool_call_at | TIMESTAMP | YES | — | — |
| last_checkin_activity_id | INTEGER | YES | — | — |
| last_checkin_at | TIMESTAMP | YES | — | — |
| ended_at | TIMESTAMP | YES | — | — |
| ended_reason | TEXT | YES | — | — |
| last_human_prompt_at | TIMESTAMP | YES | `NULL` | — |
| last_human_prompt | TEXT | YES | `NULL` | — |
| activity_entered_at | TIMESTAMP | YES | `NULL` | — |

インデックス:
- `idx_sessions_cli_live` UNIQUE ON `sessions`(harness, cli_session_id)
- `idx_sessions_live` ON `sessions`(last_heartbeat_at)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE sessions (
  session_id TEXT PRIMARY KEY,
  id_kind TEXT NOT NULL CHECK (id_kind IN ('bridge','ephemeral')),
  harness TEXT, host TEXT, cwd TEXT,
  cli_session_id TEXT, cli_pid INTEGER,
  cli_resolve_status TEXT CHECK (cli_resolve_status IS NULL
    OR cli_resolve_status IN ('resolved','header_missing','not_found','stale')),
  mode TEXT NOT NULL DEFAULT 'interactive' CHECK (mode IN ('interactive','headless')),
  last_heartbeat_at TIMESTAMP,
  last_tool_call_at TIMESTAMP,
  last_checkin_activity_id INTEGER, last_checkin_at TIMESTAMP,
  ended_at TIMESTAMP, ended_reason TEXT CHECK (ended_reason IS NULL
    OR ended_reason IN ('unregister','ttl','superseded','stale_on_startup')), last_human_prompt_at TIMESTAMP DEFAULT NULL, last_human_prompt TEXT DEFAULT NULL, activity_entered_at TIMESTAMP DEFAULT NULL,
  CHECK ((ended_at IS NULL) = (ended_reason IS NULL))
)
```

</details>

### signal_events

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| kind | TEXT | NO | — | — |
| source | TEXT | NO | — | — |
| summary | TEXT | NO | — | — |
| detail | TEXT | YES | — | — |
| refs | TEXT | YES | — | — |
| context | TEXT | YES | — | — |
| fingerprint | TEXT | NO | — | — |
| occurrence_count | INTEGER | NO | `1` | — |
| first_seen_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| last_seen_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| session_id | TEXT | YES | — | — |
| status | TEXT | NO | `'new'` | — |
| promoted_type | TEXT | YES | — | — |
| promoted_id | INTEGER | YES | — | — |

インデックス:
- `idx_signal_kind` ON `signal_events`(kind, last_seen_at)
- `idx_signal_status` ON `signal_events`(status, last_seen_at)
- `idx_signal_fingerprint_new` UNIQUE ON `signal_events`(fingerprint)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE signal_events (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    kind             TEXT NOT NULL,
    source           TEXT NOT NULL,
    summary          TEXT NOT NULL,
    detail           TEXT,
    refs             TEXT,
    context          TEXT,
    fingerprint      TEXT NOT NULL,
    occurrence_count INTEGER NOT NULL DEFAULT 1,
    first_seen_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen_at     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    session_id       TEXT,
    status           TEXT NOT NULL DEFAULT 'new'
                     CHECK (status IN ('new', 'triaged', 'promoted', 'dismissed')),
    promoted_type    TEXT,
    promoted_id      INTEGER,
    CHECK ((promoted_type IS NULL) = (promoted_id IS NULL))
)
```

</details>

### skill_card_deliveries

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| session_id | TEXT | NO | — | — |
| card_id | INTEGER | NO | — | — |
| prompt_seq | INTEGER | NO | — | — |
| mode | TEXT | NO | — | — |
| created_at | TEXT | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_skill_card_deliveries_created` ON `skill_card_deliveries`(created_at)
- `idx_skill_card_deliveries_session` ON `skill_card_deliveries`(session_id, card_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE skill_card_deliveries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    card_id     INTEGER NOT NULL REFERENCES skill_cards(id) ON DELETE CASCADE,
    prompt_seq  INTEGER NOT NULL,
    mode        TEXT NOT NULL CHECK (mode IN ('pointer', 'inline')),
    created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### skill_card_sessions

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| session_id | TEXT | NO | — | PK |
| prompt_seq | INTEGER | NO | `0` | — |
| updated_at | TEXT | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE skill_card_sessions (
    session_id  TEXT PRIMARY KEY,
    prompt_seq  INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### skill_cards

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| name | TEXT | NO | — | — |
| material_id | INTEGER | NO | — | — |
| summary | TEXT | NO | — | — |
| kind | TEXT | NO | — | — |
| triggers_json | TEXT | NO | — | — |
| origin | TEXT | NO | — | — |
| source_path | TEXT | YES | — | — |
| archived_path | TEXT | YES | — | — |
| status | TEXT | NO | `'active'` | — |
| archived_at | TEXT | YES | — | — |
| archived_reason | TEXT | YES | — | — |
| delivered_count | INTEGER | NO | `0` | — |
| inlined_count | INTEGER | NO | `0` | — |
| opened_count | INTEGER | NO | `0` | — |
| last_delivered_at | TEXT | YES | — | — |
| last_opened_at | TEXT | YES | — | — |
| created_at | TEXT | NO | `CURRENT_TIMESTAMP` | — |
| updated_at | TEXT | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_skill_cards_source_path` UNIQUE ON `skill_cards`(source_path)
- `idx_skill_cards_status` ON `skill_cards`(status)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE skill_cards (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL UNIQUE
                      CHECK (LENGTH(name) BETWEEN 1 AND 64 AND name NOT GLOB '*[^a-z0-9-]*'),
    material_id       INTEGER NOT NULL REFERENCES materials(id),
    summary           TEXT NOT NULL CHECK (LENGTH(TRIM(summary)) > 0 AND LENGTH(summary) <= 120),
    kind              TEXT NOT NULL CHECK (kind IN ('skill', 'workflow', 'rule')),
    -- {"keywords": [str, ...], "exclude": [str, ...], "repos": ["owner/name", ...], "paths": [str, ...]}
    triggers_json     TEXT NOT NULL,
    origin            TEXT NOT NULL CHECK (origin IN ('ai', 'human', 'file')),
    source_path       TEXT,
    archived_path     TEXT,
    status            TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    archived_at       TEXT,
    archived_reason   TEXT CHECK (archived_reason IS NULL OR LENGTH(archived_reason) <= 200),
    delivered_count   INTEGER NOT NULL DEFAULT 0,
    inlined_count     INTEGER NOT NULL DEFAULT 0,
    opened_count      INTEGER NOT NULL DEFAULT 0,
    last_delivered_at TEXT,
    last_opened_at    TEXT,
    created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((status = 'archived') = (archived_at IS NOT NULL))
)
```

</details>

### stop_notices

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| warning_id | INTEGER | NO | — | PK |
| remote | INTEGER | NO | `0` | — |
| spread | INTEGER | NO | `1` | — |
| quote | TEXT | YES | — | — |
| scope | TEXT | YES | — | — |
| update_kind | TEXT | YES | — | — |
| update_words | TEXT | YES | — | — |
| update_at | TIMESTAMP | YES | — | — |
| update_seen_at | TIMESTAMP | YES | — | — |
| reply_seen_at | TIMESTAMP | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE stop_notices (
    warning_id     INTEGER PRIMARY KEY REFERENCES warnings(id) ON DELETE CASCADE,
    remote         INTEGER NOT NULL DEFAULT 0 CHECK (remote IN (0, 1)),
    spread         INTEGER NOT NULL DEFAULT 1 CHECK (spread IN (0, 1)),
    quote          TEXT,
    scope          TEXT,
    update_kind    TEXT CHECK (update_kind IS NULL OR update_kind IN ('narrowed', 'changed', 'withdrawn', 'resumed')),
    update_words   TEXT,
    update_at      TIMESTAMP,
    update_seen_at TIMESTAMP,
    reply_seen_at  TIMESTAMP,
    CHECK ((quote IS NULL) = (scope IS NULL)),
    CHECK ((update_kind IS NULL) = (update_at IS NULL))
)
```

</details>

### subject_aliases

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| subject_id | INTEGER | NO | — | — |
| alias | TEXT | NO | — | PK |
| auto_link | INTEGER | NO | `1` | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_subject_aliases_subject` ON `subject_aliases`(subject_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE subject_aliases (
    subject_id  INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    alias       TEXT NOT NULL COLLATE NOCASE CHECK (LENGTH(TRIM(alias)) >= 2),
    -- 本文中の語との一致で記録を自動リンクするか。2文字の別名（例: 軽め）は一般語と
    -- 衝突しやすいので、名前の解決には使うが自動リンクには使わない
    auto_link   INTEGER NOT NULL DEFAULT 1 CHECK (auto_link IN (0, 1)),
    created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (alias),
    CHECK (auto_link = 0 OR LENGTH(TRIM(alias)) >= 3)
)
```

</details>

### subject_facts

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| subject_id | INTEGER | NO | — | — |
| key | TEXT | NO | — | — |
| value | TEXT | NO | — | — |
| observed_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| verified_at | TIMESTAMP | YES | — | — |
| verified_by | TEXT | YES | — | — |
| source_type | TEXT | YES | — | — |
| source_id | INTEGER | YES | — | — |
| superseded_by | INTEGER | YES | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス:
- `idx_subject_facts_current` UNIQUE ON `subject_facts`(subject_id, key)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE subject_facts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id    INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    key           TEXT NOT NULL CHECK (LENGTH(TRIM(key)) > 0),
    value         TEXT NOT NULL,
    observed_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    -- 実物で確かめた時刻。NULL は未確認（記録から拾っただけ）
    verified_at   TIMESTAMP,
    -- 誰が確かめたか（Claudeが実物を見た／人が言った）
    verified_by   TEXT CHECK (verified_by IS NULL OR verified_by IN ('claude', 'human')),
    source_type   TEXT CHECK (source_type IS NULL OR source_type IN ('decision', 'log', 'material', 'activity')),
    source_id     INTEGER,
    superseded_by INTEGER REFERENCES subject_facts(id),
    created_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((source_type IS NULL) = (source_id IS NULL)),
    CHECK ((verified_at IS NULL) = (verified_by IS NULL))
)
```

</details>

### subject_kinds

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| kind | TEXT | NO | — | PK |
| description | TEXT | NO | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE subject_kinds (
    kind        TEXT PRIMARY KEY CHECK (LENGTH(kind) > 0 AND kind NOT GLOB '*[^a-z0-9-]*'),
    description TEXT NOT NULL CHECK (LENGTH(TRIM(description)) > 0),
    created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### subjects

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| kind | TEXT | NO | — | — |
| handle | TEXT | NO | — | — |
| name | TEXT | NO | — | — |
| description | TEXT | YES | — | — |
| anchor | TEXT | YES | — | — |
| tag_id | INTEGER | YES | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| updated_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE subjects (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL REFERENCES subject_kinds(kind),
    handle      TEXT NOT NULL UNIQUE
                CHECK (LENGTH(handle) > 0 AND handle NOT GLOB '*[^a-z0-9-]*'),
    name        TEXT NOT NULL CHECK (LENGTH(TRIM(name)) > 0),
    description TEXT,
    -- 事実を確かめに行く先（ホスト名、リポジトリURLなど）。D#2195 の anchor
    anchor      TEXT,
    -- 対象に対応する domain タグ（例: repo calm ↔ domain:calm）。タグは「作業の領域」、
    -- 対象は「確かめに行ける具体物」。名前の解決はそれぞれに残し、この列で行き来する
    tag_id      INTEGER REFERENCES tags(id) ON DELETE SET NULL,
    created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

</details>

### tag_vec

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| rowid | — | YES | — | — |
| embedding | — | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE VIRTUAL TABLE tag_vec USING vec0(
  embedding float[384] distance_metric=cosine
)
```

</details>

### tag_vec_chunks

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| chunk_id | INTEGER | NO | — | PK |
| size | INTEGER | NO | — | — |
| validity | BLOB | NO | — | — |
| rowids | BLOB | NO | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "tag_vec_chunks"(chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,size INTEGER NOT NULL,validity BLOB NOT NULL,rowids BLOB NOT NULL)
```

</details>

### tag_vec_info

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| key | TEXT | NO | — | PK |
| value | ANY | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "tag_vec_info" (key text primary key, value any)
```

</details>

### tag_vec_rowids

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| rowid | INTEGER | NO | — | PK |
| id | — | YES | — | — |
| chunk_id | INTEGER | YES | — | — |
| chunk_offset | INTEGER | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "tag_vec_rowids"(rowid INTEGER PRIMARY KEY AUTOINCREMENT,id,chunk_id INTEGER,chunk_offset INTEGER)
```

</details>

### tag_vec_vector_chunks00

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| rowid | — | NO | — | PK |
| vectors | BLOB | NO | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "tag_vec_vector_chunks00"(rowid PRIMARY KEY,vectors BLOB NOT NULL)
```

</details>

### tags

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| namespace | TEXT | NO | `''` | — |
| name | TEXT | NO | — | — |
| notes | TEXT | YES | — | — |
| description | TEXT | YES | `NULL` | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| canonical_id | INTEGER | YES | — | — |
| archived_at | TIMESTAMP | YES | `NULL` | — |
| archived_reason | TEXT | YES | `NULL` | — |
| last_injected_at | TIMESTAMP | YES | `NULL` | — |
| notes_updated_at | TIMESTAMP | YES | `NULL` | — |

インデックス:
- `idx_tags_archived_at` ON `tags`(archived_at)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "tags" (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  namespace TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL,
  notes TEXT,
  description TEXT DEFAULT NULL
    CHECK(description IS NULL OR LENGTH(description) <= 100),
  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  canonical_id INTEGER REFERENCES tags(id), archived_at TIMESTAMP DEFAULT NULL, archived_reason TEXT DEFAULT NULL
  CHECK(archived_reason IS NULL OR LENGTH(archived_reason) <= 100), last_injected_at TIMESTAMP DEFAULT NULL, notes_updated_at TIMESTAMP DEFAULT NULL,
  UNIQUE(namespace, name)
)
```

</details>

### tidy_handouts

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| kind | TEXT | NO | — | — |
| target_id | INTEGER | NO | — | — |
| other_id | INTEGER | NO | `0` | — |
| session_id | TEXT | YES | — | — |
| shown_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| outcome | TEXT | YES | — | — |
| done_at | TIMESTAMP | YES | — | — |
| done_session_id | TEXT | YES | — | — |

インデックス:
- `idx_tidy_handouts_open` ON `tidy_handouts`(shown_at)
- `idx_tidy_handouts_target` ON `tidy_handouts`(kind, target_id, other_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE tidy_handouts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL CHECK (kind IN ('judge', 'confirm', 'ask', 'stop', 'conflict', 'unsettled', 'close')),
    target_id       INTEGER NOT NULL,
    other_id        INTEGER NOT NULL DEFAULT 0,
    session_id      TEXT,
    shown_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    outcome         TEXT CHECK (outcome IS NULL OR outcome IN ('done', 'shelved', 'kept', 'unhandled')),
    done_at         TIMESTAMP,
    done_session_id TEXT,
    CHECK ((outcome IS NOT NULL AND outcome <> 'unhandled') = (done_at IS NOT NULL))
)
```

</details>

### topic_tags

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| topic_id | INTEGER | NO | — | PK |
| tag_id | INTEGER | NO | — | PK |

インデックス:
- `idx_topic_tags_tag` ON `topic_tags`(tag_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE topic_tags (
  topic_id INTEGER NOT NULL REFERENCES discussion_topics(id) ON DELETE CASCADE,
  tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
  PRIMARY KEY (topic_id, tag_id)
)
```

</details>

### topic_vec

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| rowid | — | YES | — | — |
| embedding | — | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE VIRTUAL TABLE topic_vec USING vec0(
  embedding float[384] distance_metric=cosine
)
```

</details>

### topic_vec_chunks

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| chunk_id | INTEGER | NO | — | PK |
| size | INTEGER | NO | — | — |
| validity | BLOB | NO | — | — |
| rowids | BLOB | NO | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "topic_vec_chunks"(chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,size INTEGER NOT NULL,validity BLOB NOT NULL,rowids BLOB NOT NULL)
```

</details>

### topic_vec_info

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| key | TEXT | NO | — | PK |
| value | ANY | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "topic_vec_info" (key text primary key, value any)
```

</details>

### topic_vec_rowids

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| rowid | INTEGER | NO | — | PK |
| id | — | YES | — | — |
| chunk_id | INTEGER | YES | — | — |
| chunk_offset | INTEGER | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "topic_vec_rowids"(rowid INTEGER PRIMARY KEY AUTOINCREMENT,id,chunk_id INTEGER,chunk_offset INTEGER)
```

</details>

### topic_vec_vector_chunks00

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| rowid | — | NO | — | PK |
| vectors | BLOB | NO | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "topic_vec_vector_chunks00"(rowid PRIMARY KEY,vectors BLOB NOT NULL)
```

</details>

### unrecorded_writes

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| cli_session_id | TEXT | NO | — | — |
| activity_id | INTEGER | NO | — | — |
| write_count | INTEGER | NO | — | — |
| files | TEXT | NO | `'[]'` | — |
| started_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| last_write_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| closed_at | TIMESTAMP | YES | `NULL` | — |
| closed_by | TEXT | YES | `NULL` | — |

インデックス:
- `idx_unrecorded_writes_activity` ON `unrecorded_writes`(activity_id)
- `idx_unrecorded_writes_open` UNIQUE ON `unrecorded_writes`(cli_session_id, activity_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE unrecorded_writes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cli_session_id TEXT NOT NULL,
    activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
    write_count INTEGER NOT NULL CHECK (write_count > 0),
    files TEXT NOT NULL DEFAULT '[]',
    started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_write_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    closed_at TIMESTAMP DEFAULT NULL,
    closed_by TEXT DEFAULT NULL CHECK (closed_by IS NULL OR closed_by IN ('self', 'successor')),
    CHECK ((closed_at IS NULL) = (closed_by IS NULL))
)
```

</details>

### vec_index

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| rowid | — | YES | — | — |
| embedding | — | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE VIRTUAL TABLE vec_index USING vec0(
  embedding float[384] distance_metric=cosine
)
```

</details>

### vec_index_chunks

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| chunk_id | INTEGER | NO | — | PK |
| size | INTEGER | NO | — | — |
| validity | BLOB | NO | — | — |
| rowids | BLOB | NO | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "vec_index_chunks"(chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,size INTEGER NOT NULL,validity BLOB NOT NULL,rowids BLOB NOT NULL)
```

</details>

### vec_index_info

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| key | TEXT | NO | — | PK |
| value | ANY | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "vec_index_info" (key text primary key, value any)
```

</details>

### vec_index_rowids

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| rowid | INTEGER | NO | — | PK |
| id | — | YES | — | — |
| chunk_id | INTEGER | YES | — | — |
| chunk_offset | INTEGER | YES | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "vec_index_rowids"(rowid INTEGER PRIMARY KEY AUTOINCREMENT,id,chunk_id INTEGER,chunk_offset INTEGER)
```

</details>

### vec_index_vector_chunks00

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| rowid | — | NO | — | PK |
| vectors | BLOB | NO | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "vec_index_vector_chunks00"(rowid PRIMARY KEY,vectors BLOB NOT NULL)
```

</details>

### warnings

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| id | INTEGER | NO | — | PK |
| decision_id | INTEGER | NO | — | — |
| role | TEXT | NO | — | — |
| activity_id | INTEGER | YES | — | — |
| session_id | TEXT | YES | — | — |
| human_voice | INTEGER | NO | `0` | — |
| verdict | TEXT | YES | — | — |
| reason | TEXT | YES | — | — |
| replied_at | TIMESTAMP | YES | — | — |
| replied_session_id | TEXT | YES | — | — |
| delivered_at | TIMESTAMP | YES | — | — |
| delivered_session_id | TEXT | YES | — | — |
| missed_at | TIMESTAMP | YES | — | — |
| missed_cause | TEXT | YES | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |
| asked_human_at | TIMESTAMP | YES | `NULL` | — |
| asked_human_text | TEXT | YES | `NULL` | — |
| human_words | TEXT | YES | `NULL` | — |
| woken_at | TIMESTAMP | YES | `NULL` | — |
| woken_session_id | TEXT | YES | `NULL` | — |
| unreachable_reason | TEXT | YES | `NULL` | — |
| answered_in_conversation_at | TIMESTAMP | YES | `NULL` | — |
| off_target | INTEGER | NO | `0` | — |
| match_kind | TEXT | YES | `NULL` | — |
| window_kind | TEXT | YES | `NULL` | — |
| last_shown_at | TIMESTAMP | YES | `NULL` | — |
| read_at | TIMESTAMP | YES | `NULL` | — |
| obsolete_at | TIMESTAMP | YES | `NULL` | — |
| obsolete_cause | TEXT | YES | `NULL` | — |
| near_decision_id | INTEGER | YES | `NULL` | — |
| rechecked | INTEGER | NO | `0` | — |

インデックス:
- `idx_warnings_near_decision` ON `warnings`(near_decision_id)
- `idx_warnings_decision` ON `warnings`(decision_id)
- `idx_warnings_open_session` ON `warnings`(session_id)
- `idx_warnings_open_activity` ON `warnings`(activity_id)

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE warnings (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id          INTEGER NOT NULL REFERENCES decisions(id),
    role                 TEXT NOT NULL CHECK (role IN ('writer', 'partner')),
    activity_id          INTEGER REFERENCES activities(id),
    session_id           TEXT,
    human_voice          INTEGER NOT NULL DEFAULT 0 CHECK (human_voice IN (0, 1)),
    verdict              TEXT CHECK (verdict IS NULL
                           OR verdict IN ('conflict', 'compatible', 'unverifiable', 'supersede')),
    reason               TEXT,
    replied_at           TIMESTAMP,
    replied_session_id   TEXT,
    delivered_at         TIMESTAMP,
    delivered_session_id TEXT,
    missed_at            TIMESTAMP,
    missed_cause         TEXT,
    created_at           TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, asked_human_at TIMESTAMP DEFAULT NULL, asked_human_text TEXT DEFAULT NULL, human_words TEXT DEFAULT NULL, woken_at TIMESTAMP DEFAULT NULL, woken_session_id TEXT DEFAULT NULL, unreachable_reason TEXT DEFAULT NULL, answered_in_conversation_at TIMESTAMP DEFAULT NULL, off_target INTEGER NOT NULL DEFAULT 0 CHECK (off_target IN (0, 1)), match_kind TEXT DEFAULT NULL
    CHECK (match_kind IS NULL OR match_kind IN ('line', 'superseded', 'near')), window_kind TEXT DEFAULT NULL, last_shown_at TIMESTAMP DEFAULT NULL, read_at TIMESTAMP DEFAULT NULL, obsolete_at TIMESTAMP DEFAULT NULL, obsolete_cause TEXT DEFAULT NULL
    CHECK (obsolete_cause IS NULL OR obsolete_cause IN ('retracted', 'superseded')), near_decision_id INTEGER DEFAULT NULL REFERENCES decisions(id), rechecked INTEGER NOT NULL DEFAULT 0 CHECK (rechecked IN (0, 1)),
    CHECK (role = 'writer' OR activity_id IS NOT NULL),
    CHECK ((verdict IS NULL) = (replied_at IS NULL)),
    CHECK ((missed_at IS NULL) = (missed_cause IS NULL))
)
```

</details>

### write_receipts

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| write_id | TEXT | NO | — | PK |
| seq | INTEGER | NO | — | PK |
| entity_type | TEXT | NO | — | — |
| entity_id | INTEGER | NO | — | — |
| created_at | TIMESTAMP | NO | `CURRENT_TIMESTAMP` | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE write_receipts (
    write_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (write_id, seq)
)
```

</details>

### yoyo_lock

| カラム名 | 型 | NULL | デフォルト | PK |
|---|---|---|---|---|
| locked | INT | NO | `1` | PK |
| ctime | TIMESTAMP | YES | — | — |
| pid | INT | NO | — | — |

インデックス: なし（自動生成される主キー索引を除く）

<details><summary>CREATE文（生成元migration）</summary>

```sql
CREATE TABLE "yoyo_lock" ("locked" INT DEFAULT 1, "ctime" TIMESTAMP,"pid" INT NOT NULL,PRIMARY KEY ("locked"))
```

</details>
