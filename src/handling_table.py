"""窓を起こす・仕事を渡す・終える条件の表。待つ時間などの数も、ここが正。

手元のhook・起動器・サーバーは、この表の数（amount）を読んで動く。別のつなぎ方の起こし役を作る人は、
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
    # 変えられる環境変数。hookと起動器が読むものは窓の環境、サーバーが読むものはサーバーの環境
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
    "stop_followup_days": Value(7, "日", "これより古い止める指示は、範囲・再開・返事を運ばない", read_by="both"),
    "stop_agent_days": Value(1, "日", "これより古い止める指示は、手伝い役に見せない", read_by="both"),
    "stop_pace_seconds": Value(180, "秒", "読む道具の前で、止める指示を見に行く間隔", read_by="hook"),
    "premise_wait_seconds": Value(1, "秒", "道具の前で、読んだ決定の変化をサーバーに聞いて待つ上限", read_by="hook"),
    "premise_pause_seconds": Value(60, "秒", "サーバーが時間内に返さなかった窓で、読んだ決定の変化を聞かずに置く長さ", read_by="hook"),
    "goal_recheck_hours": Value(6, "時間", "人・外の返事を待つ条件を、確かめ直すよう促すまで", "CALM_GOAL_RECHECK_HOURS"),
    "turn_end_check_from": Value(3, "回目", "記録の有無を、人の何回目の発言から確かめるか", read_by="hook"),
    "turn_end_block_limit": Value(1, "回", "1つの会話で、終わりを止める回数の上限", read_by="hook"),
    "oneoff_close_days": Value(14, "日", "一回きりの相談・調査を閉じるまでの、動きの無い日数", "CALM_ONEOFF_AUTOCLOSE_DAYS"),
    "stale_close_days": Value(30, "日", "止まった作業を閉じるまでの、動きの無い日数", "CALM_STALE_AUTOCLOSE_DAYS"),
    "touch_grace_days": Value(7, "日", "題や説明だけでも触られた作業を、自動で閉じずに置く日数"),
    "project_close_days": Value(60, "日", "続いているプロジェクトの止まった作業を閉じるまでの、動きの無い日数", "CALM_PROJECT_STALE_DAYS"),
    "window_idle_minutes": Value(60, "分", "心拍も道具の呼び出しも無い窓を、閉じたとみなすまで"),
    "overlap_moved_minutes": Value(60, "分", "これより長く動いていない窓とは、同じ物を触っていても突き合わせない"),
    "overlap_per_response": Value(2, "件", "同じ物を触っている窓の知らせを、1回の応答に載せる上限"),
    "overlap_per_day": Value(5, "件", "同じ物を触っている窓の知らせを、1つの窓に1日に届ける上限（急ぎは除く）"),
    "conflict_nudge_minutes": Value(30, "分", "ターンの終わりが分からない窓に、食い違いを直すよう促す間隔"),
    "lost_ask_days": Value(14, "日", "受け箱に入らなかった問いの控えを、片づかないまま閉じるまで"),
    "lost_ask_anonymous_minutes": Value(30, "分", "窓を見分けられない接続で、断られた問いを直前の物とみなす長さ"),
    "human_words_days": Value(30, "日", "人の言葉の控えを残す長さ", read_by="both"),
    "human_words_shows": Value(3, "回", "結ばれずに残った人の言葉を、次の窓に見せる回数の上限"),
    "research_calls": Value(5, "回", "記録を残さずに続いたWeb検索・ページ取得を、促すまでの回数", read_by="both"),
    "research_gap_minutes": Value(60, "分", "これより間が空いた調べものは、別の物として数え直す", read_by="both"),
    "resend_same_minutes": Value(30, "分", "失敗した書き込みと同じ中身のやり直しを、同じ書き込みとみなす長さ", read_by="launcher"),
    "resend_keep_days": Value(30, "日", "送り直しても入らなかった記録を、手元に残す長さ", read_by="launcher"),
    "wait_recheck_days": Value(30, "日", "返事の無い人待ちを、まだ要るか確かめ直すまで", "CALM_WAIT_RECHECK_DAYS"),
    "tidy_settle_days": Value(7, "日", "判定だけ・人の確認だけが残ったgoalと、食い違ったままの決定を、片付けに出すまで"),
    "tidy_rest_days": Value(7, "日", "同じ片付けをもう一度渡すまで"),
    "tidy_long_rest_days": Value(30, "日", "残すと決めた物と、上限まで渡しても動かない物を、もう一度渡すまで"),
    "tidy_tries": Value(3, "回", "同じ片付けを、間を延ばす前に渡す回数"),
    "tidy_window_hours": Value(1, "時間", "同じ窓に次の片付けを渡すまで"),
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
    # hook:<イベント>:<ファイル> / tool:<道具> / server:<モジュール>:<関数・クラス>（起動器の処理もserverで書く）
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
        when=f"問いに返事が付いた、{_v('board_route_minutes')}返事の無い問いが近い作業に頼まれた（掲示板でしか呼べない窓の名指しは待たない）、"
             f"または{_v('board_reply_hours')}の期限を過ぎた。返事は{_v('pickup_days')}以内のものだけ",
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
        hands="相手の決定と、reply_warningで返す選択肢。hookの無いつなぎ方では、人の止める指示とその続きもここで渡す",
        forbids="返事を書くまで出す。サブエージェントには出さない",
        evidence="届けた時刻と返事（warningsのdelivered_at・replied_at）",
        runs_by="どの道具の応答にも付く知らせ",
        bound_to=("server:src.middleware.warning_middleware:WarningDeliveryMiddleware",),
        works_on=_on(YES, YES, YES, PART),
        gap="起動器を通らない接続のうち、接続のidも無い窓には届かない",
    ),
    Row(
        "conflict-next-response", "食い違いの結果と、直していない分の促しを、次の応答で渡す", HAND,
        when="後から書いた窓が、食い違う・置き換えると返した。または直す側の窓が、直さないままターンを終えた"
             f"（ターンの終わりが分からない窓には{_v('conflict_nudge_minutes')}おき）",
        hands="結果の1行（返事は求めない）か、どの決定をどちらの側が直すか",
        forbids="結果を出すのは1回だけで、止まっている窓は起こさない。人の答えを待つ間は促さない。サブエージェントには出さない",
        evidence="届けた時刻（conflict_pairsのnotice_delivered_at・nudged_at）",
        runs_by="どの道具の応答にも付く知らせ",
        bound_to=("server:src.middleware.warning_middleware:WarningDeliveryMiddleware",),
        works_on=_on(YES, YES, YES, PART),
        gap="起動器を通らない接続のうち、接続のidも無い窓には届かない",
    ),
    Row(
        "premise-changes", "読んだ決定の変化を、読んだ窓へ渡す", HAND,
        when="窓が読んだ決定が、読んだ後に置き換え・取り下げ・移し替えられた。書き換える道具の前では毎回、"
             f"読む道具の前では{_v('stop_pace_seconds')}ごとにも見る",
        hands="古い方と新しい方の題と、それぞれ誰が決めたか。返事は求めない",
        forbids="同じ変化は1回だけで、道具は拒まない。その窓が自分で変えた決定と、記録だけの窓には出さない。"
                "手伝い役には、手伝い役が読んだ分だけを出す",
        evidence="窓ごとの読んだ時の状態（サーバーのメモリだけ。DBには残さない）",
        runs_by=f"どの道具の応答にも付く知らせと、道具の実行前に動くhook（待つのは{_v('premise_wait_seconds')}まで。"
                f"返らなければ{_v('premise_pause_seconds')}は聞かない）",
        bound_to=(
            "server:src.middleware.premise_middleware:PremiseChangeMiddleware", "hook:PreToolUse:stop_notice_hook.py",
        ),
        works_on=_on(YES, YES, PART, PART),
        gap="サーバーが起動し直すと、読んだ控えは消える（前の呼び出しより後の変化を、読んだか分からない物として1回出す）。"
            "hookの無いつなぎ方では次のCALMの応答まで届かず、接続のidも無い窓には届かない",
    ),
    Row(
        "stop-notice", "人の止める指示を、作業中の窓と手伝い役へ渡す", HAND,
        when="別の窓で人が、入っている作業かその上の作業を止めた・範囲を変えた・再開した。書き換える道具の前では毎回、"
             f"読む道具の前では{_v('stop_pace_seconds')}ごとに見る",
        hands="人の言葉そのもの。止めた窓には、受けた窓の返事（済んだ所・まだの所）",
        forbids="見せるのは窓ごと・手伝い役ごとに1回だけで、その1回の道具を拒んで見せる。再開と返事では拒まない",
        evidence="届けた時刻（warningsのdelivered_at、stop_noticesのupdate_seen_at・reply_seen_at）",
        runs_by="道具の実行前・発話時・ターンの終わりに動くhook",
        bound_to=(
            "hook:PreToolUse:stop_notice_hook.py", "hook:SubagentStart:stop_notice_hook.py",
            "hook:SubagentStop:stop_notice_hook.py", "hook:UserPromptSubmit:user_prompt_submit_hook.py",
            "hook:Stop:stop_hook.py",
        ),
        works_on=_on(YES, YES, NO, NO),
        tell="人の止める指示は、作業の途中で届くとは限らない（区切りごとにcheck_inし直して確かめる）",
        gap="作業に入っていない窓と、Codexの手伝い役には届かない。hookの無いつなぎ方では、次のCALMの応答で渡す",
    ),
    Row(
        "overlap-note", "同じ物を触っている別の窓を、次の応答で知らせる", HAND,
        when=f"同じファイル・同じエラー・同じ外部の物・同じ作業を触る窓が、{_v('overlap_moved_minutes')}以内に動いている",
        hands="相手の窓の種類・機械・作業の題と、重なっている物。障害の対応が重なれば、続ける側を決める促しも",
        forbids=f"1回の応答に{_v('overlap_per_response')}、1つの窓に1日{_v('overlap_per_day')}まで（急ぎは除く）。サブエージェントには出さない",
        evidence="届けた時刻（session_notesのdelivered_at）",
        runs_by="どの道具の応答にも付く知らせ。触っている物は、起動器が送る目印とadd_logsの本文から拾う",
        bound_to=("server:src.middleware.shared_awareness_middleware:SharedAwarenessMiddleware",),
        works_on=_on(YES, YES, YES, PART),
        gap="起動器を通らない接続のファイルとブランチは分からない。接続のidも無い窓には、check_inの応答で作業ごとに1日1回だけ渡す",
    ),
    Row(
        "near-windows", "近い作業と、そこにいる窓の呼び方を渡す", HAND,
        when="作業を作った、または開いた",
        hands="題と説明の近い作業・最後に動いた時刻・そこにいる窓・話しかけ方・どちらが先に入ったか",
        forbids="手分けしている親子の作業は出さない。check_inでは、サブエージェントに出さない",
        evidence="応答のnear_activitiesとenv.nearby_sessions（出した印は残さない）",
        runs_by="add_activityとcheck_inの応答",
        bound_to=("tool:add_activity", "tool:check_in"),
        works_on=_on(YES, YES, YES, YES),
        gap="埋め込みが無ければ近い作業は探せず、同じ作業にいる窓だけを出す",
    ),
    Row(
        "previous-windows", "前に入った窓の生死と、記録の無い書き換えを渡す", HAND,
        when="前に別の窓が入っていた作業を開いた",
        hands="生きている窓の呼び方と、終わった窓が最後の記録の後に書き換えた回数・ファイル",
        forbids="入り直しでは、記録の無い書き換えだけを出す。サブエージェントには出さない",
        evidence="記録が書かれるまで残る書き換えの控え（unrecorded_writes）",
        runs_by="check_inの応答",
        bound_to=("server:src.services.previous_window_service:build",),
        works_on=_on(YES, YES, YES, YES),
        gap="書き換えを数えられるのは、手元のClaude Codeの窓が残した分だけ。生きている窓を終わったと見誤ることがある",
    ),
    Row(
        "repo-rules", "このリポジトリに限った人の決まりを渡す", HAND,
        when="作業を開いた窓の作業場所に、範囲をそのリポジトリに限った人の決定がある",
        hands="決定の題を新しい順に。残りは件数だけ",
        forbids="作業場所が分からない窓には出さない",
        evidence="応答のcontext.repo_rules（出した印は残さない）",
        runs_by="check_inの応答",
        bound_to=("server:src.services.instruction_scope_service:repo_rules",),
        works_on=_on(YES, YES, NO, NO),
        tell="このリポジトリに限った人の決まりは、check_inに出ない（searchで引く）",
    ),
    Row(
        "human-words", "記録に結ばれていない人の言葉を渡す", HAND,
        when="人が言った名前・値・状態が、決定にも対象の事実にも引用されていない。言った窓が閉じていれば、同じ作業を次に開いた窓に出す",
        hands="人の言葉の原文の頭と、引用して残す手順",
        forbids=f"言った窓には1つの発言につき1回、次の窓には{_v('human_words_shows')}まで。{_v('human_words_days')}で消す。"
                "サブエージェントと別の機械の窓には出さない",
        evidence="見せた印と結ばれた時刻（human_wordsのnudged_at・shown_count・settled_at）",
        runs_by="発話と選択肢の答えを控えるhookと、どの道具の応答にも付く知らせ",
        bound_to=(
            "hook:UserPromptSubmit:user_prompt_submit_hook.py", "hook:PostToolUse:human_words_hook.py",
            "server:src.middleware.human_words_middleware:HumanWordsMiddleware",
        ),
        works_on=_on(YES, PART, NO, NO), beta="human-words",
        gap="Codexでは、選択肢の画面の答えは控えず、言った窓への確かめは次の発話でしか出ない",
    ),
    Row(
        "lost-ask", "受け箱に入らなかった問いを返す", HAND,
        when="add_askが断られた。または、作業を人待ちにしたのに、止める問いも人の条件も無い",
        hands="断られた問いの中身と、通る直し方",
        forbids=f"同じ窓の次の応答には1回だけ。{_v('lost_ask_days')}片づかなければ閉じる。無人の記録では控えず、出さない",
        evidence="控えと片づき方（lost_asksのshown_at・settled_how）",
        runs_by="断った応答・人待ちにした応答・同じ窓の次の応答・その作業を開いた応答",
        bound_to=(
            "server:src.middleware.lost_ask_middleware:LostAskCaptureMiddleware",
            "server:src.middleware.lost_ask_middleware:LostAskNoticeMiddleware",
        ),
        works_on=_on(YES, YES, YES, YES),
        gap=f"窓を見分けられない接続では、{_v('lost_ask_anonymous_minutes')}以内に断られた問いを自分の物とみなすので、別の窓の問いが混じりうる",
    ),
    Row(
        "resent-writes", "接続が切れて返事の無かった記録を、送り直して渡す", HAND,
        when="記録を足す道具の返事が来ないまま接続が切れ、つながり直した。書いた窓が閉じていれば、別の窓の起動器が送る",
        hands="書いた中身をサーバーへ。窓には、送り直した件数・入らなかった理由を次の応答で1回",
        forbids=f"番号の控えがある記録は二重に書かない（同じ中身のやり直しは{_v('resend_same_minutes')}以内）。書き換える道具は預からない",
        evidence=f"番号の控え（write_receipts）と、手元のheld-writes（入らなかった物は{_v('resend_keep_days')}残す）",
        runs_by="起動器と、番号を確かめるサーバー",
        bound_to=(
            "server:src.infra.held_writes:WriteKeeper", "server:src.middleware.held_writes_middleware:HeldWritesMiddleware",
        ),
        works_on=_on(YES, YES, NO, NO),
        tell="接続が切れて失敗した書き込みは、送り直されない（入ったかを確かめてから書き直す）",
    ),
    Row(
        "research-nudge", "調べものの途中で、要点を残すよう促す", HAND,
        when=f"記録を残さずに、Web検索・ページ取得が{_v('research_calls')}続いた。{_v('research_gap_minutes')}空けば数え直す",
        hands="要点を残す道具と、見た元・確かめ方の書き方",
        forbids="1続きの調べものにつき1回だけで、呼び出しは止めない。サブエージェントは数えない",
        evidence="促した時刻と残した時刻（research_runsのnudged_at・saved_at）",
        runs_by="Web検索・ページ取得の前に動くhook",
        bound_to=("hook:PreToolUse:research_nudge_hook.py",),
        works_on=_on(YES, NO, NO, NO),
        tell="調べものが続いても、要点を残す促しは出ない（途中でadd_logsに残す）",
    ),
    Row(
        "lessons-on-checkin", "hookの無い窓へ、作業に近い教訓を渡す", HAND,
        when="起動器を通らない窓が作業を開いた",
        hands="題と説明に近い教訓と、人に「前に言った」と返されたときの申し出方",
        forbids="hookが教訓を配る窓には付けない。教訓の配達を切っていれば、教訓は付けない",
        evidence="教訓ごとの添えた回数（feedback_entriesのattached_count）",
        runs_by="check_inの応答",
        bound_to=("server:src.services.remote_window_service:attach",),
        works_on=_on(NA, NA, NO, YES),
        tell="躓きの教訓は届かない（get_feedback_entriesで引く）",
    ),
    Row(
        "expired-records", "期限や前提の版が過ぎた記録に、印を付けて渡す", HAND,
        when="終わりの日を過ぎた・前提のCALMの版が今と違う・どの版の話か分からない記録を、検索や作業を開いた応答で返す",
        hands="過ぎた日・前提の版を書いた1行（validity_note）",
        forbids="順位は変えず、隠さない。期限の書かれていない記録には付けない",
        evidence="記録に付けた期限と版（record_validity）",
        runs_by="記録を返す道具の応答",
        bound_to=("tool:check_in", "tool:search", "tool:get_decisions", "tool:set_validity"),
        works_on=_on(YES, YES, YES, YES),
    ),
    Row(
        "tidy-handout", "溜まった片付けを、作業を開いた窓に1件渡す", HAND,
        when=f"判定だけ残ったgoal・食い違ったままの決定が{_v('tidy_settle_days')}、返事の無い人待ちが{_v('wait_recheck_days')}動かない。"
             "または、日数を過ぎても自動で閉じられない作業がある",
        hands="対象の題と、片付ける道具の書き方",
        forbids=f"同じ窓には{_v('tidy_window_hours')}に1件。同じ物は{_v('tidy_rest_days')}、残すと決めた物と{_v('tidy_tries')}渡した物は"
                f"{_v('tidy_long_rest_days')}渡さない。サブエージェント・無人実行には出さない",
        evidence="渡した時刻と結果（tidy_handoutsのshown_at・outcome）",
        runs_by="窓の最初のcheck_inの応答。CALM_TIDY=0 で切れる",
        bound_to=(
            "server:src.services.tidy_service:take_with_conn", "server:src.middleware.tidy_middleware:TidyMiddleware",
        ),
        works_on=_on(YES, YES, YES, YES),
        gap="時刻では動かない。窓を見分けられない接続は、まとめて1つの窓と数える",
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
        hands="入っている作業の題・状態・goalの次の一手・結ばれていない人の言葉と、会話の記録の場所",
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
        hands="残す決定（人の答えなら効く範囲も）か、残さない理由",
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
        "settle-conflict", "食い違う決定の組を決着させる", END,
        when="どちらかの決定が置き換わった・取り下げられた、問いに答えが付いた、または返事が別の判定に書き直された",
        hands="両方とも人が決めた決定なら、サーバーが受け箱へ問いを1件だけ積む。ほかは、直す側を返事の応答で伝える",
        forbids="人が決めた決定と、誰が決めたか分からない決定は、Claudeの決定では置き換えない",
        evidence="組の行と問い（conflict_pairsのask_id）",
        runs_by="返事を書く窓が呼ぶreply_warning・add_decisions",
        bound_to=("tool:reply_warning", "tool:add_decisions"),
        works_on=_on(YES, YES, YES, YES),
    ),
    Row(
        "window-ends", "動かない窓を、名簿で閉じる", END,
        when=f"起動器が終わりを知らせた・起動器の心拍が途絶えた。または、心拍も道具の呼び出しも{_v('window_idle_minutes')}無い",
        hands="閉じた理由。返していない警告は、返らなかった物として数える",
        forbids="時間切れで閉じた窓は、次の呼び出しか心拍で開き直す",
        evidence="閉じた時刻と理由（sessionsのended_at・ended_reason）",
        runs_by="起動器の知らせと、道具の呼び出しのついでに走る掃除",
        bound_to=(
            "server:src.services.session_ledger_service:mark_ended",
            "server:src.services.session_ledger_service:close_idle_sessions",
        ),
        works_on=_on(YES, YES, YES, PART),
        gap="起動器を通らない接続のうち、接続のidも無い窓は名簿に載らない。遠隔の窓は、閉じても時間切れまで生きて見える",
    ),
    Row(
        "auto-close-oneoff", "一回きりの相談・調査を、自動で閉じる", END,
        when=f"相談・調査だけの進行中の作業が、{_v('oneoff_close_days')}進んでいない（題や説明の書き直しは進みに数えない）",
        hands="閉じた作業の題を、閉じた応答に載せる",
        forbids="開いた問い・依存・満たされていない条件のある作業は閉じない。"
                f"{_v('touch_grace_days')}以内に触られたか、止まっているわけを書いたばかりの作業も閉じない",
        evidence="自動で閉じた印（closed_by='auto'）と、開き直された時刻（auto_closes）",
        runs_by="check_inの応答を組むサーバー",
        bound_to=("server:src.services.oneoff_autoclose_service:close_stale_oneoffs_with_conn",),
        works_on=_on(YES, YES, YES, YES),
        gap="時刻では動かない。誰もcheck_inしなければ、日数を過ぎても閉じない",
    ),
    Row(
        "auto-close-stale", "止まった作業を、自動で閉じる", END,
        when=f"続いているプロジェクトでない分野の作業が、{_v('stale_close_days')}進んでいない（題や説明の書き直しは進みに数えない）",
        hands="閉じた作業の題を、閉じた応答に載せる",
        forbids="開いた問い・pin・未判定のgoal・未完了の作業とのつながりがあれば閉じない。"
                f"{_v('touch_grace_days')}以内に触られたか、止まっているわけを書いたばかりの作業も閉じない",
        evidence="自動で閉じた印（closed_by='auto'）と、開き直された時刻（auto_closes）",
        runs_by="check_inの応答を組むサーバー",
        bound_to=("server:src.services.oneoff_autoclose_service:close_stale_work_with_conn",),
        works_on=_on(YES, YES, YES, YES),
        gap="時刻では動かない。誰もcheck_inしなければ、日数を過ぎても閉じない",
    ),
    Row(
        "auto-close-project", "続いているプロジェクトの止まった作業を、自動で閉じる", END,
        when=f"作る仕事が4分の1以上の分野の作業が、{_v('project_close_days')}進んでいない（題や説明の書き直しは進みに数えない）",
        hands="閉じた作業の題を、閉じた応答に載せる",
        forbids="開いた問い・pin・未判定のgoal・未完了の作業とのつながりがあるもの、CALM_AUTOCLOSE_KEEP_DOMAINSの分野は閉じない。"
                f"{_v('touch_grace_days')}以内に触られたか、止まっているわけを書いたばかりの作業も閉じない",
        evidence="自動で閉じた印（closed_by='auto'）と、開き直された時刻（auto_closes）",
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
