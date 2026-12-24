"""新入场/平仓/挂单保护的回归测试（大周期确认、追单、限价、震荡区间、close、挂单频率）。"""
from __future__ import annotations

import pandas as pd
import pytest

from sim import config as C, engine as E, entry_filter, market_setup


def _trend_df(n=90, base=3300.0, up=True, step=0.05, accel=0.0008, wick=0.4):
    closes = []
    for i in range(n):
        move = step * i + accel * i * i
        closes.append(base + move if up else base + 5.0 - move)
    ema = pd.Series(closes).ewm(span=20, adjust=False).mean().tolist()
    rows = []
    for i, c in enumerate(closes):
        prev = closes[i - 1] if i else c
        rows.append({"time": 1_700_000_000 + i * 900, "open": prev,
                     "high": max(c, prev) + wick, "low": min(c, prev) - wick,
                     "close": c, "atr": 1.0, "ema20": ema[i], "tick_volume": 10.0})
    return pd.DataFrame(rows)


def _flat_df(n=20, price=99.0):
    return pd.DataFrame([{"time": 1_700_000_000 + i * 900, "open": price - 1,
                          "high": price + 1, "low": price - 1, "close": price,
                          "atr": 1.0, "ema20": price, "tick_volume": 10.0}
                         for i in range(n)])


class _Hold:
    def plan(self, warmup):
        last = float(warmup["close"].iloc[-1])
        return E.ZonePlan("上涨通道", last + 50, last - 50)

    def decide(self, ctx, state):
        return E.BarDecision("hold")


def _runner(df, j):
    r = E.EpisodeRunner(_Hold(), "t", use_ticks=False)
    r.begin(df, j)
    r._make_ep(j, int(df["time"].iloc[j]), float(df["atr"].iloc[j]))
    return r


def _buy_decision(close):
    return E.BarDecision("place_stop", "buy", close + 0.8, close - 2.0,
                         close + 3.8, close + 5.8, reason="突破")


def test_entry_filter_higher_timeframe_gate_uses_dynamic_label(monkeypatch):
    monkeypatch.setattr(C, "ENTRY_HTF_FILTER_ENABLED", True)
    monkeypatch.setattr(C, "ENTRY_HTF_MIN_SCORE", 3)
    good = market_setup.evaluate(_trend_df(up=True))
    bear_htf = market_setup.evaluate(_trend_df(up=False))
    neutral_htf = {"bull_count": 1, "bear_count": 1, "ema_dist_atr": 0.0,
                   "ema_slope_atr": 0.0, "pos20": 0.5, "ret3_atr": 0.0}
    assert entry_filter.check(good, "buy", htf_setup=good, htf_label="H1") == (True, "")
    ok, why = entry_filter.check(good, "buy", htf_setup=bear_htf, htf_label="4h")
    assert not ok and "大周期 4h" in why and "趋势条件" in why
    ok, why = entry_filter.check(good, "buy", htf_setup=neutral_htf, htf_label="30m")
    assert not ok and "30m" in why
    assert entry_filter.check(good, "buy", htf_setup=None) == (True, "")
    assert entry_filter.check(good, "buy", htf_setup={}) == (True, "")


def test_entry_filter_chase_and_limit_overextension(monkeypatch):
    monkeypatch.setattr(C, "ENTRY_MAX_CHASE_ATR", 2.0)
    good = market_setup.evaluate(_trend_df(up=True))
    atr = good["atr"]
    chase = {"bull_count": 5, "bear_count": 5, "ema_slope_atr": 1.0, "ema_dist_atr": 1.0,
             "ret3_atr": 3.27, "atr": atr}
    ok, why = entry_filter.check(chase, "buy", action="place_stop",
                                 entry=3300 + 0.8 * atr, close=3300.0)
    assert not ok and "不追" in why
    # 做空：setup.ret3_atr 为负，sgn*ret3 同样 = +3.27 -> 拦截
    chase_sell = dict(chase, ret3_atr=-3.27, ema_slope_atr=-1.0, ema_dist_atr=-1.0)
    ok, why = entry_filter.check(chase_sell, "sell", action="place_stop",
                                 entry=3300 - 0.8 * atr, close=3300.0)
    assert not ok and "不追" in why
    # 回踩后启动（沿交易方向 -0.28 ATR）不受 pos20=0.90 限制
    pullback = {"bull_count": 4, "ema_slope_atr": 0.9, "ema_dist_atr": 1.5,
                "ret3_atr": -0.28, "pos20": 0.90, "atr": atr}
    assert entry_filter.check(pullback, "buy", action="place_stop",
                              entry=3300 + 0.8 * atr, close=3300.0) == (True, "")

    # 限价单在 |距 EMA20|>=2 ATR 时禁止；突破单不受这条限价保护影响
    extended = {"bull_count": 5, "bear_count": 5, "ema_slope_atr": 1.0,
                "ema_dist_atr": 2.47, "ret3_atr": 0.2, "atr": atr}
    ok, why = entry_filter.check(extended, "buy", action="place_limit",
                                 entry=3300 - 0.5 * atr, close=3300.0)
    assert not ok and "限价" in why and "极端" in why
    assert entry_filter.check(extended, "buy", action="place_stop",
                              entry=3300 + 0.8 * atr, close=3300.0) == (True, "")


