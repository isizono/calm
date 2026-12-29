-- Migration 0112: 配っている決まりの版と、各セッションに渡した版を残す
--
-- depends: 0111_add_board_questions
--
-- 背景:
--   利用ガイド・タグの注意書き・常時の振る舞いは、セッションが開いたときや初めてタグに触れたときに
--   一度だけ渡る。書き換えても、開いたままのセッションは前に読んだ文のまま動き続けていた。
--   変わった行だけを届けるには、そのセッションに渡した文を、サーバーが替わった後も引けるようにする
--   必要がある。
--
-- 変更内容:
--   rule_versions: 決まりの文を、書き換わるたびに版を1つ上げて1行ずつ残す。nameは、利用ガイドなら
--     配り先の種類、タグの注意書きならタグ、常時の振る舞いなら空文字
--   session_rules: セッション（起動器の識別子）ごとに、最後に渡した版
--   どちらも新しい表で、既存の行は変えない。

CREATE TABLE rule_versions (
    kind TEXT NOT NULL CHECK (kind IN ('guide', 'habits', 'tag_notes')),
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    body TEXT NOT NULL,
    changed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (kind, name, version)
);

CREATE TABLE session_rules (
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    given_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (session_id, kind, name),
    FOREIGN KEY (kind, name, version) REFERENCES rule_versions(kind, name, version)
);

CREATE INDEX idx_session_rules_version ON session_rules(kind, name, version);
