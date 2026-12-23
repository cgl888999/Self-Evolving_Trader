"""按当前完整方案重放 episodes_live 历史订单，输出逐步复盘统计。

当前方案 = 入场过滤（含大周期/追单/震荡/品种止损ATR） + 挂单频率(max8/冷却4)
         + 小周期时间止损(第10根<0.25R) + close 防守限制。
时间止损用历史K线做收盘价的 mark-to-market 粗估（不调用模型、不联网）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import analyze_live_rules as A  # noqa: E402
from sim import config as C, entry_filter as F, market_setup as M, rules  # noqa: E402


def _met(rows, vals):
    vs = [float(v) for v in vals]
    w = [x for x in vs if x > 0]
    l = [x for x in vs if x < 0]
    eq = peak = dd = 0.0
    for x in vs:
        eq += x
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    return {
        "n": len(vs), "wins": len(w),
        "win_rate": round(len(w) / len(vs), 4) if vs else None,
        "total_R": round(sum(vs), 4) if vs else 0.0,
        "mean_R": round(sum(vs) / len(vs), 4) if vs else None,
        "avg_win": round(sum(w) / len(w), 4) if w else None,
        "avg_loss": round(sum(l) / len(l), 4) if l else None,
        "payoff": round((sum(w) / len(w)) / abs(sum(l) / len(l)), 4) if w and l else None,
        "profit_factor": round(sum(w) / abs(sum(l)), 4) if w and l else None,
        "max_dd_R": round(dd, 2),
    }


def _time_exit_R(t, bars_n, min_r):
    """成交后第 bars_n 根收盘浮盈 < min_r 时按收盘价离场；否则保持实际结果。"""
    if t["dur"] <= bars_n:
        return t["R"], False, None
    target = [b for b in t["bars"] if int(b["i"]) <= t["fidx"] + bars_n]
    if not target:
        return t["R"], False, None
    px = float(target[-1]["close"])
    sgn = 1 if t["side"] == "buy" else -1
    mark = sgn * (px - t["entry"]) / t["risk"]
    half = any(h is not None and int(h) <= t["fidx"] + bars_n for h in t["half_bars"])
    val = 0.5 * t["tp1_rr"] + 0.5 * mark if half else mark
    if val < min_r:
        return val, True, round(mark, 2)
    return t["R"], False, round(mark, 2)


def main():
    files = sorted(Path("episodes_live").glob("live_*.json"))
    trades = []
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
        blocked, total_places = A._pending_replay(steps)
        pend_blocked = any(bs[0] == j and bs[1] == act and bs[2] == side for bs in blocked)
        fill = ex_step = None
        half_bars = []
        for st in steps:
            a = (st.get("decision") or {}).get("action")
            pos = st.get("position") or {}
            if a == "filled" and fill is None:
                fill = st
            if fill is not None and pos.get("half_closed"):
                half_bars.append(st.get("bar_index"))
            if a == "auto_exit" and ex_step is None:
                ex_step = st
        if not fill:
            continue
        pos = fill.get("position") or {}
        fidx = int(fill.get("bar_index"))
        entry = float(pos.get("entry") or 0)
        risk = float(pos.get("initial_risk") or abs(entry - float(pos.get("sl") or entry)) or 0)
        if risk <= 0:
            continue
        bars = [r for r in base.to_dict("records") if int(r["i"]) >= fidx]
        if ex_step and ex_step.get("bar_index") is not None:
            bars = [r for r in bars if int(r["i"]) <= int(ex_step["bar_index"])]
        exit_idx = int(bars[-1]["i"]) if bars else fidx
        trades.append(dict(
            ep=d["episode_id"], start=int(d.get("real_time_start") or 0),
            sym=d["symbol"], iv=interval, R=d["result_R"], ok=ok, why=why,
            pend_blocked=pend_blocked, places=total_places, entry=entry, risk=risk,
            side=pos.get("side") or side, fidx=fidx, dur=exit_idx - fidx, bars=bars,
            half_bars=half_bars, tp1_rr=abs(float(pos.get("tp1") or 0) - entry) / risk,
            cycle=dec.get("cycle") or d.get("cycle") or "", act=act,
            outcome=d.get("outcome"), tb=(d.get("labels") or {}).get("tb_label"),
            mfe=(d.get("labels") or {}).get("mfe_R"), mae=(d.get("labels") or {}).get("mae_R"),
        ))
    C.set_timeframe("15m")
    # 回放文件按盘口编号命名，不一定按时间；回撤必须按开仓时间排序才有效。
    trades.sort(key=lambda t: (t["start"], t["ep"]))

    all_r = [t["R"] for t in trades]
    kept37 = [t for t in trades if t["ok"]]
    final = [t for t in kept37 if not t["pend_blocked"]]
    vals = [_time_exit_R(t, C.SMALL_TF_EXIT_BARS, C.SMALL_TF_EXIT_MIN_R)[0] for t in final]

    print("== 逐步口径 ==")
    print("原始已结算      ", _met(trades, all_r))
    print(f"入场过滤保留{len(kept37)}  ", _met(kept37, [t["R"] for t in kept37]))
    print("再过滤挂单频率  ", _met(final, [t["R"] for t in final]))
    print("再加小周期时间止损", _met(final, vals))

    print("\n== 时间止损触发明细 ==")
    changed = []
    for t, v in zip(final, vals):
        new_r, hit, mark = _time_exit_R(t, C.SMALL_TF_EXIT_BARS, C.SMALL_TF_EXIT_MIN_R)
        if hit:
            changed.append((t, t["R"], new_r, mark))
    print(f"触发 {len(changed)} 笔（按收盘浮盈<{C.SMALL_TF_EXIT_MIN_R:g}R 离场）")
    for t, old, new_r, mark in sorted(changed, key=lambda x: x[1]):
        print(f"  {t['ep']:14s} {t['sym']:7s} {t['iv']:3s} 持仓{t['dur']:2d}根 "
              f"原R={old:+.2f} -> 新R={new_r:+.2f} (第{C.SMALL_TF_EXIT_BARS}根收盘浮盈{mark:+.2f}R)")

    print(f"\n== 挂单频率拦截（{len(kept37)} 笔入场保留单中） ==")
    for t in kept37:
        if t["pend_blocked"]:
            print(f"  {t['ep']:14s} {t['sym']:7s} {t['iv']:3s} R={t['R']:+.2f} "
                  f"places={t['places']}")

    print(f"\n== 最终 {len(final)} 笔按周期 ==")
    for iv in ("5m", "15m", "30m", "1h"):
        sub = [t for t in final if t["iv"] == iv]
        v = [_time_exit_R(t, C.SMALL_TF_EXIT_BARS, C.SMALL_TF_EXIT_MIN_R)[0] for t in sub]
        print(f"  {iv:3s} {_met(sub, v)}")

    print(f"\n== 最终 {len(final)} 笔按品种 ==")
    for sym in sorted({t["sym"] for t in final}):
        sub = [t for t in final if t["sym"] == sym]
        if len(sub) < 2:
            continue
        v = [_time_exit_R(t, C.SMALL_TF_EXIT_BARS, C.SMALL_TF_EXIT_MIN_R)[0] for t in sub]
        print(f"  {sym:8s} {_met(sub, v)}")

    print("\n== 最终交易列表（按新R降序） ==")
    for t, v in sorted(zip(final, vals), key=lambda x: -x[1]):
        print(f"  {t['ep']:14s} {t['sym']:7s} {t['iv']:3s} {t['side']:4s} {t['act']:10s} "
              f"原R={t['R']:+5.2f} 新R={v:+5.2f} 持仓{t['dur']:2d}根 tb={str(t['tb']):4s} "
              f"周期={t['cycle']}")


if __name__ == "__main__":
    main()
