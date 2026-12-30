-- Migration 0141: 仕事の進みで止まりを測り、自動で閉じた結果と、窓に渡した片付けを残す
--
-- depends: 0102_activities_stop_reason 0131_add_done_checks
--
-- 背景:
--   止まりの長さは updated_at で測っていたので、説明の書き直しや一括の整理で時計が巻き戻った。
--   自動で閉じた作業に誰かが入り直しても残らず、閉じた当たり外れが分からなかった。判定だけ・人の確認だけが
--   残った作業や、返事の無い人待ちは、片付ける担い手がCALMの外にあり、無い環境では溜まるだけだった。
--
-- 変更内容（列と表の追加。既存の列は書き換えない）:
--   - activities.resumed_at: 作業を始めた・閉じた作業を動かし直した時刻。前からある行は、自動で閉じた後に
--     開いているものだけ updated_at を入れ、ほかはNULL
--   - activities.idle_floor_at: 自動で閉じるまでの日数を、これより前からは数えない時刻。いま開いている行に updated_at を
--     入れ、新しい行はNULL。測り方が変わった直後に、行を触ったことで延びていた作業がまとめて閉じないようにする
--   - auto_closes: サーバーが動きの無さで閉じた1回につき1行。reopened_at は誰かが入り直した時刻。
--     これまでに閉じた分は、行に残っている最後の1回だけを写す（入り直した時刻は残っていないので updated_at）
--   - tidy_handouts: 作業を開いた窓に渡した片付け1件。outcome はその後にどうなったか

ALTER TABLE activities ADD COLUMN resumed_at TIMESTAMP DEFAULT NULL;
ALTER TABLE activities ADD COLUMN idle_floor_at TIMESTAMP DEFAULT NULL;

CREATE TABLE auto_closes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL CHECK (kind IN ('oneoff', 'stale', 'project', 'unknown')),
    status      TEXT NOT NULL,
    idle_days   INTEGER,
    closed_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    reopened_at TIMESTAMP
);
CREATE INDEX idx_auto_closes_activity ON auto_closes(activity_id);

INSERT INTO auto_closes (activity_id, kind, status, closed_at, reopened_at)
SELECT id,
       CASE WHEN closed_reason LIKE '一回きりの相談・調査で、%' THEN 'oneoff' ELSE 'unknown' END,
       CASE WHEN closed_reason LIKE '%（済み: %' THEN 'completed' ELSE 'shelved' END,
       closed_at,
       CASE WHEN status IN ('pending', 'in_progress', 'snoozed') THEN updated_at END
FROM activities
WHERE closed_by = 'auto' AND closed_reason LIKE '%日動きが無かったため自動で閉じた%'
ORDER BY closed_at, id;

UPDATE activities SET resumed_at = updated_at
WHERE closed_by = 'auto' AND status IN ('pending', 'in_progress', 'snoozed');

UPDATE activities SET idle_floor_at = updated_at WHERE status IN ('pending', 'in_progress', 'snoozed');

CREATE TABLE tidy_handouts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL CHECK (kind IN ('judge', 'confirm', 'ask', 'stop', 'conflict', 'unsettled', 'close')),
    target_id       INTEGER NOT NULL,
    other_id        INTEGER NOT NULL DEFAULT 0,
    session_id      TEXT,
    shown_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    outcome         TEXT CHECK (outcome IS NULL OR outcome IN ('done', 'shelved', 'kept', 'unhandled')),
    done_at         TIMESTAMP,
    done_session_id TEXT,
    CHECK ((outcome IS NOT NULL AND outcome <> 'unhandled') = (done_at IS NOT NULL))
);
CREATE INDEX idx_tidy_handouts_target ON tidy_handouts(kind, target_id, other_id);
CREATE INDEX idx_tidy_handouts_open ON tidy_handouts(shown_at) WHERE outcome IS NULL;
