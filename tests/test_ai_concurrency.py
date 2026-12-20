"""AI 并发上限：全局闸门最多同时放行 C.MAX_CONCURRENT_AI 个分析，0 = 不限制。"""
import threading
import time

import pytest

from sim import ai_decider as A, config as C


def test_default_is_unlimited(monkeypatch):
    monkeypatch.setattr(C, "MAX_CONCURRENT_AI", 0)
    assert C.MAX_CONCURRENT_AI == 0
    ai = A.AIDecider()
    # 不限制时多个线程可以同时进入分析
    barrier = threading.Barrier(4, timeout=2)
    errors = []

    def work():
        try:
            with A._Slot(ai):
                barrier.wait()
        except Exception as exc:      # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(3)
    assert not errors and A.ai_running() == 0


def test_limit_queues_extra_analysis(monkeypatch):
    monkeypatch.setattr(C, "MAX_CONCURRENT_AI", 1)
    first, second = A.AIDecider(), A.AIDecider()
    waited = []
    second.on_wait = lambda: waited.append(1)
    slot = A._Slot(first)
    slot.__enter__()
    result = {}

    def run_second():
        with A._Slot(second):
            result["acquired"] = True

    t = threading.Thread(target=run_second)
    t.start()
    try:
        time.sleep(0.3)
        assert "acquired" not in result, "达到上限时第二个分析必须排队"
        assert A.ai_running() == 1
        assert waited == [1], "排队时应通知一次 on_wait"
    finally:
        slot.__exit__(None, None, None)
    t.join(2)
    assert result.get("acquired") is True
    assert A.ai_running() == 0


def test_queued_analysis_can_be_cancelled(monkeypatch):
    monkeypatch.setattr(C, "MAX_CONCURRENT_AI", 1)
    holder = A._Slot(A.AIDecider())
    holder.__enter__()
    try:
        ai = A.AIDecider()
        ai.cancel_check = lambda: True
        with pytest.raises(InterruptedError):
            with A._Slot(ai):
                pass
    finally:
        holder.__exit__(None, None, None)
    assert A.ai_running() == 0


def test_plan_and_decide_hold_a_slot(monkeypatch):
    monkeypatch.setattr(C, "MAX_CONCURRENT_AI", 1)
    ai = A.AIDecider()
    seen = []

    def fake_plan(self, warmup):
        seen.append(A.ai_running())
        return A.ZonePlan("震荡区间", 1.0, 0.0)

    def fake_decide(self, ctx, state, *, phase="decide"):
        seen.append(A.ai_running())
        return A.BarDecision("hold")

    monkeypatch.setattr(A.AIDecider, "_plan", fake_plan)
    monkeypatch.setattr(A.AIDecider, "_decide", fake_decide)
    ai.plan(None)
    ai.decide(None, None)
    assert seen == [1, 1]
    assert A.ai_running() == 0
