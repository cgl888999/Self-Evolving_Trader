"""对比当前 53 笔保留交易：有移动止损 vs 不加移动止损（不再 modify 止损/止盈）。

数据来自 episodes_live 历史记录与保存的 K 线。无移动止损版本从成交那根开始，
只用初始 SL/TP1/TP2 模拟（TP1 平半仓后自动保本），并保留当前小周期时间止损
（第10根收盘浮盈<0.25R 离场）。K 线快照通常只到原局出场那根，若无移动止损后
到快照末尾仍未出场，按最后收盘价 mark-to-market 并在结果里标明“数据截止”。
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


def _selected_records():
    out = []
    for f in sorted(Path("episodes_live").glob("live_*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        if d.get("result_R") is None:
            continue
        meta = d.get("meta") or {}
        chart = meta.get("chart") or {}
        interval = meta.get("interval") or "15m"
        C.set_timeframe(interval)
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
        ht = A._htf_bars(chart.get("h1") or [], bar_t + C.BASE_TF_SEC, C.HIGH_TF_SEC)
        s = M.evaluate(bd)
        hs = M.evaluate(ht) if len(ht) else {}
        final_sl = None
        try:
            final_sl, _, _ = rules.enforce(side, float(dec.get("entry")), float(dec.get("sl")),
                                           float(dec.get("tp1")), float(dec.get("tp2")))
        except Exception:
            pass
        ok, _why = F.check(s, side, action=act, entry=float(dec.get("entry") or 0) or None,
                           close=close, htf_setup=hs, htf_label=C.HIGH_TF_LABEL,
                           cycle=dec.get("cycle") or d.get("cycle") or "",
                           sl=final_sl, symbol=str(d.get("symbol") or ""))
        blocked, _ = A._pending_replay(steps)
        pend_blocked = any(bs[0] == j and bs[1] == act and bs[2] == side for bs in blocked)
        if not ok or pend_blocked:
            continue
        fill = None
        ex = None
        mods = 0
        for st in steps:
            a = (st.get("decision") or {}).get("action")
            if a == "filled" and fill is None:
                fill = st
            if a == "modify" and (st.get("extra") or {}).get("applied"):
                mods += 1
            if a == "auto_exit" and ex is None:
                ex = st
        if fill is None or ex is None:
            continue
        pos0 = fill.get("position") or {}
        fidx = int(fill.get("bar_index"))
        entry = float(pos0.get("entry") or 0)
        sl = float(pos0.get("sl") or 0)
        tp1 = float(pos0.get("tp1") or 0)
        tp2 = float(pos0.get("tp2") or 0)
        risk = float(pos0.get("initial_risk") or abs(entry - sl) or 0)
        if risk <= 0:
            continue
        rows = [r for r in base.to_dict("records") if int(r["i"]) >= fidx]
        exit_idx = int(ex.get("bar_index", rows[-1]["i"]))
        rows = [r for r in rows if int(r["i"]) <= exit_idx]
        out.append(dict(ep=d["episode_id"], sym=d["symbol"], iv=interval, side=side,
                        R=d["result_R"], entry=entry, sl=sl, tp1=tp1, tp2=tp2, risk=risk,
                        fidx=fidx, exit_idx=exit_idx, rows=rows, mods=mods,
                        outcome=d.get("outcome")))
    C.set_timeframe("15m")
    return out


def _no_trail_R(r):
    """无移动止损（保留初始SL/TP1/TP2、TP1半仓自动保本、第10根<0.25R小周期时间止损）。"""
    side = r["side"]; entry = r["entry"]; risk = r["risk"]; sgn = 1 if side == "buy" else -1
    sl = r["sl"]; tp1 = r["tp1"]; tp2 = r["tp2"]; half = False; realized = 0.0
    rr1 = abs(tp1 - entry) / risk
    # 成交当根之后开始判定，与原引擎一致（成交当根仅用可确认价格；这里从下一根起）
    rows = [x for x in r["rows"] if int(x["i"]) > r["fidx"]]
    last_i = r["fidx"]
    for b in rows:
        hi, lo = float(b["high"]), float(b["low"]); cl = float(b["close"]); bi = int(b["i"])
        last_i = bi
        hit_sl = lo <= sl if side == "buy" else hi >= sl
        if not half:
            hit_tp1 = hi >= tp1 if side == "buy" else lo <= tp1
            if hit_sl and hit_tp1:
                # 同根保守按止损先（无 tick）
                return -1.0, "止损", "same_bar_conservative"
            if hit_sl:
                return -1.0, "止损", ""
            if hit_tp1:
                half = True; realized = 0.5 * rr1; sl = max(sl, entry) if side == "buy" else min(sl, entry)
        else:
            hit_tp2 = hi >= tp2 if side == "buy" else lo <= tp2
            if hit_sl and hit_tp2:
                return realized + 0.5 * (-1.0), "剩余半仓止损", "same_bar_conservative"
            if hit_sl:
                return realized + 0.5 * (-1.0 if sgn * (sl - entry) <= 0 else (sgn * (sl - entry) / risk)), "剩余半仓止损", ""
            if hit_tp2:
                rest = (tp2 - entry) / risk if side == "buy" else (entry - tp2) / risk
                return realized + 0.5 * rest, "止盈", ""
        age = bi - r["fidx"]
        if age == int(C.SMALL_TF_EXIT_BARS):
            profit_r = sgn * (cl - entry) / risk
            if profit_r < float(C.SMALL_TF_EXIT_MIN_R) - 1e-9:
                if half:
                    return realized + 0.5 * sgn * (cl - entry) / risk, "小周期时间止损", ""
                return profit_r, "小周期时间止损", ""
    # 到快照末尾仍未出场：按最后收盘价 mark-to-market
    if rows:
        cl = float(rows[-1]["close"])
        if half:
            return realized + 0.5 * sgn * (cl - entry) / risk, "数据截止", "snapshot_end"
        return sgn * (cl - entry) / risk, "数据截止", "snapshot_end"
    return 0.0, "无数据", "no_bars"


def _met(rs):
    vals = [x["R"] for x in rs]
    w = [x for x in vals if x > 0]; l = [x for x in vals if x < 0]
    eq = peak = dd = 0.0
    for x in vals:
        eq += x; peak = max(peak, eq); dd = min(dd, eq - peak)
    return dict(n=len(vals), wins=len(w), win_rate=round(len(w) / len(vals), 3) if vals else None,
                total_R=round(sum(vals), 2), mean_R=round(sum(vals) / len(vals), 3) if vals else None,
                payoff=round((sum(w) / len(w)) / abs(sum(l) / len(l)), 2) if w and l else None,
                max_dd_R=round(dd, 2))


def main():
    recs = _selected_records()
    new = []
    for r in recs:
        nr, out, note = _no_trail_R(r)
        new.append(dict(r, R=nr, new_outcome=out, note=note))
    print("selected", len(recs), "with applied modify", sum(1 for r in recs if r["mods"] > 0))
    print("ORIGINAL (with trailing) ", _met(recs))
    print("NO TRAILING (at snapshot)", _met(new))
    print("\nchanged trades (orig R -> no-trail R):")
    ch = [r for r in new if abs(r["R"] - next(x["R"] for x in recs if x["ep"] == r["ep"])) > 1e-9]
    for r in ch:
        old = next(x["R"] for x in recs if x["ep"] == r["ep"])
        print(f"  {r['ep']:14s} {r['sym']:7s} {r['iv']:3s} mods={r['mods']} "
              f"原={old:+.2f} -> 无移损={r['R']:+.2f} [{r['new_outcome']}] {r['note']}")
    print("\nnote counts:", {k: sum(1 for r in new if r["note"] == k) for k in set(r["note"] for r in new)})
    print("new outcome counts:", {k: sum(1 for r in new if r["new_outcome"] == k) for k in set(r["new_outcome"] for r in new)})


if __name__ == "__main__":
    main()
