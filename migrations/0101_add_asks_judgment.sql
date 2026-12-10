-- Migration 0101: asksに判断の履歴（どこで聞いたか・推奨・選ばれた答え・誰が選んだか）を追加
--
-- depends: 0100_skill_cards_unique_source_path
--
-- 背景:
--   人に聞いて決めたことは、受け箱に積んだaskだけでなく、会話の中でその場で聞いて
--   決定として記録したものも同じ「問いと答え」である。後者はこれまでaskに残らず、
--   「誰が選んだか」「エージェントの推奨と人の選択がずれたか」がどこにも残らなかった。
--   聞くべきか・何を推奨すべきかを過去の判断から引けるよう、askに判断の履歴を持たせる。
--
-- 変更内容:
--   - origin: 'inbox'（受け箱に積んだask、既定）| 'inline'（会話の中で聞き、
--     add_decisionsで決定と一緒に記録したask）
--   - recommended: エージェントが推奨した答え（選択肢があればそのどれか）
--   - chosen: 選ばれた答え（選択肢があればそのどれか。自由回答なら空）
--   - decided_by: 'human'（人が選んだ）| 'claude'（人が任せた・Claudeが決めた）。不明は空
--
-- 既存データへの遡及適用は行わない:
--   既存のaskはorigin='inbox'で埋まり、ほかの列は空のまま残る。

ALTER TABLE asks ADD COLUMN origin TEXT NOT NULL DEFAULT 'inbox'
  CHECK (origin IN ('inbox', 'inline'));
ALTER TABLE asks ADD COLUMN recommended TEXT;
ALTER TABLE asks ADD COLUMN chosen TEXT;
ALTER TABLE asks ADD COLUMN decided_by TEXT
  CHECK (decided_by IS NULL OR decided_by IN ('human', 'claude'));
