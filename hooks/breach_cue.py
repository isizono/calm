"""人の発話の言い回しから、人とのやりとりの破れの合図と、人の言葉を組で残す頼みを窓に渡す（UserPromptSubmit から呼ぶ）。

破れかどうかの正本は人の発話で、数えるのは受けた窓である。hook は言い回しに当てて、
聞き返しの台帳（signal_events）へ積むよう頼む文を返すだけで、発話の本文は保存しない。
"""
from __future__ import annotations

import re

# 時を表す語（「前に」「さっき」「昨日」「もう」）。「名前に」「お前に」「午前」「事前」の「前」は外す。
# 「先方にはさっき伝えたよ」のように、ほかの人に言ったと報告しているだけの形も外す
_BEFORE = r"(?<!に)(?<!には)(?<!にも)(?:さっき|(?<![名お午直手事])前|(?<![おな])まえ|この間|(?<!一)昨日|一昨日)"
_WHEN = rf"(?:{_BEFORE}|(?<!に)(?<!には)(?<!にも)(?:もう|すでに|既に|とっくに))(?:に|から)?も?\s*"
_TOLD = r"(?:言った|言って(?:い?[るた]|ある)|答えた|答えて(?:い?[るた]|ある))"
_SETTLED = r"(?:伝えた|説明した|教えた|教えて(?:い?[るた]|ある)|決めた|決まった|決まって(?:い?[るた]))"
_STOP = r"(?=[。！!…\n]|\s*$)"
_STOP_OR_ASK = r"(?=[。！!？?…\n]|\s*$)"
# 言い切りを責める語尾。後ろに頼みが続く前置き（「前に言ったけどAPIはRESTで」「もう決めたはずなので進めて」）や、
# 名詞に掛かる形（「決めたはずのファイル」「言ったのにして」）、記憶を確かめる問い（「言ったっけ」）には当てない
_BLAME = (
    r"(?:っ?じゃん|じゃない(?:か|の|です|[?？。！!]|$)|でしょ(?!う)|だろ(?!う)|のに(?![しす変合戻はもつ関対])"
    rf"|はず(?:なのに|(?:(?:だ|です)よ?ね?)?{_STOP_OR_ASK})|(?:ん(?:だ|です))?けど{_STOP_OR_ASK}"
    rf"|って(?:ば)?{_STOP}|よね{_STOP_OR_ASK})"
)
# 「前にも言った」と繰り返しを言う形は前置きでも訴えとみなすが、前の話を引いて頼む形（「前にも言ったとおり直して」）は外す
_NOT_MODIFIER = (
    r"(?!とおり|通り|どおり|よう|みたい|やつ|こと|もの|ほう|ところ|とき|まま|ので|ため|から(?!聞|もう)|っけ|か(?!ら)|ら|り"
    r"|の(?!に)|[?？]|\s*[一-龥々ァ-ヶーA-Za-z])"
)
# 前と違うと言い切る形。「前と違う場所に置いて」「前と逆の順で」「前と矛盾しないように」は頼みなので外す
_ASSERT = (
    r"(?=よ(?![うり])|ね|じゃ(?:ん|ない)|ん(?:だ|じゃ|です)|って|でしょ(?!う)|だろ(?!う)|ぞ|から|[。！!…、,\n]|\s*$)"
)
_DIFFERS = (
    rf"(?:(?:食い)?(?:違う|ちがう){_ASSERT}|(?:(?:食い)?違って|ちがって|変わって|矛盾して)い?[るた]{_ASSERT}"
    r"|(?:逆|矛盾)(?:だ(?!った)|です|じゃ|なんだ|なんです|になって(?:い?る)|[。！!…、,\n]|\s*$))"
)

