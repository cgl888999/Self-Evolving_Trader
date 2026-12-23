"""在当前“顺势突破前5根极值”方向下，测试放宽其他过滤条件的组合效果。

数据：episodes_live 历史订单；先按当前方案算好每笔的 pending 拦截与时间止损后 R，
再遍历入场过滤参数，看保留笔数/胜率/总R/盈亏比/回撤变化。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import analyze_live_rules as A  # noqa: E402
from sim import config as C, entry_filter as F, market_setup as M, rules  # noqa: E402

ATTRS = (
    "ENTRY_FILTER_ENABLED", "ENTRY_TREND_MIN_SCORE", "ENTRY_HTF_FILTER_ENABLED",
    "ENTRY_HTF_MIN_SCORE", "ENTRY_MIN_EMA_SLOPE_ATR", "ENTRY_MIN_EMA_DIST_ATR",
    "ENTRY_STOP_MIN_DIST_ATR", "ENTRY_RANGE_STOP_MIN_DIST_ATR",
    "ENTRY_RANGE_MIN_WIDTH_ATR", "ENTRY_MAX_CHASE_ATR", "ENTRY_LIMIT_MAX_EXT_ATR",
    "ENTRY_BREAKOUT_FILTER_ENABLED", "ENTRY_BREAKOUT_MIN_PRIOR_ATR",
    "SYMBOL_ATR_RULES_ENABLED", "ENTRY_ALLOW_LIMIT",
)


def _time_exit_R(t, bars_n=10, min_r=0.25):
    if t["dur"] <= bars_n:
        return t["R"]
    tgt = [b for b in t["bars"] if int(b["i"]) <= t["fidx"] + bars_n]
    if not tgt:
        return t["R"]
    px = float(tgt[-1]["close"])
    sgn = 1 if t["side"] == "buy" else -1
    mark = sgn * (px - t["entry"]) / t["risk"]
    half = any(h is not None and int(h) <= t["fidx"] + bars_n for h in t["half_bars"])
    val = 0.5 * t["tp1_rr"] + 0.5 * mark if half else mark
    return val if val < min_r else t["R"]


def load_records():
    files = sorted(Path("episodes_live").glob("live_*.json"))
    out = []
    for f in files:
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
        t = dict(R=d["result_R"], entry=entry, risk=risk, side=pos.get("side") or side,
                 fidx=fidx, dur=exit_idx - fidx, bars=bars, half_bars=half_bars,
                 tp1_rr=abs(float(pos.get("tp1") or 0) - entry) / risk)
        new_r = _time_exit_R(t)
        out.append(dict(
            ep=d["episode_id"], start=int(d.get("real_time_start") or 0),
            sym=d["symbol"], iv=interval, action=act, side=side,
            cycle=dec.get("cycle") or d.get("cycle") or "", entry=float(dec.get("entry") or 0) or None,
            close=close, sl=final_sl, setup=s, htf=hs, htf_label=htf_label,
            symbol=str(d.get("symbol") or ""), R=d["result_R"], newR=new_r,
            pend_blocked=pend_blocked,
        ))
    C.set_timeframe("15m")
    out.sort(key=lambda r: (r["start"], r["ep"]))
    return out


def metrics(recs, selected):
    rs = [r["newR"] for r in recs if selected(r)]
    if not rs:
        return {"n": 0, "wins": 0, "win_rate": 0.0, "total_R": 0.0, "mean_R": 0.0,
                "payoff": 0.0, "max_dd_R": 0.0}
    w = [x for x in rs if x > 0]
    l = [x for x in rs if x < 0]
    eq = peak = dd = 0.0
    for x in rs:
        eq += x
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    return {"n": len(rs), "wins": len(w), "win_rate": round(len(w) / len(rs), 3),
            "total_R": round(sum(rs), 2), "mean_R": round(sum(rs) / len(rs), 3),
            "payoff": round((sum(w) / len(w)) / abs(sum(l) / len(l)), 2) if w and l else None,
            "max_dd_R": round(dd, 2)}


def eval_cfg(recs, **overrides):
    saved = {k: getattr(C, k) for k in ATTRS}
    try:
        for k, v in overrides.items():
            setattr(C, k, v)
        ok_map = {}
        for r in recs:
            ok, _ = F.check(r["setup"], r["side"], action=r["action"], entry=r["entry"],
                            close=r["close"], htf_setup=r["htf"], htf_label=r["htf_label"],
                            cycle=r["cycle"], sl=r["sl"], symbol=r["symbol"])
            ok_map[r["ep"]] = ok
        return metrics(recs, lambda r: ok_map[r["ep"]] and not r["pend_blocked"])
    finally:
        for k, v in saved.items():
            setattr(C, k, v)


def main():
    recs = load_records()
    print("records", len(recs))
    print("CURRENT", eval_cfg(recs))
    print("\n-- 单条件放宽（其余保持当前） --")
    tests = [
        ("trend=2", {"ENTRY_TREND_MIN_SCORE": 2}),
        ("trend=1", {"ENTRY_TREND_MIN_SCORE": 1}),
        ("htf=2", {"ENTRY_HTF_MIN_SCORE": 2}),
        ("htf=1", {"ENTRY_HTF_MIN_SCORE": 1}),
        ("htf off", {"ENTRY_HTF_FILTER_ENABLED": False}),
        ("slope=0.2", {"ENTRY_MIN_EMA_SLOPE_ATR": 0.2}),
        ("slope=0.1", {"ENTRY_MIN_EMA_SLOPE_ATR": 0.1}),
        ("slope=0", {"ENTRY_MIN_EMA_SLOPE_ATR": 0.0}),
        ("dist=0.2", {"ENTRY_MIN_EMA_DIST_ATR": 0.2}),
        ("dist=0.1", {"ENTRY_MIN_EMA_DIST_ATR": 0.1}),
        ("dist=0", {"ENTRY_MIN_EMA_DIST_ATR": 0.0}),
        ("stop_gap=0.2", {"ENTRY_STOP_MIN_DIST_ATR": 0.2}),
        ("range_gap=0.3", {"ENTRY_RANGE_STOP_MIN_DIST_ATR": 0.3}),
        ("range_width=1.0", {"ENTRY_RANGE_MIN_WIDTH_ATR": 1.0}),
        ("chase=3", {"ENTRY_MAX_CHASE_ATR": 3.0}),
        ("chase=10", {"ENTRY_MAX_CHASE_ATR": 10.0}),
        ("limit_ext=3", {"ENTRY_LIMIT_MAX_EXT_ATR": 3.0}),
        ("limit_ext=10", {"ENTRY_LIMIT_MAX_EXT_ATR": 10.0}),
        ("breakout=0.25", {"ENTRY_BREAKOUT_MIN_PRIOR_ATR": 0.25}),
        ("breakout=0", {"ENTRY_BREAKOUT_MIN_PRIOR_ATR": 0.0}),
        ("breakout off", {"ENTRY_BREAKOUT_FILTER_ENABLED": False}),
    ]
    for name, kw in tests:
        print(f"{name:18s}", eval_cfg(recs, **kw))

    print("\n-- 组合：放宽趋势类条件，同时保留/调整突破前5根极值 --")
    combos = [
        ("trend2+htf2", {"ENTRY_TREND_MIN_SCORE": 2, "ENTRY_HTF_MIN_SCORE": 2}),
        ("trend2+htf2+slope0.2", {"ENTRY_TREND_MIN_SCORE": 2, "ENTRY_HTF_MIN_SCORE": 2, "ENTRY_MIN_EMA_SLOPE_ATR": 0.2}),
        ("trend2+htf2+slope0.2+dist0.2", {"ENTRY_TREND_MIN_SCORE": 2, "ENTRY_HTF_MIN_SCORE": 2, "ENTRY_MIN_EMA_SLOPE_ATR": 0.2, "ENTRY_MIN_EMA_DIST_ATR": 0.2}),
        ("trend2+htf2+slope0.1+dist0.1", {"ENTRY_TREND_MIN_SCORE": 2, "ENTRY_HTF_MIN_SCORE": 2, "ENTRY_MIN_EMA_SLOPE_ATR": 0.1, "ENTRY_MIN_EMA_DIST_ATR": 0.1}),
        ("trend2+htf2+slope0+dist0", {"ENTRY_TREND_MIN_SCORE": 2, "ENTRY_HTF_MIN_SCORE": 2, "ENTRY_MIN_EMA_SLOPE_ATR": 0.0, "ENTRY_MIN_EMA_DIST_ATR": 0.0}),
        ("trend1+htf2+slope0.2+dist0.2", {"ENTRY_TREND_MIN_SCORE": 1, "ENTRY_HTF_MIN_SCORE": 2, "ENTRY_MIN_EMA_SLOPE_ATR": 0.2, "ENTRY_MIN_EMA_DIST_ATR": 0.2}),
        ("trend1+htf1+slope0.2+dist0.2", {"ENTRY_TREND_MIN_SCORE": 1, "ENTRY_HTF_MIN_SCORE": 1, "ENTRY_MIN_EMA_SLOPE_ATR": 0.2, "ENTRY_MIN_EMA_DIST_ATR": 0.2}),
        ("trend1+htf1+slope0+dist0", {"ENTRY_TREND_MIN_SCORE": 1, "ENTRY_HTF_MIN_SCORE": 1, "ENTRY_MIN_EMA_SLOPE_ATR": 0.0, "ENTRY_MIN_EMA_DIST_ATR": 0.0}),
        ("htf_off+trend2+slope0.2+dist0.2", {"ENTRY_HTF_FILTER_ENABLED": False, "ENTRY_TREND_MIN_SCORE": 2, "ENTRY_MIN_EMA_SLOPE_ATR": 0.2, "ENTRY_MIN_EMA_DIST_ATR": 0.2}),
        ("trend2+htf2+slope0.2+dist0.2+stop0.2", {"ENTRY_TREND_MIN_SCORE": 2, "ENTRY_HTF_MIN_SCORE": 2, "ENTRY_MIN_EMA_SLOPE_ATR": 0.2, "ENTRY_MIN_EMA_DIST_ATR": 0.2, "ENTRY_STOP_MIN_DIST_ATR": 0.2}),
        ("trend2+htf2+slope0.2+dist0.2+br0.25", {"ENTRY_TREND_MIN_SCORE": 2, "ENTRY_HTF_MIN_SCORE": 2, "ENTRY_MIN_EMA_SLOPE_ATR": 0.2, "ENTRY_MIN_EMA_DIST_ATR": 0.2, "ENTRY_BREAKOUT_MIN_PRIOR_ATR": 0.25}),
        ("trend2+htf2+slope0.2+dist0.2+br0", {"ENTRY_TREND_MIN_SCORE": 2, "ENTRY_HTF_MIN_SCORE": 2, "ENTRY_MIN_EMA_SLOPE_ATR": 0.2, "ENTRY_MIN_EMA_DIST_ATR": 0.2, "ENTRY_BREAKOUT_MIN_PRIOR_ATR": 0.0}),
        ("trend2+htf2+slope0+dist0+br0.25", {"ENTRY_TREND_MIN_SCORE": 2, "ENTRY_HTF_MIN_SCORE": 2, "ENTRY_MIN_EMA_SLOPE_ATR": 0.0, "ENTRY_MIN_EMA_DIST_ATR": 0.0, "ENTRY_BREAKOUT_MIN_PRIOR_ATR": 0.25}),
    ]
    for name, kw in combos:
        print(f"{name:38s}", eval_cfg(recs, **kw))

    # 粗网格：保留突破 0.5，趋势/HTF/斜率/距离 放宽
    print("\n-- 网格（breakout=0.5，按总R降序，n>=10） --")
    rows = []
    for tr in (1, 2, 3):
        for htf in (1, 2, 3):
            for sl in (0.0, 0.1, 0.2, 0.3):
                for di in (0.0, 0.1, 0.2, 0.3):
                    kw = {"ENTRY_TREND_MIN_SCORE": tr, "ENTRY_HTF_MIN_SCORE": htf,
                          "ENTRY_MIN_EMA_SLOPE_ATR": sl, "ENTRY_MIN_EMA_DIST_ATR": di}
                    m = eval_cfg(recs, **kw)
                    if m["n"] >= 10:
                        rows.append((m["total_R"], m["win_rate"], m, kw))
    for total, wr, m, kw in sorted(rows, key=lambda x: (-x[0], -x[1]))[:20]:
        print(kw, m)


if __name__ == "__main__":
    main()
