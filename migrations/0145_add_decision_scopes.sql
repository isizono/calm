-- Migration 0145: 人の指示が効く範囲を残す表を足す
--
-- depends: 0133_add_human_words
--
-- 背景:
--   人の指示を決定に残すとき、どこまで効くかを書く欄が無かった。「今日はテストを省いていい」が
--   決まりとして残ると、別の作業の窓も同じように省いていた。
--
-- 変更内容（表を足すだけで、既存の表には触らない）:
--   - decision_scopes: 決定1件につき1行。scope は activity（その作業だけ）・repo（そのリポジトリだけ）・
--     all（どの作業でも）。範囲を選ばずに残した決定（この表より前の決定など）には行が無い
--   - activity_id: scope が activity のときの作業。書いた窓が作業を開いていなければNULLで、
--     どの作業の範囲にも入らない
--   - repo: scope が repo のときのリポジトリ。gitリモートoriginの "owner/name"、無ければ本体のフォルダ、
--     または書いた窓が渡した名前

CREATE TABLE decision_scopes (
    decision_id INTEGER PRIMARY KEY REFERENCES decisions (id) ON DELETE CASCADE,
    scope TEXT NOT NULL CHECK (scope IN ('activity', 'repo', 'all')),
    activity_id INTEGER DEFAULT NULL,
    repo TEXT DEFAULT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((scope = 'repo') = (repo IS NOT NULL)),
    CHECK (scope = 'activity' OR activity_id IS NULL)
);
CREATE INDEX idx_decision_scopes_repo ON decision_scopes (decision_id) WHERE scope = 'repo';
