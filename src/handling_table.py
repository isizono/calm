"""窓を起こす・仕事を渡す・終える条件の表。待つ時間などの数も、ここが正。

手元のhookとサーバーは、この表の数（amount）を読んで動く。別のつなぎ方の起こし役を作る人は、
get_handling_table でこの表を読んで写す。表は条件を読めるようにするだけで、守らせはしない。

- 行を足す・変えるときは、担う実装（bound_to）も書く。登録と食い違えば
  tests/unit/test_handling_table.py が落ちる
- 数を変えるときは VALUES だけを変える。文はそこから組む
- hookが起動のたびに読むので、標準ライブラリだけで書く

表の文（body）は既定の数で組む。窓やサーバーごとの環境変数を混ぜると、設定の違う2つのサーバーが
1つのDBを使うとき、互いの文を書き換えと取り違えて版が上がり続ける。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Value:
    amount: int
    unit: str
    what: str
    # 変えられる環境変数。hookが読むものは窓の環境、サーバーが読むものはサーバーの環境
    env: str | None = None
    read_by: str = "server"


_POLL = 15
_YIELD = _POLL * 4
_PARENT_GRACE = _YIELD * 2 + _POLL

VALUES: dict[str, Value] = {
    "wake_poll_seconds": Value(_POLL, "秒", "待っている窓が答えを見に行く間隔", read_by="hook"),
    "wait_limit_seconds": Value(86400 - 300, "秒", "1回の待機が続く長さの上限", read_by="hook"),
    "asker_yield_seconds": Value(_YIELD, "秒", "質問した窓が、作業の窓に先を譲る上限", read_by="hook"),
    "parent_grace_seconds": Value(_PARENT_GRACE, "秒", "上の作業の窓が引き取るまでの時間", read_by="hook"),
    "parent_stuck_seconds": Value(
        _PARENT_GRACE * 4, "秒", "先の窓が生きているのに引き取らないとき、上の作業の窓が引き取るまでの時間", read_by="hook"
    ),
    "any_window_seconds": Value(300, "秒", "どの窓も引き取らない答えを、作業に関係なく1つの窓が引き取るまでの時間", read_by="hook"),
    "give_back_seconds": Value(600, "秒", "引き取った窓が片づけないとき、別の窓へ戻すまでの時間", read_by="hook"),
    "pickup_days": Value(7, "日", "これより古い答え・返事・警告では、起こさず、無人でも拾わない", read_by="both"),
    "human_recent_seconds": Value(300, "秒", "人が話しかけてからこの間は、警告でその窓を起こさない"),
    "idle_sweep_minutes": Value(30, "分", "人の発話が途絶えてから、記録の漏れを拾わせに起こすまで", "CALM_IDLE_SWEEP_MINUTES", "hook"),
    "snooze_days": Value(3, "日", "寝かせた作業を未着手に戻すまで", "CALM_SNOOZE_DURATION_DAYS"),
    "absent_ask_minutes": Value(10, "分", "返事の無い依頼欄を受け箱に積むまで", "CALM_ABSENT_ASK_MINUTES", "hook"),
    "board_route_minutes": Value(30, "分", "返事の無い掲示板の問いを、近い作業に頼むまで"),
    "board_reply_hours": Value(4, "時間", "掲示板の問いが返事を待つ長さ"),
    "unattended_delay_minutes": Value(15, "分", "誰も片づけない答えを、無人で記録し始めるまで"),
    "unattended_per_day": Value(30, "件", "1日に無人の記録へ渡す上限"),
    "stop_pace_seconds": Value(180, "秒", "読む道具の前で、止める指示を見に行く間隔", read_by="hook"),
    "goal_recheck_hours": Value(6, "時間", "人・外の返事を待つ条件を、確かめ直すよう促すまで", "CALM_GOAL_RECHECK_HOURS"),
    "turn_end_check_from": Value(3, "回目", "記録の有無を、人の何回目の発言から確かめるか", read_by="hook"),
    "turn_end_block_limit": Value(1, "回", "1つの会話で、終わりを止める回数の上限", read_by="hook"),
    "oneoff_close_days": Value(14, "日", "一回きりの相談・調査を閉じるまでの、動きの無い日数", "CALM_ONEOFF_AUTOCLOSE_DAYS"),
    "stale_close_days": Value(30, "日", "止まった作業を閉じるまでの、動きの無い日数", "CALM_STALE_AUTOCLOSE_DAYS"),
    "project_close_days": Value(60, "日", "続いているプロジェクトの止まった作業を閉じるまでの、動きの無い日数", "CALM_PROJECT_STALE_DAYS"),
}


def amount(name: str) -> int:
    return VALUES[name].amount


def _v(name: str) -> str:
    value = VALUES[name]
    return f"{value.amount}{value.unit}"


# ---- 局面 ----

WAKE, HAND, END = "起こす", "渡す", "終える"
PHASES = {"wake": WAKE, "hand": HAND, "end": END}

# ---- つなぎ方 ----

CLAUDE_CODE, CODEX, REMOTE, HOOKLESS = "claude_code", "codex", "remote", "hookless"
CONNECTIONS = {
    CLAUDE_CODE: "手元のClaude Code",
    CODEX: "手元のCodex",
    REMOTE: "起動器を通す遠隔接続（CALM_URL）",
    HOOKLESS: "起動器を通らない接続（コネクタ・Duet）",
}

YES, PART, NO, NA = "yes", "part", "no", "na"
MARKS = {YES: "動く", PART: "一部だけ動く", NO: "動かない", NA: "対象が無い"}


def _on(claude_code: str, codex: str, remote: str, hookless: str) -> dict[str, str]:
    return {CLAUDE_CODE: claude_code, CODEX: codex, REMOTE: remote, HOOKLESS: hookless}


@dataclass(frozen=True)
class Row:
    name: str
    title: str
    phase: str
    when: str
    hands: str
    forbids: str
    evidence: str
    runs_by: str
    # hook:<イベント>:<ファイル> / tool:<道具> / server:<モジュール>:<関数・クラス>
    bound_to: tuple[str, ...]
    works_on: dict[str, str] = field(hash=False)
    # 動かない窓に知らせる文。働くと思い込んで待つおそれがある行にだけ書く
    tell: str | None = None
    # 入れた人だけの働き（CALM_BETA の名）
    beta: str | None = None
    # 条件の矛盾と空き
    gap: str | None = None

    @property
    def needs_hook(self) -> bool:
        return all(b.startswith("hook:") for b in self.bound_to)


_NO_WAKE = "人の答え・掲示板の返事・食い違いの警告が来ても、止まった窓は起きない（check_inかget_asksで確かめる）"

ROWS: tuple[Row, ...] = (
    Row(
        "answer-wakes-worker", "人の答えで、その作業の窓を起こす", WAKE,
        when=f"入っている未完了の作業を止めている問い（通知希望）に答えが付いた。{_v('wake_poll_seconds')}ごとに見る",
        hands="問いの番号と状態だけ。答えの本文はget_asksで読ませる",
        forbids="1つの答えで起こす窓は1つ、1回だけ。サブエージェント・無人実行・その窓が自分で片づけた答えでは起こさない",
        evidence="問いごとの引き取りの印（ask_claims）と、待っている窓の名簿（ask_waiters）",
        runs_by="ターンを終えた窓が裏に残す待機",
        bound_to=("hook:Stop:ask_waiter_hook.py",),
        works_on=_on(YES, NO, NO, NO), tell=_NO_WAKE,
        gap="1回の待機は24時間弱で切れる。その後に来た答えでは、人が次に話すか窓を開き直すまで起きない",
    ),
    Row(
        "answer-wakes-asker", "人の答えで、質問した窓を起こす", WAKE,
        when=f"add_askで積んだ問い（通知希望）に答えが付き、その作業で待っている窓が居ない、"
             f"または{_v('asker_yield_seconds')}たっても引き取らない",
        hands="問いの番号と状態だけ",
        forbids="作業の窓が引き取ったら起こさない。サブエージェント・無人実行の問いでは待たない",
        evidence="問いごとの引き取りの印（ask_claims）",
        runs_by="質問した窓が裏に残す待機",
        bound_to=("hook:PostToolUse:ask_answer_rewake_hook.py",),
        works_on=_on(YES, NO, NO, NO), tell=_NO_WAKE,
    ),
    Row(
        "answer-wakes-parent", "人の答えで、上の作業の窓を起こす", WAKE,
        when=f"下に束ねた作業を止めている問いの答えを、作業の窓も質問した窓も引き取らないまま{_v('parent_grace_seconds')}"
             f"（その窓が生きているなら{_v('parent_stuck_seconds')}）たった",
        hands="問いの番号と状態だけ",
        forbids="近い段の窓から順に1つだけ。作業の窓と質問した窓より先に取らない",
        evidence="問いごとの引き取りの印（ask_claims）",
        runs_by="上の作業に入ってターンを終えた窓の待機",
        bound_to=("hook:Stop:ask_waiter_hook.py",),
        works_on=_on(YES, NO, NO, NO), tell=_NO_WAKE,
    ),
    Row(
        "answer-wakes-any", "引き取り手の無い答えで、どれか1つの窓を起こす", WAKE,
        when=f"答えから{_v('any_window_seconds')}（関係する窓が生きているなら{_v('parent_stuck_seconds')}）たっても引き取りが無い。"
             f"{_v('pickup_days')}以内の答えだけ",
        hands="問いの番号と状態だけ",
        forbids=f"最後にターンを終えた1つだけ。片づけないまま{_v('give_back_seconds')}たてば、一度だけ別の窓へ戻す",
        evidence="引き取った問いの控え（ask_idle）",
        runs_by="ターンを終えた窓の待機",
        bound_to=("hook:Stop:ask_waiter_hook.py",),
        works_on=_on(YES, NO, NO, NO), tell=_NO_WAKE,
    ),
    Row(
        "board-wakes", "掲示板の返事・宛名・期限で、窓を起こす", WAKE,
        when=f"自分の問いに返事が付いた、自分の別名あての問いが出た、または自分の問いが{_v('board_reply_hours')}の期限を過ぎた。"
             f"{_v('pickup_days')}以内のものだけ",
        hands="投稿の番号と、読んで答える・閉じる手順",
        forbids="会話にもう出ている投稿と、次の応答で届け済みの返事では起こさない。1件で起こす窓は1つ",
        evidence="投稿ごとの引き取りの印（board_claims・board_due_claims）",
        runs_by="問いを出した窓の待機。その窓が閉じていれば、同じ作業で最後にターンを終えた窓",
        bound_to=("hook:Stop:ask_waiter_hook.py",),
        works_on=_on(YES, NO, NO, NO), tell=_NO_WAKE,
    ),
    Row(
        "warning-wakes", "食い違いの警告で、窓を起こす", WAKE,
        when=f"人が決めた決定が、入っている作業と食い違うおそれがあり、まだ誰も読んでいない。{_v('pickup_days')}以内のものだけ",
        hands="警告の番号と、決定を読んで返事を書く手順",
        forbids=f"人が{_v('human_recent_seconds')}以内に話しかけた窓は起こさない。1件で起こすのは1回だけ",
        evidence="警告の行に付く起こした印（warnings）",
        runs_by="その作業で最後にターンを終えた窓の待機",
        bound_to=("hook:Stop:ask_waiter_hook.py",),
        works_on=_on(YES, NO, NO, NO), tell=_NO_WAKE,
    ),
    Row(
        "idle-sweep", "手の空いた窓を起こし、記録の漏れを拾わせる", WAKE,
        when=f"人の発話が途絶えて{_v('idle_sweep_minutes')}たち、その発話の後に記録の掃除をしていない",
        hands="sync-memoryを最小・無言で回す指示",
        forbids="同じ人の発話に対して1回だけ。サブエージェント・無人実行では起こさない。人に見える文は出させない",
        evidence="会話の記録に残る、起こした文とsync-memoryの呼び出し",
        runs_by="ターンを終えた窓が裏に残す待機",
        bound_to=("hook:Stop:idle_sweep_hook.py",),
        works_on=_on(YES, NO, YES, NO), beta="idle-sweep",
    ),
    Row(
        "snooze-returns", "寝かせた作業を戻す", WAKE,
        when=f"寝かせてから{_v('snooze_days')}たった後に、作業の一覧が引かれた",
        hands="作業を未着手（pending）に戻す。窓は起こさない",
        forbids="期限の前には戻さない",
        evidence="作業の状態（get_activities）",
        runs_by="一覧を返すサーバー",
        bound_to=("tool:get_activities",),
        works_on=_on(YES, YES, YES, YES),
        gap="時刻では動かない。誰も一覧を引かなければ、期限を過ぎても寝たまま",
    ),
    Row(
        "request-to-inbox", "返事の無い依頼を、受け箱へ渡す", HAND,
        when=f"応答の最後に人への依頼があり、人の返事が{_v('absent_ask_minutes')}無い。その前に窓が閉じたときも積む",
        hands="依頼の文・選択肢・作業名・リポジトリとブランチ・背景を、作業を止める問いとして積む",
        forbids="本文の途中の質問とClaude宛ての頼みは積まない。人が戻ったら取り下げる。サブエージェント・無人実行では積まない",
        evidence="stop-escalationの付いた問い（get_asks）",
        runs_by="ターンを終えた窓が裏に残す待機と、窓が閉じるときのhook",
        bound_to=("hook:Stop:absent_ask_hook.py", "hook:SessionEnd:absent_ask_session_end_hook.py"),
        works_on=_on(YES, NO, NO, NO), beta="absent-ask",
        tell="返事の無い依頼欄は受け箱に回らない（待つ問いはadd_askで積む）",
    ),
    Row(
        "answer-next-prompt", "起こさなかった窓へ、人が次に話したときに答えを知らせる", HAND,
        when="その窓が積んだ問い・入っている作業の問いに、まだ知らせていない答えがある",
        hands="問いの番号・状態と、答えを読む手順",
        forbids="同じ答えは同じ窓に1回だけ",
        evidence="窓ごとの知らせ済みの控え（hook_state）",
        runs_by="人の発話のたびに動くhook",
        bound_to=("hook:UserPromptSubmit:user_prompt_submit_hook.py",),
        works_on=_on(YES, YES, NO, NO), tell=_NO_WAKE,
    ),
    Row(
        "answer-on-checkin", "作業を開いた窓へ、答えの付いた問いを渡す", HAND,
        when="開いた作業（と、その下の作業）を止めている問いに、片づいていない答えがある",
        hands="問いと答えの頭、片づけ方",
        forbids="別の窓が起きて片づけている途中の答えは、引き取らせない",
        evidence="片づけた窓と時刻（asksのtriaged_session_id・triaged_at）",
        runs_by="check_inの応答",
        bound_to=("tool:check_in",),
        works_on=_on(YES, YES, YES, YES),
    ),
    Row(
        "board-next-response", "掲示板の返事・答えの頼み・期限を、次の応答で渡す", HAND,
        when=f"問いに返事が付いた、{_v('board_route_minutes')}返事の無い問いが近い作業に頼まれた、"
             f"または{_v('board_reply_hours')}の期限を過ぎた。{_v('pickup_days')}以内のものだけ",
        hands="返事の本文の頭と、受け入れて閉じる手順",
        forbids="1件につき1回だけ。サブエージェントと無人の記録には出さない",
        evidence="届けた窓と時刻（board_repliesのdelivered_*）",
        runs_by="どの道具の応答にも付く知らせ",
        bound_to=("server:src.middleware.board_delivery_middleware:BoardDeliveryMiddleware",),
        works_on=_on(YES, YES, YES, PART),
        gap="起動器を通らない接続のうち、接続のidも無い窓には、作業を開いた応答でしか届かない",
    ),
    Row(
        "warning-next-response", "食い違いの警告を、次の応答で渡す", HAND,
        when="書いた決定か入っている作業が、ほかの決定と食い違うおそれがあり、返事がまだ無い",
        hands="相手の決定と、reply_warningで返す選択肢",
        forbids="返事を書くまで出す。サブエージェントには出さない",
        evidence="届けた時刻と返事（warningsのdelivered_at・replied_at）",
        runs_by="どの道具の応答にも付く知らせ",
        bound_to=("server:src.middleware.warning_middleware:WarningDeliveryMiddleware",),
        works_on=_on(YES, YES, YES, PART),
        gap="起動器を通らない接続のうち、接続のidも無い窓には届かない",
    ),
    Row(
        "stop-notice", "人の止める指示を、作業中の窓へ渡す", HAND,
        when="別の窓で人が作業を止めた・範囲を変えた。書き換える道具の前では毎回、"
             f"読む道具の前では{_v('stop_pace_seconds')}ごとに見る",
        hands="人の言葉そのもの",
        forbids="見せるのは1回だけ。書き換えの道具は、その1回を拒んで見せる",
        evidence="届けた時刻（warningsのdelivered_at）",
        runs_by="道具の実行前・発話時・ターンの終わりに動くhook",
        bound_to=(
            "hook:PreToolUse:stop_notice_hook.py", "hook:UserPromptSubmit:user_prompt_submit_hook.py",
            "hook:Stop:stop_hook.py",
        ),
        works_on=_on(YES, YES, NO, NO),
        tell="人の止める指示は、作業の途中では届かない（区切りごとにcheck_inし直して確かめる）",
    ),
    Row(
        "unattended-record", "誰も片づけない答えを、無人の記録へ渡す", HAND,
        when=f"答え・掲示板の返事が{_v('unattended_delay_minutes')}たっても片づかない。{_v('pickup_days')}以内のものだけ",
        hands="問いと投稿の番号。使わせるのは記録の道具だけ",
        forbids=f"ファイルとコマンドには触らせない。1件1回、1日{_v('unattended_per_day')}まで。窓が引き取っている間は渡さない",
        evidence="片づけた時刻（asksのtriaged_at）と、1日に渡した数の控え",
        runs_by="サーバーが起動する claude -p。CALM_UNATTENDED_PICKUP=0 で切れる",
        bound_to=("server:src.services.unattended_pickup:enable",),
        works_on=_on(YES, YES, YES, YES),
        gap="サーバーのマシンにclaudeが無ければ動かない。動かないことは、どの窓にも知らせない",
    ),
    Row(
        "handover-first-response", "前の会話の要点を、新しい窓へ渡す", HAND,
        when="会話で最初にCALMの道具を呼んだ",
        hands="同じ場所の近い作業・人の決定・開いた問い",
        forbids="1つの会話に1回だけ。つなぎ直しでは出さない。サブエージェントと無人の記録には出さない",
        evidence="会話ごとの渡した印（session_handovers）",
        runs_by="どの道具の応答にも付く知らせ",
        bound_to=("server:src.middleware.handover_middleware:SessionHandoverMiddleware",),
        works_on=_on(YES, YES, YES, NO),
        tell="前の会話の要点は自動で出ない（続きの作業にcheck_inする）",
    ),
    Row(
        "restore-after-compact", "会話が縮んだ直後に、作業の立ち位置を渡す", HAND,
        when="会話の圧縮が終わった",
        hands="入っている作業の題・状態・goalの次の一手と、会話の記録の場所",
        forbids="Claude Codeでは、圧縮のほかの始まり方では出さない",
        evidence="会話の記録に残る、足した文",
        runs_by="会話の始まりに動くhook",
        bound_to=("hook:SessionStart:session_start_hook.py",),
        works_on=_on(YES, YES, PART, NO),
        tell="会話が縮んでも作業の立ち位置は出ない（check_inし直す）",
        gap="起動器を通す遠隔接続では会話の記録の場所しか出ず、作業の題と次の一手が欠ける",
    ),
    Row(
        "rule-updates", "書き換わった決まりとこの表の変わった行を、開いた窓へ渡す", HAND,
        when="窓が読んだ後に、利用ガイド・常時の振る舞い・タグの注意書き・読んだことのあるこの表が書き換わった",
        hands="変わった行だけ",
        forbids="同じ変更は1回だけ。自分で書いた変更と、読んだことの無い表の変更は出さない",
        evidence="窓ごとの渡した版（session_rules）",
        runs_by="どの道具の応答にも付く知らせ。起動器を通らない接続ではcheck_inの1行",
        bound_to=("server:src.middleware.rule_update_middleware:RuleUpdateMiddleware",),
        works_on=_on(YES, YES, YES, PART),
    ),
    Row(
        "delegate", "別の窓へ仕事を渡す", HAND,
        when="今の窓の頼みと別の仕事を、新しい窓・裏の窓に任せる",
        hands="作業の番号と題・背景・作業場所・終わりの条件・越えない線・結果を返す先",
        forbids="裏の窓から、さらに裏の窓を立てない。人の同意が要る事を、同意済みとして渡さない",
        evidence="渡した作業へのcheck_in（get_work_board・get_sessions）",
        runs_by="渡す窓。裏の窓の入れ子だけはhookが拒む",
        bound_to=("tool:add_activity", "hook:PreToolUse:deny_nested_bg_hook.py"),
        works_on=_on(YES, PART, YES, PART),
        gap="渡す物がそろっているかは、誰も確かめない。入れ子を拒むのはClaude Codeのhookだけ",
    ),
    Row(
        "wait-recheck", "待ちが済んでいないか、確かめ直しを促す", HAND,
        when=f"人・外の返事を待つ条件に{_v('goal_recheck_hours')}書き込みが無い、または確かめ方の付いた待ちのある作業を開いた",
        hands="待ちの中身と、見る対象・済んだ印",
        forbids="対象は見に行かない。済んだとは決めつけず、見るのは窓に任せる",
        evidence="見た物の記録（作業のstop_check_seen）",
        runs_by="作業を開いた応答と、人に聞く直前の応答",
        bound_to=(
            "server:src.middleware.done_check_middleware:DoneCheckMiddleware",
            "server:src.services.goal_service:build_goal_block_for_activity",
        ),
        works_on=_on(YES, YES, YES, YES),
    ),
    Row(
        "turn-end-check", "ターンを終える前に、記録の有無を確かめる", END,
        when=f"人の{_v('turn_end_check_from')}以降の発言で、作業に入っていない。または終わったと言うのに、経緯の記録が無い",
        hands="足りない記録と、書く道具",
        forbids=f"1つの会話で止めるのは{_v('turn_end_block_limit')}まで。スキルの途中では止めない",
        evidence="会話の記録に残る、止めた文",
        runs_by="ターンの終わりに動くhook",
        bound_to=("hook:Stop:stop_hook.py",),
        works_on=_on(YES, YES, YES, NO),
        tell="終わり際に記録の漏れは確かめられない（自分で残してから終える）",
    ),
    Row(
        "close-activity", "作業を閉じる", END,
        when="終わりの条件を満たした。または、要らなくなった",
        hands="閉じた主体・閉じた理由・人が答えたこと",
        forbids="hookの無い接続では、human_answerが空なら閉じない。片づかない問いは、応答で知らせる",
        evidence="閉じた時刻・主体・理由（activitiesのclosed_*）",
        runs_by="閉じる窓が呼ぶupdate_activity",
        bound_to=("tool:update_activity",),
        works_on=_on(YES, YES, YES, YES),
        gap="hookのある窓でhuman_answerを書かなくても止まらない。起動器を通す遠隔接続も、書かずに閉じられる",
    ),
    Row(
        "judge-goal", "goalを判定して閉じる", END,
        when="開いた条件が無く、満たした条件が1つ以上ある（達成）。または理由を付けて打ち切る（failed）",
        hands="判定・理由・判定した主体。結んだ未完了の作業も一緒に閉じる",
        forbids="開いた条件・崩れた条件・裏づけの無い人の条件が残るうちは、達成にしない",
        evidence="判定の記録（goalsのjudged_*）",
        runs_by="判定する窓が呼ぶjudge_goal",
        bound_to=("tool:judge_goal",),
        works_on=_on(YES, YES, YES, YES),
    ),
    Row(
        "settle-ask", "人の問いを片づける", END,
        when="答えを読み、決定に残すか、残さないと決めた",
        hands="残す決定か、残さない理由",
        forbids="答えを読まずに片づけない。答えの無い問いは、取り下げか、答えになった記録で閉じる",
        evidence="振り分けの結果と時刻（asksのtriage・triaged_at）",
        runs_by="答えを引き取った窓が呼ぶresolve_ask・add_decisions",
        bound_to=("tool:resolve_ask", "tool:add_decisions"),
        works_on=_on(YES, YES, YES, YES),
    ),
    Row(
        "close-board-question", "掲示板の問いを閉じる", END,
        when=f"受け入れる返事が来た。または{_v('board_reply_hours')}の期限が過ぎ、集まった分で決めた",
        hands="受け入れた答え・決めたことを書いた記録（closes_questions）",
        forbids="人にしか決められないことは、掲示板で閉じずadd_askへ積む",
        evidence="閉じた記録と時刻（board_questionsのclosed_*）",
        runs_by="問いを出した窓が呼ぶadd_logs・add_decisions",
        bound_to=("tool:add_logs", "tool:add_decisions"),
        works_on=_on(YES, YES, YES, YES),
        gap="期限は知らせるだけで、過ぎても自動では閉じない",
    ),
    Row(
        "auto-close-oneoff", "一回きりの相談・調査を、自動で閉じる", END,
        when=f"相談・調査だけの進行中の作業に、{_v('oneoff_close_days')}動きが無い",
        hands="閉じた作業の題を、閉じた応答に載せる",
        forbids="開いた問い・依存・満たされていない条件のある作業は閉じない",
        evidence="自動で閉じた印（closed_by='auto'）",
        runs_by="check_inの応答を組むサーバー",
        bound_to=("server:src.services.oneoff_autoclose_service:close_stale_oneoffs_with_conn",),
        works_on=_on(YES, YES, YES, YES),
        gap="時刻では動かない。誰もcheck_inしなければ、日数を過ぎても閉じない",
    ),
    Row(
        "auto-close-stale", "止まった作業を、自動で閉じる", END,
        when=f"続いているプロジェクトでない分野の作業に、{_v('stale_close_days')}動きが無い",
        hands="閉じた作業の題を、閉じた応答に載せる",
        forbids="開いた問い・pin・未判定のgoal・未完了の作業とのつながりがあれば閉じない",
        evidence="自動で閉じた印（closed_by='auto'）",
        runs_by="check_inの応答を組むサーバー",
        bound_to=("server:src.services.oneoff_autoclose_service:close_stale_work_with_conn",),
        works_on=_on(YES, YES, YES, YES),
        gap="時刻では動かない。誰もcheck_inしなければ、日数を過ぎても閉じない",
    ),
    Row(
        "auto-close-project", "続いているプロジェクトの止まった作業を、自動で閉じる", END,
        when=f"作る仕事が4分の1以上の分野の作業に、{_v('project_close_days')}動きが無い",
        hands="閉じた作業の題を、閉じた応答に載せる",
        forbids="開いた問い・pin・未判定のgoal・未完了の作業とのつながりがあるもの、CALM_AUTOCLOSE_KEEP_DOMAINSの分野は閉じない",
        evidence="自動で閉じた印（closed_by='auto'）",
        runs_by="check_inの応答を組むサーバー",
        bound_to=("server:src.services.oneoff_autoclose_service:close_project_stale_work_with_conn",),
        works_on=_on(YES, YES, YES, YES),
        gap="時刻では動かない。誰もcheck_inしなければ、日数を過ぎても閉じない",
    ),
)

# 起こす・渡す・終えるのどれも担わないhook。新しいhookは、表の行か、ここのどちらかに入れる
OTHER_HOOKS = frozenset({
    "hook_state.py", "sanitize_backfill_hook.py", "recorder_session_hook.py", "feedback_hook.py", "skill_card_hook.py",
    "preblock_hook.py", "ask_recheck_hook.py", "agent_identity_hook.py", "deferred_context_hook.py",
    "sanitize_tool_result_hook.py", "message_display_id_titles.py",
    # 窓が自分で片づけた答えに知らせ済みの印を付ける（起こす行のforbidsを支える）
    "ask_self_action_hook.py",
})

_CELLS = (
    ("条件", "when"), ("渡す物", "hands"), ("禁止", "forbids"), ("証拠", "evidence"), ("担う側", "runs_by"),
    ("入れ方", "beta"), ("矛盾・空き", "gap"),
)


def body() -> str:
    """版を比べる文。1つの欄を1行にし、どの行にも題を付ける（変わった行だけが届いても読めるように）。"""
    lines = []
    for row in ROWS:
        for label, key in _CELLS:
            text = getattr(row, key)
            if text:
                lines.append(f"{row.title}｜{label}: {'CALM_BETA に ' if key == 'beta' else ''}{text}")
        works = "・".join(f"{CONNECTIONS[c]}={MARKS[m]}" for c, m in row.works_on.items())
        lines.append(f"{row.title}｜つなぎ方: {works}")
    return "\n".join(lines)


def missing(connection: str, *, hooks_silent: bool = False) -> list[str]:
    """そのつなぎ方で働くと思い込みやすいのに、働かないこと。hooks_silent: hookが動いた跡の無い窓。"""
    tells = [
        row.tell for row in ROWS
        if row.tell and (row.works_on[connection] == NO or (hooks_silent and row.needs_hook))
    ]
    return list(dict.fromkeys(tells))
