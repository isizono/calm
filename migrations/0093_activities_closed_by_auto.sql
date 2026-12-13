-- Migration 0093: activities.closed_by のCHECKに 'auto' を足す
--
-- depends: 0092_feedback_output_timing
--
-- destructive: closed_by 列を落とすが、値は同じmigration内で作る新しい列へ全て
--   写してから落とし、新しい列を closed_by に改名する。失われる値は無い。
--
-- 背景:
--   一回きりの相談・調査のactivityをサーバーが自動で閉じるとき、誰が閉じたかを
--   'auto' として残す。SQLiteは列のCHECKを後から変えられず、テーブルの作り直しは
--   ON DELETE CASCADEの子が多く事故の範囲が大きいため、closed_by列だけを足し直す。
--
-- 変更内容:
--   - 'auto' を許すCHECK付きの列を足し、値を写し、古い列を落として改名する。
--     写しのUPDATEは値のある行だけに当てる（検索インデックスのAFTER UPDATE
--     トリガーが行ごとに動くため）。updated_atは変えない。
--   - 列の並びは closed_by が末尾に移る。

ALTER TABLE activities ADD COLUMN closed_by_new TEXT DEFAULT NULL
    CHECK (closed_by_new IS NULL
           OR (closed_by_new IN ('goal_judge', 'user', 'claude', 'external', 'auto') AND closed_at IS NOT NULL));

UPDATE activities SET closed_by_new = closed_by WHERE closed_by IS NOT NULL;

ALTER TABLE activities DROP COLUMN closed_by;

ALTER TABLE activities RENAME COLUMN closed_by_new TO closed_by;
