"""程序计算的客观行情快照：趋势六条件 + 入场过滤/经验卡匹配用的无量纲指标。

趋势六条件（和页面的黄金趋势判断同一套逻辑，全部满足才算趋势）：
1. 三根均线依次排列（MA5/MA10/MA20 多头排列或空头排列）
2. 布林带中轨斜率（向上/向下）
3. 价格在布林中轨上方/下方（最近 3 根收盘同侧）
4. 最近 5 根方向一致（至少 4 根朝同方向推进且净变化同向）
5. 布林带带宽扩张（当前带宽 > 此前 20 根均值）
6. 高低结构（多头高点抬高且低点抬高；空头相反）

无量纲指标（跨品种可比，用于入场过滤和经验卡相似度匹配）：
ema_dist_atr  收盘距 EMA20 的 ATR 倍数（正=在均线上方）
ema_slope_atr EMA20 最近 5 根斜率（ATR 倍数）
pos20         收盘在近 20 根最高/最低区间中的位置（0~1）
ret3_atr      最近 3 根累计涨跌（ATR 倍数）
"""
from __future__ import annotations

import math

import pandas as pd

MA_PERIODS = (5, 10, 20)
BOLL_PERIOD = 20
BOLL_MULT = 2.0
BANDWIDTH_LOOKBACK = 20
PRICE_SIDE_BARS = 3
DIRECTION_BARS = 5
DIRECTION_MIN = 4
STRUCT_BARS = 3

CONDITION_LABELS = (
    ("ma", "三均线排列"),
    ("slope", "布林中轨斜率"),
    ("price", "价格在中轨同侧"),
    ("direction", "近5根方向一致"),
    ("bandwidth", "布林带宽扩张"),
    ("structure", "高低结构"),
)
SETUP_KEYS = ("ema_dist_atr", "ema_slope_atr", "pos20", "ret3_atr")


def _trend_conditions(close: pd.Series, high: pd.Series, low: pd.Series) -> dict | None:
    n = len(close)
    need = max(max(MA_PERIODS), BOLL_PERIOD + BANDWIDTH_LOOKBACK,
               PRICE_SIDE_BARS, DIRECTION_BARS + 1, STRUCT_BARS * 2)
    if n < need:
        return None
    i = n - 1
    ma = {p: close.rolling(p).mean() for p in MA_PERIODS}
    mid = close.rolling(BOLL_PERIOD).mean()
    std = close.rolling(BOLL_PERIOD).std(ddof=0)
    bw = ((mid + BOLL_MULT * std) - (mid - BOLL_MULT * std)) / mid * 100.0
    vals = [close.iloc[i], mid.iloc[i], mid.iloc[i - 1], bw.iloc[i],
            *(ma[p].iloc[i] for p in MA_PERIODS)]
    try:
        if not all(math.isfinite(float(v)) for v in vals):
            return None
    except (TypeError, ValueError):
        return None

    ma5, ma10, ma20 = (float(ma[p].iloc[i]) for p in MA_PERIODS)
    mid_now, mid_prev = float(mid.iloc[i]), float(mid.iloc[i - 1])
    ma_bull, ma_bear = ma5 > ma10 > ma20, ma5 < ma10 < ma20
    slope_bull, slope_bear = mid_now > mid_prev, mid_now < mid_prev

    c_tail = close.iloc[i - PRICE_SIDE_BARS + 1:i + 1].to_numpy(float)
    m_tail = mid.iloc[i - PRICE_SIDE_BARS + 1:i + 1].to_numpy(float)
    price_bull = bool((c_tail > m_tail).all())
    price_bear = bool((c_tail < m_tail).all())

    diffs = close.diff().iloc[i - DIRECTION_BARS + 1:i + 1].to_numpy(float)
    up_n, down_n, net = int((diffs > 0).sum()), int((diffs < 0).sum()), float(diffs.sum())
    dir_bull = up_n >= DIRECTION_MIN and net > 0
    dir_bear = down_n >= DIRECTION_MIN and net < 0

    bw_now = float(bw.iloc[i])
    bw_prev_mean = float(bw.iloc[i - BANDWIDTH_LOOKBACK:i].mean())
    bw_ok = math.isfinite(bw_prev_mean) and bw_now > bw_prev_mean

    hi_recent = float(high.iloc[i - STRUCT_BARS + 1:i + 1].max())
    hi_prev = float(high.iloc[i - STRUCT_BARS * 2 + 1:i - STRUCT_BARS + 1].max())
    lo_recent = float(low.iloc[i - STRUCT_BARS + 1:i + 1].min())
    lo_prev = float(low.iloc[i - STRUCT_BARS * 2 + 1:i - STRUCT_BARS + 1].min())
    struct_bull = hi_recent > hi_prev and lo_recent > lo_prev
    struct_bear = hi_recent < hi_prev and lo_recent < lo_prev

    bull = [ma_bull, slope_bull, price_bull, dir_bull, bw_ok, struct_bull]
    bear = [ma_bear, slope_bear, price_bear, dir_bear, bw_ok, struct_bear]
    bull_n, bear_n = sum(bull), sum(bear)
    if bull_n == len(bull):
        trend = "bull"
    elif bear_n == len(bear):
        trend = "bear"
    else:
        trend = "none"
    return {
        "trend": trend,
        "bull_count": bull_n,
        "bear_count": bear_n,
        "cond_bull": {key: bool(bull[j]) for j, (key, _) in enumerate(CONDITION_LABELS)},
        "cond_bear": {key: bool(bear[j]) for j, (key, _) in enumerate(CONDITION_LABELS)},
    }


