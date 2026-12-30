-- Migration 0108: 返事の欄に「人に問うた」を持たせる
--
-- depends: 0107_add_warnings
--
-- 背景:
--   警告を受けた窓が返事の道具を使わず、ターンの終わりの出力で人に問うて止まることがある。
--   これは返事でも見逃しでもないので、返らない警告として台帳に積まず、別の状態として残す。
--
-- 変更内容:
--   - asked_human_at: 返事の無いままターンを終えた窓が、最後の出力で人に頼みを出していた時刻
--   - asked_human_text: そのとき抜き出した頼みの本文（警告と関係ある頼みかを後から見分けるため）

ALTER TABLE warnings ADD COLUMN asked_human_at TIMESTAMP DEFAULT NULL;
ALTER TABLE warnings ADD COLUMN asked_human_text TEXT DEFAULT NULL;
