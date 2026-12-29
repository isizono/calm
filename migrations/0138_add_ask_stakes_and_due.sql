-- Migration 0138: 問いに「何が大事か」と任意の期限を残す
--
-- depends: 0123_warning_outcomes
--
-- 背景:
--   人が本人で答える番には、戻せない・外に出る・費用がかかる・設計や好みに関わる問いだけを
--   残し、止めている作業の数・取り消しにくさ・期限・待った日数の順に並べる。どの問いが
--   それに当たるかと期限は、積んだ側が書かないとサーバーには分からない。
--
-- 変更内容:
--   stakes: 当てはまるもの（irreversible / external / cost / design / taste）のJSON配列。
--     '[]' はどれにも当てはまらない問いで、人の番に出さずClaudeがおすすめで決める。
--     NULLは未分類で、これまでどおり人の番に出す
--   due_on: いつまでに決めたいか（YYYY-MM-DD）。無くてよい
--   どちらもNULL許容の列追加だけで、既存の行は変えない。

ALTER TABLE asks ADD COLUMN stakes TEXT CHECK (stakes IS NULL OR json_valid(stakes));
ALTER TABLE asks ADD COLUMN due_on TEXT;
