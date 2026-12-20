def _chart_data(df, ep) -> dict:
    """整局回放的图表数据：M15 从 warmup 起点到结束，H1 对齐窗口。含 ema20。
    每根带绝对序号 bar_index，便于和 steps 对齐；时间仅存收盘秒级给对齐用（不展示日期）。"""
    import math
    from . import data as D, config as C
    i0 = ep.start_index
    lo = max(0, i0 - C.WARMUP_BARS)
    # 用最后一个带 bar_index 的 step 来定右边界，保证覆盖整局实际走到的最远 K 线
    # （steps 里有 init_zone/rezone 事件行，且碰区间前的空等根不进 steps，
    #  所以不能用 i0+len(steps)，会截断尾部导致当前 bar 找不到、H1 对齐失败）
    max_bi = i0
    for s in ep.steps:
        if isinstance(s, dict) and "bar_index" in s:
            max_bi = max(max_bi, int(s["bar_index"]))
    hi = min(len(df), max_bi + 3)
    m15 = df.iloc[lo:hi]
    def pack(r, idx):
        v = lambda x: (None if (x is None or (isinstance(x, float) and math.isnan(x))) else round(float(x), 3))
        return {"i": int(idx), "t": int(r["time"]),
                "o": v(r["open"]), "h": v(r["high"]), "l": v(r["low"]),
                "c": v(r["close"]), "ema20": v(r.get("ema20"))}
    m15_bars = [pack(r, idx) for idx, (_, r) in zip(m15.index, m15.iterrows())]
    # H1：覆盖这段 M15 的时间范围（只取已收盘的，画图用全程不算未来函数因为是回放展示）
    end_time = int(df.iloc[hi - 1]["time"]) + C.BASE_TF_SEC
    h1 = D.h1_closed_before(end_time, 200)
    start_t = int(m15.iloc[0]["time"])
    h1 = h1[h1["time"] >= start_t - C.HIGH_TF_SEC * 10]
    h1_bars = [{"t": int(r["time"]), "o": round(float(r["open"]), 3),
                "h": round(float(r["high"]), 3), "l": round(float(r["low"]), 3),
                "c": round(float(r["close"]), 3),
                "ema20": (None if pd_isna(r.get("ema20")) else round(float(r["ema20"]), 3))}
               for _, r in h1.iterrows()]
    return {"m15": m15_bars, "h1": h1_bars, "start_index": int(i0),
            "warmup_len": int(i0 - lo)}


def pd_isna(x):
    try:
        import math
        return x is None or (isinstance(x, float) and math.isnan(x))
    except Exception:
        return x is None
