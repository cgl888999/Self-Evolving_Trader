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


def test_manual_full_reset_clears_context_and_tracks_rounds(monkeypatch):
    calls = []
    ai = _ai(monkeypatch, calls)
    state = EpisodeState()
    ai.decide(_ctx(30), state)
    ai.decide(_ctx(30), state)          # 同一根重跑：增量会话继续（仅测试计数）
    assert ai.session_rounds() == 2
    ai.reset_conversation()
    assert ai.session_rounds() == 0
    assert ai.last_session_rounds() == 2
    assert ai._convo == [] and ai._convo_ready is False
    ai.decide(_ctx(31), state)          # 重置后第一根必须是完整请求
    assert ai.last_trace.get("delta") is False
    assert ai.session_rounds() == 1


def test_auto_context_resets_do_not_reset_session_rounds(monkeypatch):
    """自动上下文重置（每 N 根压缩一次）不是会话边界：本会话轮数要继续累计，
    手动全量分析时才把累计轮数滚成“上次会话轮数”。"""
    calls = []
    ai = _ai(monkeypatch, calls)
    monkeypatch.setattr(C, "PROMPT_DELTA_RESET_BARS", 3)
    state = EpisodeState()
    for i in range(5):
        ai.decide(_ctx(30, start=i), state)
    assert sum(c["history"] is not None and len(c["history"]) == 1 for c in calls) >= 2  # 确实发生过自动重置
    assert ai.session_rounds() == 5
    assert ai.last_session_rounds() == 0
    ai.reset_conversation()
    assert ai.session_rounds() == 0
    assert ai.last_session_rounds() == 5
    ai.reset_conversation()             # 连点两次：上次会话轮数不能被清成 0
    assert ai.last_session_rounds() == 5


def test_new_trading_day_rolls_session_rounds(monkeypatch):
    calls = []
    ai = _ai(monkeypatch, calls)
    state = EpisodeState()
    ai.decide(_ctx(30, start=66), state)     # 第 1 个交易日
    ai.decide(_ctx(30, start=67), state)     # 跨到第 2 个交易日：新会话
    assert ai.last_session_rounds() == 1
    assert ai.session_rounds() == 1


