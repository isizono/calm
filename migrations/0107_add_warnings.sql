-- Migration 0107: 食い違いの警告と返事の欄（warnings）を足す
--
-- depends: 0106_sessions_last_human_prompt_at
--
-- 背景:
--   決定が書かれたとき、その決定と食い違うかもしれない作業に知らせ、両側の窓に
--   「食い違う／両立する／確かめられない／置き換える」を返してもらう。返事が返らない
--   警告を数えるため、警告は宛先の作業ごとに1行の返事の欄を持つ。宛先は窓ではなく
--   作業にする（窓が死んでも警告は作業に残り、後継が受け取れる）。
--
-- 変更内容:
--   - warnings: 決定1件 × 宛先1件で1行。role='writer' は決定を書いた窓への返事の欄
--     （宛先は書いた窓のセッション。作業が分かれば activity_id も持つ）、role='partner'
--     は食い違うかもしれない相手の作業への返事の欄
--   - 返事（verdict・reason・replied_*）、届けた印（delivered_*）、返らなかったと
--     数えた印（missed_*）を持つ。「確かめ中」は返事待ちの行があることから導く

CREATE TABLE warnings (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id          INTEGER NOT NULL REFERENCES decisions(id),
    role                 TEXT NOT NULL CHECK (role IN ('writer', 'partner')),
    activity_id          INTEGER REFERENCES activities(id),
    session_id           TEXT,
    human_voice          INTEGER NOT NULL DEFAULT 0 CHECK (human_voice IN (0, 1)),
    verdict              TEXT CHECK (verdict IS NULL
                           OR verdict IN ('conflict', 'compatible', 'unverifiable', 'supersede')),
    reason               TEXT,
    replied_at           TIMESTAMP,
    replied_session_id   TEXT,
    delivered_at         TIMESTAMP,
    delivered_session_id TEXT,
    missed_at            TIMESTAMP,
    missed_cause         TEXT,
    created_at           TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (role = 'writer' OR activity_id IS NOT NULL),
    CHECK ((verdict IS NULL) = (replied_at IS NULL)),
    CHECK ((missed_at IS NULL) = (missed_cause IS NULL))
);
CREATE INDEX idx_warnings_open_activity ON warnings(activity_id) WHERE replied_at IS NULL;
CREATE INDEX idx_warnings_open_session ON warnings(session_id) WHERE replied_at IS NULL;
CREATE INDEX idx_warnings_decision ON warnings(decision_id);