def test_entry_filter_range_cycle_stricter_stop_and_narrow_range():
    good = market_setup.evaluate(_trend_df(up=True))
    atr = good["atr"]
    hi5 = good["prior5_high"]
    # 现价在前5根高点之上 0.2ATR；entry=close+0.35 -> 距前高 0.55ATR（突破过滤通过）
    close = hi5 + 0.2 * atr
    base = dict(good, range10_width_atr=2.5)
    ok, why = entry_filter.check(base, "buy", action="place_stop",
                                 entry=close + 0.35 * atr, close=close, cycle="震荡区间")
    assert not ok and "震荡区间" in why
    assert entry_filter.check(base, "buy", action="place_stop",
                              entry=close + 0.45 * atr, close=close, cycle="震荡区间") == (True, "")
    # 非震荡区间 0.35 ATR 仍按 0.3 门槛通过（且已突破前高 0.55ATR）
    assert entry_filter.check(base, "buy", action="place_stop",
                              entry=close + 0.35 * atr, close=close, cycle="上涨通道") == (True, "")
    narrow = dict(base, range10_width_atr=1.0)
    ok, why = entry_filter.check(narrow, "buy", action="place_stop",
                                 entry=close + 0.8 * atr, close=close, cycle="震荡区间")
    assert not ok and "窄区间" in why
    # 限价单不受突破前5根极值限制
    assert entry_filter.check(narrow, "buy", action="place_limit",
                              entry=3299.0, close=3300.0, cycle="震荡区间") == (True, "")


def test_engine_htf_filter_blocks_when_higher_timeframe_not_confirmed(monkeypatch):
    monkeypatch.setattr(C, "ENTRY_HTF_FILTER_ENABLED", True)
    monkeypatch.setattr(C, "ENTRY_HTF_MIN_SCORE", 3)
    df = _trend_df(up=True)
    j = 80
    htf = _trend_df(up=False)
    monkeypatch.setattr(E.P, "h1_frame", lambda *a, **k: htf)
    r = _runner(df, j)
    r.commit_decision(df, j, _buy_decision(float(df["close"].iloc[j])))
    assert r.state.pending is None
    step = r.ep.steps[-1]
    assert step["extra"]["applied"] is False and "入场过滤拦截" in step["decision"]["reason"]
    assert "大周期" in step["decision"]["reason"]


def test_engine_htf_filter_uses_current_thread_timeframe_label(monkeypatch):
    """主周期换成 1h 时，大周期标签动态变成 4h，而不是写死 H1。"""
    monkeypatch.setattr(C, "ENTRY_HTF_FILTER_ENABLED", True)
    monkeypatch.setattr(C, "ENTRY_HTF_MIN_SCORE", 3)
    C.set_timeframe("1h")
    try:
        assert C.BASE_TF_LABEL == "1h" and C.HIGH_TF_LABEL == "4h"
        good = market_setup.evaluate(_trend_df(up=True))
        htf = market_setup.evaluate(_trend_df(up=False))
        ok, why = entry_filter.check(good, "buy", htf_setup=htf, htf_label=C.HIGH_TF_LABEL)
        assert not ok and "4h" in why
    finally:
        C.set_timeframe("15m")


