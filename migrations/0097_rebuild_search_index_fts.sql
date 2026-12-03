-- Migration 0097: search_index_ftsを全量で作り直す（0096 と題付き決定の取り下げの直しの後始末）
--
-- depends: 0096_narrow_search_update_triggers
--
-- 背景:
--   次の2つの壊れ方で、search_index_fts に既に不整合が残っている可能性がある。
--   1. 取り下げ済みの記録を本文ごと更新したとき(インポートの更新など)、検索同期の
--      UPDATE トリガーが rowid=NULL で FTS5 に書き込み、後から作られた別の記録と
--      rowid が衝突する孤立行(0096 でトリガーを直した)。
--   2. 題付きの決定を取り下げるとき、FTS5 の delete に決定の本文でなく題を渡して
--      いたため、本文の語がその rowid に残り、題の語の件数が負になる
--      (retract_service の削除値を直した)。
--   どちらも新しく起きなくなったが、既にある行は直らない。
--
-- 変更内容:
--   0072 と同じ手順。contentless FTS5 は 'rebuild' が使えないので 'delete-all' で
--   全消去し、search_index の各行について元の表の現在値から入れ直す。式は各 INSERT
--   トリガーと同じ(decision は FTS の title に本文、body に理由)。search_index に
--   行の無い孤立行は入れ直されないので消える。元の行が無い search_index の行は入れない
--   (title/body が NULL の行を FTS5 に作らない。search_index の行そのものは vec_index と
--   一緒に消す必要があるので、ここでは残す)。
--   取り下げ済みなのに search_index に残っている行はここでは消さない(vec_index と
--   一緒に消す必要があり、件数は検索の健全性チェックで数える)。

INSERT INTO search_index_fts(search_index_fts) VALUES('delete-all');

INSERT INTO search_index_fts (rowid, title, body)
SELECT
  si.id,
  CASE si.source_type
    WHEN 'decision' THEN d.decision
    WHEN 'log' THEN l.title
    WHEN 'material' THEN m.title
    WHEN 'topic' THEN t.title
    WHEN 'activity' THEN a.title
  END,
  CASE si.source_type
    WHEN 'decision' THEN d.reason
    WHEN 'log' THEN l.content
    WHEN 'material' THEN m.content
    WHEN 'topic' THEN t.description
    WHEN 'activity' THEN a.description
  END
FROM search_index si
LEFT JOIN decisions d ON si.source_type = 'decision' AND si.source_id = d.id
LEFT JOIN discussion_logs l ON si.source_type = 'log' AND si.source_id = l.id
LEFT JOIN materials m ON si.source_type = 'material' AND si.source_id = m.id
LEFT JOIN discussion_topics t ON si.source_type = 'topic' AND si.source_id = t.id
LEFT JOIN activities a ON si.source_type = 'activity' AND si.source_id = a.id
WHERE COALESCE(d.id, l.id, m.id, t.id, a.id) IS NOT NULL;
