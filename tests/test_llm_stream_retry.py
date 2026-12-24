"""流式响应被对端中途掐断（incomplete chunked read / 读超时）时要自动重试。"""
from __future__ import annotations

import httpx
import pytest

from sim import llm


OK_LINES = [
    'data: {"choices":[{"delta":{"content":"{\\"action\\":\\"hold\\"}"}}]}',
    'data: {"usage":{"prompt_tokens":10,"completion_tokens":2}}',
    'data: [DONE]',
]


class _Ok:
    status_code = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_lines(self):
        yield from OK_LINES


class _Broken:
    """已经吐了一点内容后连接被掐断（就是 incomplete chunked read 的样子）。"""
    status_code = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_lines(self):
        yield 'data: {"choices":[{"delta":{"reasoning_content":"先想一下"}}]}'
        raise httpx.RemoteProtocolError(
            "peer closed connection without sending complete message body (incomplete chunked read)")


@pytest.fixture
def plain_endpoint(monkeypatch):
    """走普通（非内置池）流式接口的分支。"""
    monkeypatch.setattr(llm.request_policy, "matches", lambda base: False)
    monkeypatch.setattr(llm, "_key", lambda base: "test-key")
    monkeypatch.setattr(llm, "_base", lambda: "https://example.test/v1")
    monkeypatch.setattr(llm, "_model", lambda: "test-model")
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)


def test_chat_stream_retries_when_peer_closes_midstream(monkeypatch, plain_endpoint):
    calls = {"n": 0}
    pieces = []

    def fake_stream(method, url, **kw):
        calls["n"] += 1
        return _Broken() if calls["n"] == 1 else _Ok()

    monkeypatch.setattr(llm.httpx, "stream", fake_stream)
    text, usage = llm.chat_stream("sys", "user", max_tokens=100,
                                  on_piece=lambda p, k: pieces.append((k, p)))
    assert calls["n"] == 2
    assert '"action"' in text
    assert usage.get("completion_tokens") == 2
    # 重试时在流里给个提示，界面不会像卡住
    assert any("正在重试" in p for _, p in pieces)


def test_chat_stream_gives_up_after_all_transport_attempts(monkeypatch, plain_endpoint):
    calls = {"n": 0}

    def fake_stream(method, url, **kw):
        calls["n"] += 1
        return _Broken()

    monkeypatch.setattr(llm.httpx, "stream", fake_stream)
    with pytest.raises(llm.LLMNetworkError) as ei:
        llm.chat_stream("sys", "user", max_tokens=100)
    assert calls["n"] == llm._STREAM_TRANSPORT_ATTEMPTS
    assert "连接中断" in str(ei.value)


def test_chat_stream_retries_local_abort_read_error(monkeypatch, plain_endpoint):
    """本机软件中止连接（WinError 10053 → httpx.ReadError）也要换连接重试，不直接失败。"""
    calls = {"n": 0}

    class _ReadAbort(_Ok):
        def iter_lines(self):
            raise httpx.ReadError("[Errno 10053] 你的主机中的软件中止了一个已建立的连接。")

    def fake_stream(method, url, **kw):
        calls["n"] += 1
        return _ReadAbort() if calls["n"] <= 2 else _Ok()

    monkeypatch.setattr(llm.httpx, "stream", fake_stream)
    text, usage = llm.chat_stream("sys", "user", max_tokens=100)
    assert calls["n"] == 3
    assert '"action"' in text and usage.get("completion_tokens") == 2


def test_stream_chat_helper_also_retries(monkeypatch, plain_endpoint):
    calls = {"n": 0}

    def fake_stream(method, url, **kw):
        calls["n"] += 1
        return _Broken() if calls["n"] == 1 else _Ok()

    monkeypatch.setattr(llm.httpx, "stream", fake_stream)
    text, usage = llm._stream_chat({"model": "m", "messages": []},
                                   "https://example.test/v1", None)
    assert calls["n"] == 2 and '"action"' in text and usage.get("completion_tokens") == 2
