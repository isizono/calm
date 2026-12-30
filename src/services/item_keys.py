"""一括で受け取るitemのうち、どの引数でもないキーを知らせる。"""

from collections.abc import Iterable


def unknown_key_warnings(items: list[dict], known: Iterable[str]) -> list[dict]:
    """知らないキーを渡したitemごとに {index, unknown_keys, message} を返す。

    itemはキーを自由に持てる形で受け取るため、綴り違いや別のツールの引数は検証で弾かれず、
    書けたと思い込んだまま捨てられる。
    """
    known = set(known)
    warnings = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        unknown = sorted(str(k) for k in item if k not in known)
        if not unknown:
            continue
        message = f"{', '.join(unknown)} はこのツールの引数に無いので、保存していない"
        if "related" in unknown:
            message += "。関連づけは add_relation で張る"
        warnings.append({"index": i, "unknown_keys": unknown, "message": message})
    return warnings
