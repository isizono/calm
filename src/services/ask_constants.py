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

# 記録の書き込みで閉じたaskの回答本文に、題から作って入れる文の頭。人の言葉ではない
ANSWER_RECORDED_PREFIXES = ("答えは決定「", "答えはログ「")

QUESTION_MAX_LEN = 500
CHOICE_MAX_LEN = 100
CHOICES_MAX_COUNT = 4

# add_askが組む問いの頭の2行（src/services/ask_shape.py）。1行目が作業名、2行目が決めること
WORK_LABEL = "作業："
DECIDE_LABEL = "決めてほしいこと："


def strip_auto_head(question: str) -> str:
    """問いの頭の作業名（自動askの「（作業名｜場所）」、add_askが組む「作業：…」の行と「決めてほしいこと：」の
    見出し）を外して、本文を返す。

    短く切って見せるとき、頭だけで字数が埋まって何を聞いたのかが読めなくならないようにする。
    頭が無い・区切れない文はそのまま返す。
    """
    if question.startswith(WORK_LABEL):
        _work, sep, rest = question.partition(f"\n{DECIDE_LABEL}")
        return rest if sep else question
    if not question.startswith("（"):
        return question
    end = -1
    depth = 0
    for i, ch in enumerate(question):
        if ch == "（":
            depth += 1
        elif ch == "）":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end < 0:
        # 作業名が括弧の途中で切られていると対が取れないので、区切りの後ろの閉じ括弧で切る。
        # 区切りが無ければ、作業名の長さの上限（80字）の位置までで最後の閉じ括弧を頭の終わりにする
        bar = question.find("｜")
        end = question.find("）", bar) if bar >= 0 else question.rfind("）", 0, 82)
    if end < 0:
        return question
    return question[end + 1 :].strip() or question
