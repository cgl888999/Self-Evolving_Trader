"""在放宽入场条件的基础上，测试不同小周期时间止损参数，寻找笔数/胜率/盈亏比平衡。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import analyze_live_rules as A  # noqa: E402
from sim import config as C, entry_filter as F, market_setup as M, rules  # noqa: E402

ATTRS = ("ENTRY_FILTER_ENABLED", "ENTRY_TREND_MIN_SCORE", "ENTRY_HTF_FILTER_ENABLED",
         "ENTRY_HTF_MIN_SCORE", "ENTRY_MIN_EMA_SLOPE_ATR", "ENTRY_MIN_EMA_DIST_ATR",
         "ENTRY_STOP_MIN_DIST_ATR", "ENTRY_RANGE_STOP_MIN_DIST_ATR",
         "ENTRY_RANGE_MIN_WIDTH_ATR", "ENTRY_MAX_CHASE_ATR", "ENTRY_LIMIT_MAX_EXT_ATR",
         "ENTRY_BREAKOUT_FILTER_ENABLED", "ENTRY_BREAKOUT_MIN_PRIOR_ATR",
         "SYMBOL_ATR_RULES_ENABLED", "ENTRY_ALLOW_LIMIT")


def load():
    out = []
    for f in sorted(Path("episodes_live").glob("live_*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        if d.get("result_R") is None:
            continue
        meta = d.get("meta") or {}
        chart = meta.get("chart") or {}
        interval = meta.get("interval") or "15m"
        C.set_timeframe(interval)
        high_sec, htf_label = C.HIGH_TF_SEC, C.HIGH_TF_LABEL
        steps = d.get("steps") or []
        es = A._entry_for_resolved(steps)
        if es is None:
            continue
        j = int(es.get("bar_index"))
        dec = es.get("decision") or {}
        side = str(dec.get("side") or "").lower()
        act = str(dec.get("action") or "")
        base = A._bars(chart.get("m15") or [], 10 ** 9, 10000)
        bd = A._bars(chart.get("m15") or [], j, C.CONTEXT_BARS)
        close = float(bd["close"].iloc[-1])
        bar_t = int(bd["time"].iloc[-1])
        ht = A._htf_bars(chart.get("h1") or [], bar_t + C.BASE_TF_SEC, high_sec)
        s = M.evaluate(bd)
        hs = M.evaluate(ht) if len(ht) else {}
        final_sl = None
        try:
            final_sl, _, _ = rules.enforce(side, float(dec.get("entry")), float(dec.get("sl")),
                                           float(dec.get("tp1")), float(dec.get("tp2")))
        except Exception:
            pass
        blocked, _ = A._pending_replay(steps)
        pend_blocked = any(bs[0] == j and bs[1] == act and bs[2] == side for bs in blocked)
        fill = ex = None
        half_bars = []
        for st in steps:
            a = (st.get("decision") or {}).get("action")
            pos = st.get("position") or {}
            if a == "filled" and fill is None:
                fill = st
            if fill is not None and pos.get("half_closed"):
                half_bars.append(st.get("bar_index"))
            if a == "auto_exit" and ex is None:
                ex = st
        if not fill:
            continue
        pos = fill.get("position") or {}
        fidx = int(fill.get("bar_index"))
        entry = float(pos.get("entry") or 0)
        risk = float(pos.get("initial_risk") or abs(entry - float(pos.get("sl") or entry)) or 0)
        if risk <= 0:
            continue
        bars = [r for r in base.to_dict("records") if int(r["i"]) >= fidx]
        if ex and ex.get("bar_index") is not None:
            bars = [r for r in bars if int(r["i"]) <= int(ex["bar_index"])]
        exit_idx = int(bars[-1]["i"]) if bars else fidx
        out.append(dict(
            ep=d["episode_id"], start=int(d.get("real_time_start") or 0),
            sym=d["symbol"], iv=interval, action=act, side=side,
            cycle=dec.get("cycle") or d.get("cycle") or "",
            entry=float(dec.get("entry") or 0) or None, close=close, sl=final_sl,
            setup=s, htf=hs, htf_label=htf_label, symbol=str(d.get("symbol") or ""),
            R=d["result_R"], pend_blocked=pend_blocked,
            risk=risk, fidx=fidx, dur=exit_idx - fidx, bars=bars, half_bars=half_bars,
            tp1_rr=abs(float(pos.get("tp1") or 0) - entry) / risk,
            entry_price=entry, pos_side=pos.get("side") or side,
        ))
    C.set_timeframe("15m")
    out.sort(key=lambda r: (r["start"], r["ep"]))
    return out


def time_exit_R(r, n, threshold):
    if n <= 0:
        return r["R"]
    if r["dur"] <= n:
        return r["R"]
    tgt = [b for b in r["bars"] if int(b["i"]) <= r["fidx"] + n]
    if not tgt:
        return r["R"]
    px = float(tgt[-1]["close"])
    sgn = 1 if r["pos_side"] == "buy" else -1
    mark = sgn * (px - r["entry_price"]) / r["risk"]
    half = any(h is not None and int(h) <= r["fidx"] + n for h in r["half_bars"])
    val = 0.5 * r["tp1_rr"] + 0.5 * mark if half else mark
    return val if val < threshold else r["R"]


def selected(recs, **overrides):
    saved = {k: getattr(C, k) for k in ATTRS}
    try:
        for k, v in overrides.items():
            setattr(C, k, v)
        out = []
        for r in recs:
            ok, _ = F.check(r["setup"], r["side"], action=r["action"], entry=r["entry"],
                            close=r["close"], htf_setup=r["htf"], htf_label=r["htf_label"],
                            cycle=r["cycle"], sl=r["sl"], symbol=r["symbol"])
            if ok and not r["pend_blocked"]:
                out.append(r)
        return out
    finally:
        for k, v in saved.items():
            setattr(C, k, v)


def metrics(rs, n, threshold):
    vals = [time_exit_R(r, n, threshold) for r in rs]
    if not vals:
        return None
    w = [x for x in vals if x > 0]
    l = [x for x in vals if x < 0]
    eq = peak = dd = 0.0
    for x in vals:
        eq += x
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    return dict(n=len(vals), wins=len(w), win_rate=round(len(w) / len(vals), 3),
                total_R=round(sum(vals), 2), mean_R=round(sum(vals) / len(vals), 3),
                payoff=round((sum(w) / len(w)) / abs(sum(l) / len(l)), 2) if w and l else None,
                max_dd_R=round(dd, 2))


PROFILES = {
    "current": {},
    "chase3": {"ENTRY_MAX_CHASE_ATR": 3.0},
    "relax_balanced": {"ENTRY_TREND_MIN_SCORE": 2, "ENTRY_HTF_MIN_SCORE": 2,
                       "ENTRY_MIN_EMA_SLOPE_ATR": 0.1, "ENTRY_MIN_EMA_DIST_ATR": 0.1,
                       "ENTRY_MAX_CHASE_ATR": 3.0, "ENTRY_BREAKOUT_MIN_PRIOR_ATR": 0.25},
    "relax_wide": {"ENTRY_TREND_MIN_SCORE": 1, "ENTRY_HTF_MIN_SCORE": 2,
                   "ENTRY_MIN_EMA_SLOPE_ATR": 0.0, "ENTRY_MIN_EMA_DIST_ATR": 0.0,
                   "ENTRY_MAX_CHASE_ATR": 3.0, "ENTRY_BREAKOUT_MIN_PRIOR_ATR": 0.25},
    "relax_wide_br0": {"ENTRY_TREND_MIN_SCORE": 1, "ENTRY_HTF_MIN_SCORE": 2,
                       "ENTRY_MIN_EMA_SLOPE_ATR": 0.0, "ENTRY_MIN_EMA_DIST_ATR": 0.0,
                       "ENTRY_MAX_CHASE_ATR": 3.0, "ENTRY_BREAKOUT_MIN_PRIOR_ATR": 0.0},
    "all_chase3": {"ENTRY_TREND_MIN_SCORE": 1, "ENTRY_HTF_MIN_SCORE": 1,
                   "ENTRY_MIN_EMA_SLOPE_ATR": 0.0, "ENTRY_MIN_EMA_DIST_ATR": 0.0,
                   "ENTRY_MAX_CHASE_ATR": 3.0},
}


def main():
    recs = load()
    print("records", len(recs))
    for name, kw in PROFILES.items():
        rs = selected(recs, **kw)
        print(f"\n== {name}: selected {len(rs)} ==")
        print("  no-time", metrics(rs, 0, 0.0))
        for n in (6, 8, 10, 12, 15):
            for th in (0.0, 0.25, 0.5):
                print(f"  N={n:2d} T={th:.2f}", metrics(rs, n, th))


if __name__ == "__main__":
    main()
