"""用最新入场/平仓/挂单规则重放 episodes_live 的历史实盘订单，估算优化幅度。

只读取 live_*.json 里保存的行情快照（当前周期 + 大周期）和 steps，不调用模型、不联网。
用法：python tools/analyze_live_rules.py [--out episodes_live/rule_replay.csv]
"""
from __future__ import annotations

import argparse
import collections
import csv
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sim import config as C, entry_filter, market_setup, rules  # noqa: E402


def _df_from_rows(rows, *, with_i=False):
    if not rows:
        return pd.DataFrame()
    d = pd.DataFrame(rows).copy()
    if "o" in d.columns:
        d = d.rename(columns={"t": "time", "o": "open", "h": "high", "l": "low", "c": "close"})
    elif "open" not in d.columns:
        return pd.DataFrame()
    d = d.sort_values("i" if with_i and "i" in d.columns else "time").reset_index(drop=True)
    if "atr" not in d.columns and len(d) >= 2:
        h, l, c = d["high"].astype(float), d["low"].astype(float), d["close"].astype(float)
        pc = c.shift(1)
        tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
        d["atr"] = tr.ewm(alpha=1.0 / C.ATR_PERIOD, adjust=False, min_periods=C.ATR_PERIOD).mean()
    return d


def _bars(rows, bar_j, n):
    d = _df_from_rows(rows, with_i=True)
    if d.empty or "i" not in d.columns:
        return d
    d = d[d["i"].astype(int) <= int(bar_j)]
    return d.tail(n).reset_index(drop=True)


def _htf_bars(rows, close_time, high_sec):
    d = _df_from_rows(rows)
    if d.empty:
        return d
    d = d[d["time"].astype(int) + int(high_sec) <= int(close_time)]
    return d.tail(C.H1_CONTEXT_BARS).reset_index(drop=True)


def _opening_placements(steps):
    out = []
    for s in steps:
        dec = s.get("decision") or {}
        ex = s.get("extra") or {}
        if (dec.get("action") in ("place_stop", "place_limit")
                and ex.get("applied") and s.get("position") is None
                and s.get("pending")):
            out.append(s)
    return out


def _entry_for_resolved(steps):
    """返回实际成交那笔仓位的开仓挂单步骤。"""
    fill_idx = None
    fill_step = None
    for i, s in enumerate(steps):
        if (s.get("decision") or {}).get("action") == "filled":
            fill_idx, fill_step = i, s
            break
    if fill_idx is None:
        return None
    pos = fill_step.get("position") or {}
    side = pos.get("side")
    entry = pos.get("entry")
    cands = []
    for s in steps[:fill_idx]:
        dec = s.get("decision") or {}
        ex = s.get("extra") or {}
        if (dec.get("action") in ("place_stop", "place_limit")
                and ex.get("applied") and s.get("position") is None and s.get("pending")):
            p = s.get("pending") or {}
            if (not side or p.get("side") == side) and (entry is None or abs(float(p.get("entry", 0)) - float(entry)) < 1e-9):
                cands.append(s)
    if not cands:
        cands = _opening_placements(steps[:fill_idx])
    return cands[-1] if cands else None


def _pending_replay(steps):
    """按新规则回放实际挂单/撤单历史，返回(是否拦截实际开仓单, 被拦订单数, 总开仓挂单数)。"""
    places = 0
    last_cancel_bar = None
    last_cancel_side = ""
    active_side = ""
    blocked = []
    total = 0
    for s in steps:
        dec = s.get("decision") or {}
        ex = s.get("extra") or {}
        act = dec.get("action")
        pend = s.get("pending")
        if act in ("place_stop", "place_limit") and ex.get("applied") and s.get("position") is None and pend:
            total += 1
            side = str(dec.get("side") or "")
            j = s.get("bar_index")
            hit = None
            if places >= int(C.PENDING_MAX_PLACEMENTS or 0) > 0:
                hit = "max_places"
            elif (last_cancel_bar is not None and C.PENDING_CANCEL_COOLDOWN_BARS > 0):
                try:
                    diff = int(j) - int(last_cancel_bar)
                except (TypeError, ValueError):
                    diff = C.PENDING_CANCEL_COOLDOWN_BARS
                same = (not last_cancel_side) or (not side) or side == last_cancel_side
                if 0 <= diff < int(C.PENDING_CANCEL_COOLDOWN_BARS) and same:
                    hit = "cooldown"
            if hit:
                blocked.append((j, act, side, hit))
            else:
                places += 1
            active_side = side
        elif act == "cancel" and ex.get("applied") and s.get("position") is None:
            last_cancel_bar = s.get("bar_index")
            co = ex.get("cancelled_order") or {}
            last_cancel_side = str(co.get("side") or active_side or "")
            active_side = ""
        elif pend is not None and s.get("position") is None:
            active_side = str((pend or {}).get("side") or active_side)
    return blocked, total


