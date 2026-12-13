-- Migration 0099: 手順カード（skill_cards等3テーブル）を追加
--
-- depends: 0098_habits_always_pool_ceiling_active_status
--
-- 背景:
--   手順・ワークフロー・長めのルールは、資材に手で書くか plugin の skill として
--   PR で配るしかなく、書いても「要る場面で手元に届く」経路が無かった。skill として
--   置けば名前と説明が毎回の文脈に載り、数が増えると常時の文脈を食う。
--   手順カードは、本文を資材に置き、配達条件（語・場所）と使われ方の数だけを
--   ここに持つ。UserPromptSubmit の hook が発話と条件を照合し、当たったカードの
--   見出しだけ（短いものは本文ごと）をそのターンに届ける。
--
-- スキーマ:
--   skill_cards            カード本体。本文は material_id の資材。status='archived'
--                          は配達しない（復帰できる）。source_path はファイル由来の
--                          カード（~/.claude/skills 等から取り込んだもの）の元の場所、
--                          archived_path はアーカイブで退避した先
--   skill_card_deliveries  配達の記録（セッション内の再配達間隔の判定に使う）
--   skill_card_sessions    セッションごとの発話の通し番号（再配達間隔の基準）
--
-- 変更内容:
--   1. skill_cards / skill_card_deliveries / skill_card_sessions を新設

CREATE TABLE skill_cards (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL UNIQUE
                      CHECK (LENGTH(name) BETWEEN 1 AND 64 AND name NOT GLOB '*[^a-z0-9-]*'),
    material_id       INTEGER NOT NULL REFERENCES materials(id),
    summary           TEXT NOT NULL CHECK (LENGTH(TRIM(summary)) > 0 AND LENGTH(summary) <= 120),
    kind              TEXT NOT NULL CHECK (kind IN ('skill', 'workflow', 'rule')),
    -- {"keywords": [str, ...], "exclude": [str, ...], "repos": ["owner/name", ...], "paths": [str, ...]}
    triggers_json     TEXT NOT NULL,
    origin            TEXT NOT NULL CHECK (origin IN ('ai', 'human', 'file')),
    source_path       TEXT,
    archived_path     TEXT,
    status            TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    archived_at       TEXT,
    archived_reason   TEXT CHECK (archived_reason IS NULL OR LENGTH(archived_reason) <= 200),
    delivered_count   INTEGER NOT NULL DEFAULT 0,
    inlined_count     INTEGER NOT NULL DEFAULT 0,
    opened_count      INTEGER NOT NULL DEFAULT 0,
    last_delivered_at TEXT,
    last_opened_at    TEXT,
    created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((status = 'archived') = (archived_at IS NOT NULL))
);

CREATE INDEX idx_skill_cards_status ON skill_cards (status);

CREATE TABLE skill_card_deliveries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    card_id     INTEGER NOT NULL REFERENCES skill_cards(id) ON DELETE CASCADE,
    prompt_seq  INTEGER NOT NULL,
    mode        TEXT NOT NULL CHECK (mode IN ('pointer', 'inline')),
    created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX idx_skill_card_deliveries_session ON skill_card_deliveries (session_id, card_id);
CREATE INDEX idx_skill_card_deliveries_created ON skill_card_deliveries (created_at);

CREATE TABLE skill_card_sessions (
    session_id  TEXT PRIMARY KEY,
    prompt_seq  INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
