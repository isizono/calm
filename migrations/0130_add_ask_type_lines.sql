-- Migration 0130: askに問いの型・1件ごとの危なさ・人の答え方を残す
--
-- depends: 0105_asks_withdraw_kind
--
-- 背景:
--   人に聞くか聞かずに決めるかの線は、窓ごとに読む決まりの文章にしか無く、読まない窓では
--   毎回おすすめどおりに答えられてきた種類の問いでも人を待って止まっていた。問いの型ごとに
--   人の答え方を数え、聞かなくてよい型かをサーバーがその場で判定できるようにする。
--
-- 変更内容:
--   - ask_type: 問いを積むClaudeが選ぶ型。NULLは型の無い問い（自動で積んだ問い・メタask・既存の行）で、
--     判定にも数えにも使わない
--   - risks: 積むClaudeが書いた、戻せない・外に出る・費用がかかる、のうち当てはまるもの（JSON配列）。
--     []は「どれも当てはまらない」と確かめた印、NULLは確かめていない
--   - answer_signal: 人の答え方。entrusted=任せた、as_recommended=おすすめどおり、already_done=本人が先に
--     済ませた、needless=聞かなくてよかった、overrode=おすすめを覆した。NULLは数えない
--   - signal_at: その答え方が出た時刻
--   - settled_by_line: 1なら、人に聞かずおすすめで答え済みにした問い
--   判定の結果は保存せず、読むたびに数える。どれも列の追加だけで、既存の行は埋めない。

ALTER TABLE asks ADD COLUMN ask_type TEXT CHECK (ask_type IS NULL OR ask_type IN (
  'merge', 'cleanup', 'proceed', 'naming', 'design_detail', 'design_core', 'taste', 'outside', 'fact'));
ALTER TABLE asks ADD COLUMN risks TEXT;
ALTER TABLE asks ADD COLUMN answer_signal TEXT CHECK (answer_signal IS NULL OR answer_signal IN (
  'entrusted', 'as_recommended', 'already_done', 'needless', 'overrode'));
ALTER TABLE asks ADD COLUMN signal_at TIMESTAMP;
ALTER TABLE asks ADD COLUMN settled_by_line INTEGER NOT NULL DEFAULT 0 CHECK (settled_by_line IN (0, 1));
