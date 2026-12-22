"""canon（チームの公式文書置き場）を使うツール。

``CALM_CANON_URL`` が設定されているときだけ登録する。設定の無いCALMではツール一覧も
振る舞いも変わらない（`docs/spec/openapi.yaml` と `docs/reference.md` の表は、
設定の無い状態のツール一覧を写したもの）。中身は ``src/services/canon_bridge_service.py``。
"""

from __future__ import annotations

from typing import Literal

from canon_protocol import CanonError, ProtocolError

from src.services import canon_bridge_service as canon

_registered = False


def _guard(fn, *args, **kwargs) -> dict:
    try:
        result = fn(*args, **kwargs)
    except canon.CanonNotConfigured as e:
        return {"error": {"code": "CANON_NOT_CONFIGURED", "message": str(e)}}
    except CanonError as e:
        return {"error": {"code": e.code, "status": e.status, "message": e.message}}
    except (ProtocolError, ValueError) as e:
        return {"error": {"code": "CANON_PROTOCOL_ERROR", "message": str(e)}}
    except OSError as e:
        return {"error": {"code": "CANON_UNREACHABLE", "message": str(e)}}
    return result if isinstance(result, dict) else {"items": result}


def canon_publish(dry_run: bool = False) -> dict:
    """手元の一覧ファイル（canonに載せていいもの）に従って、canonへ上げ直す。

    一覧に入っていて中身が変わったものを上げ、一覧から外れたものをcanonから下ろす。
    同じことは一定間隔で自動でも行われるので、ふだんは呼ばなくてよい。今すぐ反映したい
    とき、または dry_run=True で何が上がるかを確かめたいときに使う。

    一覧の書き方（1行1件。ファイルの場所は環境変数 CALM_CANON_PUBLISH_LIST、既定はDBと同じフォルダの
    canon-publish.txt）::

        space: team
        calm:material:<番号>   designs/canon.md
        calm:decision:<番号>   decisions/header.md
        file:notes/onboarding.md

    Args:
        dry_run: Trueなら上げずに、上がるもの・下ろすものだけ返す

    Returns:
        pushed（上げた載せ先）, unchanged（変わっていない件数）, removed（下ろした載せ先）,
        conflicts（canon側が先に変わっていて上げなかったもの）, missing（出どころが無いもの）,
        errors, warnings
    """
    return _guard(canon.publish, dry_run=dry_run)


def canon_ask(
    question: str,
    space: str,
    path: str = "",
    queue: Literal["auto", "always", "never"] = "auto",
) -> dict:
    """canonに質問する。まず文書を探し、当たりが無ければスペースの受け箱に積む。

    受け箱に積まれた質問には担当の人（かその手元のClaude）が答え、答えが付くと
    canon_my_questions で見える。答えを使う前に、手元のCALMの決定と食い違っていないか
    search で確かめること。

    Args:
        question: 質問の文
        space: 聞く先のスペース
        path: 絞り込むフォルダ（省略でスペース全体）
        queue: auto=当たりが無いときだけ積む / always=必ず積む / never=探すだけ

    Returns:
        hits（当たった文書の箇所）, queued（積んだときの質問のid）
    """
    return _guard(canon.ask, question, space, path, queue)


def canon_my_questions() -> dict:
    """自分がcanonに出した質問と、付いた答えを返す。"""
    return _guard(canon.my_questions)


def canon_pull(space: str, path: str) -> dict:
    """canonの文書を取り寄せ、そのときの写しをCALMの資材として残す。

    写しは読むだけのもの。直したいときは canon_request_edit で修正依頼を出す。

    Args:
        space: スペース
        path: 文書のパス

    Returns:
        material（作った資材）, version（取り寄せた版）, editor（その文書の担当）
    """
    return _guard(canon.pull, space, path)


def canon_request_edit(space: str, path: str, base_version: str, body: str, title: str = "") -> dict:
    """canonの文書に修正依頼を出す。本文は直したあとの全文。

    Args:
        space: スペース
        path: 文書のパス
        base_version: もとにした版（canon_pull の version）。先に変わっていれば断られる
        body: 直したあとの本文（全文）
        title: 題も変えるときだけ
    """
    return _guard(canon.request_edit, space, path, base_version, body, title)


def canon_inbox() -> dict:
    """自分が担当するスペースに来た、答え待ちの質問と修正依頼を返す。"""
    return _guard(canon.inbox)


def canon_reply(
    action: Literal["answer", "merge", "reject"],
    id: str,
    body: str = "",
) -> dict:
    """canon_inbox に来たものに返す。

    - answer: 質問 id に body で答える
    - merge: 修正依頼 id を手元（出どころの資材かmdファイル）に取り込み、取り込み済みにする。
      手元が依頼のもとにした版から変わっていれば止まる。取り込んだ中身は次の上げ直しで載る。
      決定・トピック・ログが出どころのものは取り込まない（新しく記録する）
    - reject: 修正依頼 id を断る。body は断る理由

    Args:
        action: answer / merge / reject
        id: 質問か修正依頼のid
        body: 答えの文、または断る理由
    """
    if action == "answer":
        if not body.strip():
            return {"error": {"code": "VALIDATION_ERROR", "message": "answer には body が要る"}}
        return _guard(canon.answer, id, body)
    if action == "merge":
        return _guard(canon.merge_edit_request, id)
    if action == "reject":
        return _guard(canon.reject_edit_request, id, body)
    return {"error": {"code": "VALIDATION_ERROR", "message": f"action が不正: {action}"}}


TOOLS = (canon_publish, canon_ask, canon_my_questions, canon_pull, canon_request_edit, canon_inbox, canon_reply)


def register_canon_tools(mcp, *, start_sync: bool = True) -> bool:
    """設定があるときだけツールを登録し、自動の上げ直しを始める。登録したらTrue。"""
    global _registered
    if not canon.is_configured():
        return False
    if not _registered:
        for fn in TOOLS:
            mcp.tool()(fn)
        _registered = True
    if start_sync:
        canon.start_sync_thread()
    return True