def _atr_from_frame(df: pd.DataFrame, close: pd.Series, high: pd.Series, low: pd.Series) -> float | None:
    if "atr" in df.columns:
        try:
            v = float(pd.to_numeric(df["atr"], errors="coerce").iloc[-1])
            if math.isfinite(v) and v > 0:
                return v
        except (TypeError, ValueError, IndexError):
            pass
    n = len(close)
    if n < 2:
        return None
    trs = []
    for j in range(max(1, n - 14), n):
        pc = float(close.iloc[j - 1])
        trs.append(max(float(high.iloc[j]) - float(low.iloc[j]),
                       abs(float(high.iloc[j]) - pc), abs(float(low.iloc[j]) - pc)))
    if not trs:
        return None
    v = sum(trs) / len(trs)
    return v if math.isfinite(v) and v > 0 else None


def evaluate(df: pd.DataFrame | None) -> dict:
    """用最后一根已收盘 K 线算客观快照；数据不足返回 {}。"""
    if df is None or len(df) < 10:
        return {}
    try:
        d = df.reset_index(drop=True)
        close = pd.to_numeric(d["close"], errors="coerce")
        high = pd.to_numeric(d["high"], errors="coerce")
        low = pd.to_numeric(d["low"], errors="coerce")
        open_series = pd.to_numeric(d["open"], errors="coerce") if "open" in d.columns else None
        if close.tail(5).isna().any() or high.tail(5).isna().any() or low.tail(5).isna().any():
            return {}
        atr = _atr_from_frame(d, close, high, low)
        if atr is None:
            return {}
        ema = None
        if "ema20" in d.columns:
            ec = pd.to_numeric(d["ema20"], errors="coerce")
            if pd.notna(ec.iloc[-1]):
                ema = ec
        if ema is None:
            ema = close.ewm(span=20, adjust=False).mean()
        ema_now = float(ema.iloc[-1])
        if not math.isfinite(ema_now):
            return {}
        ema_prev = ema_now
        if len(ema) >= 6 and pd.notna(ema.iloc[-6]):
            ema_prev = float(ema.iloc[-6])
        close_now = float(close.iloc[-1])
        tail = slice(max(0, len(d) - 20), len(d))
        hi20 = float(high.iloc[tail].max())
        lo20 = float(low.iloc[tail].min())
        pos20 = (close_now - lo20) / (hi20 - lo20) if hi20 > lo20 else 0.5
        ret3 = close_now - float(close.iloc[-4]) if len(close) >= 4 else 0.0
        tail10 = slice(max(0, len(d) - 10), len(d))
        range10 = float(high.iloc[tail10].max()) - float(low.iloc[tail10].min())
        prior5_high = prior5_low = None
        if len(d) >= 6:
            prior5 = slice(len(d) - 6, len(d) - 1)   # 不含当前决策K线的前 5 根
            prior5_high = float(high.iloc[prior5].max())
            prior5_low = float(low.iloc[prior5].min())
        out = {
            "atr": round(atr, 6),
            "ema_dist_atr": round((close_now - ema_now) / atr, 4),
            "ema_slope_atr": round((ema_now - ema_prev) / atr, 4),
            "pos20": round(max(0.0, min(1.0, pos20)), 4),
            "ret3_atr": round(ret3 / atr, 4),
            "range10_width_atr": round(range10 / atr, 4),
        }
        if prior5_high is not None:
            out["prior5_high"] = round(prior5_high, 6)
            out["prior5_low"] = round(prior5_low, 6)
        # 最后一根决策K线的形态：收盘在当根振幅中的位置（0=最低，1=最高）和实体/振幅，
        # 用于判断“回调单是否已经企稳”（不在还在下跌的阴线里直接挂限价单）。
        try:
            last_h = float(high.iloc[-1]); last_l = float(low.iloc[-1]); last_o = float(open_series.iloc[-1]) if open_series is not None else float(close.iloc[-1])
            rng = last_h - last_l
            out["last_close_pos"] = round((close_now - last_l) / rng, 4) if rng > 0 else 0.5
            out["last_body_atr"] = round((close_now - last_o) / atr, 4)
        except Exception:
            pass
        # 最近 50 根（不含当前决策K线）的高/低/收，供入场“前 N 根触位拒绝”过滤使用。
        n_prior = min(50, len(d) - 1)
        if n_prior > 0:
            sl_prior = slice(len(d) - 1 - n_prior, len(d) - 1)
            out["prior_highs"] = [round(float(x), 6) for x in high.iloc[sl_prior]]
            out["prior_lows"] = [round(float(x), 6) for x in low.iloc[sl_prior]]
            out["prior_closes"] = [round(float(x), 6) for x in close.iloc[sl_prior]]
        trend = _trend_conditions(close, high, low)
        if trend:
            out.update(trend)
        return out
    except (KeyError, TypeError, ValueError, IndexError):
        return {}


