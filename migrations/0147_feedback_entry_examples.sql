-- Migration 0147: 教訓に、当たる場面と当たらない場面の例を持たせる
--
-- depends: 0121_add_mechanism_status 0132_warnings_near_decision
--
-- 背景:
--   教訓を書いた時に、条件が本当に当たるかを試していなかった。届かない条件や、関係ない時に
--   割り込む条件がそのまま残っていた。例を持たせ、書く時と条件を直す時に当てて確かめる。
--
-- 変更内容（NULL許容の列の追加で、既存の行は変えない）:
--   - examples_json: {"hit": [場面, ...], "miss": [場面, ...]} のJSON文字列。形と検査は
--     src/services/feedback_scenes.py。NULL は、例を求める前に書かれたまま条件を直していない教訓

ALTER TABLE feedback_entries ADD COLUMN examples_json TEXT DEFAULT NULL;
