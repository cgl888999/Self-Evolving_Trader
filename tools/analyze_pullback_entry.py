"""分析“强趋势 + 浅回调（相对前面几根K线）”特征与当前方案下交易结果的关系。"""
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


def _time_exit_newR(t, bars_n=10, min_r=0.25):
    if t["dur"] <= bars_n:
        return t["R"], False
    tgt = [b for b in t["bars"] if int(b["i"]) <= t["fidx"] + bars_n]
    if not tgt:
        return t["R"], False
    px = float(tgt[-1]["close"])
    sgn = 1 if t["side"] == "buy" else -1
    mark = sgn * (px - t["entry"]) / t["risk"]
    half = any(h is not None and int(h) <= t["fidx"] + bars_n for h in t["half_bars"])
    val = 0.5 * t["tp1_rr"] + 0.5 * mark if half else mark
    return (val, True) if val < min_r else (t["R"], False)


def main():
    files = sorted(Path("episodes_live").glob("live_*.json"))
    rows = []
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
        ok, why = F.check(s, side, action=act, entry=float(dec.get("entry") or 0) or None,
                          close=close, htf_setup=hs, htf_label=htf_label,
                          cycle=dec.get("cycle") or d.get("cycle") or "",
                          sl=final_sl, symbol=str(d.get("symbol") or ""))
        if not ok:
            continue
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
        if not fill or len(bd) < 20:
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
        t = dict(R=d["result_R"], side=pos.get("side") or side, entry=entry, risk=risk,
                 fidx=fidx, dur=exit_idx - fidx, bars=bars, half_bars=half_bars,
                 tp1_rr=abs(float(pos.get("tp1") or 0) - entry) / risk)
        newR, hit = _time_exit_newR(t)
        if pend_blocked:
            continue
        H = bd["high"].to_numpy(float)
        L = bd["low"].to_numpy(float)
        Cc = bd["close"].to_numpy(float)
        O = bd["open"].to_numpy(float)
        atr = s.get("atr") or 0
        if atr <= 0:
            continue
        sgn = 1 if side == "buy" else -1
        pb5 = sgn * ((H[-5:].max() - close) if side == "buy" else (close - L[-5:].min())) / atr
        pb10 = sgn * ((H[-10:].max() - close) if side == "buy" else (close - L[-10:].min())) / atr
        hi5, lo5 = H[-5:].max(), L[-5:].min()
        pos5 = (close - lo5) / (hi5 - lo5) if hi5 > lo5 else 0.5
        pos5 = sgn * (2 * pos5 - 1)
        ret3 = sgn * (Cc[-1] - Cc[-4]) / atr
        ret2 = sgn * (Cc[-1] - Cc[-3]) / atr
        last1 = sgn * (Cc[-1] - O[-1]) / atr
        last3 = [sgn * (Cc[k] - Cc[k - 1]) / atr for k in (-3, -2, -1)]
        adv_bars = sum(1 for x in last3 if x > 0)
        adv_prior = sgn * (Cc[-4] - Cc[-9]) / atr
        prior3 = sgn * (Cc[-3] - Cc[-6]) / atr
        ratio3_prior = max(0.0, -ret3) / max(0.01, adv_prior) if adv_prior > 0 else np.nan
        ratio2_prior = max(0.0, -ret2) / max(0.01, prior3) if prior3 > 0 else np.nan
        rng10 = max(0.01, (H[-10:].max() - L[-10:].min()) / atr)
        hi_prev5 = H[-6:-1].max() if len(H) >= 6 else H[-1]
        lo_prev5 = L[-6:-1].min() if len(L) >= 6 else L[-1]
        # 正值 = 做多入场价高于前5根高点 / 做空入场价低于前5根低点（突破前5根极值）
        ent_vs_hi = ((entry - hi_prev5) if side == "buy" else (lo_prev5 - entry)) / atr
        # 含最新一根的前 5 根极值
        ent_vs_hi_incl = ((entry - H[-5:].max()) if side == "buy" else (L[-5:].min() - entry)) / atr
        rows.append(dict(
            ep=d["episode_id"], sym=d["symbol"], iv=interval, R=d["result_R"], newR=newR,
            hit=hit, side=side, act=act,
            score=(s.get("bull_count") if side == "buy" else s.get("bear_count")),
            hscore=(hs.get("bull_count") if side == "buy" else hs.get("bear_count")) if hs else np.nan,
            slope=sgn * (s.get("ema_slope_atr") or 0), dist=sgn * (s.get("ema_dist_atr") or 0),
            ret3=ret3, ret2=ret2, last1=last1, adv_bars=adv_bars, pb5=pb5, pb10=pb10,
            pos5=pos5, adv_prior=adv_prior, ratio3_prior=ratio3_prior, prior3=prior3,
            ratio2_prior=ratio2_prior, pb10_ratio=pb10 / rng10,
            pos20=(s.get("pos20", 0.5) if side == "buy" else 1 - s.get("pos20", 0.5)),
            ent_vs_hi=ent_vs_hi, ent_vs_hi_incl=ent_vs_hi_incl,
            cyc=dec.get("cycle") or d.get("cycle") or "",
        ))
    C.set_timeframe("15m")
    df = pd.DataFrame(rows)
    print(f"final trades={len(df)} totalR={df.newR.sum():+.2f} win={(df.newR > 0).mean():.1%}")
    cols = ["ep", "sym", "iv", "newR", "pb5", "pb10", "pos5", "ret3", "last1", "adv_bars",
            "adv_prior", "ratio3_prior", "ratio2_prior", "pb10_ratio", "pos20"]
    print(df[cols].round(2).sort_values("newR", ascending=False).to_string(index=False))

    print("\nSpearman correlation with newR:")
    for c in ["pb5", "pb10", "pos5", "ret3", "ret2", "last1", "adv_bars", "adv_prior",
              "ratio3_prior", "ratio2_prior", "pb10_ratio", "pos20", "slope", "dist", "score", "hscore"]:
        sub = df[[c, "newR"]].dropna()
        if len(sub) > 3:
            print(f"  {c:14s} rho={sub[c].corr(sub.newR, method='spearman'):+.2f}")

    print("\nBuckets:")
    for c in ["pb5", "pb10", "pos5", "ret3", "ret2", "adv_bars", "ratio3_prior", "ratio2_prior", "pb10_ratio"]:
        sub = df[[c, "newR"]].dropna()
        if len(sub) < 4:
            continue
        try:
            sub = sub.copy()
            sub["b"] = pd.qcut(sub[c], 4, duplicates="drop")
        except Exception:
            continue
        g = sub.groupby("b", observed=True).agg(n=("newR", "size"), win=("newR", lambda x: (x > 0).mean()),
                                                totalR=("newR", "sum"), meanR=("newR", "mean"))
        print(f"-- {c}\n{g.round(2).to_string()}")
    print("\nent_vs_hi threshold (newR with time exit):")
    for col in ("ent_vs_hi", "ent_vs_hi_incl"):
        for t in (-0.2, 0.0, 0.25, 0.5):
            sub = df[df[col] >= t]
            if len(sub):
                w = sub[sub.newR > 0].newR
                l = sub[sub.newR < 0].newR
                payoff = (w.sum() / len(w)) / abs(l.sum() / len(l)) if len(w) and len(l) else 0
                print(f"  {col} >= {t:+.2f}: n={len(sub)} win={len(w)}/{len(sub)}={len(w)/len(sub):.0%} "
                      f"R={sub.newR.sum():+.2f} mean={sub.newR.mean():+.2f} payoff={payoff:.2f}")
            for stop_only in (True,):
                sub2 = sub[sub.act == "place_stop"] if stop_only else sub
                if len(sub2):
                    w2 = sub2[sub2.newR > 0].newR
                    l2 = sub2[sub2.newR < 0].newR
                    payoff2 = (w2.sum() / len(w2)) / abs(l2.sum() / len(l2)) if len(w2) and len(l2) else 0
                    print(f"     stop only: n={len(sub2)} win={len(w2)}/{len(sub2)}={len(w2)/len(sub2):.0%} "
                          f"R={sub2.newR.sum():+.2f} payoff={payoff2:.2f}")
    out = Path("episodes_live/pullback_features.csv")
    df.to_csv(out, index=False, encoding="utf-8-sig")
    print("\nsaved", out)


if __name__ == "__main__":
    main()