def test_h1_delta_only_sends_newly_closed_h1(monkeypatch):
    calls = []
    ai = _ai(monkeypatch, calls)

    def h1(t, n=None):
        k = 2 + max(0, (t - 54000) // 3600)
        rows = [{"time": 36000 + i * 3600, "open": 10 + i, "high": 11 + i, "low": 9 + i,
                 "close": 10.5 + i, "ema20": 10.2 + i, "atr": 1.0, "tick_volume": 10.0}
                for i in range(k)]
        return pd.DataFrame(rows)

    monkeypatch.setattr(P.D, "h1_closed_before", h1)
    state = EpisodeState()
    ai.decide(_ctx(30, start=30), state)
    ai.decide(_ctx(30, start=34), state)        # 跨过一根新收盘的 H1
    assert ai.last_trace.get("delta") is True
    block = calls[1]["user"].split(f"【新收盘的大周期 {C.HIGH_TF_LABEL}】")[1].split("【")[0].strip().splitlines()
    assert len(block) == 2                       # 表头 + 仅这一根新 H1
    assert "12.50" in block[1]


def test_time_going_backwards_forces_full_context(monkeypatch):
    """K 线时间倒退（切行情/回放）不能接着增量拼，必须重发完整上下文。"""
    calls = []
    ai = _ai(monkeypatch, calls)
    state = EpisodeState()
    ai.decide(_ctx(30, start=10), state)
    ai.decide(_ctx(30, start=0), state)
    assert ai.last_trace.get("delta") is False
    assert len(calls[1]["history"]) == 1
    assert "当前周期" in calls[1]["user"]


def test_reset_during_inflight_request_does_not_pollute_new_session(monkeypatch):
    """AI 请求进行中点“全量分析”：这次旧会话的结果不能计进新会话。"""
    calls = []
    box = {}

    def fake_chat(system, user, max_tokens=None, temperature=None, **kw):
        if len(calls) == 1:                      # 第 2 次请求（增量）期间被重置
            box["ai"].reset_conversation()
        calls.append(user)
        return ('{"action":"hold","cycle":"震荡区间","upper":110,"lower":90,"reason":"继续观察"}', {})

    monkeypatch.setattr(ai_decider.llm, "chat", fake_chat)
    monkeypatch.setattr(P.D, "h1_closed_before", lambda *a, **k: pd.DataFrame())
    ai = AIDecider(card_provider=lambda cycle, around_time=None, market_context=None: "CARD")
    ai.market_provider = lambda frame: {}
    box["ai"] = ai
    state = EpisodeState()
    ai.decide(_ctx(30), state)
    ai.decide(_ctx(31), state)                   # 期间被 reset_conversation
    assert ai.session_rounds() == 0              # 旧会话的这一次不算进新会话
    assert ai.last_session_rounds() == 1
    assert ai._convo == [] and ai._convo_ready is False
    ai.decide(_ctx(32), state)
    assert ai.last_trace.get("delta") is False   # 重置后第一根仍是全量
    assert ai.session_rounds() == 1


def test_aux_data_disappearing_is_stated(monkeypatch):
    """上一根有辅助数据、这一根没了：必须明说，不能让模型沿用旧数据。"""
    calls = []
    ai = _ai(monkeypatch, calls)
    box = {"on": True}
    ai.market_provider = (lambda frame: {"source": "binance", "age_s": 1,
                                         "flow": {"text": "订单流XYZ"}} if box["on"] else {})
    state = EpisodeState()
    ai.decide(_ctx(30), state)
    assert "订单流XYZ" in calls[0]["user"]
    box["on"] = False
    ai.decide(_ctx(31), state)
    assert "本根没有提供（上一根那份已不适用" in calls[1]["user"]


def test_delta_resets_when_token_budget_exceeded(monkeypatch):
    calls = []
    ai = _ai(monkeypatch, calls)
    monkeypatch.setattr(C, "PROMPT_DELTA_MAX_TOKENS", 100)   # 极小预算，第二根就会超
    state = EpisodeState()
    ai.decide(_ctx(30), state)
    ai.decide(_ctx(31), state)
    assert calls[0]["history"] is not None and len(calls[0]["history"]) == 1
    # 第二根估算 token 超预算 -> 重新全量（history 只剩卡片）
    assert calls[1]["history"] is not None and len(calls[1]["history"]) == 1


def test_cycle_change_appends_new_cards_without_full_reset(monkeypatch):
    """AI 改判周期时不重置对话（保缓存前缀），而是把新周期卡片作为本根补充消息。"""
    calls = []
    counter = {"n": 0}

    def provider(cycle, around_time=None, market_context=None):
        counter["n"] += 1
        return f"CARDS-{cycle}-{counter['n']}"

    def fake_chat(system, user, max_tokens=None, temperature=None, **kw):
        snap = dict(kw)
        if snap.get("history") is not None:
            snap["history"] = [dict(m) for m in snap["history"]]
        calls.append({"system": system, "user": user, **snap})
        cyc = "震荡区间" if len(calls) <= 3 else "上涨通道"
        return (f'{{"action":"hold","cycle":"{cyc}","upper":110,"lower":90,"reason":"继续观察"}}', {})

    monkeypatch.setattr(ai_decider.llm, "chat", fake_chat)
    monkeypatch.setattr(P.D, "h1_closed_before", lambda *a, **k: pd.DataFrame())
    ai = AIDecider(card_provider=provider)
    ai.market_provider = lambda frame: {}
    state = EpisodeState()
    ai.decide(_ctx(30), state)     # 模型答：震荡区间
    ai.decide(_ctx(31), state)     # 震荡区间
    ai.decide(_ctx(32), state)     # 震荡区间
    ai.decide(_ctx(33), state)     # 本根开始仍用震荡区间，模型答：上涨通道
    assert ai.last_cycle == "上涨通道"
    ai.decide(_ctx(34), state)     # 本根周期变为上涨通道 -> 不重置，追加新周期卡片
    fifth = calls[4]
    assert ai.last_trace.get("delta") is True       # 不是全量重置
    assert fifth["history"] is not None and len(fifth["history"]) >= 8
    assert "CARDS-上涨通道" in fifth["user"] and "周期判断已更新" in fifth["user"]
