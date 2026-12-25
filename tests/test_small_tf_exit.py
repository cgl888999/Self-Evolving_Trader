"""小周期时间止损（成交后 N 根仍未走出最低浮盈 -> 收盘离场）测试。"""
from __future__ import annotations

import pandas as pd

from sim import config as C, engine as E


class _Hold:
    def plan(self, warmup):
        return E.ZonePlan("上涨通道", 150.0, 50.0)

    def decide(self, ctx, state):
        return E.BarDecision("hold")


def _df(closes):
    rows = []
    for i, c in enumerate(closes):
        rows.append({"time": 1_700_000_000 + i * 900, "open": c, "high": c + 1.0,
                     "low": c - 1.0, "close": c, "atr": 5.0, "ema20": c,
                     "tick_volume": 10.0})
    return pd.DataFrame(rows)


def _runner_with_position(df, j=0, entry=100.0, sl=95.0, tp1=150.0, tp2=160.0, side="buy"):
    r = E.EpisodeRunner(_Hold(), "t", use_ticks=False)
    r.plan = E.ZonePlan("上涨通道", 150.0, 50.0)
    r.active = True
    r.engaged = True
    r.atr = 5.0
    r._make_ep(j, int(df["time"].iloc[j]), 5.0)
    r.state.risk = abs(entry - sl)
    r.state.position = E.Position(side, entry, sl, tp1, tp2, initial_risk=abs(entry - sl))
    r.ep.steps.append(E._snap(j, df.iloc[j], r.state, E.BarDecision("filled")))
    return r


def test_stale_trade_exits_at_n_bars_when_profit_below_min(monkeypatch):
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", True)
    monkeypatch.setattr(C, "EMA_FLAT_EXIT_ENABLED", False)   # 本文件只测时间止损
    monkeypatch.setattr(C, "SMALL_TF_EXIT_BARS", 5)
    monkeypatch.setattr(C, "SMALL_TF_EXIT_MIN_R", 0.25)
    monkeypatch.setattr(C, "SMALL_TF_HARD_EXIT_BARS", 0)
    df = _df([100.0] + [100.5] * 8)       # 浮盈只有 (100.5-100)/5=0.1R < 0.25R
    r = _runner_with_position(df)
    for j in range(1, 5):
        r.feed(df, j)
    assert not r.done and r.state.position is not None
    r.feed(df, 5)
    assert r.done and r.ep.outcome == "小周期时间止损"
    assert abs(r.ep.result_R - 0.1) < 1e-9
    exited = [s for s in r.ep.steps if s.get("extra", {}).get("outcome") == "小周期时间止损"]
    assert exited and exited[-1]["decision"]["action"] == "auto_exit"


def test_trade_above_min_profit_keeps_running(monkeypatch):
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", True)
    monkeypatch.setattr(C, "EMA_FLAT_EXIT_ENABLED", False)   # 本文件只测时间止损
    monkeypatch.setattr(C, "SMALL_TF_EXIT_BARS", 5)
    monkeypatch.setattr(C, "SMALL_TF_EXIT_MIN_R", 0.25)
    monkeypatch.setattr(C, "SMALL_TF_HARD_EXIT_BARS", 0)
    df = _df([100.0, 100.5, 100.5, 100.5, 100.5, 102.0, 102.0, 102.0])
    r = _runner_with_position(df)
    for j in range(1, 6):
        r.feed(df, j)
    # 第 5 根收盘浮盈 (102-100)/5=0.4R >= 0.25R -> 不触发时间止损
    assert not r.done and r.state.position is not None
    r.feed(df, 6)
    assert not r.done and r.state.position is not None


def test_hard_hold_limit_can_be_enabled(monkeypatch):
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", True)
    monkeypatch.setattr(C, "EMA_FLAT_EXIT_ENABLED", False)   # 本文件只测时间止损
    monkeypatch.setattr(C, "SMALL_TF_EXIT_BARS", 0)
    monkeypatch.setattr(C, "SMALL_TF_HARD_EXIT_BARS", 3)
    df = _df([100.0, 102.0, 102.0, 102.0, 102.0])
    r = _runner_with_position(df)
    for j in range(1, 4):
        r.feed(df, j)
    assert r.done and r.ep.outcome == "小周期持仓上限"
    assert abs(r.ep.result_R - 0.4) < 1e-9


def test_time_stop_fires_when_age_skips_past_n(monkeypatch):
    """重启/补行情导致 age 从 <N 直接跳过 N：在首次到达 age>=N 时补检一次，不能永远漏掉。"""
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", True)
    monkeypatch.setattr(C, "EMA_FLAT_EXIT_ENABLED", False)
    monkeypatch.setattr(C, "SMALL_TF_EXIT_BARS", 5)
    monkeypatch.setattr(C, "SMALL_TF_EXIT_MIN_R", 0.25)
    monkeypatch.setattr(C, "SMALL_TF_HARD_EXIT_BARS", 0)
    df = _df([100.0] + [100.5] * 8)       # 浮盈 0.1R < 0.25R
    r = _runner_with_position(df)
    # 直接在第 7 根（age=7 > 5）才处理，模拟年龄跳过 5
    assert r._small_tf_time_exit(df, 7)
    assert r.done and r.ep.outcome == "小周期时间止损"


def test_time_stop_checks_only_once_after_n(monkeypatch):
    """到达第 N 根时已达标（>=MIN_R）→ 记为已检查，之后回落到门槛下也不再触发（保持一次性口径）。"""
    monkeypatch.setattr(C, "SMALL_TF_EXIT_ENABLED", True)
    monkeypatch.setattr(C, "EMA_FLAT_EXIT_ENABLED", False)
    monkeypatch.setattr(C, "SMALL_TF_EXIT_BARS", 5)
    monkeypatch.setattr(C, "SMALL_TF_EXIT_MIN_R", 0.25)
    monkeypatch.setattr(C, "SMALL_TF_HARD_EXIT_BARS", 0)
    df = _df([100.0, 100.5, 100.5, 100.5, 100.5, 102.0, 100.5, 100.5])  # 第5根 0.4R >= 0.25R，第6根 0.1R
    r = _runner_with_position(df)
    for j in range(1, 6):
        r.feed(df, j)
    assert not r.done and r.state.position is not None
    assert r.state.position.time_exit_checked is True
    r.feed(df, 6)
    assert not r.done and r.state.position is not None
