-- Migration 0131: 待ちに「済んだと分かる確かめ方」を持たせる列を足す
--
-- depends: 0095_goal_conditions_bound_records_checked 0102_activities_stop_reason 0123_warning_outcomes
--
-- 背景:
--   待ちには「何を見れば済んだと分かるか」が無く、済んでいるのに開いたまま残ったり、人の
--   「やった」の一言だけで閉じて実際には済んでいなかったりした。見る対象と済んだ印を待ちに持たせ、
--   見た結果を書いて閉じられるようにする。
--
-- 変更内容（どれもNULL許容のADD COLUMNで、既存行はNULLのまま始まる）:
--   goal_conditions（goalの条件）:
--     - check_target: 見る対象（PRのアドレス・ファイル・画面など）
--     - check_done: 済んだ印（それがどう見えたら済みか）
--     - check_seen: 最後に見て分かったこと（見た時刻は既存の checked_at）
--     - check_passed_at: 見て済みと確かめた時刻。last_satisfied_at より前なら、その後に確かめずに
--       済みにされたので数えない
--   activities（止まっている理由）:
--     - stop_check_target / stop_check_done / stop_check_seen: 同じ3つ
--     - stop_checked_at: 最後に見た時刻

ALTER TABLE goal_conditions ADD COLUMN check_target TEXT DEFAULT NULL;
ALTER TABLE goal_conditions ADD COLUMN check_done TEXT DEFAULT NULL;
ALTER TABLE goal_conditions ADD COLUMN check_seen TEXT DEFAULT NULL;
ALTER TABLE goal_conditions ADD COLUMN check_passed_at TIMESTAMP DEFAULT NULL;

ALTER TABLE activities ADD COLUMN stop_check_target TEXT DEFAULT NULL;
ALTER TABLE activities ADD COLUMN stop_check_done TEXT DEFAULT NULL;
ALTER TABLE activities ADD COLUMN stop_check_seen TEXT DEFAULT NULL;
ALTER TABLE activities ADD COLUMN stop_checked_at TIMESTAMP DEFAULT NULL;
