-- Migration 0144: 決まりの版に、起こす・渡す・終える条件の表と、動かない働きの1行を加える
--
-- depends: 0112_add_rule_versions 0132_warnings_near_decision
--
-- 背景:
--   窓を起こす・仕事を渡す・終える条件を1つの表にまとめて道具で返す。読んだ後に表が変わったら、
--   読んだ窓へ変わった行だけを届けるので、利用ガイドなどと同じ置き場に版と渡した版を残す。
--   窓の最初の応答に一度だけ出す「このつなぎ方で動かない働き」の1行も、出した印を同じ所に残す。
--
-- 変更内容:
--   rule_versions.kind の CHECK に 'handling'（条件の表）と 'limits'（動かない働きの1行。nameは
--   つなぎ方）を足す。SQLite は CHECK だけを変えられないので表を作り直す。既存の行はそのまま移す。
--   session_rules からの外部キーは rule_versions の名のまま残す（legacy_alter_table）。

PRAGMA legacy_alter_table = ON;

ALTER TABLE rule_versions RENAME TO rule_versions_old_0144;

CREATE TABLE rule_versions (
    kind TEXT NOT NULL CHECK (kind IN ('guide', 'habits', 'tag_notes', 'handling', 'limits')),
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    body TEXT NOT NULL,
    changed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (kind, name, version)
);

INSERT INTO rule_versions (kind, name, version, body, changed_at)
SELECT kind, name, version, body, changed_at FROM rule_versions_old_0144;

DROP TABLE rule_versions_old_0144;

PRAGMA legacy_alter_table = OFF;
