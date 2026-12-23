"""按品种适配的止损/ATR 规则与引擎校验测试。"""
from __future__ import annotations

import pandas as pd

from sim import config as C, engine as E, entry_filter, market_setup, symbol_rules


def _trend_df(n=90, base=3300.0, step=0.05, accel=0.0008, wick=0.4):
    closes = [base + step * i + accel * i * i for i in range(n)]
    ema = pd.Series(closes).ewm(span=20, adjust=False).mean().tolist()
    rows = []
    for i, c in enumerate(closes):
        prev = closes[i - 1] if i else c
        rows.append({"time": 1_700_000_000 + i * 900, "open": prev,
                     "high": max(c, prev) + wick, "low": min(c, prev) - wick,
                     "close": c, "atr": 1.0, "ema20": ema[i], "tick_volume": 10.0})
    return pd.DataFrame(rows)


class _Decider:
    def __init__(self, symbol=""):
        self.symbol = symbol

    def plan(self, warmup):
        last = float(warmup["close"].iloc[-1])
        return E.ZonePlan("上涨通道", last + 50, last - 50)

    def decide(self, ctx, state):
        return E.BarDecision("hold")


def _runner(df, j, symbol=""):
    r = E.EpisodeRunner(_Decider(symbol), "t", use_ticks=False)
    r.begin(df, j)
    r._make_ep(j, int(df["time"].iloc[j]), float(df["atr"].iloc[j]))
    return r


def test_symbol_alias_normalization_and_rules():
    assert symbol_rules.normalize_symbol("xauusd") == "XAUUSD"
    assert symbol_rules.normalize_symbol("XAUUSD.a") == "XAUUSD"
    assert symbol_rules.normalize_symbol("XAUUSDm") == "XAUUSD"
    assert symbol_rules.normalize_symbol("XAUUSDT") == "XAUUSD"
    assert symbol_rules.normalize_symbol("US30") == "DOW"
    assert symbol_rules.normalize_symbol("JP225") == "NIKKEI"
    assert symbol_rules.normalize_symbol("GER40") == "DAX"
    assert symbol_rules.normalize_symbol("XTIUSD") == "USOIL"
    assert symbol_rules.normalize_symbol("XBRUSD") == "UKOIL"
    assert symbol_rules.normalize_symbol("BTCUSDT") == "BTCUSD"
    assert symbol_rules.normalize_symbol("DXY") == "USDX"
    xau = symbol_rules.rules_for("XAUUSD")
    assert xau["stop_atr_min"] < xau["stop_atr_target"] < xau["stop_atr_max"]
    # 不同品种的 ATR 止损范围确实不同
    assert symbol_rules.rules_for("BTCUSD")["stop_atr_max"] != symbol_rules.rules_for("NIKKEI")["stop_atr_max"]
    # 未知品种回退默认规则，不报错
    assert symbol_rules.rules_for("SOME_NEW_SYMBOL") == symbol_rules.DEFAULT_RULES
    text = symbol_rules.describe("XAUUSD")
    assert "品种止损/ATR 参考" in text and "允许范围" in text
    assert "XAUUSD" not in text          # 提示词仍隐藏具体品种名


def test_entry_filter_symbol_stop_atr_bounds():
    df = _trend_df()
    good = market_setup.evaluate(df)
    atr = good["atr"]
    close = float(df["close"].iloc[-1])
    entry = close + 0.8 * atr
    # XAUUSD 允许 1.8~3.8 ATR：2.5 ATR 通过
    assert entry_filter.check(good, "buy", action="place_stop", entry=entry, close=close,
                              sl=entry - 2.5 * atr, symbol="XAUUSD") == (True, "")
    # 过窄（1.5 ATR）被拒
    ok, why = entry_filter.check(good, "buy", action="place_stop", entry=entry, close=close,
                                 sl=entry - 1.5 * atr, symbol="XAUUSD")
    assert not ok and "最小" in why and "ATR" in why
    # 过宽（4.0 ATR）：XAUUSD 上限 3.8 被拒，BTCUSD 上限 4.0 通过（体现按品种适配）
    ok, why = entry_filter.check(good, "buy", action="place_stop", entry=entry, close=close,
                                 sl=entry - 4.0 * atr, symbol="XAUUSD")
    assert not ok and "最大" in why
    assert entry_filter.check(good, "buy", action="place_stop", entry=entry, close=close,
                              sl=entry - 4.0 * atr, symbol="BTCUSD") == (True, "")
    # 没传 symbol 时不启用该品种校验（兼容旧调用/测试）
    assert entry_filter.check(good, "buy", action="place_stop", entry=entry, close=close,
                              sl=entry - 10.0 * atr) == (True, "")


def test_engine_uses_final_stop_after_rr_enforce_and_symbol_bounds():
    df = _trend_df()
    j = 80
    close = float(df["close"].iloc[j])
    entry = close + 0.8
    # 原始止损 2.0 ATR，但 TP1 给到 +6 ATR，rules.enforce 会把最终止损放宽到 4.0 ATR；
    # XAUUSD 上限 3.8 ATR -> 按最终止损拦截
    dec = E.BarDecision("place_stop", "buy", entry, entry - 2.0, entry + 6.0, entry + 8.0)
    r = _runner(df, j, symbol="XAUUSD")
    r.commit_decision(df, j, dec)
    assert r.state.pending is None
    step = r.ep.steps[-1]
    assert step["extra"]["applied"] is False and "入场过滤拦截" in step["decision"]["reason"]
    assert "ATR" in step["decision"]["reason"]

    # 同样的单在 BTCUSD 上限 4.0 ATR 内 -> 通过
    dec2 = E.BarDecision("place_stop", "buy", entry, entry - 2.0, entry + 6.0, entry + 8.0)
    r2 = _runner(df, j, symbol="BTCUSD")
    r2.commit_decision(df, j, dec2)
    assert r2.state.pending is not None
