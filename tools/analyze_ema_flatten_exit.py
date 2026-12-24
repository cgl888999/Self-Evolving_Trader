"""复盘：均线(EMA20)走平时提前出局 vs 当前规则（含小周期时间止损）。"""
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
        ok, _ = F.check(s, side, action=act, entry=float(dec.get("entry") or 0) or None,
                        close=close, htf_setup=hs, htf_label=htf_label,
                        cycle=dec.get("cycle") or d.get("cycle") or "",
                        sl=final_sl, symbol=str(d.get("symbol") or ""))
        blocked, _ = A._pending_replay(steps)
        pend_blocked = any(bs[0] == j and bs[1] == act and bs[2] == side for bs in blocked)
        if not ok or pend_blocked:
            continue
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
        if not fill or not ex:
            continue
        pos = fill.get("position") or {}
        fidx = int(fill.get("bar_index"))
        entry = float(pos.get("entry") or 0)
        risk = float(pos.get("initial_risk") or abs(entry - float(pos.get("sl") or entry)) or 0)
        if risk <= 0:
            continue
        rows = base.to_dict("records")
        exit_idx = int(ex.get("bar_index", rows[-1]["i"]))
        bars = [r for r in rows if fidx <= int(r["i"]) <= exit_idx]
        # 需要之前几根 ema20 才能算入场后第一根的斜率
        full = [r for r in rows if int(r["i"]) <= exit_idx]
        out.append(dict(ep=d["episode_id"], sym=d["symbol"], iv=interval, side=pos.get("side") or side,
                        entry=entry, risk=risk, R=d["result_R"], fidx=fidx, exit_idx=exit_idx,
                        bars=bars, full=full, half_bars=half_bars,
                        tp1_rr=abs(float(pos.get("tp1") or 0) - entry) / risk))
    C.set_timeframe("15m")
    return out


def _atr(rows, end_i, period=14):
    lo = max(1, end_i - period + 1)
    trs = []
    for k in range(lo, end_i + 1):
        h, l, pc = float(rows[k]["high"]), float(rows[k]["low"]), float(rows[k - 1]["close"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / len(trs) if trs else 0.0


def sim(t, *, slope_th=0.1, look=5, min_profit_r=None, use_time_exit=True):
    """返回 (新R, 是否被均线走平提前平仓, 触发说明)。"""
    sgn = 1 if t["side"] == "buy" else -1
    rows = t["full"]
    pos_by_i = {int(r["i"]): k for k, r in enumerate(rows)}
    half_done = False
    for k, r in enumerate(t["bars"]):
        bi = int(r["i"])
        if bi == t["fidx"]:
            continue
        idx = pos_by_i.get(bi)
        if idx is None or idx < look:
            continue
        ema_now = r.get("ema20")
        ema_prev = rows[idx - look].get("ema20")
        if ema_now is None or ema_prev is None:
            continue
        atr = _atr(rows, idx)
        if atr <= 0:
            continue
        slope = sgn * (float(ema_now) - float(ema_prev)) / atr
        close = float(r["close"])
        mark = sgn * (close - t["entry"]) / t["risk"]
        # TP1 半仓近似：用 half_bars 标记
        half = any(h is not None and int(h) <= bi for h in t["half_bars"])
        cur_r = (0.5 * t["tp1_rr"] + 0.5 * mark) if half else mark
        if slope <= slope_th and (min_profit_r is None or cur_r >= min_profit_r):
            return cur_r, True, (bi - t["fidx"], round(slope, 2), round(cur_r, 2))
        if use_time_exit and (bi - t["fidx"]) == int(C.SMALL_TF_EXIT_BARS):
            if cur_r < float(C.SMALL_TF_EXIT_MIN_R):
                return cur_r, False, ("time", round(cur_r, 2))
    return t["R"], False, None


def met(vals):
    w = [x for x in vals if x > 0]
    l = [x for x in vals if x < 0]
    eq = peak = dd = 0.0
    for x in vals:
        eq += x
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    return dict(n=len(vals), wins=len(w), win_rate=round(len(w) / len(vals), 3) if vals else None,
                total_R=round(sum(vals), 2), mean_R=round(sum(vals) / len(vals), 3) if vals else None,
                payoff=round((sum(w) / len(w)) / abs(sum(l) / len(l)), 2) if w and l else None,
                maxDD=round(dd, 2))


def main():
    recs = load()
    print("trades", len(recs))
    print("baseline(actual)", met([r["R"] for r in recs]))
    for th in (0.0, 0.1, 0.2, 0.3):
        for mp in (None, 0.0, 0.25):
            vals = [sim(r, slope_th=th, min_profit_r=mp)[0] for r in recs]
            print(f"slope<={th} min_profit={mp}:", met(vals))


if __name__ == "__main__":
    main()
