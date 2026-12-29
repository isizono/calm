-- Migration 0125: 窓が今の作業に入った時刻と、作業の説明を書いた時刻を持たせる
--
-- depends: 0115_add_close_answers
--
-- 背景:
--   同じ作業や近い作業に2つの窓が入ったとき、どちらが先に入ったかを両方の窓に同じに
--   見せないと、譲り合いや両方作りが起きる。last_checkin_at は入り直すたびに進むので、
--   先に入った方を決められない。
--   また、説明を書いた後に決まったことが増えていても、入る窓は説明だけを読んで進む。
--   updated_at は状態の変更でも進むので、説明を書いた時刻は分からない。
--
-- 変更内容:
--   - sessions.activity_entered_at: last_checkin_activity_id の作業に入った時刻（ミリ秒まで）。
--     同じ作業に入り直しても進めない。NULLの行は last_checkin_at で代える
--   - activities.description_updated_at: 説明を最後に書き換えた時刻。NULLなら created_at で代える
--   どちらも NULL 許容の追加で、既存の行は変えない。

ALTER TABLE sessions ADD COLUMN activity_entered_at TIMESTAMP DEFAULT NULL;
ALTER TABLE activities ADD COLUMN description_updated_at TIMESTAMP DEFAULT NULL;