def _close_guard(df, j, step):
    """返回 (是否被新 close 规则拦截, 说明, profit_r)。"""
    pos = step.get("position") or {}
    if not pos:
        return False, "无持仓", 0.0
    row = df[df["i"].astype(int) == int(j)] if "i" in df.columns else pd.DataFrame()
    if row.empty:
        return False, "找不到决策K线", 0.0
    bar = row.iloc[0]
    side = pos.get("side")
    entry = float(pos.get("entry") or 0)
    risk = float(pos.get("initial_risk") or abs(entry - float(pos.get("sl") or entry)) or 0)
    if risk <= 0:
        return False, "risk<=0", 0.0
    direction = 1 if side == "buy" else -1
    profit_r = direction * (float(bar["close"]) - entry) / risk
    max_abs = float(C.AI_CLOSE_MAX_ABS_R or 0)
    if max_abs > 0 and abs(profit_r) > max_abs + 1e-9:
        return True, f"|R|={abs(profit_r):.2f}>{max_abs:g}", profit_r
    if C.AI_CLOSE_REQUIRE_REVERSAL:
        prev = df[(df["i"].astype(int) < int(j)) & (df["i"].astype(int) >= int(j) - 1)] if "i" in df.columns else pd.DataFrame()
        rows = list(prev.itertuples(index=False)) + [bar]
        if len(rows) >= 2:
            rows = rows[-2:]
            if side == "buy":
                rev = all(float(r.close) < float(r.open) for r in rows)
            else:
                rev = all(float(r.close) > float(r.open) for r in rows)
            if not rev:
                return True, "无连续2根反向K", profit_r
    return False, "允许", profit_r


