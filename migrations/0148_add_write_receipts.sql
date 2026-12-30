-- Migration 0148: 記録の書き込みに、送った側が付けた番号の控えを残す
--
-- depends: 0132_warnings_near_decision
--
-- 背景:
--   書き込みの途中で接続が切れると、送った側には失敗に見えるが、記録は入っていることがある。
--   中身を見比べて確かめる方法は、保存のときに本文の番号の書き方を書き換えるので当てにならない。
--   送った側が付けた番号を記録と同じトランザクションで残し、送り直しのときに入ったかを確かめる。
--
-- 変更内容（表の追加だけで、既存の行には触れない）:
--   write_receipts
--     - write_id: 起動器が書き込み1回ごとに付ける番号。送り直しでは同じ番号を使う
--     - seq: その書き込みで作った記録の並び。同じ write_id の2回目の書き込みは主キーで弾かれる
--     - entity_type / entity_id: 作った記録

CREATE TABLE write_receipts (
    write_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (write_id, seq)
);