def snapshot_features(df: pd.DataFrame | None) -> dict:
    """经验卡匹配用的紧凑特征（不含价格单位）。"""
    ev = evaluate(df)
    out = {k: ev[k] for k in SETUP_KEYS if k in ev}
    for key in ("trend", "bull_count", "bear_count", "range10_width_atr"):
        if key in ev:
            out[key] = ev[key]
    return out


def features_from_bars_text(text: str | None) -> dict:
    """从经验卡存的最近 20 根 K 线（开,高,低,收,ema20,量...）反推紧凑特征。

    旧卡没有保存 setup 字段时用它兜底；20 根不够算完整趋势六条件，只给均线/区间指标。
    """
    rows = [r for r in str(text or "").split(";") if r.strip()]
    if len(rows) < 10:
        return {}
    rows = rows[-20:]
    opens, highs, lows, closes, emas = [], [], [], [], []
    for row in rows:
        parts = row.split(",")
        if len(parts) < 4:
            return {}
        try:
            o, h, l, c = (float(parts[k]) for k in range(4))
        except ValueError:
            return {}
        if not all(math.isfinite(x) and x > 0 for x in (o, h, l, c)):
            return {}
        opens.append(o)
        highs.append(h)
        lows.append(l)
        closes.append(c)
        ema = None
        if len(parts) > 4 and parts[4].strip() not in ("", "-"):
            try:
                v = float(parts[4])
                if math.isfinite(v) and v > 0:
                    ema = v
            except ValueError:
                ema = None
        emas.append(ema)
    if len(closes) < 10:
        return {}
    trs = []
    for j in range(max(1, len(closes) - 14), len(closes)):
        pc = closes[j - 1]
        trs.append(max(highs[j] - lows[j], abs(highs[j] - pc), abs(lows[j] - pc)))
    atr = sum(trs) / len(trs) if trs else 0.0
    if not math.isfinite(atr) or atr <= 0:
        return {}
    # EMA20：优先用卡里存的 ema20 列；缺失就从收盘价递推
    if emas[-1] is None:
        alpha = 2.0 / 21.0
        val = closes[0]
        emas = []
        for c in closes:
            val = c if not emas else val + alpha * (c - val)
            emas.append(val)
    ema_now = float(emas[-1])
    ema_prev = float(emas[-6]) if len(emas) >= 6 and emas[-6] is not None else ema_now
    close_now = closes[-1]
    hi20, lo20 = max(highs), min(lows)
    pos20 = (close_now - lo20) / (hi20 - lo20) if hi20 > lo20 else 0.5
    ret3 = close_now - closes[-4] if len(closes) >= 4 else 0.0
    return {
        "ema_dist_atr": round((close_now - ema_now) / atr, 4),
        "ema_slope_atr": round((ema_now - ema_prev) / atr, 4),
        "pos20": round(max(0.0, min(1.0, pos20)), 4),
        "ret3_atr": round(ret3 / atr, 4),
    }


