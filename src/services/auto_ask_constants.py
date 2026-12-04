"""自動ask（hooks/absent_ask_hook.py）の目印と、設計上いつも起きる取り下げの理由。

hookと監査（workflow_audit_service）の両方がこの値を使う。hookからも読み込むので、
このモジュールは標準ライブラリ以外を読み込まない。
"""
from __future__ import annotations

# 返事待ちのまま止まったセッションの最後の応答から作るaskの目印
AUTO_ASK_TAG = "stop-escalation"

# 人がセッションに戻って発話したときの取り下げ理由
USER_RETURNED_REASON = "ユーザーがセッションに戻って直接やりとりしたため取り下げ"
# 同じセッションが新しい自動askを作ったときの、前の自動askの取り下げ理由
SUPERSEDED_REASON = "同じセッションの新しい依頼で置き換えたため取り下げ"

# 監査の雑音検出が数えない取り下げ理由
AUTO_ASK_EXPECTED_WITHDRAW_REASONS = (USER_RETURNED_REASON, SUPERSEDED_REASON)
