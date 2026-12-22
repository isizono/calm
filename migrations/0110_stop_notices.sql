-- Migration 0110: 宛先の作業が決まらない人の止める指示（stop_notices）を足す
--
-- depends: 0109_stop_notice
--
-- 背景:
--   人が窓Aで「止めて」と言った時点で、止めたい仕事をしている窓Bがまだ作業を作っていない
--   ことがある。作業に宛てる warnings の行（role='partner' は activity_id 必須）には置けない
--   ので、窓に宛てて持つ。宛先は、指示の時点で窓Aと同じ cwd で生きていて、作業にまだ
--   check_in していない窓。窓Bの仕事に当たるかは窓Bが確かめるので、返事は求めず1回だけ見せる。
--
-- 変更内容:
--   - stop_notices: 人の声の決定1件 × 宛先の窓1つで1行。届けたら delivered_* を立てる

CREATE TABLE stop_notices (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id          INTEGER NOT NULL REFERENCES decisions(id),
    from_session_id      TEXT,
    to_session_id        TEXT NOT NULL,
    human_words          TEXT NOT NULL,
    created_at           TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    delivered_at         TIMESTAMP,
    delivered_session_id TEXT
);
CREATE INDEX idx_stop_notices_open ON stop_notices(to_session_id) WHERE delivered_at IS NULL;
