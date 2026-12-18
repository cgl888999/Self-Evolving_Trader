"""扫描 MT5 终端里所有品种的"趋势性"，用来挑适合本策略的市场。

    python tools\\trend_scan.py            # 默认 H1，600 根
    python tools\\trend_scan.py --tf 15m --bars 800

指标：
- adx_trend：ADX(14) > 25 的时间占比（%）。这是"行情有多少时间处于趋势状态"，
  最直观地反映"这个品种会不会一直在震荡"。全样本中位数约 56%，超过 65 才算明显趋势型。
- adx_mean：ADX 均值。
- er50：滚动 50 根效率比中位数（净位移 ÷ 总行程）。越接近 1 走势越"直"，
  0.10 以下基本是来回磨。
- atr_pct：ATR 占价格百分比。本策略的区间宽度是 3×ATR，
  这个值太小意味着利润空间被点差吃掉。

注意：只读行情，不下单；对不在自选里的品种会临时选中读完再取消。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from web import mt5_trade  # noqa: E402

_TF = {"1m": "TIMEFRAME_M1", "5m": "TIMEFRAME_M5", "15m": "TIMEFRAME_M15",
       "30m": "TIMEFRAME_M30", "1h": "TIMEFRAME_H1", "4h": "TIMEFRAME_H4", "1d": "TIMEFRAME_D1"}


def _adx(df: pd.DataFrame, n: int = 14):
    h, l, c = df["high"], df["low"], df["close"]
    up, dn = h.diff(), -l.diff()
    plus = np.where((up > dn) & (up > 0), up, 0.0)
    minus = np.where((dn > up) & (dn > 0), dn, 0.0)
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / n, adjust=False).mean()
    pdi = 100 * pd.Series(plus, index=df.index).ewm(alpha=1 / n, adjust=False).mean() / atr
    mdi = 100 * pd.Series(minus, index=df.index).ewm(alpha=1 / n, adjust=False).mean() / atr
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return dx.ewm(alpha=1 / n, adjust=False).mean(), atr


def _scan(mt5, symbol: str, tf, bars: int):
    rates = mt5.copy_rates_from_pos(symbol, tf, 0, bars)
    if rates is None or len(rates) < 200:
        return None
    df = pd.DataFrame(rates)
    adx, atr = _adx(df)
    adx = adx.dropna()
    close = df["close"].to_numpy(float)
    path = pd.Series(close).diff().abs().rolling(50).sum()
    net = pd.Series(close).diff(50).abs()
    er50 = float((net / path.replace(0, np.nan)).dropna().median())
    return {"symbol": symbol, "adx_mean": float(adx.mean()),
            "adx_trend": float((adx > 25).mean() * 100), "er50": er50,
            "atr_pct": float(atr.iloc[-1] / close[-1] * 100),
            "ret20": float((close[-1] / close[-21] - 1) * 100) if len(close) > 21 else 0.0}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tf", default="1h", choices=sorted(_TF))
    ap.add_argument("--bars", type=int, default=600)
    ap.add_argument("--top", type=int, default=20)
    args = ap.parse_args()

    mt5 = mt5_trade.terminal()
    tf = getattr(mt5, _TF[args.tf])
    rows = []
    for info in mt5.symbols_get() or []:
        visible = info.visible
        if not visible and not mt5.symbol_select(info.name, True):
            continue
        try:
            item = _scan(mt5, info.name, tf, args.bars)
        finally:
            if not visible:
                mt5.symbol_select(info.name, False)
        if item:
            rows.append(item)
    frame = pd.DataFrame(rows).sort_values(["adx_trend", "adx_mean"], ascending=False)
    cols = ["symbol", "adx_mean", "adx_trend", "er50", "atr_pct", "ret20"]
    print(f"周期 {args.tf} · {args.bars} 根 · 可分析 {len(frame)} 个品种")
    print(f"趋势状态占比中位数 {frame.adx_trend.median():.1f}% · ATR% 中位数 {frame.atr_pct.median():.3f}")
    print("\n=== 趋势性最强 ===")
    print(frame.head(args.top)[cols].round({"adx_mean": 1, "adx_trend": 0, "er50": 3,
                                            "atr_pct": 3, "ret20": 1}).to_string(index=False))
    print("\n=== 最像震荡 ===")
    print(frame.tail(10)[cols].round({"adx_mean": 1, "adx_trend": 0, "er50": 3,
                                      "atr_pct": 3, "ret20": 1}).to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
