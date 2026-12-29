-- Migration 0135: 止める知らせの範囲・取り下げ・再開と、返事を運んだ印を持たせる
--
-- depends: 0123_warning_outcomes
--
-- 背景:
--   人が止めたとき、止める知らせは止めた作業に入っている窓へ発言の全文で届くだけだった。
--   一部だけ止めたい時も全部止まり、止めた後に範囲を絞る・取り下げる・再開することを、
--   もう読んだ窓へ伝える道が無かった。済んだ所・まだの所の返事も、止めた窓には戻らなかった。
--
-- 変更内容:
--   - stop_notices: 止める知らせの行（warnings の human_words のある行）1件につき1行。
--     下の作業と手伝い役にも広げたか、止めた窓が返した一節と範囲、その後の知らせ
--     （絞った・範囲を変えた・取り下げた・再開した）と、
--     それを相手の窓に、相手の返事を止めた窓に見せた時刻を持つ。
--     この移行より前の行には作らない（前の返事や範囲を、今さら知らせないため）

CREATE TABLE stop_notices (
    warning_id     INTEGER PRIMARY KEY REFERENCES warnings(id) ON DELETE CASCADE,
    remote         INTEGER NOT NULL DEFAULT 0 CHECK (remote IN (0, 1)),
    spread         INTEGER NOT NULL DEFAULT 1 CHECK (spread IN (0, 1)),
    quote          TEXT,
    scope          TEXT,
    update_kind    TEXT CHECK (update_kind IS NULL OR update_kind IN ('narrowed', 'changed', 'withdrawn', 'resumed')),
    update_words   TEXT,
    update_at      TIMESTAMP,
    update_seen_at TIMESTAMP,
    reply_seen_at  TIMESTAMP,
    CHECK ((quote IS NULL) = (scope IS NULL)),
    CHECK ((update_kind IS NULL) = (update_at IS NULL))
);
