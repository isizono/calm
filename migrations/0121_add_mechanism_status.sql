-- Migration 0121: 教訓を配った後の結末の回数と、手入れの知らせを出した時刻を残す
--
-- depends: 0115_add_close_answers
--
-- 背景:
--   仕組みが動いていないとき、壊れているのか・切ってあるのか・場面が来ていないだけなのかを
--   見分けられず、外すか直すかを決められなかった。教訓は配達と押し切りの通算の回数しか無く、
--   最後に届いたのはいつか、その後どうなったかが分からない。直した後の効き目も、直す前の
--   回数に埋もれて読めない。
--
-- 変更内容:
--   1. feedback_entries に回数と時刻を足す。いつ・どの窓に届いたかの履歴は持たない
--      - last_delivered_at: 最後に届いた時刻（前からある教訓は、次に届くまでNULL）
--      - delivered_human / delivered_automatic: 届いた回数のうち、人と話した窓の分と自動で動いた分
--      - outcome_stopped / outcome_fixed / outcome_unchanged: 最後の手入れの後の結末の回数
--      - reviewed_delivered / reviewed_overridden: 最後に手入れしたときの配達と押し切りの回数
--        （今の回数との差が手入れの後の回数）。既にある教訓は0で、これまでの回数を全部
--        「手入れの後」と数える
--   2. feedback_outcome_waits: 結末がまだ決まっていない配達。決まったら回数に足して行を消す。
--      コマンド・引数の本文は残さず、同じ操作かを比べるためのハッシュだけを持つ
--   3. mechanism_notices: 手入れの知らせを出した項目と時刻

ALTER TABLE feedback_entries ADD COLUMN last_delivered_at TIMESTAMP;
ALTER TABLE feedback_entries ADD COLUMN delivered_human INTEGER NOT NULL DEFAULT 0;
ALTER TABLE feedback_entries ADD COLUMN delivered_automatic INTEGER NOT NULL DEFAULT 0;
ALTER TABLE feedback_entries ADD COLUMN outcome_stopped INTEGER NOT NULL DEFAULT 0;
ALTER TABLE feedback_entries ADD COLUMN outcome_fixed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE feedback_entries ADD COLUMN outcome_unchanged INTEGER NOT NULL DEFAULT 0;
ALTER TABLE feedback_entries ADD COLUMN reviewed_delivered INTEGER NOT NULL DEFAULT 0;
ALTER TABLE feedback_entries ADD COLUMN reviewed_overridden INTEGER NOT NULL DEFAULT 0;

CREATE TABLE feedback_outcome_waits (
    session_id    TEXT NOT NULL,
    entry_id      INTEGER NOT NULL REFERENCES feedback_entries(id),
    fingerprint   TEXT NOT NULL,
    target        TEXT NOT NULL,
    later_calls   INTEGER NOT NULL DEFAULT 0,
    created_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (session_id, entry_id)
);

CREATE TABLE mechanism_notices (
    item      TEXT PRIMARY KEY,
    shown_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
