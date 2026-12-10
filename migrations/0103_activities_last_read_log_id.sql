-- Migration 0103: activitiesに「どのログまで読んだか」を持たせる
--
-- depends: 0102_activities_stop_reason
--
-- 背景:
--   子を束ねるアクティビティ（orch）には、子の作業をするセッションが報告をログで書く。
--   まとめ役のセッションは入れ替わる（閉じて別の窓口が引き継ぐ）ので、前回どこまで
--   読んだかがセッションの中にしか無いと、引き継いだ側は届いた報告を見分けられない。
--   アクティビティの側に読んだ位置を残し、check_inで「前回から届いたログ」を出せるようにする。
--
-- 変更内容:
--   - last_read_log_id: そのアクティビティのcheck_inで最後に読んだログのid。
--     NULL許容のADD COLUMNで、既存行はNULLのまま始まる（NULLの間は、次のcheck_inで
--     その時点の最新のidから数え始める）

ALTER TABLE activities ADD COLUMN last_read_log_id INTEGER DEFAULT NULL;
