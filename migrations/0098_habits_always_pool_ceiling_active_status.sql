-- Migration 0098: habits always層プールのDB天井トリガーを status='active' だけで数える
--
-- depends: 0097_rebuild_search_index_fts
--
-- 背景:
--   0065 の天井トリガー2本は `active = 1 AND trigger_mode = 'always'` で合計を数え、
--   status を見ない。アプリ層（habit_service の昇格ゲート）と配信は
--   `active = 1 AND status = 'active'` だけを数えるので、archived の always habit が
--   多いと、アプリのゲートを通った更新が DB の天井で落ち、利用者には理由の読めない
--   DATABASE_ERROR が返る（例: 有効1300字・archived 700字で90字を昇格すると、
--   アプリは1390字で通し、DBは2090字と見て拒否する）。
--
-- 変更内容:
--   2本を DROP して、同じ名前・同じラチェット（2000字を超え、かつ増えるときだけ拒否）で
--   作り直す。違いは次の3点だけ。
--   - 合計の条件に `status = 'active'` を加える（アプリ層・配信と同じ集合）
--   - NEW/OLD がプールに入るかの判定にも status を加える
--   - UPDATE トリガーの `OF` に status を加え、archived→active の復帰も見張る
--
-- 注意（将来のmigration作者向け）:
--   0065 と同じく、habits を DROP+RENAME で再構築する migration を書くときは、
--   本トリガー2本の再作成を同じ migration に含めること。

DROP TRIGGER IF EXISTS trg_habits_always_pool_ratchet_ceiling_ins;
DROP TRIGGER IF EXISTS trg_habits_always_pool_ratchet_ceiling_upd;

CREATE TRIGGER trg_habits_always_pool_ratchet_ceiling_ins
BEFORE INSERT ON habits
FOR EACH ROW
WHEN NEW.active = 1 AND NEW.status = 'active' AND NEW.trigger_mode = 'always'
BEGIN
    SELECT RAISE(ABORT, 'always pool ratchet ceiling (2000 chars) exceeded')
    WHERE (
        (SELECT COALESCE(SUM(LENGTH(content)), 0) FROM habits
         WHERE active = 1 AND status = 'active' AND trigger_mode = 'always')
        + LENGTH(NEW.content)
    ) > 2000;
END;

CREATE TRIGGER trg_habits_always_pool_ratchet_ceiling_upd
BEFORE UPDATE OF content, active, trigger_mode, status ON habits
FOR EACH ROW
WHEN NEW.active = 1 AND NEW.status = 'active' AND NEW.trigger_mode = 'always'
BEGIN
    SELECT RAISE(ABORT, 'always pool ratchet ceiling (2000 chars) exceeded and increasing')
    WHERE (
        (SELECT COALESCE(SUM(LENGTH(content)), 0) FROM habits
         WHERE active = 1 AND status = 'active' AND trigger_mode = 'always')
        - (CASE WHEN OLD.active = 1 AND OLD.status = 'active' AND OLD.trigger_mode = 'always'
                THEN LENGTH(OLD.content) ELSE 0 END)
        + LENGTH(NEW.content)
    ) > 2000
    AND (
        (SELECT COALESCE(SUM(LENGTH(content)), 0) FROM habits
         WHERE active = 1 AND status = 'active' AND trigger_mode = 'always')
        - (CASE WHEN OLD.active = 1 AND OLD.status = 'active' AND OLD.trigger_mode = 'always'
                THEN LENGTH(OLD.content) ELSE 0 END)
        + LENGTH(NEW.content)
    ) > (SELECT COALESCE(SUM(LENGTH(content)), 0) FROM habits
         WHERE active = 1 AND status = 'active' AND trigger_mode = 'always');
END;
