-- Migration 0134: 食い違う決定の組を、決着するまで持つ
--
-- depends: 0107_add_warnings 0123_warning_outcomes
--
-- 背景:
--   「食い違う」の返事を書けば警告は閉じ、直したか・人に聞いたかは残らなかった。同じ決定と食い違う窓が
--   いくつもあると、それぞれが会話の中で人に同じことを聞き、聞かずに終えた窓の分は誰も気づかなかった。
--   また、相手を探せなかったときと、いなかったときの見分けが付かなかった。
--
-- 変更内容（新しい表と列の追加で、既存の行は変えない）:
--   - conflict_pairs: 食い違う（か置き換える）と返された決定の組。1組1行。人への問い（ask_id）・
--     相手の作業へ届けた結果の1行（notice_*）・直していない窓への促し（nudged_*）を持つ。
--     決定が置き換え・取り下げになったか、問いに答えが出たかは列に持たず、決定と問いの側から導く
--   - conflict_replies: その組について返った返事。1つの組に複数の窓が返す
--   - conflict_rechecks: 相手を探せなかった決定と、件数の上限で見なかった相手が残る決定。次に決定を書いた時に照らし直す
--   - warnings.rechecked: あとから照らし直して置いた、書いた窓の欄

CREATE TABLE conflict_pairs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    earlier_decision_id INTEGER NOT NULL REFERENCES decisions(id),
    later_decision_id   INTEGER NOT NULL REFERENCES decisions(id),
    earlier_activity_id INTEGER REFERENCES activities(id) ON DELETE SET NULL,
    later_activity_id   INTEGER REFERENCES activities(id) ON DELETE SET NULL,
    ask_id              INTEGER REFERENCES asks(id) ON DELETE SET NULL,
    aligned_at          TIMESTAMP,
    notice_verdict      TEXT CHECK (notice_verdict IS NULL OR notice_verdict IN ('conflict', 'supersede')),
    notice_reason       TEXT,
    notice_at           TIMESTAMP,
    notice_delivered_at TIMESTAMP,
    notice_session_id   TEXT,
    turn_ended_at       TIMESTAMP,
    nudged_at           TIMESTAMP,
    nudged_session_id   TEXT,
    created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (earlier_decision_id, later_decision_id),
    CHECK (earlier_decision_id < later_decision_id)
);
CREATE INDEX idx_conflict_pairs_later ON conflict_pairs(later_decision_id);
CREATE INDEX idx_conflict_pairs_earlier_activity ON conflict_pairs(earlier_activity_id);
CREATE INDEX idx_conflict_pairs_later_activity ON conflict_pairs(later_activity_id);
CREATE INDEX idx_conflict_pairs_ask ON conflict_pairs(ask_id) WHERE ask_id IS NOT NULL;

CREATE TABLE conflict_replies (
    pair_id     INTEGER NOT NULL REFERENCES conflict_pairs(id) ON DELETE CASCADE,
    warning_id  INTEGER NOT NULL REFERENCES warnings(id) ON DELETE CASCADE,
    decision_id INTEGER NOT NULL REFERENCES decisions(id),
    activity_id INTEGER REFERENCES activities(id) ON DELETE SET NULL,
    session_id  TEXT,
    verdict     TEXT NOT NULL,
    reason      TEXT NOT NULL,
    linked      INTEGER NOT NULL DEFAULT 0 CHECK (linked IN (0, 1)),
    replied_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (pair_id, warning_id)
);
CREATE INDEX idx_conflict_replies_warning ON conflict_replies(warning_id);
CREATE INDEX idx_conflict_replies_session ON conflict_replies(session_id);

CREATE TABLE conflict_rechecks (
    decision_id       INTEGER PRIMARY KEY REFERENCES decisions(id) ON DELETE CASCADE,
    cause             TEXT NOT NULL CHECK (cause IN ('unsearched', 'cut')),
    writer_session_id TEXT,
    human_voice       INTEGER NOT NULL CHECK (human_voice IN (0, 1)),
    tries             INTEGER NOT NULL DEFAULT 0,
    created_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

ALTER TABLE warnings ADD COLUMN rechecked INTEGER NOT NULL DEFAULT 0 CHECK (rechecked IN (0, 1));
