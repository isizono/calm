-- Migration 0105: 取り下げたaskに「要らなくなった」の印と、止めていた作業の控えを残す
--
-- depends: 0104_continue_request_skips_phase_confirmation
--
-- 背景:
--   askの取り下げは「誤って積んだ」ものを消す用途で、取り下げると止めていた作業との
--   結び（ask_blocks）を消していた。止めていた作業が全部閉じた・別の決定で用が済んだ・
--   重複している、といった「もう要らない」askをClaudeが判断して閉じるには、後から
--   人がそれを見分けられることと、間違いなら元に戻せることが要る。
--
-- 変更内容:
--   withdraw_kind: 'obsolete'（もう要らないと判断して取り下げた）。NULLはそれ以外の取り下げ
--   withdrawn_blocks: 取り下げた時点で止めていた作業のidのJSON配列。開き直すときに結びを戻す
--   reopened_at / reopened_session_id: 最後に開き直した日時と、開き直したセッション
--   reopened_from: 開き直したときに打ち消した取り下げ（印と理由）。開き直すと取り下げの列は
--     空に戻るので、「Claudeが要らないと閉じたが間違いだった」ことを後から見返せるようにここへ移す
--   どれもNULL許容の列追加だけで、既存の行は変えない。

ALTER TABLE asks ADD COLUMN withdraw_kind TEXT CHECK (withdraw_kind IN ('obsolete'));
ALTER TABLE asks ADD COLUMN withdrawn_blocks TEXT;
ALTER TABLE asks ADD COLUMN reopened_at TIMESTAMP NULL;
ALTER TABLE asks ADD COLUMN reopened_session_id TEXT;
ALTER TABLE asks ADD COLUMN reopened_from TEXT;
