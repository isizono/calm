"""askまわりで、サービスとhookの両方が使う文言・目印。

hookからも読み込むので、このモジュールは標準ライブラリ以外を読み込まない。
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

# add_logs の resolves で閉じた ask の振り分け理由に入れる目印（ask_service.settle_by_record_with_conn）。
# 記録のidを持たないlogの経路では、hooks/ask_self_action_hook.py がこの目印で
# 自分の書き込みで閉じたaskを引く。
RESOLVES_CLOSED_MARK = "resolvesで閉じた"
