-- Migration 0107: 数え上げ(session_mark_counters)の名前に cwd_read を足す
--
-- depends: 0106_add_session_notes
-- destructive: session_mark_countersの名前のCHECKを広げるため新しい表へ全行を写したうえで旧表をDROP TABLEする（行はそのまま）
--
-- 背景:
--   見回りは、launcherが作業フォルダを読めなかった回(cwd_unavailable)がランタイムの
--   読み取りの過半数になったら知らせる。その分母に、作業フォルダを読めたと報告した
--   ヘッダー(cwd_miss が0)の数を数える。
--
-- スキーマ:
--   session_mark_counters  name に cwd_read（作業フォルダを読めたと報告したヘッダーの数）を足す

CREATE TABLE session_mark_counters_new (
  day TEXT NOT NULL,
  harness TEXT NOT NULL,
  name TEXT NOT NULL CHECK (name IN (
    'marks_written', 'cwd_unavailable', 'cwd_read', 'header_rejected', 'write_failed',
    'matched_strong', 'matched_medium', 'notes_queued', 'notes_delivered', 'urgent_asks',
    'match_failed', 'deliver_failed', 'jobs_dropped')),
  count INTEGER NOT NULL DEFAULT 0 CHECK (count >= 0),
  PRIMARY KEY (day, harness, name)
);
INSERT INTO session_mark_counters_new (day, harness, name, count)
  SELECT day, harness, name, count FROM session_mark_counters;
DROP TABLE session_mark_counters;
ALTER TABLE session_mark_counters_new RENAME TO session_mark_counters;
