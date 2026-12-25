"""均线走平 + 拒绝K线/破结构K线 → 先减仓一部分保住利润；跌破均线离场测试。"""
from __future__ import annotations

import pandas as pd

from sim import config as C, engine as E


class _Hold:
    def plan(self, warmup):
        return E.ZonePlan("上涨通道", 150.0, 50.0)

    def decide(self, ctx, state):
        return E.BarDecision("hold")


def _df(rows):
    data = []
    for i, r in enumerate(rows):
        data.append({"time": 1_700_000_000 + i * 900, "atr": 1.0, "tick_volume": 10.0, **r})
    return pd.DataFrame(data)


def _bar(close, *, open_=None, high=None, low=None):
    o = close if open_ is None else open_
    h = max(o, close) + 0.2 if high is None else high
    l = min(o, close) - 0.2 if low is None else low
    return {"open": o, "high": h, "low": l, "close": close}


def _runner(df, *, side="buy", entry=100.0, sl=95.0, tp1=150.0, tp2=160.0, half=False,
            trimmed=False, fidx=0):
    r = E.EpisodeRunner(_Hold(), "t", use_ticks=False)
    r.plan = E.ZonePlan("上涨通道", 150.0, 50.0)
    r.active = True
    r.engaged = True
    r.atr = 1.0
    r._make_ep(fidx, int(df["time"].iloc[fidx]), 1.0)
    p = E.Position(side, entry, entry if half else sl, tp1, tp2, initial_risk=abs(entry - sl))
    if half:
        p.half_closed = True
        p.pre_be_sl = sl
    p.trimmed = trimmed
    r.state.risk = abs(entry - sl)
    r.state.position = p
    r.ep.steps.append(E._snap(fidx, df.iloc[fidx], r.state, E.BarDecision("filled")))
    return r


def _flat_rows(n=12, close=101.0, ema0=100.0, ema_step=0.01):
    """均线走平、浮盈 0.2R（不到减仓门槛 0.3R）的安全序列。"""
    return [{"open": close - 0.1, "high": close + 0.2, "low": close - 0.4, "close": close,
             "ema20": ema0 + ema_step * i} for i in range(n)]


def test_flat_plus_rejection_candle_trims_part_of_position_before_tp1(monkeypatch):
    """EMA走平 + 明显拒绝K线 + 浮盈≥0.3R → 只减仓一部分、移保本，不整单平掉。"""
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", False)
    rows = _flat_rows(8, close=101.0, ema0=100.0, ema_step=0.01)   # 浮盈 0.2R，不触发减仓
    # 第6根：长上影拒绝K线（上影 0.8ATR，收盘回到振幅下半区），收盘 102.6 = 0.52R
    rows[6] = {"open": 104.0, "high": 104.8, "low": 102.0, "close": 102.6, "ema20": 100.06}
    rows[7] = {"open": 102.7, "high": 102.8, "low": 102.0, "close": 102.5, "ema20": 100.07}
    df = _df(rows)
    r = _runner(df, half=False)
    for j in range(1, 7):
        r.feed(df, j)
        if r.done:
            break
    p = r.state.position
    assert not r.done and p is not None
    assert p.trimmed is True
    assert abs(p.closed_frac - 0.5) < 1e-9
    assert 0.2 < p.realized_R < 0.3            # 0.5 * 0.52R
    assert abs(p.sl - 100.0) < 1e-9             # 剩余止损收到入场价保本
    trims = [s for s in r.ep.steps if (s.get("decision") or {}).get("action") == "auto_trim"]
    assert len(trims) == 1 and trims[0]["extra"]["outcome"] == "均线走平+拒绝K线减仓"


def test_flat_plus_structure_break_candle_trims(monkeypatch):
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", False)
    rows = []
    for i in range(6):
        rows.append({"open": 102.8, "high": 103.2, "low": 102.5, "close": 103.0,
                     "ema20": 100.0 + 0.01 * i})
    # 第5根：收盘 102.2 跌破前3根最低价 102.5（破结构），浮盈 0.44R，无长上影
    rows[5] = {"open": 102.8, "high": 103.0, "low": 101.8, "close": 102.2, "ema20": 100.05}
    df = _df(rows)
    r = _runner(df, half=False)
    for j in range(1, 6):
        r.feed(df, j)
    p = r.state.position
    assert not r.done and p is not None and p.trimmed is True
    assert abs(p.closed_frac - 0.5) < 1e-9
    trims = [s for s in r.ep.steps if (s.get("decision") or {}).get("action") == "auto_trim"]
    assert trims and trims[0]["extra"]["outcome"] == "均线走平+破结构减仓"


