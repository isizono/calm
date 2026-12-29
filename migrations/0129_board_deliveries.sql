-- Migration 0129: 掲示板の問いに返事を待つ期限と答えを頼んだ先を、返事に届けた印を持たせる
--
-- depends: 0111_add_board_questions
-- destructive: board_replies の全行を WHERE 無しで UPDATE するが、書くのはこの migration で足した列
--   （delivered_at）だけで、既にある値は変えない
--
-- 背景:
--   返事が付いたことは、問いを置いた窓が作業を開き直すか、題だけの新着の知らせに気づくかしないと
--   分からなかった。名指しの無い問いには答える役も締める役も無く、置いたまま全員が待っていた。
--   返事・答えの頼み・期限の知らせを、それぞれ1回だけ次の応答に載せるため、届けた印をDBに持つ。
--
-- 変更内容（列の追加と、既にある返事への印付け）:
--   board_questions
--     - reply_by: 返事を待つ期限。NULL（この変更より前の問い）は、答えを頼まず期限も知らせない
--     - reply_by_told_at: 期限を過ぎたことを問いの側の窓に知らせた時刻
--     - routed_activity_id / routed_match / routed_at: 答えを頼む作業と、選んだ理由の種類、選んだ時刻。
--       作業がNULLで時刻だけあるのは、近い作業がまだ無かった印
--     - request_delivered_at / request_delivered_session_id: 頼みを届けた時刻と窓
--   board_replies
--     - session_id: 返事を書いた窓（分からなければNULL）。自分の書いた返事を自分に届けないために使う
--     - delivered_at / delivered_session_id: 返事を届けた時刻と窓（窓を見分けられない接続に届けたら空文字）
--   既にある返事には届けた時刻を入れる（変更の前の返事を、まとめて届けないため）。
--   窓はNULLのままにし、返事で待っている窓を起こす動きと記録役の引き取りは、前の返事でも続ける。

ALTER TABLE board_questions ADD COLUMN reply_by TIMESTAMP;
ALTER TABLE board_questions ADD COLUMN reply_by_told_at TIMESTAMP;
ALTER TABLE board_questions ADD COLUMN routed_activity_id INTEGER REFERENCES activities(id) ON DELETE SET NULL;
ALTER TABLE board_questions ADD COLUMN routed_match TEXT;
ALTER TABLE board_questions ADD COLUMN routed_at TIMESTAMP;
ALTER TABLE board_questions ADD COLUMN request_delivered_at TIMESTAMP;
ALTER TABLE board_questions ADD COLUMN request_delivered_session_id TEXT;

ALTER TABLE board_replies ADD COLUMN session_id TEXT;
ALTER TABLE board_replies ADD COLUMN delivered_at TIMESTAMP;
ALTER TABLE board_replies ADD COLUMN delivered_session_id TEXT;

UPDATE board_replies SET delivered_at = CURRENT_TIMESTAMP;

CREATE INDEX idx_board_replies_undelivered ON board_replies(question_log_id) WHERE delivered_at IS NULL;
