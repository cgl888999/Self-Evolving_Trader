"""增量对话缓存：完整卡片只发一次，之后每根只追加新数据；前缀保持逐字一致。"""
import pandas as pd
import pytest

from sim import ai_decider, config as C, prompt as P
from sim.ai_decider import AIDecider
from sim.engine import EpisodeState


def _ctx(n=30, start=0):
    rows = []
    for i in range(n):
        t = (start + i) * 900
        base = 100 + i
        rows.append({"time": t, "open": base, "high": base + 0.5, "low": base - 0.5,
                     "close": base + 0.2, "ema20": base + 0.1, "atr": 1.0,
                     "tick_volume": 100.0, "taker_buy_volume": 60.0})
    return pd.DataFrame(rows)


def _ai(monkeypatch, calls):
    def fake_chat(system, user, max_tokens=None, temperature=None, **kw):
        snap = dict(kw)
        if snap.get("history") is not None:
            snap["history"] = [dict(m) for m in snap["history"]]
        calls.append({"system": system, "user": user, **snap})
        return ('{"action":"hold","cycle":"震荡区间","upper":110,"lower":90,"reason":"继续观察"}', {})

    monkeypatch.setattr(ai_decider.llm, "chat", fake_chat)
    monkeypatch.setattr(P.D, "h1_closed_before", lambda *a, **k: pd.DataFrame())
    ai = AIDecider(card_provider=lambda cycle, around_time=None, market_context=None: "CARD-完整内容")
    ai.market_provider = lambda frame: {}
    return ai


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setattr(C, "PROMPT_DELTA_MODE", True)
    monkeypatch.setattr(C, "PROMPT_DELTA_RESET_BARS", 20)
    monkeypatch.setattr(C, "CARD_REFRESH_BARS", 20)


def test_first_call_sends_full_cards_then_delta_only(monkeypatch):
    calls = []
    ai = _ai(monkeypatch, calls)
    state = EpisodeState()
    ai.decide(_ctx(30), state)
    ai.decide(_ctx(31), state)

    assert len(calls) == 2
    first, second = calls
    # 第一次：历史里只有完整卡片；完整行情在动态 user 里
    assert len(first["history"]) == 1
    assert first["history"][0]["role"] == "user" and "CARD-完整内容" in first["history"][0]["content"]
    assert first["stable_user"] == ""
    assert "CARD-完整内容" not in first["user"]        # 卡片不在动态 user 里
    # 第二次：历史里应有卡片、第一次 user、第一次 assistant，再加增量
    history = second["history"]
    assert len(history) == 3
    assert history[0]["role"] == "user" and "CARD-完整内容" in history[0]["content"]
    assert history[1]["role"] == "user" and "当前周期" in history[1]["content"]
    assert history[2]["role"] == "assistant" and '"action":"hold"' in history[2]["content"]
    # 增量只带新一根，不重复完整窗口；状态没变就只写“同前”
    assert "新增 K 线" in second["user"]
    assert "130.2" in second["user"]                  # 第 31 根的 close
    assert "100.2" not in second["user"]              # 旧窗口没有被重复发送
    assert "状态】同前" in second["user"]


def test_full_prefix_is_identical_between_turns(monkeypatch):
    calls = []
    ai = _ai(monkeypatch, calls)
    state = EpisodeState()
    ai.decide(_ctx(30), state)
    ai.decide(_ctx(31), state)
    first, second = calls
    # 第二次请求的前 3 条（system + 卡片 + 完整行情）与第一次完全一致
    assert second["history"][0]["content"].startswith(P.CARDS_BLOCK_HEADER)
    assert second["history"][0]["content"] == first["history"][0]["content"]
    assert second["history"][1]["content"] == first["user"]
    assert second["system"] == first["system"]


