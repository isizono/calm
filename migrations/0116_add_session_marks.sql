-- Migration 0105: セッションが今触っているものの目印(session_marks)と、その書き込みの数え上げ表を足す
--
-- depends: 0104_continue_request_skips_phase_confirmation
--
-- 背景:
--   同じものを触っている別のセッションに気づけるよう、各セッションが今触っている
--   リポジトリ・ブランチ・変更中のファイルと、ログに出たエラー・外部リソースを、
--   自己申告させずに残す。リポジトリ・ブランチ・ファイルはlauncherがリクエストの
--   ヘッダーで送り、エラー・外部リソースはサーバーがログの本文とタグから抜く。
--   秘密と個人情報は入れない（元の文字列は残さず、正規化した照合キーと表示名だけ）。
--
-- スキーマ:
--   session_marks  セッションごとの目印。(session_id, kind, fingerprint)で一意
--     session_id   セッション台帳(sessions)の識別子。サブエージェントの分は親の行に付ける。
--                  台帳の行より先に書かれることがあるので外部キーは張らない
--     activity_id  書いたときのそのセッションのlast_checkin_activity_id（無ければNULL）
--     kind         repo / branch / file / error / resource
--     fingerprint  照合キー。repoは小文字のowner/name、branchは"owner/name:ブランチ"、
--                  fileは"owner/name:相対パス"、errorは正規化した文のハッシュ、
--                  resourceは正規化した名前
--     label        表示名（errorは置き換え済みの文を短く切ったもの）
--     created_at   初めて書いた時刻 / updated_at 最後に書いた時刻
--   session_mark_counters  ランタイム(harness)ごと・日ごと(UTC)の数え上げ。黙って
--                  壊れていないかを見回りが読む
--     name  marks_written（書いた目印の数）/ cwd_unavailable（launcherが作業フォルダを
--           読めなかった回数）/ header_rejected（壊れた・大きすぎるヘッダー）/
--           write_failed（書き込みの失敗）
--
-- 掃除:
--   error・resourceは7日、repo・branch・fileは終わったセッションの分を7日で消す
--   （session_marks_service.cleanup_stale_marks）。

CREATE TABLE session_marks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  activity_id INTEGER,
  kind TEXT NOT NULL CHECK (kind IN ('repo', 'branch', 'file', 'error', 'resource')),
  fingerprint TEXT NOT NULL CHECK (length(fingerprint) BETWEEN 1 AND 600),
  label TEXT NOT NULL CHECK (length(label) BETWEEN 1 AND 300),
  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE (session_id, kind, fingerprint)
);
CREATE INDEX idx_session_marks_match ON session_marks(kind, fingerprint);
CREATE INDEX idx_session_marks_updated ON session_marks(kind, updated_at);

CREATE TABLE session_mark_counters (
  day TEXT NOT NULL,
  harness TEXT NOT NULL,
  name TEXT NOT NULL CHECK (name IN ('marks_written', 'cwd_unavailable', 'header_rejected', 'write_failed')),
  count INTEGER NOT NULL DEFAULT 0 CHECK (count >= 0),
  PRIMARY KEY (day, harness, name)
);
