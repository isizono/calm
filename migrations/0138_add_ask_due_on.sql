-- Migration 0138: 問いに任意の期限を残す
--
-- depends: 0132_warnings_near_decision
--
-- 背景:
--   人が答える番のものを、期限・止めている作業の数・取り消しにくさ・待った日数の順に並べる。
--   期限のほかは手元の記録から数えられるが、いつまでに決めたいかは積んだ側が書かないと分からない。
--
-- 変更内容:
--   due_on: いつまでに決めたいか（YYYY-MM-DD）。無くてよい。
--   NULL許容の列追加だけで、既存の行は変えない。

ALTER TABLE asks ADD COLUMN due_on TEXT;