def _trend_line(label: str, tr: dict) -> str:
    side = tr.get("trend")
    out = []
    for key, name in (("bull", "多头"), ("bear", "空头")):
        cond = tr.get(f"cond_{key}") or {}
        missing = [lbl for k, lbl in CONDITION_LABELS if not cond.get(k)]
        out.append(f"{name} {tr.get(f'{key}_count', 0)}/6"
                   + (f"（未满足：{'、'.join(missing)}）" if missing else "（全部满足）"))
    verdict = {"bull": "多头趋势", "bear": "空头趋势"}.get(side, "非趋势")
    return f"{label}趋势条件（当前判定：{verdict}）：" + "；".join(out)


def describe(setup: dict | None, h1_setup: dict | None = None,
             htf_label: str = "") -> str:
    """把客观快照写成提示词里的一段文字；没有可用数据返回空串。

    htf_label 是当前主周期对应的大周期标签（H1/4h/30m 等），动态传入不写死。
    """
    setup = setup or {}
    lines = []
    if setup.get("cond_bull"):
        lines.append(_trend_line("当前周期", setup))
    if h1_setup and h1_setup.get("cond_bull"):
        label = f"大周期（{htf_label}）" if htf_label else "大周期"
        lines.append(_trend_line(label, h1_setup))
    if any(k in setup for k in SETUP_KEYS):
        bits = []
        if "ema_dist_atr" in setup:
            bits.append(f"收盘距 EMA20 {setup['ema_dist_atr']:+.2f} ATR")
        if "ema_slope_atr" in setup:
            bits.append(f"EMA20 最近5根斜率 {setup['ema_slope_atr']:+.2f} ATR")
        if "ret3_atr" in setup:
            bits.append(f"最近3根累计 {setup['ret3_atr']:+.2f} ATR")
        if "pos20" in setup:
            bits.append(f"20根区间位置 {setup['pos20'] * 100:.0f}%")
        if "range10_width_atr" in setup:
            bits.append(f"近10根区间宽度 {setup['range10_width_atr']:.2f} ATR")
        if bits:
            lines.append("均线/波动：" + "；".join(bits))
    if not lines:
        return ""
    return "\n".join(["【客观指标（程序按上一根已收盘K线计算；趋势与入场过滤以此为准）】", *lines])