# (種類, 言い回しの型)。先に当たったものを使う。人の実際の言い方に合わせて、時・動詞・語尾の組で持つ。
# 誤って当たると台帳が汚れるので、頼みや許しに読める言い方は逃してよい側に倒す
_CUES: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = tuple(
    (kind, tuple(re.compile(p, re.IGNORECASE) for p in patterns))
    for kind, patterns in (
        (
            "precedent_miss",
            (
                # さっき言った。・もう答えたよ・昨日言ったでしょ
                _WHEN + _TOLD + rf"(?:よ(?![うり])|ね|{_BLAME}|{_STOP})",
                # 前にも言ったけど・昨日も伝えた
                _BEFORE + r"(?:に)?も\s*(?:" + _TOLD + r"|伝えた|説明した|教えた)" + _NOT_MODIFIER,
                # 昨日伝えたじゃん・もう決めたはず
                _WHEN + _SETTLED + _BLAME,
                # 言ったじゃん・答えたのに
                r"(?<!に)(?:言った|答えた|伝えた|教えた)"
                rf"(?:っ?じゃん|じゃない(?:か|の|[?？。！!]|$)|でしょ(?!う)|だろ(?!う)|よね{_STOP_OR_ASK})",
                r"(?<!に)(?:言った|答えた)のに(?![しす変合戻はもつ関対])",
                r"決めなかったっけ",
                r"それ(?:は|も)?(?:もう)?(?:言った|答えた)よ(?![うり])",
                # 何度も言わせないで・何回も同じことを聞かないで・二度言わせないで
                r"(?:何[度回]も?|なんども|なんかいも|[二2２][度回]も?|同じ(?:こと|話|質問)(?:を)?(?:また)?)\s*(?:同じ(?:こと|話|質問)を?)?"
                r"(?:(?:言わせ|答えさせ|説明させ)(?:ないで|んな|るな|ない(?:$|[。！!])|てる|る(?:の|ん))|聞かないで|聞くな"
                rf"|聞くの(?:は?やめ|{_STOP_OR_ASK})|聞いてくるな)",
                r"(?:何[度回]も|なんども|なんかいも)(?:言って(?:る|いる|きた)|言った(?!ら)|言うけど|答えて(?:る|いる)|答えた(?!ら))",
                r"一[回度](?:言った|答えた)(?:でしょ(?!う)|じゃん|のに(?![しす変合戻はもつ関対]))",
                # また同じ話・また聞くの
                r"また同じ(?:話|質問|問い)(?:か(?:よ|い)?|なの|じゃん|です(?:か|ね))?" + _STOP_OR_ASK,
                r"また同じ(?:話|質問|問い|こと)(?:を)?(?:して|聞いて|言って)い?る(?:よ(?![うり])|ね|じゃ|の?" + _STOP_OR_ASK + ")",
                r"また(?:それ|その話|これ|同じこと)?(?:を)?聞く(?:の|ん)(?:か(?:よ|い)?|です(?:か)?|だ)?" + _STOP_OR_ASK,
                # メモに書いてあるから聞かないで
                r"(?:記録|CALM|メモ|決定)(?:に|を|で).{0,20}?(?:残って(?:い)?る|書いて(?:あ)?る|ある|(?:見れば|引けば|読めば)(?:わか|分か)る)"
                r"(?:ん)?(?:だ|です)?(?:から|ので|のに|でしょ|じゃん).{0,10}?(?:聞かないで|聞くな)",
            ),
        ),
        (
            "custom:silent_decision",
            (
                # 任せる言い方（「勝手に進めて」「勝手に直しておいて」）は許しなので、止める・責める語尾だけに当てる
                r"(?:勝手に|黙って|無断で|聞かずに|確認せずに|相談(?:も)?(?:なし(?:に|で)|せずに))[^、。\n]{0,12}?"
                r"(?:決め|進め|変え|消さ|消し|やら|やっ|作ら|作っ|直さ|直し|削除し|マージし|送ら|送っ|書か|書い)"
                r"(?:ないで|んな|んじゃ|るな|ちゃ(?:った|って[るた]|だめ|ダメ|いけない)|た(?![らいり])|て(?:い)?[るた]|られ)",
                # 「先方に聞いてから進めて」は段取りの頼み
                r"(?<!に)聞いてから(?:決め|進め|やっ|変え|消し)て",
            ),
        ),
        (
            "custom:human_found_conflict",
            (
                r"(?:(?<![名お午直手事])前|さっき|昨日|この間|前回)(?:の(?:話|説明|決定)|に決めたの|に言ってたの)?と(?:真)?" + _DIFFERS,
                r"(?:(?<![名お午直手事])前|さっき|昨日)(?:に|と)?言って(?:る|た)(?:こと)?(?:が|と)" + _DIFFERS,
                r"(?<![名お午直手事])前と言ってることが" + _DIFFERS,
                r"(?:言ってること|話)が" + _DIFFERS,
            ),
        ),
    )
)

