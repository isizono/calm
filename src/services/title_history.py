"""活動の題を変えたときに、前の題を説明の末尾へ残す行の扱い。"""

# 前の題を残す行の頭
PREVIOUS_TITLE_PREFIX = "前の題: "


def _rows(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith(PREVIOUS_TITLE_PREFIX)]


def strip_previous_titles(description: str) -> str:
    """前の題の行を除いた説明を返す。説明の言い回しを読む判定は、昔の題を今の状況として読まない。"""
    return "\n".join(
        line for line in description.splitlines() if not line.startswith(PREVIOUS_TITLE_PREFIX)
    ).rstrip()


def keep_previous_titles(old_description: str, new_description: str, replaced_title: str | None) -> str:
    """前の題の行を、書き込む説明に残す。

    old_descriptionに行があれば、それを正としてnew_description側の行は捨てて末尾に付け直す
    （読み出した説明はcitationが展開されていて、書き戻されると同じ題が別の行に見える）。
    replaced_title（今回置き換える題）があれば、まだ無ければ1行足す。
    """
    kept = _rows(old_description)
    if replaced_title is not None:
        line = PREVIOUS_TITLE_PREFIX + " ".join(replaced_title.split())
        if line not in kept:
            kept = kept + [line]
    if not kept:
        return new_description
    body = strip_previous_titles(new_description) if _rows(old_description) else new_description.rstrip()
    if not body:
        return "\n".join(kept)
    return body + "\n\n" + "\n".join(kept)
