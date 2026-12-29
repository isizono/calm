-- Migration 0121: 教訓を配った後の結末と、手入れの知らせを出した時刻を残す
--
-- depends: 0115_add_close_answers
--
-- 背景:
--   仕組みが動いていないとき、壊れているのか・切ってあるのか・場面が来ていないだけなのかを
--   見分けられず、外すか直すかを決められなかった。教訓は配達と押し切りの通算の回数しか無く、
--   いつ・どんな窓に届いて、その後どうなったかが分からない。直した後の効き目も、直す前の
--   回数に埋もれて読めない。
--
-- 変更内容:
--   1. feedback_deliveries: 教訓を1回配るごとに1行。outcomeは stopped（やめた）・fixed（直した）・
--      unchanged（そのまま）・unknown（不明）で、NULLはまだ決まっていない。発話・コマンド・
--      引数の本文は残さず、同じ操作かを比べるためのハッシュだけを持つ
--   2. feedback_entries に、最後に手入れしたときの配達と押し切りの回数を足す（今の回数との差が
--      手入れの後の回数）。既にある教訓は0で、これまでの回数を全部「手入れの後」と数える
--   3. mechanism_notices: 手入れの知らせを出した項目と時刻

CREATE TABLE feedback_deliveries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id      INTEGER NOT NULL REFERENCES feedback_entries(id),
    session_id    TEXT NOT NULL,
    timing        TEXT NOT NULL CHECK (timing IN ('utterance', 'tool_fail', 'pre_tool', 'output')),
    fingerprint   TEXT,
    target        TEXT,
    later_calls   INTEGER NOT NULL DEFAULT 0,
    outcome       TEXT CHECK (outcome IS NULL OR outcome IN ('stopped', 'fixed', 'unchanged', 'unknown')),
    delivered_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX idx_feedback_deliveries_undecided ON feedback_deliveries(session_id) WHERE outcome IS NULL;
CREATE INDEX idx_feedback_deliveries_delivered ON feedback_deliveries(delivered_at);

ALTER TABLE feedback_entries ADD COLUMN reviewed_delivered INTEGER NOT NULL DEFAULT 0;
ALTER TABLE feedback_entries ADD COLUMN reviewed_overridden INTEGER NOT NULL DEFAULT 0;

CREATE TABLE mechanism_notices (
    item      TEXT PRIMARY KEY,
    shown_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
