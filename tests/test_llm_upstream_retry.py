"""上游 429（套餐并发满）/ 502（线路暂不可用）自动退避重试，以及进程级在飞并发上限。"""
from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager

import pytest

from sim import config as C
from sim import llm

OK_LINES = [
    'data: {"choices":[{"delta":{"content":"{\\"action\\":\\"hold\\"}"}}]}',
    'data: {"usage":{"prompt_tokens":10,"completion_tokens":2}}',
    'data: [DONE]',
]


class _Resp:
    def __init__(self, status_code=200, lines=(), body=b"", headers=None):
        self.status_code = status_code
        self._lines = list(lines)
        self._body = body
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_lines(self):
        yield from self._lines

    def read(self):
        return self._body


def _err(status: int, code: str, message: str, headers=None) -> _Resp:
    body = json.dumps({"error": {"code": code, "message": message, "type": code}}).encode("utf-8")
    return _Resp(status, body=body, headers=headers)


@pytest.fixture
def endpoint(monkeypatch):
    monkeypatch.setattr(llm.request_policy, "matches", lambda base: False)
    monkeypatch.setattr(llm, "_key", lambda base: "test-key")
    monkeypatch.setattr(llm, "_base", lambda: "https://example.test/v1")
    monkeypatch.setattr(llm, "_model", lambda: "test-model")
    sleeps = []
    monkeypatch.setattr(llm.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(llm._UpstreamLimiter, "MIN_PAUSE_S", 0.01)
    monkeypatch.setattr(llm._UpstreamLimiter, "MAX_PAUSE_S", 0.01)
    monkeypatch.setattr(C, "MAX_CONCURRENT_AI", 0)
    llm._UPSTREAM.reset()
    yield sleeps
    llm._UPSTREAM.reset()


def test_package_concurrency_429_retries_until_success(monkeypatch, endpoint):
    """套餐并发满 429 不再直接失败：退避重试，成功后正常返回。"""
    monkeypatch.setattr(llm, "_busy_delay", lambda fail_no, exc: 0.01)
    calls = {"n": 0}
    pieces = []

    def fake_stream(method, url, **kw):
        calls["n"] += 1
        if calls["n"] < 3:
            return _err(429, "package_concurrency_limit_exceeded",
                        "套餐并发已达上限，请等待当前请求完成重试", headers={"retry-after": "0"})
        return _Resp(200, lines=OK_LINES)

    monkeypatch.setattr(llm.httpx, "stream", fake_stream)
    text, usage = llm.chat_stream("sys", "user", max_tokens=100,
                                  on_piece=lambda p, k: pieces.append((k, p)))
    assert calls["n"] == 3
    assert '"action"' in text and usage.get("completion_tokens") == 2
    assert any("自动重试" in p for _, p in pieces)
    assert llm._UPSTREAM.inflight == 0


def test_502_channel_error_retries_until_success(monkeypatch, endpoint):
    """502 模型线路暂不可用：自动重试到成功。"""
    calls = {"n": 0}

    def fake_stream(method, url, **kw):
        calls["n"] += 1
        if calls["n"] < 3:
            return _err(502, "channel_error", "模型线路暂时不可用，请稍后再试")
        return _Resp(200, lines=OK_LINES)

    monkeypatch.setattr(llm.httpx, "stream", fake_stream)
    text, _ = llm.chat_stream("sys", "user", max_tokens=100)
    assert calls["n"] == 3 and '"action"' in text


def test_non_retryable_status_raises_immediately(monkeypatch, endpoint):
    calls = {"n": 0}

    def fake_stream(method, url, **kw):
        calls["n"] += 1
        return _err(401, "unauthorized", "invalid api key")

    monkeypatch.setattr(llm.httpx, "stream", fake_stream)
    with pytest.raises(RuntimeError, match="HTTP 401"):
        llm.chat_stream("sys", "user", max_tokens=100)
    assert calls["n"] == 1


def test_persistent_429_gives_up_after_busy_attempts(monkeypatch, endpoint):
    monkeypatch.setattr(llm, "_busy_delay", lambda fail_no, exc: 0.0)
    calls = {"n": 0}

    def fake_stream(method, url, **kw):
        calls["n"] += 1
        return _err(429, "package_concurrency_limit_exceeded", "套餐并发已达上限")

    monkeypatch.setattr(llm.httpx, "stream", fake_stream)
    with pytest.raises(RuntimeError, match="HTTP 429"):
        llm.chat_stream("sys", "user", max_tokens=100)
    assert calls["n"] == llm._UPSTREAM_BUSY_ATTEMPTS
    assert llm._UPSTREAM.inflight == 0


def test_upstream_limiter_caps_concurrent_requests(monkeypatch):
    """MAX_CONCURRENT_AI=2 时，真正发往上游的流式请求最多同时 2 个。"""
    monkeypatch.setattr(llm.request_policy, "matches", lambda base: False)
    monkeypatch.setattr(llm, "_key", lambda base: "test-key")
    monkeypatch.setattr(C, "MAX_CONCURRENT_AI", 2)
    llm._UPSTREAM.reset()
    gate = threading.Lock()
    state = {"active": 0, "peak": 0}

    @contextmanager
    def fake_stream(method, url, **kw):
        with gate:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        try:
            time.sleep(0.05)
            yield _Resp(200, lines=OK_LINES)
        finally:
            with gate:
                state["active"] -= 1

    monkeypatch.setattr(llm.httpx, "stream", fake_stream)
    results = []

    def worker():
        try:
            results.append(llm._stream_chat({"model": "m", "messages": []},
                                            "https://example.test/v1", None)[0])
        except Exception as exc:          # noqa: BLE001
            results.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    try:
        assert state["peak"] == 2
        assert len(results) == 6 and all('"action"' in r for r in results)
        assert llm._UPSTREAM.inflight == 0
    finally:
        llm._UPSTREAM.reset()


def test_concurrency_error_tightens_limit_to_others_in_flight(monkeypatch):
    """上游报套餐并发满、且还有 2 个请求在飞：上限临时收紧到 2，冷却后恢复设置值。"""
    monkeypatch.setattr(C, "MAX_CONCURRENT_AI", 4)
    llm._UPSTREAM.reset()
    try:
        llm._UPSTREAM.acquire()
        llm._UPSTREAM.acquire()
        assert llm._UPSTREAM.cap == 4
        llm._UPSTREAM.note_concurrency_limit(0.01)
        assert llm._UPSTREAM.cap == 2
    finally:
        llm._UPSTREAM.release()
        llm._UPSTREAM.release()
    assert llm._UPSTREAM.cap == 2
    llm._UPSTREAM.reset()
    assert llm._UPSTREAM.cap == 4
