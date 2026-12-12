-- Migration 0102: activitiesに「止まっている理由」を書き込む列を足す
--
-- depends: 0101_add_asks_judgment
--
-- 背景:
--   作業ボードは止まり方（stop.kind）と理由を記録から導くが、ただ触られていない
--   （stalled・idle・unstarted・resting）作業では「なぜ止まったか・誰の手にあるか」が
--   記録に現れず、「触られていない」としか出せない。作業者や見回りが分かっている理由を
--   一行で書き置けるようにする。
--
-- 変更内容（どれもNULL許容のADD COLUMNで、既存行はNULLのまま始まる）:
--   - stop_reason: 止まっている理由の一行
--   - stop_holder: 誰の手にあるか（'human' | 'claude' | 'external'）
--   - stop_reason_source: 誰が書いたか（'worker'=作業者 | 'patrol'=見回り）
--   - stop_reason_at: 書いた時刻

ALTER TABLE activities ADD COLUMN stop_reason TEXT DEFAULT NULL;
ALTER TABLE activities ADD COLUMN stop_holder TEXT DEFAULT NULL
    CHECK (stop_holder IS NULL OR stop_holder IN ('human', 'claude', 'external'));
ALTER TABLE activities ADD COLUMN stop_reason_source TEXT DEFAULT NULL
    CHECK (stop_reason_source IS NULL OR stop_reason_source IN ('worker', 'patrol'));
ALTER TABLE activities ADD COLUMN stop_reason_at TEXT DEFAULT NULL;
