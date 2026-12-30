-- Migration 0111: 掲示板の投稿に「問い」の印と閉じた印を持たせる
--
-- depends: 0105_asks_withdraw_kind
--
-- 背景:
--   掲示板（素タグboardのトピック）の投稿はふつうのログで、どれが問いで、どれに返事が付き、
--   どれが済んだかを持っていなかった。開いたままの問いを後から来たセッションに見せることも、
--   誰も呼べずに置かれた問いがどれだけあるかを数えることもできなかった。
--
-- 変更内容:
--   board_questions: 問いとして投稿したログ1件につき1行。asked_toは呼んだ相手の名前で、
--     誰も呼んでいなければ'なし'。閉じた記録はclosed_by_type/closed_by_idに持つ
--     （その記録が取り消されたら、問いは開いているものとして扱う）
--   board_replies: 返事として投稿したログと、返事先の問い
--   どちらも新しい表で、既存の行は変えない。

CREATE TABLE board_questions (
    log_id INTEGER PRIMARY KEY REFERENCES discussion_logs(id) ON DELETE CASCADE,
    asked_to TEXT NOT NULL,
    session_id TEXT,
    activity_id INTEGER REFERENCES activities(id) ON DELETE SET NULL,
    closed_at TIMESTAMP,
    closed_by_type TEXT CHECK (closed_by_type IN ('log', 'decision')),
    closed_by_id INTEGER,
    closed_session_id TEXT,
    CHECK ((closed_at IS NULL) = (closed_by_type IS NULL)),
    CHECK ((closed_at IS NULL) = (closed_by_id IS NULL))
);

CREATE TABLE board_replies (
    log_id INTEGER PRIMARY KEY REFERENCES discussion_logs(id) ON DELETE CASCADE,
    question_log_id INTEGER NOT NULL REFERENCES board_questions(log_id) ON DELETE CASCADE
);

CREATE INDEX idx_board_replies_question ON board_replies(question_log_id);
