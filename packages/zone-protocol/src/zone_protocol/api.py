"""zoneサーバーのHTTPの経路と、それを呼ぶ小さなクライアント。

1件のものは ZONE/1 のテキスト（Content-Type: text/zone）で運び、一覧や検索結果は
JSON で返す。認証は ``Authorization: Bearer <トークン>``（トークンはzoneの画面で
Googleログインのあとに発行する）。

| 経路 | 送るもの | 返るもの |
|------|----------|----------|
| GET    /v1/me                                  | -                  | JSON {user, spaces:[{space, role}]} |
| PUT    /v1/spaces/{space}/docs/{path}          | document           | document（Editor/Updated/Version付き） |
| GET    /v1/spaces/{space}/docs/{path}          | -                  | document |
| DELETE /v1/spaces/{space}/docs/{path}          | -                  | JSON {deleted: true} |
| GET    /v1/spaces/{space}/docs?prefix=         | -                  | JSON {documents:[{path,title,version,editor,updated,source}]} |
| GET    /v1/search?q=&space=&prefix=&limit=     | -                  | JSON {hits:[{space,path,title,version,heading,snippet,score}]} |
| POST   /v1/questions?queue=auto|always|never   | question           | JSON {hits:[...], question: question文字列 or null} |
| GET    /v1/questions?mine=1                    | -                  | JSON {questions:[{question: ZONE/1文字列, answer: ZONE/1文字列 or null}]} |
| GET    /v1/inbox                               | -                  | JSON {questions:[...], edit_requests:[...]}（ZONE/1文字列の配列） |
| POST   /v1/questions/{id}/answer               | answer             | question（Status: answered） |
| POST   /v1/edit-requests                       | edit-request       | edit-request（Id/Status付き）。版が古ければ 409 |
| GET    /v1/edit-requests/{id}                  | -                  | edit-request |
| POST   /v1/edit-requests/{id}/close            | JSON {status, note}| edit-request |

エラーは JSON {error: {code, message}}。409 は版の衝突（Base-Version が今の版と違う）。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from zone_protocol.kinds import (
    Answer,
    Document,
    EditRequest,
    Question,
    validate_path,
    validate_space,
)
from zone_protocol.message import loads

MEDIA_TYPE = "text/zone"
API_PREFIX = "/v1"

QUEUE_AUTO = "auto"
QUEUE_ALWAYS = "always"
QUEUE_NEVER = "never"
QUEUE_MODES = (QUEUE_AUTO, QUEUE_ALWAYS, QUEUE_NEVER)


def doc_route(space: str, path: str) -> str:
    validate_space(space)
    validate_path(path)
    return f"{API_PREFIX}/spaces/{space}/docs/{urllib.parse.quote(path, safe='/')}"


def docs_route(space: str) -> str:
    validate_space(space)
    return f"{API_PREFIX}/spaces/{space}/docs"


class ZoneError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message


class Conflict(ZoneError):
    """版の衝突（409）。"""


# send(method, url, headers, body) -> (status, headers, body)
Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], bytes]]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """転送に従わない。従うと Authorization を別の宛先へ送ってしまうことがある。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def _urllib_transport(timeout: float) -> Transport:
    opener = urllib.request.build_opener(_NoRedirect)

    def send(method: str, url: str, headers: dict[str, str], body: bytes | None):
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers.items()), e.read()

    return send


@dataclass
class Hit:
    space: str
    path: str
    title: str
    heading: str
    snippet: str
    score: float
    version: str


