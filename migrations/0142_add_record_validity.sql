-- Migration 0142: 資材・決定・ログに、いつ時点の話か・終わりの日・前提の版を持たせる
--
-- depends: 0120_add_fix_checks
--
-- 背景:
--   機械の一時的な状態や、特定の版での手順を書いた記録が、期限を過ぎても版が変わっても
--   そのまま引かれ、読んだ側は文の中の日付に気づかない限り古いと分からなかった。
--
-- 変更内容（表の追加だけで、既存の行は変えない。行の無い記録はこれまでどおり）:
--   record_validity: 記録1件につき高々1行
--     - as_of: いつ時点の話か（YYYY-MM-DD）
--     - valid_until: 終わりの日（YYYY-MM-DD。この日まで有効）
--     - versions: 前提の版。{道具の名前: 版} のJSON
--     - told_by: 外の人の話を写したとき、その人や場所
--     - session_id: 最後に書いた窓

CREATE TABLE record_validity (
    record_type TEXT NOT NULL CHECK (record_type IN ('decision', 'log', 'material')),
    record_id   INTEGER NOT NULL,
    as_of       TEXT DEFAULT NULL,
    valid_until TEXT DEFAULT NULL,
    versions    TEXT DEFAULT NULL,
    told_by     TEXT DEFAULT NULL,
    session_id  TEXT DEFAULT NULL,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    PRIMARY KEY (record_type, record_id)
);
