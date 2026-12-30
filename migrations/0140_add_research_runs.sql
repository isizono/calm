-- Migration 0140: 続けて行った調べもの（Web検索とページ取得）の回を持つ表を足す
--
-- depends: 0078_add_sessions
--
-- 背景:
--   調べものの要点を途中で残すかは案内文に頼っていて、残さないまま窓が落ちると調べたことが消えた。
--   続けて何回調べたか、残すよう促したか、その後に記録が残ったかを、並んだhookのプロセスと
--   サーバーの両方から見えるようDBに持つ。
--
-- 変更内容（新しい表だけ。既存の表には触れない）:
--   research_runs: 1行が、記録を残さず続けた調べもの1回分
--     - cli_session_id: 会話の識別子
--     - calls: Web検索とページ取得の回数
--     - started_at / last_call_at: 最初と最後の呼び出しの時刻
--     - nudged_at: 要点を残すよう促した時刻。NULLはまだ促していない
--     - saved_at: 記録が残った時刻。NULLは残っていない

CREATE TABLE research_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cli_session_id TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 1,
    started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_call_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    nudged_at TIMESTAMP,
    saved_at TIMESTAMP
);

CREATE INDEX idx_research_runs_open ON research_runs(cli_session_id) WHERE saved_at IS NULL;
