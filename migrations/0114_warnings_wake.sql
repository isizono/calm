-- Migration 0114: 警告の行に、窓を起こした印・起こせない理由・会話で答えた印を持たせる
--
-- depends: 0111_add_board_questions
--
-- 背景:
--   止まっている窓は、次に人が話しかけるまで自分の作業に宛てた警告に気づかなかった。待機している
--   窓を警告でも起こすようにし、同じ警告で2度起こさないことと、起こした結果（返事が来たか）を
--   数えられることのために、起こした印を行に残す。起こせない相手の分は書いた窓が確かめるので、
--   決定を書いた時点で相手を起こせなかった理由も残す。返事の道具を使わずに人との会話で答えて
--   終えた窓は、返さなかった窓と見分けが付かなかったので、後から付けられる印を足す。
--
-- 変更内容（どれも NULL 許容の列の追加で、既存の行は変えない）:
--   - woken_at / woken_session_id: この警告で待機中の窓を起こした時刻と窓（1件につき1回）
--   - unreachable_reason: 決定を書いた時点で、相手の作業に起こせる窓が無かった理由
--   - answered_in_conversation_at: 窓が「人との会話で答えた」と印を付けた時刻。返事
--     （verdict・replied_at）は空のままで、伝えたことは reason、付けた窓は replied_session_id に持つ

ALTER TABLE warnings ADD COLUMN woken_at TIMESTAMP DEFAULT NULL;
ALTER TABLE warnings ADD COLUMN woken_session_id TEXT DEFAULT NULL;
ALTER TABLE warnings ADD COLUMN unreachable_reason TEXT DEFAULT NULL;
ALTER TABLE warnings ADD COLUMN answered_in_conversation_at TIMESTAMP DEFAULT NULL;
