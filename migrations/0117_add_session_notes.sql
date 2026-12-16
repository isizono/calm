-- Migration 0106: 同じものを触っている別のセッションの知らせ(session_notes)を積む表を足し、数え上げの名前を増やす
--
-- depends: 0105_add_session_marks
-- destructive: session_mark_countersの名前のCHECKを広げるため新しい表へ全行を写したうえで旧表をDROP TABLEする（行はそのまま）
--
-- 背景:
--   セッションの目印(session_marks)を他の生きているセッションの目印と突き合わせ、
--   強い一致（同じエラー・同じ外部リソース・同じリポジトリのファイル2件以上・同じ作業へのcheck_in）を
--   宛先のセッションの次のツール呼び出しの応答の末尾で知らせる。突き合わせは応答の外で行い、
--   知らせはこの表に積んでから届ける。ローカルとリモートのサーバーは別プロセスでDBだけを
--   共有するので、積んだ側と届ける側が違っても届くよう、表に置く。
--
-- スキーマ:
--   session_notes  積んだ知らせ。1行が1件
--     recipient_session_id   宛先のセッション（台帳の識別子）。接続IDの無いリモートへ
--                            check_inの応答で渡した分はNULL（作業単位で数える）
--     recipient_activity_id  宛先の作業（積んだときのlast_checkin_activity_id、無ければNULL）
--     peer_session_id        知らせの中で言及する相手のセッション
--     peer_activity_id       相手の作業（無ければNULL）
--     strength               一致の強さ。積むのは strong だけ
--     kind / fingerprint / label  一致した目印の種類・照合キー・表示名。kind の activity は
--                            同じ作業へのcheck_in、file は同じリポジトリのファイル2件以上の重なり
--                            （fingerprint はリポジトリ、label は件数と代表のファイル）
--     pair_key               同じ組では1回だけにするための鍵（自分の作業・相手の作業・目印の種類と指紋。
--                            作業が無ければセッションで代用）。一意
--     urgent                 incident・outage・障害のタグが付いた一致（askも1件積む）
--     created_at / delivered_at  積んだ時刻・届けた時刻
--     capped_at              1日の上限を超えて届けなかった時刻（その分は名簿の理由にだけ出る）
--   session_mark_counters  name に matched_strong・matched_medium（突き合わせで見つけた一致の相手数）、
--                          notes_queued（積んだ数）、notes_delivered（届けた数）、urgent_asks（積んだask）、
--                          match_failed・deliver_failed（突き合わせ・届けの失敗）、jobs_dropped（書き手の
--                          別スレッドの待ちがあふれて捨てた仕事）を足す

CREATE TABLE session_notes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  recipient_session_id TEXT,
  recipient_activity_id INTEGER,
  peer_session_id TEXT NOT NULL,
  peer_activity_id INTEGER,
  strength TEXT NOT NULL CHECK (strength IN ('strong')),
  kind TEXT NOT NULL CHECK (kind IN ('file', 'error', 'resource', 'activity')),
  fingerprint TEXT NOT NULL CHECK (length(fingerprint) BETWEEN 1 AND 600),
  label TEXT NOT NULL CHECK (length(label) BETWEEN 1 AND 300),
  pair_key TEXT NOT NULL UNIQUE,
  urgent INTEGER NOT NULL DEFAULT 0 CHECK (urgent IN (0, 1)),
  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  delivered_at TIMESTAMP,
  capped_at TIMESTAMP,
  CHECK (delivered_at IS NULL OR capped_at IS NULL)
);
CREATE INDEX idx_session_notes_pending ON session_notes(recipient_session_id)
  WHERE delivered_at IS NULL AND capped_at IS NULL;
CREATE INDEX idx_session_notes_delivered ON session_notes(recipient_session_id, delivered_at);

CREATE TABLE session_mark_counters_new (
  day TEXT NOT NULL,
  harness TEXT NOT NULL,
  name TEXT NOT NULL CHECK (name IN (
    'marks_written', 'cwd_unavailable', 'header_rejected', 'write_failed',
    'matched_strong', 'matched_medium', 'notes_queued', 'notes_delivered', 'urgent_asks',
    'match_failed', 'deliver_failed', 'jobs_dropped')),
  count INTEGER NOT NULL DEFAULT 0 CHECK (count >= 0),
  PRIMARY KEY (day, harness, name)
);
INSERT INTO session_mark_counters_new (day, harness, name, count)
  SELECT day, harness, name, count FROM session_mark_counters;
DROP TABLE session_mark_counters;
ALTER TABLE session_mark_counters_new RENAME TO session_mark_counters;