def test_close_action_guard_rejects_deep_loss_profit_and_no_reversal():
    df = _trend_df(up=True)
    j = 80
    close = float(df["close"].iloc[j])

    r = _runner(df, j)
    r.state.position = E.Position("buy", close + 10.0, close + 5.0, close + 30.0, close + 40.0,
                                  initial_risk=5.0)
    r.state.risk = 5.0
    r.commit_decision(df, j, E.BarDecision("close", reason="想平"))
    assert not r.done and r.state.position is not None
    step = r.ep.steps[-1]
    assert step["extra"]["applied"] is False and "主动平仓拦截" in step["decision"]["reason"]
    assert "浮亏" in step["decision"]["reason"]

    r2 = _runner(df, j)
    r2.state.position = E.Position("buy", close - 10.0, close - 15.0, close + 10.0, close + 20.0,
                                   initial_risk=5.0)
    r2.state.risk = 5.0
    r2.commit_decision(df, j, E.BarDecision("close", reason="想跑"))
    assert not r2.done and "浮盈" in r2.ep.steps[-1]["decision"]["reason"]

    r3 = _runner(df, j)
    r3.state.position = E.Position("buy", close + 0.5, close - 4.5, close + 10.0, close + 20.0,
                                   initial_risk=5.0)
    r3.state.risk = 5.0
    r3.commit_decision(df, j, E.BarDecision("close", reason="想平"))
    assert not r3.done and "连续" in r3.ep.steps[-1]["decision"]["reason"]


def test_pending_cooldown_and_max_placements(monkeypatch):
    monkeypatch.setattr(C, "ENTRY_FILTER_ENABLED", False)
    df = _flat_df()
    r = _runner(df, 0)
    buy = E.BarDecision("place_stop", "buy", 110.0, 105.0, 115.0, 120.0)
    r.commit_decision(df, 1, buy)
    assert r.state.pending is not None
    # 第 2 根主动撤单；随后 4 根内同方向不得再挂，反向可以挂
    r.commit_decision(df, 2, E.BarDecision("cancel"))
    assert r.state.pending is None
    r.commit_decision(df, 3, buy)
    assert r.state.pending is None
    assert "挂单频率限制" in r.ep.steps[-1]["decision"]["reason"]
    # 反向不受同方向冷却限制
    r.commit_decision(df, 4, E.BarDecision("place_stop", "sell", 90.0, 95.0, 85.0, 80.0))
    assert r.state.pending is not None and r.state.pending.side == "sell"
    # 撤掉空单后，冷却期内同方向再挂空被拦；满 4 根后放行
    r.commit_decision(df, 5, E.BarDecision("cancel"))
    assert r.state.pending is None
    r.commit_decision(df, 6, E.BarDecision("place_stop", "sell", 90.0, 95.0, 85.0, 80.0))
    assert r.state.pending is None
    assert "挂单频率限制" in r.ep.steps[-1]["decision"]["reason"]
    r.commit_decision(df, 9, E.BarDecision("place_stop", "sell", 90.0, 95.0, 85.0, 80.0))
    assert r.state.pending is not None and r.state.pending.side == "sell"


def test_pending_max_placements_per_episode(monkeypatch):
    monkeypatch.setattr(C, "ENTRY_FILTER_ENABLED", False)
    monkeypatch.setattr(C, "PENDING_CANCEL_COOLDOWN_BARS", 0)
    monkeypatch.setattr(C, "PENDING_MAX_PLACEMENTS", 3)
    df = _flat_df(30)
    r = _runner(df, 0)
    def buy_at(entry):
        return E.BarDecision("place_stop", "buy", entry, entry - 5.0,
                             entry + 5.0, entry + 10.0)
    r.commit_decision(df, 1, buy_at(110.0))
    r.commit_decision(df, 2, buy_at(112.0))
    r.commit_decision(df, 3, buy_at(114.0))
    assert r.state.pending is not None
    r.commit_decision(df, 4, buy_at(116.0))
    assert "挂单频率限制" in r.ep.steps[-1]["decision"]["reason"]
    assert "上限 3" in r.ep.steps[-1]["decision"]["reason"]


