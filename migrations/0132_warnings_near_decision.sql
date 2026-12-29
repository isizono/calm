-- Migration 0132: 警告の行に、関係を返してもらう近い決定を持たせる
--
-- depends: 0107_add_warnings 0123_warning_outcomes
--
-- 背景:
--   新しい決定が古い決定をやめさせる物でも、書き手が置き換えの印を付け忘れると、古い決定が
--   有効なまま後の窓に渡っていた。似た決定を並べるだけでは印が付かず、付け忘れの数も分からなかった。
--
-- 変更内容（NULL 許容の列と索引の追加で、既存の行は変えない）:
--   - near_decision_id: 書いた窓の欄（role='writer'）のうち、近い決定1件との関係を返してもらう欄が指す決定。
--     新しい決定1件につき近い決定の数だけ行を置く。NULL はこれまでどおり、食い違うかもしれない作業の欄

ALTER TABLE warnings ADD COLUMN near_decision_id INTEGER DEFAULT NULL REFERENCES decisions(id);
CREATE INDEX idx_warnings_near_decision ON warnings(near_decision_id) WHERE near_decision_id IS NOT NULL;
