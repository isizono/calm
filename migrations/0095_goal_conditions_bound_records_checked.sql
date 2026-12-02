-- Migration 0095: goal条件の束縛先にlog/materialを足し、待ちの最終確認(checked_at/checked_by)を追加
--
-- depends: 0092_feedback_output_timing
-- destructive: goal_conditionsのCHECK制約更新のため新テーブルへ全行を写したうえで旧テーブルをDROP TABLEする（行・idは保たれ、索引は作り直す）
--
-- 背景:
--   人間の答えを書いた記録（log/decision）が、答えた待ち（条件）をその場で閉じ、
--   条件の束縛（bound）をその記録に向ける。束縛は条件が指す記録の唯一のポインタで、
--   読み出し時に束縛先の生死から済/崩れを導出する。閉じていない待ちについても、
--   「確認したがまだ待ち」を状態を変えずに残せるようにする。
--
-- 変更内容:
--   1. bound_typeのCHECKに'log'と'material'を足す（CHECK値一覧の変更にはテーブル
--      再作成が必要。goal_conditionsを参照するFK・トリガーは無く、索引は
--      idx_goal_conditions_goalの1本だけなので、写したあと作り直す）
--   2. checked_at: 誰かが待ちを最後に確認した（まだ待ちと確かめた、または状態を
--      変えた）時刻
--   3. checked_by: checked_atを書いた確認の主体（claude=セッション自身の確認、
--      human=人間本人の確認をセッションが代わりに記録した）。checked_atと一緒に
--      書くことはサービス層で守る
--   既存の列・CHECKはすべてそのまま。

PRAGMA defer_foreign_keys = ON;

CREATE TABLE goal_conditions_new (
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
    checked_by        TEXT CHECK (checked_by IS NULL OR checked_by IN ('claude', 'human')),
    CHECK (state <> 'satisfied' OR last_satisfied_at IS NOT NULL),
    CHECK (state <> 'waived' OR LENGTH(TRIM(COALESCE(note, ''))) > 0),
    CHECK ((bound_type IS NULL) = (bound_id IS NULL))
);

INSERT INTO goal_conditions_new (
    id, goal_id, statement, actor, state, note, last_satisfied_at,
    bound_type, bound_id, created_at, updated_at
)
SELECT
    id, goal_id, statement, actor, state, note, last_satisfied_at,
    bound_type, bound_id, created_at, updated_at
FROM goal_conditions;

DROP TABLE goal_conditions;
ALTER TABLE goal_conditions_new RENAME TO goal_conditions;

CREATE INDEX idx_goal_conditions_goal ON goal_conditions(goal_id);