def test_flat_alone_does_not_trim_or_close(monkeypatch):
    """只有均线走平、没有拒绝K线/破结构K线 → 不减仓也不离场（不再一刀切全平）。"""
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", False)
    rows = []
    for i in range(14):
        rows.append({"open": 102.0, "high": 102.3, "low": 101.8, "close": 102.2,
                     "ema20": 100.0 + 0.01 * i})     # 浮盈 0.44R，收在上半区、无长上影
    df = _df(rows)
    r = _runner(df, half=False)
    for j in range(1, 14):
        r.feed(df, j)
    assert not r.done and r.state.position is not None
    assert r.state.position.closed_frac == 0 and r.state.position.trimmed is False


def test_weak_trim_only_once(monkeypatch):
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", False)
    rows = _flat_rows(8, close=101.0, ema0=100.0, ema_step=0.01)
    rows[6] = {"open": 104.0, "high": 104.8, "low": 102.0, "close": 102.6, "ema20": 100.06}
    rows[7] = {"open": 104.8, "high": 105.2, "low": 102.0, "close": 102.4, "ema20": 100.07}
    df = _df(rows)
    r = _runner(df, half=False)
    for j in range(1, 8):
        r.feed(df, j)
    p = r.state.position
    assert not r.done and p is not None
    assert abs(p.closed_frac - 0.5) < 1e-9
    trims = [s for s in r.ep.steps if (s.get("decision") or {}).get("action") == "auto_trim"]
    assert len(trims) == 1


def test_ema_lose_exit_after_half_close(monkeypatch):
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", False)
    n = 12
    rows = [{"open": 101.0, "high": 101.2, "low": 100.8, "close": 101.0,
             "ema20": 100.0 + 0.5 * i} for i in range(n)]    # 均线陡升、收盘在均线下方
    df = _df(rows)
    r = _runner(df, half=True)
    for j in range(1, n):
        r.feed(df, j)
        if r.done:
            break
    assert r.done and r.ep.outcome == "跌破均线离场"


def test_ema_lose_exit_not_applied_before_half_or_trim(monkeypatch):
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", False)
    n = 12
    rows = [{"open": 101.0, "high": 101.2, "low": 100.8, "close": 101.0,
             "ema20": 100.0 + 0.5 * i} for i in range(n)]
    df = _df(rows)
    r = _runner(df, half=False)
    for j in range(1, n):
        r.feed(df, j)
    assert not r.done and r.state.position is not None


def test_ema_lose_exit_applies_after_trim(monkeypatch):
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", False)
    n = 12
    rows = [{"open": 101.0, "high": 101.2, "low": 100.8, "close": 101.0,
             "ema20": 100.0 + 0.5 * i} for i in range(n)]
    df = _df(rows)
    r = _runner(df, half=False, trimmed=True)
    for j in range(1, n):
        r.feed(df, j)
        if r.done:
            break
    assert r.done and r.ep.outcome == "跌破均线离场"


def test_weak_trim_and_ema_exit_can_be_disabled(monkeypatch):
    monkeypatch.setattr(C, "EMA_FLAT_EXIT_ENABLED", False)
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", False)
    rows = _flat_rows(12, close=102.2, ema0=100.0, ema_step=0.01)
    rows[6] = {"open": 104.0, "high": 104.8, "low": 102.0, "close": 102.6, "ema20": 100.06}
    df = _df(rows)
    r = _runner(df, half=True)
    for j in range(1, 12):
        r.feed(df, j)
    assert not r.done and r.state.position is not None


def test_default_config_weak_trim_settings():
    assert C.WEAK_TRIM_ENABLED is True
    assert C.WEAK_TRIM_FRAC == 0.5
    assert C.WEAK_TRIM_MIN_R == 0.3
    assert C.WEAK_TRIM_REJECTION_WICK_ATR == 0.5
    assert C.WEAK_TRIM_STRUCT_BARS == 3
