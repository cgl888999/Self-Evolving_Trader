"""均线走平/跌破均线离场（TP1 平半仓后）测试。"""
from __future__ import annotations

import pandas as pd

from sim import config as C, engine as E


class _Hold:
    def plan(self, warmup):
        return E.ZonePlan("上涨通道", 150.0, 50.0)

    def decide(self, ctx, state):
        return E.BarDecision("hold")


def _df(closes, emas, atr=1.0):
    rows = []
    for i, (c, e) in enumerate(zip(closes, emas)):
        rows.append({"time": 1_700_000_000 + i * 900, "open": c, "high": c + 0.5,
                     "low": c - 0.5, "close": c, "atr": atr, "ema20": e, "tick_volume": 10.0})
    return pd.DataFrame(rows)


def _runner(df, *, side="buy", entry=100.0, sl=95.0, tp1=105.0, tp2=120.0, half=True, fidx=0):
    r = E.EpisodeRunner(_Hold(), "t", use_ticks=False)
    r.plan = E.ZonePlan("上涨通道", 150.0, 50.0)
    r.active = True
    r.engaged = True
    r.atr = 1.0
    r._make_ep(fidx, int(df["time"].iloc[fidx]), 1.0)
    p = E.Position(side, entry, entry if half else sl, tp1, tp2, initial_risk=abs(entry - sl))
    p.half_closed = half
    if half:
        p.pre_be_sl = sl
    r.state.risk = abs(entry - sl)
    r.state.position = p
    r.ep.steps.append(E._snap(fidx, df.iloc[fidx], r.state, E.BarDecision("filled")))
    return r


def test_ema_flat_exit_after_half_close(monkeypatch):
    monkeypatch.setattr(C, "EMA_FLAT_EXIT_ENABLED", True)
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", False)
    # EMA 走平（ema 5根前=10.0, 现在=10.05, slope=0.05ATR <=0.1），收盘 101 > ema 10.05? 需要价格在均线上方
    n = 12
    closes = [101.0] * 12
    emas = [100.0 + 0.01 * i for i in range(n)]      # 走平，且价格在 EMA 上方
    df = _df(closes, emas)
    r = _runner(df, half=True)
    for j in range(1, n):
        r.feed(df, j)
        if r.done:
            break
    assert r.done and r.ep.outcome == "均线走平离场"


def test_ema_lose_exit_after_half_close(monkeypatch):
    monkeypatch.setattr(C, "EMA_FLAT_EXIT_ENABLED", True)
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", False)
    # EMA 仍明显上升（斜率 >0.1）但收盘跌破 EMA（价格 101 在 EMA 102 下方），仍在保本止损 100 之上
    n = 12
    closes = [101.0] * 12
    emas = [100.0 + 0.5 * i for i in range(n)]
    df = _df(closes, emas)
    r = _runner(df, half=True)
    for j in range(1, n):
        r.feed(df, j)
        if r.done:
            break
    assert r.done and r.ep.outcome == "跌破均线离场"


def test_ema_flat_exit_not_applied_before_half_close(monkeypatch):
    monkeypatch.setattr(C, "EMA_FLAT_EXIT_ENABLED", True)
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", False)
    n = 12
    closes = [101.0] * 12
    emas = [100.0 + 0.01 * i for i in range(n)]     # 走平
    df = _df(closes, emas)
    r = _runner(df, half=False)
    for j in range(1, n):
        r.feed(df, j)
    assert not r.done and r.state.position is not None


def test_ema_flat_exit_can_be_disabled(monkeypatch):
    monkeypatch.setattr(C, "EMA_FLAT_EXIT_ENABLED", False)
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", False)
    n = 12
    closes = [101.0] * 12
    emas = [100.0 + 0.01 * i for i in range(n)]
    df = _df(closes, emas)
    r = _runner(df, half=True)
    for j in range(1, n):
        r.feed(df, j)
    assert not r.done and r.state.position is not None
