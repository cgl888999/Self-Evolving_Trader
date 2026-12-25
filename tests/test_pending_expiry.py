"""空仓开仓挂单超过 PENDING_CANCEL_BARS 根 K 线未触发自动撤单。"""
from __future__ import annotations

import pandas as pd

from sim import config as C, engine as E


def _df(n=20, price=99.0):
    rows = []
    for i in range(n):
        rows.append({"time": 1_700_000_000 + i * 900, "open": price - 1, "high": price + 1,
                     "low": price - 1, "close": price, "atr": 1.0,
                     "ema20": price, "tick_volume": 10.0})
    return pd.DataFrame(rows)


class _Decider:
    def __init__(self, first):
        self.first = first
        self.calls = 0

    def plan(self, warmup):
        return E.ZonePlan("震荡区间", 100.0, 99.0)

    def decide(self, ctx, state):
        self.calls += 1
        if self.calls == 1:
            return self.first
        return E.BarDecision("hold")


def test_pending_expires_after_eight_unfilled_bars(monkeypatch):
    monkeypatch.setattr(C, "ENTRY_FILTER_ENABLED", False)
    df = _df()
    dec = _Decider(E.BarDecision("place_stop", "buy", 110.0, 105.0, 115.0, 120.0))
    r = E.EpisodeRunner(dec, "exp", use_ticks=False)
    r.begin(df, 0)
    for j in range(1, 9):                 # 第 1 根挂单，随后 7 根未触发（age=7）
        r.feed(df, j)
    assert r.state.pending is not None
    assert not any(s.get("event") == "expire" for s in r.ep.steps)
    r.feed(df, 9)                          # 第 8 根仍未触发 -> 自动撤单
    assert r.state.pending is None
    exp = [s for s in r.ep.steps if s.get("event") == "expire"]
    assert len(exp) == 1 and exp[0]["bar_index"] == 9 and exp[0]["n"] == C.PENDING_CANCEL_BARS


def test_replace_pending_resets_age(monkeypatch):
    monkeypatch.setattr(C, "ENTRY_FILTER_ENABLED", False)
    df = _df()
    dec = _Decider(E.BarDecision("place_stop", "buy", 110.0, 105.0, 115.0, 120.0))
    r = E.EpisodeRunner(dec, "exp2", use_ticks=False)
    r.begin(df, 0)
    for j in range(1, 6):
        r.feed(df, j)
    # 第 6 根换成更远的挂单：年龄从这根重新算
    r.commit_decision(df, 5, E.BarDecision("place_stop", "buy", 112.0, 107.0, 118.0, 122.0),
                      manual=True)
    for j in range(6, 13):                 # 新挂单后又过了 7 根，还没到 8 根
        r.feed(df, j)
    assert r.state.pending is not None and r.state.pending.entry == 112.0
    r.feed(df, 13)                         # 第 8 根仍未触发 -> 撤单
    assert r.state.pending is None
    assert any(s.get("event") == "expire" and s.get("bar_index") == 13 for s in r.ep.steps)


def test_reverse_exit_order_is_not_expired_while_holding(monkeypatch):
    """持仓期间的反向平仓触发单不属于“空仓开仓挂单”，不按 8 根自动撤。"""
    monkeypatch.setattr(C, "ENTRY_FILTER_ENABLED", False)
    monkeypatch.setattr(C, "EMA_FLAT_EXIT_ENABLED", False)   # 本测试只测挂单超时，别被均线离场收尾
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", False)
    df = _df()
    dec = _Decider(E.BarDecision("place_stop", "sell", 80.0, 0.0, 0.0, 0.0))  # 持仓后转反向平仓单
    r = E.EpisodeRunner(dec, "exp3", use_ticks=False)
    r.begin(df, 0)
    r._make_ep(1, int(df["time"].iloc[1]), 1.0)
    r.engaged = True
    r.state.position = E.Position("buy", 100.0, 90.0, 120.0, 130.0, initial_risk=10.0)
    r.state.risk = 10.0
    r.commit_decision(df, 1, dec.first)
    assert r.state.pending is not None and r.state.pending.side == "sell"
    for j in range(2, 12):
        r.feed(df, j)
    assert r.state.pending is not None       # 超过 8 根也保留
    assert not any(s.get("event") == "expire" for s in r.ep.steps)