# 記録の整理が会話の全文を読み返すときの型。合図の型に緩い型を足す。緩い型は関係の無い発話にも当たるので、
# 発話の時点では使わない。
# 当たった発話は候補になるだけで、台帳に積むかは前の答えと突き合わせて決める
REPEAT_SCAN_PATTERNS = (
    *(p for kind, patterns in _CUES if kind != "custom:silent_decision" for p in patterns),
    *(re.compile(p) for p in (
        r"聞かないで|聞くな|聞かなくて(?:いい|も)|わざわざ聞|聞くこと(?:じゃ|では)ない",
        r"(?<![名お午直手])前(?:に|も|にも)(?:言|話|決|伝|書)|さっき(?:も)?(?:言|話|決|伝|書)|昨日(?:も)?(?:言|話|決|伝|書)",
        r"忘れ(?:た(?!ら)|て(?:る|ない|た(?!ら)))",
        r"記録(?:を)?(?:見て|読んで|引いて|に残って)",
        r"もう(?:やった|終わった|済んだ|送った|決めた|伝えた)(?!ら)",
        # 発話の合図では頼みと見分けにくいので外している言い方
        r"言わせないで|答えさせないで|何[度回]も(?:聞|言|答え|説明)|また(?:同じ(?:話|質問|問い|こと)|聞)",
    )),
)

_ROUTE = (
    'context の route は A=記録に無かった（引いても出ない）、B=記録はあったがこの窓に届いていなかった、'
    'C=届く所にあったのに見なかった。search で前の答えを引いてから決める。'
    'refs には前の答えの記録を入れる（B・C では必須。A では要らず、detail に人の答えを書く）'
)

_BODY = {
    "precedent_miss": (
        "人の今の発言は、一度答えたことをもう一度言わされた合図（二度聞き）です。"
        "言わせたのがこの窓でも前の窓でも、聞き返しの台帳に1件積みます: "
        'report_signal(kind="precedent_miss", summary="二度聞き: <人にもう一度言わせた事柄を1行>", '
        'detail="<人がもう一度言った答えの要点>", refs=[{"type": "decision", "id": <前の答え>}], '
        'context={"route": "A"|"B"|"C", "type": "answer"|"fact"|"instruction"|"lesson", '
        '"in_line": true|false})。' + _ROUTE + "。"
    ),
    "custom:silent_decision": (
        "人の今の発言は、人にしか決められないことをClaudeが黙って決めた・進めたという合図です。"
        '台帳に1件積みます: report_signal(kind="custom:silent_decision", '
        'summary="黙って決めた: <何を決めたかを1行>", detail="<人の言った要点>")。'
    ),
    "custom:human_found_conflict": (
        "人の今の発言は、食い違いを人が先に見つけたという合図です。"
        '台帳に1件積みます: report_signal(kind="custom:human_found_conflict", '
        'summary="人が先に見つけた食い違い: <何と何が食い違うかを1行>", detail="<人の言った要点>", '
        'refs=[<食い違う両方の記録>], '
        'context={"route": "A"|"B"|"C"})。' + _ROUTE + "。"
    ),
}

_TAIL = (
    "破れかどうかの正本は人の発言なので、自分が聞いていなくても積みます。"
    "積まないのは、言い回しが別の意味のとき（人が昔の自分の説明を引いて背景を話しているだけ、など）だけです。"
    "積んだら人には1行で伝え、人の言った中身は決定（add_decisions に ask.decided_by=\"human\" と効く範囲の ask.scope を付けて）で残します。"
)


# 人が決めた・教えた言い回し。当たったら、人の言葉を組で残すよう頼む
# 人が止めた・無くした言い回し。サーバーも同じ語で、説明だけの書き換えを止める指示として届けるかを決める
# （src/services/stop_notice_service.capture）
STOP_WORDS = ("止めて", "止める", "中止", "無くなった", "なくなった", "やめて", "やめる", "やめた", "取りやめ")

_VOICE_WORDS = (
    "ことにした", "ことにする", "決めた", "にしよう", "でいこう", "で行こう",
    "変えない", "じゃないと", "に聞いたら", "って言われ", *STOP_WORDS,
)

_VOICE_BODY = (
    "人の今の発言には、人が決めたこと・答え・教えた事実が含まれます。作業や問いの前に、その言葉を add_decisions に "
    'ask={"decided_by": "human", "question": "<知らない窓なら人に聞く問い>", "chosen": "<人の言った要点>", "scope": "<activity|repo|all>"} '
    "を付けて組で残します。アクティビティの説明だけに書かず、前の決定と食い違って人に聞き返すときも先に残します。"
)


# 頼みの形で作りの形・置き場所を指定する言い回し（「tasks.json に priority を足して」）。
# 頼み全般に当たるので、文の側で「作りの形を決めた頼みだけ残す」と絞る
_REQUEST_WORDS = (
    "を足して", "に足して", "を足す形", "を加えて", "に加えて", "に入れて", "に分けて", "にして", "に変えて",
    "形で実装", "で持たせて", "で持って",
)

