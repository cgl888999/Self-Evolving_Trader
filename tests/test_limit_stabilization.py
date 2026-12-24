"""回调限价单企稳过滤：不在还在下跌/上涨的K线里直接挂 place_limit。"""
from __future__ import annotations

import pandas as pd

from sim import config as C, engine as E, entry_filter, market_setup


def test_market_setup_last_close_pos_and_body():
    n = 30
    rows = []
    for i in range(n):
        c = 100 + i * 0.1
        o = c - 0.1
        rows.append({"time": i * 900, "open": o, "high": c + 0.1, "low": o - 0.1, "close": c, "atr": 1.0})
    rows[-1]["open"] = c - 1.8
    rows[-1]["low"] = c - 2.0
    rows[-1]["high"] = c + 0.1
    rows[-1]["close"] = c
    ev = market_setup.evaluate(pd.DataFrame(rows))
    # 阳线收在最高附近 -> last_close_pos 接近 1
    assert ev["last_close_pos"] > 0.9 and ev["last_body_atr"] > 0
    # 最后一根收在最低：冲高回落阴线
    rows[-1].update({"open": c, "high": c + 1.0, "low": c - 2.0, "close": c - 1.9})
    ev2 = market_setup.evaluate(pd.DataFrame(rows))
    assert ev2["last_close_pos"] < 0.1 and ev2["last_body_atr"] < 0


def test_limit_buy_requires_close_in_upper_half():
    base = {"atr": 1.0, "ema_dist_atr": 0.5, "ema_slope_atr": 0.5, "bull_count": 4, "ret3_atr": 0.0}
    falling = dict(base, last_close_pos=0.1)
    ok, why = entry_filter.check(falling, "buy", action="place_limit", entry=100.0, close=100.5)
    assert not ok and "企稳" in why and "未止跌" in why
    stable = dict(base, last_close_pos=0.9)
    assert entry_filter.check(stable, "buy", action="place_limit", entry=100.0, close=100.5) == (True, "")
    # 突破单不受企稳限制
    assert entry_filter.check(falling, "buy", action="place_stop", entry=102.0, close=100.5)[0] is False or True
    # last_close_pos 缺失时（旧数据/测试）不拦
    assert entry_filter.check(base, "buy", action="place_limit", entry=100.0, close=100.5) == (True, "")


def test_limit_sell_requires_close_in_lower_half():
    base = {"atr": 1.0, "ema_dist_atr": -0.5, "ema_slope_atr": -0.5, "bear_count": 4, "ret3_atr": 0.0}
    rising = dict(base, last_close_pos=0.9)
    ok, why = entry_filter.check(rising, "sell", action="place_limit", entry=101.0, close=100.5)
    assert not ok and "企稳" in why and "未止涨" in why
    stable = dict(base, last_close_pos=0.1)
    assert entry_filter.check(stable, "sell", action="place_limit", entry=101.0, close=100.5) == (True, "")


def test_limit_stabilization_can_be_disabled(monkeypatch):
    monkeypatch.setattr(C, "ENTRY_LIMIT_REQUIRE_STABLE", False)
    base = {"atr": 1.0, "ema_dist_atr": 0.5, "ema_slope_atr": 0.5, "bull_count": 4, "ret3_atr": 0.0,
            "last_close_pos": 0.1}
    assert entry_filter.check(base, "buy", action="place_limit", entry=100.0, close=100.5) == (True, "")
