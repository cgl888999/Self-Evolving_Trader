"""分析“入场突破价位在前面 N 根 K 线是否被触及过、触及后是否反向拒绝”对订单结果的影响。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import analyze_live_rules as A  # noqa: E402
from sim import config as C, entry_filter as F, market_setup as M, rules  # noqa: E402
from tools.replay_current_scheme import _time_exit_R  # noqa: E402


def load():
    recs = []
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
        ok, why = F.check(s, side, action=act, entry=float(dec.get("entry") or 0) or None,
                          close=close, htf_setup=hs, htf_label=htf_label,
                          cycle=dec.get("cycle") or d.get("cycle") or "",
                          sl=final_sl, symbol=str(d.get("symbol") or ""))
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
        entry_price = float(pos.get("entry") or 0)
        risk = float(pos.get("initial_risk") or abs(entry_price - float(pos.get("sl") or entry_price)) or 0)
        if risk <= 0:
            continue
        bars = [r for r in base.to_dict("records") if int(r["i"]) >= fidx]
        if ex and ex.get("bar_index") is not None:
            bars = [r for r in bars if int(r["i"]) <= int(ex["bar_index"])]
        exit_idx = int(bars[-1]["i"]) if bars else fidx
        t = dict(R=d["result_R"], entry=entry_price, risk=risk, side=side,
                 fidx=fidx, dur=exit_idx - fidx, bars=bars, half_bars=half_bars,
                 tp1_rr=abs(float(pos.get("tp1") or 0) - entry_price) / risk)
        new_r, _, _ = _time_exit_R(t, C.SMALL_TF_EXIT_BARS, C.SMALL_TF_EXIT_MIN_R)
        recs.append(dict(
            ep=d["episode_id"], start=int(d.get("real_time_start") or 0),
            sym=d["symbol"], iv=interval, action=act, side=side,
            cycle=dec.get("cycle") or d.get("cycle") or "",
            entry=float(dec.get("entry") or 0), close=close, atr=s.get("atr") or 0,
            bd=bd, ok=ok, pend_blocked=pend_blocked, R=d["result_R"], newR=new_r,
        ))
    C.set_timeframe("15m")
    recs.sort(key=lambda r: (r["start"], r["ep"]))
    return recs


def features(r):
    """计算前面 N 根是否触及入场突破价、触及后是否反向拒绝。"""
    E = float(r["entry"])
    side = r["side"]
    atr = float(r["atr"] or 0)
    bd = r["bd"]
    if atr <= 0 or len(bd) < 6:
        return {}
    # 决策 K 线之前的历史（不含当前决策 K 线）
    prev = bd.iloc[:-1]
    H = prev["high"].to_numpy(float)
    L = prev["low"].to_numpy(float)
    O = prev["open"].to_numpy(float)
    Cc = prev["close"].to_numpy(float)
    out = {}
    for M in (10, 20, 30, 50):
        if len(H) < M:
            continue
        h = H[-M:]
        l = L[-M:]
        c = Cc[-M:]
        o = O[-M:]
        tol = 0.2 * atr
        if side == "buy":
            # 触及阻力：前高接近 E（在 E±tol 内）
            touch = np.where((h >= E - tol) & (h <= E + tol))[0]
            rejected_close = 0
            rejected_next = 0
            for idx in touch:
                # 触及当根收在 E 下方 0.2ATR 以上 -> 冲高回落
                if c[idx] <= E - 0.2 * atr:
                    rejected_close += 1
                # 触及后 1~3 根收盘明显下跌（低于触及当根收盘 0.3ATR）
                nxt = c[idx + 1: idx + 4]
                if len(nxt) and float(nxt.min()) <= c[idx] - 0.3 * atr:
                    rejected_next += 1
            out[f"touch{M}"] = int(len(touch))
            out[f"reject_close{M}"] = int(rejected_close)
            out[f"reject_next{M}"] = int(rejected_next)
            out[f"touch_or_above{M}"] = int((h >= E - tol).sum())
        else:
            touch = np.where((l <= E + tol) & (l >= E - tol))[0]
            rejected_close = 0
            rejected_next = 0
            for idx in touch:
                if c[idx] >= E + 0.2 * atr:
                    rejected_close += 1
                nxt = c[idx + 1: idx + 4]
                if len(nxt) and float(nxt.max()) >= c[idx] + 0.3 * atr:
                    rejected_next += 1
            out[f"touch{M}"] = int(len(touch))
            out[f"reject_close{M}"] = int(rejected_close)
            out[f"reject_next{M}"] = int(rejected_next)
            out[f"touch_or_above{M}"] = int((l <= E + tol).sum())
    return out


def met(rs, key="newR"):
    vals = [r[key] for r in rs]
    if not vals:
        return {"n": 0}
    w = [x for x in vals if x > 0]
    l = [x for x in vals if x < 0]
    eq = peak = dd = 0.0
    for x in vals:
        eq += x
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    return {"n": len(vals), "wins": len(w), "win_rate": round(len(w) / len(vals), 3),
            "total_R": round(sum(vals), 2), "mean_R": round(sum(vals) / len(vals), 3),
            "payoff": round((sum(w) / len(w)) / abs(sum(l) / len(l)), 2) if w and l else None,
            "max_dd_R": round(dd, 2)}


def main():
    recs = load()
    for r in recs:
        r.update(features(r))
    # 当前方案最终集合：入场过滤通过 + 未被挂单频率拦截
    selected = [r for r in recs if r["ok"] and not r["pend_blocked"]]
    print("records", len(recs), "entry_ok+not_pending", len(selected))
    print("BASE", met(selected))
    print("BASE no-time", met(selected, "R"))
    for M in (10, 20, 30, 50):
        for pref in ("touch", "reject_close", "reject_next", "touch_or_above"):
            key = f"{pref}{M}"
            if key not in selected[0]:
                continue
            for th in (1, 2):
                kept = [r for r in selected if r.get(key, 0) < th]
                dropped = [r for r in selected if r.get(key, 0) >= th]
                print(f"drop {key}>={th}: kept {met(kept)} | dropped {met(dropped)}")
    # 展示当前 52 笔的 rejection 特征分布
    print("\nper-trade features M=30:")
    cols = ["ep", "sym", "iv", "side", "newR", "touch30", "reject_close30",
            "reject_next30", "touch20", "reject_close20", "reject_next20"]
    df = pd.DataFrame([{c: r.get(c) for c in cols} for r in selected])
    print(df.round(2).sort_values("newR", ascending=False).to_string(index=False))


if __name__ == "__main__":
    main()
