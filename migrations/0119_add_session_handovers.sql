-- Migration 0119: 最初の呼び出しの応答で引き継ぎを渡したセッションを残す
--
-- depends: 0115_add_close_answers
--
-- 背景:
--   作業を開かずに検索だけで答えるセッションには、直近の作業も、開いた問いも、拾い手の無い答えも
--   渡っていなかった。会話で最初の呼び出しの応答に一度だけ添えるので、渡したことをサーバーが
--   替わった後も引けるようにする必要がある。
--
-- 変更内容:
--   session_handovers: 引き継ぎを渡したセッション（起動器の識別子）と会話の組ごとに1行。
--     cli_session_idは渡したときの会話の識別子で、分からなければ空文字。同じ起動器で会話が
--     替わった（/clear）ことと、同じ会話で起動器だけが替わったことを見分けるために持つ。
--   今開いているセッションは会話の途中なので、渡したものとして行を入れる。推測で閉じた行
--   （ttl・stale_on_startup）は、心拍が届けば続きから動くので同じに扱う。

CREATE TABLE session_handovers (
    session_id TEXT NOT NULL,
    cli_session_id TEXT NOT NULL DEFAULT '',
    given_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (session_id, cli_session_id)
);

INSERT INTO session_handovers (session_id, cli_session_id)
SELECT session_id, COALESCE(cli_session_id, '') FROM sessions
 WHERE ended_at IS NULL OR ended_reason IN ('ttl', 'stale_on_startup');
