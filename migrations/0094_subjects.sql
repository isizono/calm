-- Migration 0094: 対象（subject）エンティティの新設と、relations への 'about' リンク追加
--
-- depends: 0093_activities_closed_by_auto
-- destructive: relations の型CHECKに 'subject' と relation_type 'about' を足すため、新テーブルへ全行を写したうえで旧テーブルを DROP TABLE する（行は全件保たれる）
--
-- 背景 (D#4776, D#4783, D#4784):
--   機械・リポジトリのように長く付き合うモノの「今どうなっているか」の置き場が無く、
--   同じモノの事実が数百件の decision に散っていた。モノを対象（subject）として持ち、
--   事実を key-value で、観測時刻・確認時刻・出典つきで持つ。
--
-- 変更内容:
--   1. subject_kinds: 対象の種類（machine, repo）。種類は CHECK でなく別表にし、
--      足すときは INSERT だけで済むようにする (D#4784)
--   2. subjects / subject_aliases / subject_facts
--      - subjects.tag_id で domain タグと対応づける（タグ=領域、対象=確かめられる具体物）
--      - 2文字の別名は名前の解決にだけ使い、本文一致の自動リンクには使わない
--      - subject_facts は (subject_id, key) ごとに「今の値」を部分 UNIQUE INDEX で1つに保ち、
--        古い値は superseded_by で履歴に残す
--   3. relations 再作成: source_type/target_type に 'subject'、relation_type に 'about' を足す。
--      'about' は片側が subject のときに限り、片側が subject なら必ず 'about'（テーブル CHECK）。
--      記録と対象のリンクは新しい多態表を作らず relations に載せる (D#4783)
--   4. relations_view 再作成: 'about' 行を除く。get_map 等の関連走査で、対象が多数の記録を
--      つなぐハブにならないようにする
--   5. subject 削除時に relations の行を消す CASCADE トリガー

-- legacy_alter_table=ON: relations を参照する既存 CASCADE トリガー 5 本の本体が、
-- RENAME 時に改名後の名前へ書き換えられないようにする（0046 と同じ）
PRAGMA legacy_alter_table = ON;
PRAGMA defer_foreign_keys = ON;

-- ============================================
-- 1-2. 対象のテーブル
-- ============================================

CREATE TABLE subject_kinds (
    kind        TEXT PRIMARY KEY CHECK (LENGTH(kind) > 0 AND kind NOT GLOB '*[^a-z0-9-]*'),
    description TEXT NOT NULL CHECK (LENGTH(TRIM(description)) > 0),
    created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

INSERT INTO subject_kinds (kind, description) VALUES
    ('machine', '物理・仮想の計算機（Linux機、Mac miniなど）'),
    ('repo', 'ソースコードのリポジトリ');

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
);

CREATE TABLE subject_aliases (
    subject_id  INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    alias       TEXT NOT NULL COLLATE NOCASE CHECK (LENGTH(TRIM(alias)) >= 2),
    -- 本文中の語との一致で記録を自動リンクするか。2文字の別名（例: 軽め）は一般語と
    -- 衝突しやすいので、名前の解決には使うが自動リンクには使わない
    auto_link   INTEGER NOT NULL DEFAULT 1 CHECK (auto_link IN (0, 1)),
    created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (alias),
    CHECK (auto_link = 0 OR LENGTH(TRIM(alias)) >= 3)
);

CREATE INDEX idx_subject_aliases_subject ON subject_aliases(subject_id);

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
);

-- 「今の値」は (subject_id, key) ごとに1つ
CREATE UNIQUE INDEX idx_subject_facts_current
    ON subject_facts(subject_id, key) WHERE superseded_by IS NULL;

-- ============================================
-- 3. relations 再作成
-- ============================================

ALTER TABLE relations RENAME TO relations_old_0094;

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
);

INSERT INTO relations (source_type, source_id, target_type, target_id, relation_type, created_at)
SELECT source_type, source_id, target_type, target_id, relation_type, created_at FROM relations_old_0094;

DROP TABLE relations_old_0094;

CREATE INDEX idx_relations_target ON relations(target_type, target_id);

CREATE INDEX idx_relations_belongs_to_tgt
  ON relations(target_type, target_id, source_type, source_id)
  WHERE relation_type = 'belongs_to';

CREATE INDEX idx_relations_belongs_to_src
  ON relations(source_type, source_id, target_id)
  WHERE relation_type = 'belongs_to';

-- ============================================
-- 4. relations_view 再作成（'about' を除く）
-- ============================================

DROP VIEW IF EXISTS relations_view;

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
  FROM decision_supersedes;

-- ============================================
-- 5. subject 削除時の CASCADE
-- ============================================

CREATE TRIGGER trg_relations_cascade_delete_subject
AFTER DELETE ON subjects
FOR EACH ROW
BEGIN
    DELETE FROM relations WHERE (source_type = 'subject' AND source_id = OLD.id)
                             OR (target_type = 'subject' AND target_id = OLD.id);
END;

PRAGMA legacy_alter_table = OFF;