def _metrics(rows):
    R = [r["R"] for r in rows if r["R"] is not None]
    w = [x for x in R if x > 0]
    l = [x for x in R if x < 0]
    return {
        "n": len(R), "wins": len(w), "win_rate": round(len(w) / len(R), 4) if R else None,
        "total_R": round(sum(R), 4) if R else 0.0,
        "mean_R": round(sum(R) / len(R), 4) if R else None,
        "avg_win": round(sum(w) / len(w), 4) if w else None,
        "avg_loss": round(sum(l) / len(l), 4) if l else None,
        "payoff": round((sum(w) / len(w)) / abs(sum(l) / len(l)), 4) if w and l else None,
    }


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="episodes_live/rule_replay.csv")
    args = ap.parse_args(argv)
    files = sorted(Path("episodes_live").glob("live_*.json"))
    rows = []
    unfilled = []
    close_events = []
    for f in files:
        d = json.loads(f.read_text(encoding="utf-8"))
        meta = d.get("meta") or {}
        chart = meta.get("chart") or {}
        interval = meta.get("interval") or "15m"
        C.set_timeframe(interval)
        high_sec = C.HIGH_TF_SEC
        htf_label = C.HIGH_TF_LABEL
        base_rows = chart.get("m15") or []
        htf_rows = chart.get("h1") or []
        steps = d.get("steps") or []
        resolved = d.get("result_R") is not None
        entry_step = _entry_for_resolved(steps) if resolved else None
        if entry_step is None:
            pls = _opening_placements(steps)
            entry_step = pls[0] if pls else None
        row = {"file": f.name, "episode_id": d.get("episode_id"), "symbol": d.get("symbol") or meta.get("symbol"),
               "interval": interval, "resolved": resolved, "R": d.get("result_R"),
               "outcome": d.get("outcome"), "entry_ok": None, "entry_why": "", "blocked": None,
               "action": "", "side": "", "cycle": "", "entry": None, "bar_index": None,
               "places": None, "pending_blocked": None, "pending_block_reason": "",
               "pending_blocked_count": 0, "close_blocked": False, "close_note": "", "close_profit_r": None}
        blocked, total_places = _pending_replay(steps)
        row["places"] = total_places
        if entry_step is not None:
            dec = entry_step.get("decision") or {}
            j = int(entry_step.get("bar_index"))
            side = str(dec.get("side") or "").lower()
            act = str(dec.get("action") or "")
            # 防守：取该挂单之前/当时的已收盘K线（含当前根）
            bar_df = _bars(base_rows, j, C.CONTEXT_BARS)
            close = float(bar_df["close"].iloc[-1]) if len(bar_df) else float((entry_step.get("bar") or [0, 0, 0, 0])[3])
            bar_t = int(bar_df["time"].iloc[-1]) if len(bar_df) else int(entry_step.get("t") or 0)
            htf_df = _htf_bars(htf_rows, bar_t + C.BASE_TF_SEC, high_sec)
            setup = market_setup.evaluate(bar_df) if len(bar_df) else {}
            htf_setup = market_setup.evaluate(htf_df) if len(htf_df) else {}
            cycle = dec.get("cycle") or d.get("cycle") or ""
            final_sl = None
            try:
                final_sl, _, _ = rules.enforce(side, float(dec.get("entry")), float(dec.get("sl")),
                                               float(dec.get("tp1")), float(dec.get("tp2")))
            except Exception:
                final_sl = None
            ok, why = entry_filter.check(setup, side, action=act, entry=float(dec.get("entry") or 0) or None,
                                         close=close, htf_setup=htf_setup, htf_label=htf_label, cycle=cycle,
                                         sl=final_sl, symbol=str(d.get("symbol") or ""))
            row.update({"entry_ok": bool(ok), "entry_why": why if not ok else "",
                        "action": act, "side": side, "cycle": cycle,
                        "entry": dec.get("entry"), "bar_index": j})
            # 这个开仓单本身是否被挂单频率规则拦截（按实际历史里的位置）
            # 找到对应 step 在历史中的序位（用 bar_index+action+entry 匹配）
            matched = None
            for bs in blocked:
                if bs[0] == j and bs[1] == act and bs[2] == side:
                    matched = bs
            if matched:
                row.update({"pending_blocked": True, "pending_block_reason": matched[3]})
            else:
                row["pending_blocked"] = False
            row["pending_blocked_count"] = len(blocked)
        for s in steps:
            dec = s.get("decision") or {}
            ex = s.get("extra") or {}
            if dec.get("action") == "close" and ex.get("applied"):
                cj = s.get("bar_index")
                df_all = _df_from_rows(base_rows, with_i=True)
                hit, note, pr = _close_guard(df_all, cj, s)
                close_events.append({"file": f.name, "episode_id": d.get("episode_id"),
                                     "symbol": row["symbol"], "interval": interval,
                                     "R": d.get("result_R"), "profit_r": round(pr, 3),
                                     "blocked": hit, "note": note})
                if hit:
                    row.update({"close_blocked": True, "close_note": note, "close_profit_r": round(pr, 3)})
        rows.append(row)
        if not resolved:
            unfilled.append(row)
    C.set_timeframe("15m")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if rows:
        with out.open("w", encoding="utf-8-sig", newline="") as fh:
            wr = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            wr.writeheader()
            wr.writerows(rows)

    resolved = [r for r in rows if r["resolved"]]
    evaluated = [r for r in resolved if r["entry_ok"] is not None]
    print(f"live files={len(rows)} resolved={len(resolved)} evaluated_entry={len(evaluated)} "
          f"unresolved={len(unfilled)}")
    print("\n== 原始（全部已结算交易）==")
    print(_metrics(resolved))
    kept = [r for r in evaluated if r["entry_ok"]]
    dropped = [r for r in evaluated if not r["entry_ok"]]
    print("\n== 新入场过滤后保留 ==")
    print(_metrics(kept))
    print("== 被新入场过滤拦截 ==")
    print(_metrics(dropped))
    print(f"拦截 {len(dropped)} 笔，其中亏损 {sum(1 for r in dropped if (r['R'] or 0) < 0)} 笔，"
          f"盈利 {sum(1 for r in dropped if (r['R'] or 0) > 0)} 笔；"
          f"移除总R={sum((r['R'] or 0) for r in dropped):+.2f}")
    print("\n-- 拦截原因分布 --")
    reason_bucket = collections.Counter()
    for r in dropped:
        why = r["entry_why"]
        key = "大周期" if why.startswith("大周期") else ("追单" if "不追" in why else
              ("限价" if "限价" in why else ("震荡/窄区间" if ("震荡区间" in why or "窄区间" in why) else why[:24])))
        reason_bucket[key] += 1
    print(dict(reason_bucket))
    print("\n-- 被拦截的亏损单 Top --")
    for r in sorted(dropped, key=lambda x: x["R"] or 0)[:15]:
        print(f"  {r['episode_id']:14s} {r['symbol']:7s} {r['interval']:3s} R={r['R']:+.2f} "
              f"{r['action']:10s} {r['cycle']:6s} | {r['entry_why'][:70]}")
    print("\n-- 被误拦的盈利单 --")
    for r in sorted([x for x in dropped if (x["R"] or 0) > 0], key=lambda x: -(x["R"] or 0)):
        print(f"  {r['episode_id']:14s} {r['symbol']:7s} {r['interval']:3s} R={r['R']:+.2f} "
              f"{r['action']:10s} {r['cycle']:6s} | {r['entry_why'][:70]}")
    print("\n-- 分品种：原始 vs 保留 --")
    for sym in sorted({r["symbol"] for r in evaluated}):
        a = [r for r in resolved if r["symbol"] == sym]
        b = [r for r in kept if r["symbol"] == sym]
        print(f"  {sym:8s} 原始 n={len(a):2d} 总R={sum((r['R'] or 0) for r in a):+.2f}  "
              f"保留 n={len(b):2d} 总R={sum((r['R'] or 0) for r in b):+.2f}")
    # 挂单频率
    pblock = [r for r in evaluated if r["pending_blocked"]]
    print(f"\n== 挂单频率规则：实际成交的开仓单会被拦截 {len(pblock)} 笔；"
          f"被拦总R={sum((r['R'] or 0) for r in pblock):+.2f} ==")
    for r in pblock[:15]:
        print(f"  {r['episode_id']} {r['symbol']} {r['interval']} R={r['R']:+.2f} places={r['places']} "
              f"reason={r['pending_block_reason']}")
    print("\n== 主动平仓 close 新规则检查 ==")
    for e in close_events:
        print(f"  {e['episode_id']} {e['symbol']} {e['interval']} 最终R={e['R']} "
              f"平仓时浮盈R={e['profit_r']} blocked={e['blocked']} ({e['note']})")
    # 综合模拟：入场过滤拦截的视为 0R（不下单），统计保持的交易
    simR = sum((r["R"] or 0) for r in evaluated if r["entry_ok"])
    print(f"\n== 粗估：仅入场过滤生效（被拦截交易按 0R 计）总R={simR:+.2f} "
          f"vs 原始已结算总R={sum((r['R'] or 0) for r in resolved):+.2f} ==")
    simR2 = sum((r["R"] or 0) for r in evaluated if r["entry_ok"] and not r["pending_blocked"])
    print(f"== 粗估：入场过滤 + 挂单频率同时生效（被拦按 0R）总R={simR2:+.2f} ==")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