class ZoneClient:
    """zoneサーバーを呼ぶ。依存を増やさないため標準ライブラリだけで書いている。"""

    def __init__(self, base_url: str, token: str | None, *, timeout: float = 15.0, transport: Transport | None = None):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._send = transport or _urllib_transport(timeout)

    # --- 低水準 ---

    def _request(self, method: str, route: str, *, body: str | bytes | None = None,
                 content_type: str | None = None, query: dict | None = None) -> tuple[int, dict[str, str], bytes]:
        url = self.base_url + route
        if query:
            q = {k: v for k, v in query.items() if v is not None}
            if q:
                url += "?" + urllib.parse.urlencode(q)
        headers = {"Accept": f"{MEDIA_TYPE}, application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = body.encode("utf-8") if isinstance(body, str) else body
        if data is not None:
            headers["Content-Type"] = content_type or f"{MEDIA_TYPE}; charset=utf-8"
        status, resp_headers, resp_body = self._send(method, url, headers, data)
        if status >= 400:
            code, message = "HTTP_ERROR", resp_body.decode("utf-8", "replace")[:500]
            try:
                err = json.loads(resp_body)["error"]
                code, message = err.get("code", code), err.get("message", message)
            except (ValueError, KeyError, TypeError):
                pass
            cls = Conflict if status == 409 else ZoneError
            raise cls(status, code, message)
        return status, resp_headers, resp_body

    def _json(self, *args, **kwargs) -> dict:
        _, _, body = self._request(*args, **kwargs)
        return json.loads(body or b"{}")

    # --- 文書 ---

    def me(self) -> dict:
        return self._json("GET", f"{API_PREFIX}/me")

    def put_document(self, doc: Document) -> Document:
        _, _, body = self._request("PUT", doc_route(doc.space, doc.path), body=doc.dumps())
        return Document.from_message(loads(body))

    def get_document(self, space: str, path: str) -> Document:
        _, _, body = self._request("GET", doc_route(space, path))
        return Document.from_message(loads(body))

    def delete_document(self, space: str, path: str) -> None:
        self._request("DELETE", doc_route(space, path))

    def list_documents(self, space: str, prefix: str = "") -> list[dict]:
        return self._json("GET", docs_route(space), query={"prefix": prefix or None})["documents"]

    def search(self, q: str, *, space: str | None = None, prefix: str | None = None, limit: int = 10) -> list[Hit]:
        data = self._json("GET", f"{API_PREFIX}/search", query={"q": q, "space": space, "prefix": prefix, "limit": limit})
        return [Hit(**h) for h in data["hits"]]

    # --- 質問 ---

    def ask(self, question: Question, queue: str = QUEUE_AUTO) -> tuple[list[Hit], Question | None]:
        """質問する。queue=auto は文書に当たりが無いときだけ受け箱に積む。"""
        if queue not in QUEUE_MODES:
            raise ValueError(f"queue は {QUEUE_MODES} のどれか")
        data = self._json("POST", f"{API_PREFIX}/questions", body=question.dumps(), query={"queue": queue})
        q = data.get("question")
        return [Hit(**h) for h in data["hits"]], (Question.from_message(loads(q)) if q else None)

    def my_questions(self) -> list[tuple[Question, Answer | None]]:
        data = self._json("GET", f"{API_PREFIX}/questions", query={"mine": 1})
        out = []
        for item in data["questions"]:
            q = Question.from_message(loads(item["question"]))
            a = Answer.from_message(loads(item["answer"])) if item.get("answer") else None
            out.append((q, a))
        return out

    def inbox(self) -> tuple[list[Question], list[EditRequest]]:
        data = self._json("GET", f"{API_PREFIX}/inbox")
        return (
            [Question.from_message(loads(t)) for t in data["questions"]],
            [EditRequest.from_message(loads(t)) for t in data["edit_requests"]],
        )

    def answer(self, answer: Answer) -> Question:
        route = f"{API_PREFIX}/questions/{urllib.parse.quote(answer.in_reply_to, safe='')}/answer"
        _, _, body = self._request("POST", route, body=answer.dumps())
        return Question.from_message(loads(body))

    # --- 編集依頼 ---

    def request_edit(self, req: EditRequest) -> EditRequest:
        _, _, body = self._request("POST", f"{API_PREFIX}/edit-requests", body=req.dumps())
        return EditRequest.from_message(loads(body))

    def get_edit_request(self, request_id: str) -> EditRequest:
        _, _, body = self._request("GET", f"{API_PREFIX}/edit-requests/{urllib.parse.quote(request_id, safe='')}")
        return EditRequest.from_message(loads(body))

    def close_edit_request(self, request_id: str, status: str, note: str = "") -> EditRequest:
        route = f"{API_PREFIX}/edit-requests/{urllib.parse.quote(request_id, safe='')}/close"
        _, _, body = self._request("POST", route, body=json.dumps({"status": status, "note": note}),
                                   content_type="application/json")
        return EditRequest.from_message(loads(body))
