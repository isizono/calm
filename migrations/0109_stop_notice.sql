-- Migration 0109: 人の最後の発話の本文と、警告の行に人の言葉を持たせる
--
-- depends: 0108_warnings_asked_human
--
-- 背景:
--   人が窓Aで「止めて」と言い、窓Aが別の窓Bの入っている作業を止めたとき、それを窓Bに
--   人の指示として届けたい。人の発話で始まったターンかと人の言葉そのものを、サーバーが
--   窓Aの呼び出しの時点で知る必要がある。届ける行は食い違いの警告と同じ warnings に置く。
--
-- 変更内容:
--   - sessions.last_human_prompt: UserPromptSubmit hook が人の発話のたびに本文を書き、
--     人でないターン（中継・通知）では NULL に戻す。NULL でなければ今のターンは人の発話で始まった
--   - warnings.human_words: 止める指示の行だけが持つ、人の発話の逐語。NULL 以外ならその行は
--     止める指示（role='partner'、session_id は指示を拾った窓）

ALTER TABLE sessions ADD COLUMN last_human_prompt TEXT DEFAULT NULL;
ALTER TABLE warnings ADD COLUMN human_words TEXT DEFAULT NULL;
