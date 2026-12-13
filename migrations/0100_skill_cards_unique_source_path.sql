-- Migration 0100: 手順カードの取り込み元ファイルを1枚のカードに限る
--
-- depends: 0099_add_skill_cards
--
-- 背景:
-- 取り込み（import_file）は同じファイルが既にカードになっていないかを確かめてから
-- 書き込むが、確かめる処理と書き込む処理が別のトランザクションなので、同時に呼ばれると
-- 同じファイルから2枚のカードができうる。片方がファイルを退避すると、もう片方は
-- 無いファイルを指したままになる。取り込み元のパスを持つカードに限って一意にする。

CREATE UNIQUE INDEX IF NOT EXISTS idx_skill_cards_source_path
    ON skill_cards(source_path) WHERE source_path IS NOT NULL;
