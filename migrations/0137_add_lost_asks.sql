-- Migration 0137: 受け箱に入らなかった問いの控えを残す
--
-- depends: 0123_warning_outcomes
--
-- 背景:
--   add_askが断られると、問いの中身はどこにも残らず、窓が閉じると消えていた。作業を人待ちにしただけで
--   問いを積まなかった分も、次に作業を開くまで誰も気づかず、何件あったかも数えられなかった。
--
-- 変更内容:
--   lost_asks: 受け箱に入らなかった問いを1件1行で持つ。
--     refused（断られたadd_askの引数）と unasked_wait（人待ちにしたのに問いも人の条件も無い作業）の2種類。
--     片づくと settled_at と settled_how を書き、引数の控え（payload）は消す。行は件数を数えるために残す。

CREATE TABLE lost_asks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('refused', 'unasked_wait')),
    session_id TEXT,
    activity_ids TEXT NOT NULL DEFAULT '[]',
    question TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    payload TEXT,
    refusal TEXT,
    retry_at TIMESTAMP,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    shown_at TIMESTAMP,
    shown_session_id TEXT,
    shown_count INTEGER NOT NULL DEFAULT 0,
    settled_at TIMESTAMP,
    settled_how TEXT CHECK (settled_how IS NULL OR settled_how IN ('recorded', 'cleared', 'dropped', 'expired')),
    CHECK ((settled_at IS NULL) = (settled_how IS NULL))
);

CREATE UNIQUE INDEX idx_lost_asks_open ON lost_asks (kind, fingerprint) WHERE settled_at IS NULL;
CREATE INDEX idx_lost_asks_created_at ON lost_asks (created_at);
