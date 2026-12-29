-- Migration 0133: 人の言葉の控えと、控えを記録に結ぶ行を足す
--
-- depends: 0078_add_sessions 0123_warning_outcomes
--
-- 背景:
--   人がその場で答えたこと・教えた事実は、窓が決定か対象の事実に書かない限り、窓が閉じるか
--   圧縮されると残らなかった。sessions.last_human_prompt は最後の1件を上書きするので、
--   どの言葉がまだ記録になっていないかも後から分からなかった。人が決めたという印も、
--   元の言葉があったかを確かめる手がかりが無かった。
--
-- 変更内容（表を足すだけで、既存の表には触らない）:
--   - human_words: 人の発言1件につき1行。body は原文（長い分は先頭だけ、秘密らしい部分は伏せる）。
--     asked はその直前にClaudeが聞いていたことで、答えでなければNULL。has_fact は名前・値・状態を
--     含むか。settled_at は記録に結ばれた時刻。nudged_at・shown_count は確かめの行と、次の窓に
--     見せた回数
--   - human_word_links: 記録が引用した人の言葉。state は控えに実際にあったか
--     （verified=あった、not_found=無かった、unverified=控えの無い接続で確かめられない）。
--     bulk は、同じ言葉で2つ以上の決定に答えた印。控えの本文が消えても引用は残す

CREATE TABLE human_words (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cli_session_id TEXT NOT NULL,
    activity_id INTEGER DEFAULT NULL,
    cwd TEXT DEFAULT NULL,
    said_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    body TEXT NOT NULL,
    asked TEXT DEFAULT NULL,
    has_fact INTEGER NOT NULL DEFAULT 0 CHECK (has_fact IN (0, 1)),
    nudged_at TIMESTAMP DEFAULT NULL,
    shown_count INTEGER NOT NULL DEFAULT 0,
    settled_at TIMESTAMP DEFAULT NULL
);
CREATE INDEX idx_human_words_session ON human_words (cli_session_id, id);
CREATE INDEX idx_human_words_open ON human_words (said_at) WHERE settled_at IS NULL;

CREATE TABLE human_word_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    word_id INTEGER DEFAULT NULL REFERENCES human_words (id) ON DELETE SET NULL,
    owner_type TEXT NOT NULL CHECK (owner_type IN ('decision', 'subject_fact')),
    owner_id INTEGER NOT NULL,
    quote TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('verified', 'not_found', 'unverified')),
    bulk INTEGER NOT NULL DEFAULT 0 CHECK (bulk IN (0, 1)),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX idx_human_word_links_owner ON human_word_links (owner_type, owner_id);
CREATE INDEX idx_human_word_links_word ON human_word_links (word_id);
