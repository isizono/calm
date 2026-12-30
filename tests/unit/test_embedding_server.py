"""src/infra/embedding_server.py のユニットテスト

allow_reuse_addressはクラス属性としてモジュール読み込み時にsys.platformから
決まるため、importlib.reloadで実際に再評価させて両platformの値を検証する
（reloadの副作用は実platformでの値に戻してテスト終了後に残さない）。
"""
import http.client
import importlib
import json
import socket
import sys as _real_sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.infra import embedding_server

_ACTUAL_PLATFORM = _real_sys.platform


def _reload_under_platform(monkeypatch, platform_name):
    monkeypatch.setattr(embedding_server.sys, "platform", platform_name)
    importlib.reload(embedding_server)


class TestHost:
    def test_host_is_ipv4_loopback(self):
        """localhostではなく127.0.0.1を使う（::1優先環境での接続遅延を避けるため）"""
        assert embedding_server.HOST == "127.0.0.1"


class TestAllowReuseAddress:
    def test_enabled_on_non_windows(self, monkeypatch):
        try:
            _reload_under_platform(monkeypatch, "darwin")
            assert embedding_server.EmbeddingHTTPServer.allow_reuse_address is True
        finally:
            _reload_under_platform(monkeypatch, _ACTUAL_PLATFORM)

    def test_disabled_on_windows(self, monkeypatch):
        """WindowsのSO_REUSEADDRは使用中ポートへのbindを許し多重起動防止が効かなく
        なるため、Windowsでは無効化する"""
        try:
            _reload_under_platform(monkeypatch, "win32")
            assert embedding_server.EmbeddingHTTPServer.allow_reuse_address is False
        finally:
            # importlib.reloadの副作用(クラス属性の固定)を実platformに戻す
            _reload_under_platform(monkeypatch, _ACTUAL_PLATFORM)


@pytest.fixture
def fake_sentence_transformer(monkeypatch):
    """SentenceTransformerの呼び出しを記録する偽モジュールを差し込む。

    cachedがFalseの間は、local_files_only=Trueの呼び出しで
    ローカルキャッシュ不在時と同じOSErrorを送出する。
    """
    calls = []
    state = {"cached": True}

    def _fake(name, **kwargs):
        calls.append(kwargs)
        if kwargs.get("local_files_only") and not state["cached"]:
            raise OSError("couldn't find them in the cached files")
        return object()

    module = types.ModuleType("sentence_transformers")
    module.SentenceTransformer = _fake
    monkeypatch.setitem(_real_sys.modules, "sentence_transformers", module)
    monkeypatch.setattr(embedding_server, "_model", None)
    return calls, state


def test_load_model_uses_local_cache_without_hub_access(fake_sentence_transformer):
    """キャッシュ済みならlocal_files_only=Trueの1回だけで読み込む"""
    calls, _ = fake_sentence_transformer

    embedding_server._load_model()

    assert calls == [{"device": "cpu", "local_files_only": True}]
    assert embedding_server._model is not None


def test_load_model_falls_back_to_hub_when_not_cached(fake_sentence_transformer):
    """キャッシュに無ければHubから取得し直す"""
    calls, state = fake_sentence_transformer
    state["cached"] = False

    embedding_server._load_model()

    assert calls == [
        {"device": "cpu", "local_files_only": True},
        {"device": "cpu"},
    ]
    assert embedding_server._model is not None


class _Vector(list):
    def tolist(self):
        return list(self)


class _SlowModel:
    """同時に走っている推論の数と、受け取った文を記録する。gateを閉じると推論が終わらない。"""

    def __init__(self):
        self.gate = threading.Event()
        self.gate.set()
        self.running = self.most = 0
        self.batches = []
        self._lock = threading.Lock()

    def encode(self, texts):
        with self._lock:
            self.running += 1
            self.most = max(self.most, self.running)
            self.batches.append(list(texts))
        self.gate.wait(10)
        time.sleep(0.01)
        with self._lock:
            self.running -= 1
        return [_Vector([float(len(t))]) for t in texts]


@pytest.fixture
def running_server(monkeypatch):
    model = _SlowModel()
    monkeypatch.setattr(embedding_server, "_model", model)
    server = embedding_server.EmbeddingHTTPServer((embedding_server.HOST, 0), embedding_server.EmbeddingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield model, server.server_address[1]
    model.gate.set()
    server.shutdown()
    server.server_close()


def _encode(port, texts):
    conn = http.client.HTTPConnection(embedding_server.HOST, port, timeout=10)
    try:
        conn.request("POST", "/encode", json.dumps({"texts": texts, "prefix": "query"}))
        return json.loads(conn.getresponse().read())["embeddings"]
    finally:
        conn.close()


def _wait_until(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "時間内に条件を満たさなかった"
        time.sleep(0.005)


def test_concurrent_requests_are_encoded_one_at_a_time(running_server):
    """同時に届いても推論は1件ずつ走り、全員に自分の分が返る"""
    model, port = running_server
    texts = ["あ" * n for n in range(1, 13)]

    with ThreadPoolExecutor(12) as pool:
        got = list(pool.map(lambda t: _encode(port, [t]), texts))

    assert model.most == 1
    assert got == [[[float(len(embedding_server.QUERY_PREFIX + t))]] for t in texts]


def test_request_is_dropped_when_client_disconnected_while_waiting(running_server):
    """順番を待つ間に相手が切断したリクエストは、推論せずに捨てる"""
    model, port = running_server
    model.gate.clear()
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(_encode, port, ["先"])
        _wait_until(lambda: model.running == 1)
        body = json.dumps({"texts": ["待てなかった"], "prefix": "query"}).encode()
        gone = socket.create_connection((embedding_server.HOST, port))
        gone.sendall(b"POST /encode HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        time.sleep(0.1)
        gone.close()
        model.gate.set()
        assert len(first.result()) == 1

    assert len(_encode(port, ["あと"])) == 1
    assert [t for batch in model.batches for t in batch] == [embedding_server.QUERY_PREFIX + t for t in ("先", "あと")]


def test_large_request_lets_others_in_between_chunks(running_server):
    """大きなリクエストは区切って走り、途中で順番を譲っても、結果は元の並びで全件返る"""
    model, port = running_server
    texts = ["あ" * (n % 7 + 1) for n in range(embedding_server._ENCODE_CHUNK * 2 + 5)]

    got = _encode(port, texts)

    assert [len(b) for b in model.batches] == [embedding_server._ENCODE_CHUNK, embedding_server._ENCODE_CHUNK, 5]
    assert got == [[float(len(embedding_server.QUERY_PREFIX + t))] for t in texts]
