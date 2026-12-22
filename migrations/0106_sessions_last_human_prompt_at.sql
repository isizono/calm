-- Migration 0106: sessionsに「人が最後に発話した時刻」を持たせる
--
-- depends: 0105_asks_withdraw_kind
--
-- 背景:
--   止まっている窓を起こすとき、人がいる窓（人の発話が新しい窓）は起こさず、次の発話で
--   渡したい。そのために、窓ごとに人の最後の発話の時刻を台帳に残す。
--
-- 変更内容:
--   - last_human_prompt_at: UserPromptSubmit hook が人の発話のたびに書く。
--     サブエージェント・機械が送った発話・記録係の窓では書かない。NULL許容

ALTER TABLE sessions ADD COLUMN last_human_prompt_at TIMESTAMP DEFAULT NULL;
