-- Migration 0123: 警告の行に、結末を分けるための列を足す
--
-- depends: 0109_stop_notice 0114_warnings_wake 0115_add_close_answers
--
-- 背景:
--   返らなかった警告の中に、窓を見分けられず返事を待てない分・元の決定が取り下げられたか
--   置き換えられて用が済んだ分・関係ない作業に当たった分・届いた直後に窓が落ちた分が混ざり、
--   どの窓の届け方を直すか、どの条件を絞るかが数から決まらなかった。
--
-- 変更内容（列の追加と、既存の行への印付け。返事の内容は変えない）:
--   - off_target: 返事が「当たっていない」（関係ない作業に当たった警告）。verdict は compatible のまま持つ
--   - match_kind: 相手の欄が、どの条件で見つかったか
--   - window_kind: 書いた・届いた・返した窓の種類（最後に分かったもの）
--   - last_shown_at: 返事待ちを最後に見せた時刻（初回は delivered_at。1分に1回まで書く）
--   - read_at: 届いた後に、その窓がもう一度CALMを呼んだ時刻（読まれた印）
--   - obsolete_at / obsolete_cause: 返事の無いまま、元の決定が取り下げられた・置き換えられた時刻と理由
--   - 既存の行: 窓の識別が無い書いた窓の欄を返事不明に、元の決定が消えた欄を用済みにする。届いた後に
--     CALMを呼んでいた窓の欄には読まれた印を付ける（付けないと、返さなかった分が読まれた印なしに落ちる）
--   - 人の止める指示の行（human_words）は、決定が置き換えられただけでは用済みにしない

ALTER TABLE warnings ADD COLUMN off_target INTEGER NOT NULL DEFAULT 0 CHECK (off_target IN (0, 1));
ALTER TABLE warnings ADD COLUMN match_kind TEXT DEFAULT NULL
    CHECK (match_kind IS NULL OR match_kind IN ('line', 'superseded', 'near'));
ALTER TABLE warnings ADD COLUMN window_kind TEXT DEFAULT NULL;
ALTER TABLE warnings ADD COLUMN last_shown_at TIMESTAMP DEFAULT NULL;
ALTER TABLE warnings ADD COLUMN read_at TIMESTAMP DEFAULT NULL;
ALTER TABLE warnings ADD COLUMN obsolete_at TIMESTAMP DEFAULT NULL;
ALTER TABLE warnings ADD COLUMN obsolete_cause TEXT DEFAULT NULL
    CHECK (obsolete_cause IS NULL OR obsolete_cause IN ('retracted', 'superseded'));

UPDATE warnings SET last_shown_at = delivered_at WHERE delivered_at IS NOT NULL;

UPDATE warnings SET read_at = (SELECT s.last_tool_call_at FROM sessions s WHERE s.session_id = warnings.delivered_session_id)
WHERE delivered_at IS NOT NULL
  AND (SELECT s.last_tool_call_at FROM sessions s WHERE s.session_id = warnings.delivered_session_id) > delivered_at;

UPDATE warnings SET window_kind = COALESCE(
    (SELECT CASE WHEN s.harness = 'codex' THEN 'codex' WHEN s.mode = 'headless' THEN 'headless'
                 WHEN s.harness = 'claude_code' THEN 'claude_code' ELSE 'other' END
     FROM sessions s
     WHERE s.session_id = COALESCE(warnings.replied_session_id, warnings.delivered_session_id, warnings.session_id)),
    'unlisted')
WHERE COALESCE(replied_session_id, delivered_session_id, CASE WHEN role = 'writer' THEN session_id END) IS NOT NULL;

UPDATE warnings SET window_kind = 'unidentified' WHERE role = 'writer' AND session_id IS NULL;

UPDATE warnings SET missed_at = CURRENT_TIMESTAMP, missed_cause = 'unknown_no_identity'
WHERE role = 'writer' AND session_id IS NULL AND replied_at IS NULL AND missed_at IS NULL
  AND answered_in_conversation_at IS NULL AND asked_human_at IS NULL;

UPDATE warnings SET obsolete_at = CURRENT_TIMESTAMP, obsolete_cause =
    CASE WHEN (SELECT retracted_at FROM decisions d WHERE d.id = warnings.decision_id) IS NOT NULL
         THEN 'retracted' ELSE 'superseded' END
WHERE replied_at IS NULL AND answered_in_conversation_at IS NULL
  AND ((SELECT retracted_at FROM decisions d WHERE d.id = warnings.decision_id) IS NOT NULL
       OR human_words IS NULL AND EXISTS (
                  SELECT 1 FROM decision_supersedes ds JOIN decisions n ON n.id = ds.source_id
                  WHERE ds.target_id = warnings.decision_id AND ds.kind = 'replaces' AND n.retracted_at IS NULL));

UPDATE signal_events SET status = 'dismissed',
    context = json_set(context, '$.obsolete', (
        SELECT w.obsolete_cause FROM warnings w WHERE w.id = json_extract(signal_events.context, '$.warning_id')))
WHERE kind = 'custom:unanswered_warning' AND status = 'new' AND occurrence_count = 1
  AND json_extract(context, '$.warning_id') IN (SELECT id FROM warnings WHERE obsolete_at IS NOT NULL);
