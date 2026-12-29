-- Migration 0127: 最後の記録の後にファイルを書き換えた回数を、会話と作業の組ごとに残す
--
-- depends: 0078_add_sessions
--
-- 背景:
--   1ターンで長く書き換えたセッションが記録せずに落ちると、後から同じ作業に入るセッションは、どこまで
--   書き換えが進んでいたかも、記録に無い書き換えがあることも分からなかった。手元の hook が数えた回数と
--   触ったファイルをDBに写しておけば、check_inの応答で渡せる。
--
-- 変更内容:
--   unrecorded_writes: 記録と記録の間の書き換えを1行で持つ。closed_at が NULL の行が「まだ記録の無い分」で、
--     会話（cli_session_id）と作業の組に1行まで。記録が書かれたら closed_at を入れ、次の書き換えは新しい行から
--     数える。閉じた行も、記録までに何回書き換えるものかの分布を見るためにしばらく残す。
--   - files: 書き換えたファイルのパスのJSON配列（新しい順）
--   - closed_by: self は書き換えた会話の記録、successor は終わった会話の後に入ったセッションの記録

CREATE TABLE unrecorded_writes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cli_session_id TEXT NOT NULL,
    activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
    write_count INTEGER NOT NULL CHECK (write_count > 0),
    files TEXT NOT NULL DEFAULT '[]',
    started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_write_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    closed_at TIMESTAMP DEFAULT NULL,
    closed_by TEXT DEFAULT NULL CHECK (closed_by IS NULL OR closed_by IN ('self', 'successor')),
    CHECK ((closed_at IS NULL) = (closed_by IS NULL))
);

CREATE UNIQUE INDEX idx_unrecorded_writes_open ON unrecorded_writes(cli_session_id, activity_id) WHERE closed_at IS NULL;
CREATE INDEX idx_unrecorded_writes_activity ON unrecorded_writes(activity_id) WHERE closed_at IS NULL;
