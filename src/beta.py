"""ベータ機能のフラグ。

未成熟な機能は main に入れても既定では動かさず、環境変数 ``CALM_BETA`` に
機能名をカンマ区切りで並べたときだけ動かす（例: ``CALM_BETA=absent-ask,panes``）。
フラグは機能ごとの on/off だけを持ち、段階や割合は持たない。

読む側は ``is_enabled(<機能名>)`` を呼ぶ。hook・scripts・サーバーのどこから
読んでも、そのプロセスの環境変数を見る。hook と Bash ツールから動くスクリプトは
セッションの環境を受け継ぐので、``~/.claude/settings.json`` の ``env`` に
書けば両方に効く。

機能の一覧（名前と中身）は ``BETA_FEATURES`` に置き、docs/setup.md の
「ベータ機能」節はここと揃える。一覧に無い名前を ``CALM_BETA`` に書いても
エラーにはせず、何も有効にならないだけにする（打ち間違いで起動を止めない）。
"""
from __future__ import annotations

from src.env_compat import env_get

BETA_ENV = "CALM_BETA"

# 機能名 → 説明。機能名は英小文字とハイフン。ベータを卒業した機能はここから外し、
# 読む側の is_enabled 呼び出しも消す。
BETA_FEATURES: dict[str, str] = {
    "recorder": (
        "記録役（別セッションの記録専任プロセス）を scripts/recorder.py start で付けられるようにする。"
        "長い作業の引き継ぎのときだけ使う"
    ),
    "absent-ask": (
        "応答の最後の依頼欄に人の返事が無いまましばらく経つと、依頼欄を自動でaskにして受け箱へ回す"
        "（待ち時間は CALM_ABSENT_ASK_MINUTES）。無効なら依頼欄は会話の中に残るだけで、askは作られない"
    ),
    "idle-sweep": (
        "人の発話が途絶えてしばらく経ったら、セッションを起こして記録の取りこぼしを無言で掃かせる"
        "（待ち時間は CALM_IDLE_SWEEP_MINUTES）"
    ),
    "panes": (
        "子セッション・相談役を scripts/spawn_pane.py で tmux のペインに対話セッションとして起こせるようにする。"
        "無効なら子は bg の単発で振る"
    ),
    "stale-autoclose": (
        "続いているプロジェクトでないdomainの止まった作業（in_progress・pending・期限切れsnoozed）を、"
        "動きの無い日数が CALM_STALE_AUTOCLOSE_DAYS に達したら最初のcheck_inで自動で閉じる。"
        "CALM開発のように作る仕事が続くdomainの作業と、回答待ちのaskに止められている作業は残す"
    ),
    "skill-cards": (
        "手順カードを、発話に関係するときだけそのターンに届ける（hooks/skill_card_hook.py）。"
        "sync-memory がその場で通った手順をカードに書く"
    ),
    "improvement-notes": (
        "最初のcheck_inで、気づいた改善案をfrictionシグナルに残すよう一言添える"
    ),
}


def enabled_features() -> frozenset[str]:
    """``CALM_BETA`` に書かれた機能名の集合。未設定・空なら空集合。"""
    raw = env_get(BETA_ENV) or ""
    return frozenset(name.strip().lower() for name in raw.split(",") if name.strip())


def is_enabled(feature: str) -> bool:
    """その機能がベータとして有効か。既定は無効。"""
    return feature in enabled_features()