def test_entry_filter_requires_breakout_beyond_prior_5_extreme(monkeypatch):
    monkeypatch.setattr(C, "ENTRY_BREAKOUT_FILTER_ENABLED", True)
    monkeypatch.setattr(C, "ENTRY_PRIOR_TOUCH_FILTER_ENABLED", False)
    good = market_setup.evaluate(_trend_df(up=True))
    atr = good["atr"]
    hi5 = good["prior5_high"]
    close = hi5 + 0.1 * atr
    # 做多：只比前5根高点高 0.2ATR < 0.5 -> 拦截
    ok, why = entry_filter.check(good, "buy", action="place_stop",
                                 entry=hi5 + 0.2 * atr, close=close)
    assert not ok and "前5根高点" in why
    # 高 0.6ATR 且距现价 0.5ATR -> 通过
    assert entry_filter.check(good, "buy", action="place_stop",
                              entry=hi5 + 0.6 * atr, close=close) == (True, "")
    # 限价单不受这条限制
    assert entry_filter.check(good, "buy", action="place_limit",
                              entry=hi5 - 0.5 * atr, close=close) == (True, "")

    bad = market_setup.evaluate(_trend_df(up=False))
    lo5 = bad["prior5_low"]
    close_s = lo5 - 0.1 * atr
    ok, why = entry_filter.check(bad, "sell", action="place_stop",
                                 entry=lo5 - 0.2 * atr, close=close_s)
    assert not ok and "前5根低点" in why
    assert entry_filter.check(bad, "sell", action="place_stop",
                              entry=lo5 - 0.6 * atr, close=close_s) == (True, "")


def test_entry_filter_breakout_can_be_disabled(monkeypatch):
    monkeypatch.setattr(C, "ENTRY_PRIOR_TOUCH_FILTER_ENABLED", False)
    good = market_setup.evaluate(_trend_df(up=True))
    hi5 = good["prior5_high"]
    atr = good["atr"]
    # 入场价只高前高 0.1ATR（若突破过滤开启会被拒），但距现价 0.3ATR 满足常规过滤
    close = hi5 - 0.2 * atr
    # 默认已关闭时，不要求突破前5根极值
    assert not getattr(C, "ENTRY_BREAKOUT_FILTER_ENABLED", True)
    assert entry_filter.check(good, "buy", action="place_stop",
                              entry=hi5 + 0.1 * atr, close=close) == (True, "")


def test_entry_filter_rejects_prior_touch_rejection_at_entry():
    base = {"atr": 1.0, "bull_count": 5, "bear_count": 5,
            "ema_slope_atr": 1.0, "ema_dist_atr": 1.0, "ret3_atr": 0.1}
    # 做多：前3根里有一根冲高到入场价 101.0 附近后收在 100.5（反向收回 0.5ATR）
    touched_sell_side = dict(base,
                             prior_highs=[100.2, 101.05, 100.8],
                             prior_lows=[99.2, 100.1, 99.9],
                             prior_closes=[99.8, 100.5, 100.4])
    ok, why = entry_filter.check(touched_sell_side, "buy", action="place_stop",
                                 entry=101.0, close=100.2)
    assert not ok and "反向收回" in why and "阻力" in why
    # 没有触位拒绝（前高离入场价远 / 触及后收在入场价上方）-> 通过
    clean = dict(base,
                 prior_highs=[100.2, 100.3, 100.4],
                 prior_lows=[99.2, 99.3, 99.4],
                 prior_closes=[99.8, 99.9, 100.0])
    assert entry_filter.check(clean, "buy", action="place_stop",
                              entry=101.0, close=100.2) == (True, "")
    # 做空镜像：前低触及 99 后收在 99.5（反弹收回）-> 支撑有效，拒绝
    touched_buy_side = dict(base, ema_slope_atr=-1.0, ema_dist_atr=-1.0,
                            prior_highs=[100.2, 100.0, 99.8],
                            prior_lows=[98.8, 98.95, 98.9],
                            prior_closes=[99.1, 99.5, 99.3])
    ok, why = entry_filter.check(touched_buy_side, "sell", action="place_stop",
                                 entry=99.0, close=99.8)
    assert not ok and "反向收回" in why and "支撑" in why


def test_entry_filter_chase_can_be_disabled():
    good = market_setup.evaluate(_trend_df(up=True))
    atr = good["atr"]
    chase = {"bull_count": 5, "bear_count": 5, "ema_slope_atr": 1.0, "ema_dist_atr": 1.0,
             "ret3_atr": 3.27, "atr": atr}
    assert float(C.ENTRY_MAX_CHASE_ATR or 0) == 0.0   # 当前默认关闭追单上限
    assert entry_filter.check(chase, "buy", action="place_stop",
                              entry=3300 + 0.8 * atr, close=3300.0) == (True, "")
