-- Migration 0120: 動いた版の切り替わりと、版に入った直しが動いたかの確かめを残す
--
-- depends: 0115_add_close_answers
--
-- 背景:
--   直しを含む版が入っても、サーバーがその版で動いているか、直しが実際に動いたかを誰も見ていなかった。
--   起きていないのか動いていないのかが分からないまま、数か月後に気づくことがあった。
--
-- 変更内容:
--   server_versions: サーバーが起動したときの版。前の起動と違うときだけ1行足す
--   fix_checks: 版に同梱された直し（src/fix_checks/<name>.yaml）と、見直し日を過ぎた試しの機能ごとの、
--     確かめの状態と結果。直しの中身は版に同梱したファイルが持ち、ここには名前だけを置く
--   どちらも新しい表で、既存の行は変えない。

CREATE TABLE server_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version TEXT NOT NULL,
    started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE fix_checks (
    name TEXT PRIMARY KEY,
    version TEXT NOT NULL,
    first_seen_at TIMESTAMP NOT NULL,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'worked', 'not_working', 'not_applicable', 'baseline')),
    notify_at TIMESTAMP NOT NULL,
    note TEXT,
    checked_at TIMESTAMP,
    checked_by TEXT
);