def test_delta_resets_after_configured_bars(monkeypatch):
    calls = []
    ai = _ai(monkeypatch, calls)
    monkeypatch.setattr(C, "PROMPT_DELTA_RESET_BARS", 2)
    state = EpisodeState()
    ai.decide(_ctx(30), state)          # 第一次：完整
    ai.decide(_ctx(31), state)          # 第二次：增量
    ai.decide(_ctx(32), state)          # 第三次：达到 2 根，重新发完整上下文
    assert calls[1]["history"] is not None and len(calls[1]["history"]) == 3
    assert calls[2]["history"] is not None and len(calls[2]["history"]) == 1   # 只剩卡片
    assert "当前周期" in calls[2]["user"]


def test_delta_bar_keeps_full_window_cvd(monkeypatch):
    calls = []
    ai = _ai(monkeypatch, calls)
    state = EpisodeState()
    ai.decide(_ctx(30), state)
    ai.decide(_ctx(31), state)
    full_last = P.bars_to_text(_ctx(31), include_flow=True).splitlines()[-1]
    delta_line = next(line for line in calls[1]["user"].splitlines() if line.startswith("0 "))
    # 增量最后一条 K 线应与在完整窗口上算出的那一行完全一致（CVD 不归零）
    assert delta_line == full_last


def test_delta_works_without_cards(monkeypatch):
    calls = []
    ai = _ai(monkeypatch, calls)
    ai.card_provider = lambda cycle, around_time=None, market_context=None: ""
    state = EpisodeState()
    ai.decide(_ctx(30), state)
    ai.decide(_ctx(31), state)
    assert calls[0]["history"] == []
    assert len(calls[1]["history"]) == 2          # 第一次的 user + assistant
    assert "新增 K 线" in calls[1]["user"]


def test_delta_mode_off_keeps_full_prompt(monkeypatch):
    calls = []
    ai = _ai(monkeypatch, calls)
    monkeypatch.setattr(C, "PROMPT_DELTA_MODE", False)
    state = EpisodeState()
    ai.decide(_ctx(30), state)
    ai.decide(_ctx(31), state)
    for call in calls:
        assert call["history"] is None
        assert call["stable_user"].startswith(P.CARDS_BLOCK_HEADER)
        assert "当前周期" in call["user"]


def test_new_trading_day_starts_fresh_full_context(monkeypatch):
    calls = []
    ai = _ai(monkeypatch, calls)
    state = EpisodeState()
    # 第 1 个交易日最后一根：95*900；下一根 96*900 进入新交易日
    ai.decide(_ctx(30, start=66), state)
    ai.decide(_ctx(31, start=66), state)
    assert calls[1]["history"] is not None and len(calls[1]["history"]) == 1  # 只剩卡片
    assert ai.last_trace.get("delta") is False
    assert "当前周期" in calls[1]["user"]


def test_gap_within_ten_bars_stays_incremental(monkeypatch):
    calls = []
    ai = _ai(monkeypatch, calls)
    state = EpisodeState()
    ai.decide(_ctx(30), state)          # 结束在 29
    ai.decide(_ctx(40), state)          # 结束在 39：diff 10 根
    assert ai.last_trace.get("delta") is True
    assert "新增 K 线" in calls[1]["user"]
    assert "130.2" in calls[1]["user"]   # 第 30 根
    assert "139.2" in calls[1]["user"]   # 第 39 根


def test_gap_over_ten_bars_forces_full_context(monkeypatch):
    calls = []
    ai = _ai(monkeypatch, calls)
    state = EpisodeState()
    ai.decide(_ctx(30), state)          # 结束在 29
    ai.decide(_ctx(41), state)          # 结束在 40：diff 11 根
    assert ai.last_trace.get("delta") is False
    assert calls[1]["history"] is not None and len(calls[1]["history"]) == 1
    assert "当前周期" in calls[1]["user"]


def test_session_key_supports_per_timeframe_offsets(monkeypatch):
    monkeypatch.setattr(C, "SESSION_DAY_OFFSETS", {"TEST:5m": 3600, "TEST": 0})
    # 同一个 bar，5m 的交易日从 01:00 算，15m 从 00:00 算，边界不同
    assert C.session_key(1800, "TEST", "5m") != C.session_key(1800, "TEST", "15m")
    assert C.session_key(1800, "TEST", "15m") == 0