_REQUEST_BODY = (
    "人の今の頼みが、作りの形・置き場所・持ち方（何をどこにどう持つか。例:「tasks.json の各タスクに priority を足して」）"
    "を指定していれば、人が言ったその部分は人が決めた方針です。作業の前にその方針を add_decisions に "
    'ask={"decided_by": "human", "question": "<知らない窓なら人に聞く問い>", "chosen": "<人の言った要点>", "scope": "<activity|repo|all>"} '
    "を付けて残します。question・chosen に入れるのは人が言った部分だけです。"
    "記録から引いた人の答え・値（区切り文字など）は Claude が選べる細部ではなく確定した値なので、そのとおりに使い、"
    "依頼の欄の選択肢や「変えたければ」の一言にも入れません。"
    "頼みの中の人にしか分からない値（実在する取引先のコード・宛先・担当者の名前など、記録にもリポジトリにも無い値）は、"
    "作らず引数や設定に逃がして済ませずに値そのものを依頼の欄の決めてほしいことに入れて聞き、"
    "値の段階・数字の向き・既定値・引数名・書式のように Claude が選べる作りの細部は、聞かずに決めて "
    'decided_by="claude" で残して進め、あとから依頼の欄や「逆なら言って」の一言で確かめ直しません。'
    "作業の依頼だけ（直して・テストして・コミットして）なら決定は要りません。記録の手順は変わりません。"
    "前の決定と食い違って人に聞き返すときも先に残します。"
)


def human_voice_cue_text(prompt: str | None) -> str | None:
    """人の発話が決めた・教えた言い回しか、作りの形を指定する頼みに当たれば、組で残すよう頼む文。当たらなければ None。"""
    if not prompt:
        return None
    if any(w in prompt for w in _VOICE_WORDS):
        return _VOICE_BODY
    if any(w in prompt for w in _REQUEST_WORDS):
        return _REQUEST_BODY
    return None


def match_breach(prompt: str | None) -> str | None:
    """発話に当たった破れの種類（signal の kind）。当たらなければ None。"""
    if not prompt:
        return None
    for kind, patterns in _CUES:
        if any(p.search(prompt) for p in patterns):
            return kind
    return None


def is_repeat_complaint(text: str) -> bool:
    """二度言わされた・人が先に食い違いを見つけたという訴えか。黙って決めたという訴えを兼ねていても当たる。"""
    return any(p.search(text) for kind, patterns in _CUES if kind != "custom:silent_decision" for p in patterns)


def breach_cue_text(prompt: str | None) -> str | None:
    """窓に渡す頼みの文（system-reminder の中身）。当たらなければ None。"""
    kind = match_breach(prompt)
    if kind is None:
        return None
    return _BODY[kind] + _TAIL


_SUMMARY_MAX = 80


def unreturned_breach_line(cwd: str | None, cli_session_id: str | None = None) -> str | None:
    """同じ cwd の前の窓が数え、まだ次の窓へ返していない破れがあれば、要約を1件1行で並べた文。無ければ None。

    check_in していない窓の最初の発言にだけ添える。どんな失敗も None にする。
    """
    try:
        import contextlib

        from hooks.remote_mode import is_remote_connection

        if is_remote_connection():
            return None
        from pathlib import Path

        from src.db import get_connection, get_db_path
        from src.services.breach_service import recent_unreturned

        # 入れたばかりでDBがまだ無いときに、空のファイルを作らない
        if not Path(get_db_path()).exists():
            return None
        with contextlib.closing(get_connection(load_vec=False)) as conn:
            rows = recent_unreturned(conn, cwd, viewer_cli_session_id=cli_session_id)
            conn.commit()
    except Exception:
        return None
    if not rows:
        return None
    lines = []
    for r in rows:
        s = r["summary"]
        s = s if len(s) <= _SUMMARY_MAX else s[: _SUMMARY_MAX - 1] + "…"
        lines.append(f"- {s}" + (f"（作業「{r['title']}」）" if r.get("title") else ""))
    tail = (
        "同じ仕事の続きなら、その作業に check_in して、数えた破れと前の答えを受け取ってから始めます。"
        if any(r.get("title") for r in rows)
        else ""
    )
    return (
        "前の窓が、人に同じことを二度言わせた（聞き返し・二度聞きの破れを数えた）ことがあります。"
        "人がもう一度言った答えは聞き直さずに使います:\n" + "\n".join(lines) + "\n" + tail
    )
