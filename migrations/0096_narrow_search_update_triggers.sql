-- Migration 0096: 検索同期のUPDATEトリガーを本文の列だけで、索引に行があるときだけ発火させる
--
-- depends: 0095_goal_conditions_bound_records_checked
--
-- 背景:
--   trg_search_*_update(topic・activity・decision・log・material)は列を問わず
--   AFTER UPDATE で発火し、FTS5のdeleteと再挿入を毎回行っていた。retracted_at や
--   updated_at、activities.status だけを変えるUPDATEでも走る。
--   取り下げで search_index の行が物理削除された記録にこれが走ると、
--   `(SELECT id FROM search_index WHERE ...)` が NULL を返し、
--   `INSERT INTO search_index_fts (rowid, ...) VALUES (NULL, ...)` で FTS5 が rowid を
--   自動採番する。その rowid は後から作られる別の記録の search_index.id と衝突し、
--   取り下げた記録の語で無関係な記録が検索に当たる(0072 で直したのと同じ壊れ方)。
--   これまでは呼ぶ側(un-retract の順序、pin の更新時刻、update_material の拒否)で
--   個別に避けていて、インポートの更新には防ぎが無かった。
--
-- 変更内容:
--   5つの UPDATE トリガーを、FTS に入れる列と search_index.title を作る列に絞った
--   `AFTER UPDATE OF ...` に作り直し、`WHEN EXISTS (search_index の行)` を付ける。
--   本文の式(FTS の title・body、search_index.title)は作り直し前と同じ。
--   INSERT・DELETE トリガーは変えない。既にある孤立行は 0097 の全量再構築で消す。

DROP TRIGGER IF EXISTS trg_search_topics_update;
CREATE TRIGGER trg_search_topics_update
AFTER UPDATE OF title, description ON discussion_topics
WHEN EXISTS (SELECT 1 FROM search_index WHERE source_type = 'topic' AND source_id = NEW.id)
BEGIN
  INSERT INTO search_index_fts (search_index_fts, rowid, title, body)
  VALUES ('delete',
    (SELECT id FROM search_index WHERE source_type = 'topic' AND source_id = OLD.id),
    OLD.title, OLD.description);
  UPDATE search_index
  SET title = NEW.title
  WHERE source_type = 'topic' AND source_id = NEW.id;
  INSERT INTO search_index_fts (rowid, title, body)
  VALUES (
    (SELECT id FROM search_index WHERE source_type = 'topic' AND source_id = NEW.id),
    NEW.title, NEW.description);
END;

DROP TRIGGER IF EXISTS trg_search_activities_update;
CREATE TRIGGER trg_search_activities_update
AFTER UPDATE OF title, description ON activities
WHEN EXISTS (SELECT 1 FROM search_index WHERE source_type = 'activity' AND source_id = NEW.id)
BEGIN
  INSERT INTO search_index_fts (search_index_fts, rowid, title, body)
  VALUES ('delete',
    (SELECT id FROM search_index WHERE source_type = 'activity' AND source_id = OLD.id),
    OLD.title, OLD.description);
  UPDATE search_index
  SET title = NEW.title
  WHERE source_type = 'activity' AND source_id = NEW.id;
  INSERT INTO search_index_fts (rowid, title, body)
  VALUES (
    (SELECT id FROM search_index WHERE source_type = 'activity' AND source_id = NEW.id),
    NEW.title, NEW.description);
END;

DROP TRIGGER IF EXISTS trg_search_decisions_update;
CREATE TRIGGER trg_search_decisions_update
AFTER UPDATE OF title, decision, reason ON decisions
WHEN EXISTS (SELECT 1 FROM search_index WHERE source_type = 'decision' AND source_id = NEW.id)
BEGIN
  INSERT INTO search_index_fts (search_index_fts, rowid, title, body)
  VALUES ('delete',
    (SELECT id FROM search_index WHERE source_type = 'decision' AND source_id = OLD.id),
    OLD.decision, OLD.reason);
  UPDATE search_index
  SET title = COALESCE(NEW.title, NEW.decision)
  WHERE source_type = 'decision' AND source_id = NEW.id;
  INSERT INTO search_index_fts (rowid, title, body)
  VALUES (
    (SELECT id FROM search_index WHERE source_type = 'decision' AND source_id = NEW.id),
    NEW.decision, NEW.reason);
END;

DROP TRIGGER IF EXISTS trg_search_logs_update;
CREATE TRIGGER trg_search_logs_update
AFTER UPDATE OF title, content ON discussion_logs
WHEN EXISTS (SELECT 1 FROM search_index WHERE source_type = 'log' AND source_id = NEW.id)
BEGIN
  INSERT INTO search_index_fts (search_index_fts, rowid, title, body)
  VALUES ('delete',
    (SELECT id FROM search_index WHERE source_type = 'log' AND source_id = OLD.id),
    OLD.title, OLD.content);
  UPDATE search_index
  SET title = NEW.title
  WHERE source_type = 'log' AND source_id = NEW.id;
  INSERT INTO search_index_fts (rowid, title, body)
  VALUES (
    (SELECT id FROM search_index WHERE source_type = 'log' AND source_id = NEW.id),
    NEW.title, NEW.content);
END;

DROP TRIGGER IF EXISTS trg_search_materials_update;
CREATE TRIGGER trg_search_materials_update
AFTER UPDATE OF title, content ON materials
WHEN EXISTS (SELECT 1 FROM search_index WHERE source_type = 'material' AND source_id = NEW.id)
BEGIN
  INSERT INTO search_index_fts (search_index_fts, rowid, title, body)
  VALUES ('delete',
    (SELECT id FROM search_index WHERE source_type = 'material' AND source_id = OLD.id),
    OLD.title, OLD.content);
  UPDATE search_index
  SET title = NEW.title
  WHERE source_type = 'material' AND source_id = NEW.id;
  INSERT INTO search_index_fts (rowid, title, body)
  VALUES (
    (SELECT id FROM search_index WHERE source_type = 'material' AND source_id = NEW.id),
    NEW.title, NEW.content);
END;
