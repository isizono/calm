-- Migration 0115: hookの無い接続が作業を閉じたときの、人の答えの欄の使われ方を残す
--
-- depends: 0111_add_board_questions
--
-- 背景:
--   hookの無い接続では、人がチャットで答えた後、答えを記録しないまま作業が閉じられ、
--   次のセッションが同じことをもう一度聞いていた。閉じるときに人の答えの欄を必須にするが、
--   中身は確かめられないので、いつも「無し」と書かれる・閉じられなくなる、といった形で
--   働かなくなっていないかを数えて見る必要がある。
--
-- 変更内容:
--   close_answers: 閉じる呼び出し1回につき1行。outcomeは answered（答えを書いて閉じた）・
--     none（「無し」と書いて閉じた）・refused（欄が空で断った）。答えの中身は持たない
--     （決定か作業の説明に残す）。activity_idは答えを残した（断ったなら残すはずだった）作業。
--   新しい表で、既存の行は変えない。

CREATE TABLE close_answers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    activity_id INTEGER REFERENCES activities(id) ON DELETE SET NULL,
    session_id TEXT,
    outcome TEXT NOT NULL CHECK (outcome IN ('answered', 'none', 'refused')),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
