"""把 Self-Evolving_Trader 的交易记录打包导出，供整合分析。

数据来源：
  1) episodes_live/live_*.json          实盘模拟局（AI 决策账本，已结束）
  2) episodes_live/.active_m*.json.gz   正在持仓/进行中的局（检查点）
  3) MT5 真实账户成交历史（magic 770100~870099，仅本程序开的单）
  4) episodes/ep_*.json + experiments/  回测/实验局（meta 里带模型名）

输出目录：exports/SelfEvolvingTrader_trade_package_20261225/
运行：用带 MetaTrader5 的 python（pythoncore-3.14-64）执行本脚本。
"""
from __future__ import annotations

import ast
import collections
import csv
import datetime as dt
import glob
import gzip
import json
import os
import sys
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "exports" / "SelfEvolvingTrader_trade_package_20261225"
MODEL_LIVE = "deepseek-v4.1-flash-1214"
MODEL_NOTE = ("实盘归档 meta.model 只写 'ai' 不含真实模型名；按运行中服务 /api/config 与 "
              "web/.model_cfg.json（base=channel-api.modelsfair.com/v1）标注为 " + MODEL_LIVE)
BJ = dt.timezone(dt.timedelta(hours=8))


def parse_obj(x):
    if isinstance(x, str):
        s = x.strip()
        if not s or s == "None":
            return None
        try:
            return ast.literal_eval(s)
        except Exception:
            return None
    return x


def ts_str(t):
    if t in (None, ""):
        return ""
    try:
        t = int(float(t))
    except Exception:
        return ""
    u = dt.datetime.fromtimestamp(t, dt.timezone.utc)
    return u.strftime("%Y-%m-%d %H:%M:%S")


def ts_bj(t):
    if t in (None, ""):
        return ""
    try:
        t = int(float(t))
    except Exception:
        return ""
    return dt.datetime.fromtimestamp(t, BJ).strftime("%Y-%m-%d %H:%M:%S")


def fmt(v, nd=4):
    if v is None or v == "":
        return ""
    try:
        f = float(v)
    except Exception:
        return str(v)
    if f != f:  # nan
        return ""
    r = round(f, nd)
    if r == int(r):
        return str(int(r))
    return f"{r:.{nd}f}".rstrip("0").rstrip(".")


OUTCOME_CLASS = {
    "止盈": "tp",
    "止损": "sl",
    "超时平仓": "timeout",
    "小周期时间止损": "time_stop",
    "主动平仓": "ai_close",
    "反向平仓": "reverse",
    "券商平仓": "broker_close",
    "未成交超时": "no_fill",
    "多次换区间未触发": "no_fill",
}


def outcome_class(outcome: str, status: str) -> str:
    if status == "open":
        return "open"
    if outcome in OUTCOME_CLASS:
        return OUTCOME_CLASS[outcome]
    if "券商侧不存在" in (outcome or "") or "未能建立该持仓" in (outcome or ""):
        return "void"
    return outcome or ""


def extract_episode(d, checkpoint_state=None):
    """把一个 episode dict（文件或检查点里的 ep）拆成扁平字段 + 事件明细。"""
    steps = d.get("steps") or []
    meta = d.get("meta") or {}
    sym = d.get("symbol") or meta.get("symbol") or ""
    interval = meta.get("interval") or ""
    eid = d.get("episode_id", "")
    market_id = eid.split("_")[1] if eid.startswith("live_") and eid.count("_") >= 2 else ""
    labels = d.get("labels") or {}

    events = []
    order = None           # 最后一笔有效入场挂单决策
    fill = None
    last_pos = None
    pos_after_fill = []
    exits = []
    ai_close_reason = ""
    n_place = n_cancel = n_modify = n_mod_rej = n_reject = 0
    n_skip_bars = 0
    n_skip_events = 0
    cards = set()
    fill_idx = None

    for i, s in enumerate(steps):
        ev = s.get("event")
        ex = parse_obj(s.get("extra")) or {}
        dec = parse_obj(s.get("decision"))
        pos = parse_obj(s.get("position"))
        if isinstance(pos, dict):
            last_pos = pos
            if fill is not None:
                pos_after_fill.append(pos)
        if "cards_used" in ex and isinstance(ex.get("cards_used"), list):
            cards.update(ex["cards_used"])
        if ev:
            if ev == "skip":
                n_skip_bars += int(s.get("n") or 0)
                n_skip_events += 1
            if ev == "reject":
                n_reject += 1
            events.append({
                "kind": "event", "event": ev, "t": s.get("t"), "t_utc": ts_str(s.get("t")),
                "reason": s.get("reason", ""), "from_bar": s.get("from_bar"), "to_bar": s.get("to_bar"),
                "n": s.get("n"), "cycle": s.get("cycle"),
            })
        if not isinstance(dec, dict):
            continue
        act = dec.get("action")
        if act == "hold":
            continue
        applied = ex.get("applied")
        rec = {
            "kind": "decision", "bar_index": s.get("bar_index"), "t": s.get("t"),
            "t_utc": ts_str(s.get("t")), "action": act, "applied": applied,
            "side": dec.get("side", ""), "entry": dec.get("entry"), "sl": dec.get("sl"),
            "tp1": dec.get("tp1"), "tp2": dec.get("tp2"), "reason": dec.get("reason", ""),
        }
        for k in ("filled_at", "settled_at", "exit", "outcome", "half_closed", "intrabar",
                  "manual", "reverse_exit", "cards_used"):
            if k in ex:
                v = ex[k]
                rec[k] = v if k != "cards_used" else list(v or [])
        events.append(rec)
        if act in ("place_stop", "place_limit"):
            n_place += 1
            if applied is not False and fill is None:
                pend = parse_obj(s.get("pending")) or {}
                order = {
                    "action": act,
                    "kind": pend.get("kind") or ("stop" if act == "place_stop" else "limit"),
                    "side": dec.get("side") or pend.get("side"),
                    "entry": pend.get("entry") if pend.get("entry") is not None else dec.get("entry"),
                    "sl": pend.get("sl") if pend.get("sl") is not None else dec.get("sl"),
                    "tp1": pend.get("tp1") if pend.get("tp1") is not None else dec.get("tp1"),
                    "tp2": pend.get("tp2") if pend.get("tp2") is not None else dec.get("tp2"),
                    "reason": dec.get("reason", ""),
                    "t": s.get("t"), "bar_index": s.get("bar_index"),
                }
        elif act == "cancel":
            n_cancel += 1
        elif act == "modify":
            n_modify += 1
            if applied is False:
                n_mod_rej += 1
        elif act == "filled" and fill is None:
            fill_idx = i
            ft = ex.get("settled_at")
            if ft is None:
                ft = s.get("t")
            fill = {
                "t": int(float(ft)) if ft not in (None, "") else None,
                "price": ex.get("filled_at"),
                "bar_index": s.get("bar_index"),
                "intrabar": ex.get("intrabar"),
                "sim_settled_at_present": ex.get("settled_at") is not None,
            }
        elif act == "auto_exit":
            et = ex.get("settled_at")
            if et is None:
                et = s.get("t")
            exits.append({
                "t": int(float(et)) if et not in (None, "") else None,
                "bar_index": s.get("bar_index"),
                "price": ex.get("exit"),
                "outcome": ex.get("outcome"),
                "half_closed": ex.get("half_closed"),
                "intrabar": ex.get("intrabar"),
                "kind": "auto_exit",
            })
        elif act == "close":
            ai_close_reason = dec.get("reason", "") or ai_close_reason
            n_cancel += 0

    outcome = d.get("outcome") or ""
    result_r = d.get("result_R")
    active = checkpoint_state is not None
    if active or (result_r is None and not outcome):
        status = "open"
        outcome = "持仓中"
    elif result_r is not None:
        status = "closed"
    elif fill is not None:
        status = "void"
    else:
        status = "not_filled"

    side = None
    entry = sl0 = tp1_0 = tp2_0 = None
    order_kind = ""
    if order:
        side = order["side"]
        entry, sl0, tp1_0, tp2_0 = order["entry"], order["sl"], order["tp1"], order["tp2"]
        order_kind = order["kind"]
    if fill is not None and entry in (None, ""):
        entry = fill["price"]
    # 用成交后第一份快照补全 side/risk
    if pos_after_fill:
        p0 = pos_after_fill[0]
        side = side or p0.get("side")
        entry = p0.get("entry", entry)

    final_pos = None
    if active:
        final_pos = checkpoint_state
    elif last_pos is not None:
        final_pos = last_pos
    if final_pos is not None:
        side = side or final_pos.get("side")
        if entry in (None, ""):
            entry = final_pos.get("entry")

    def num(v):
        try:
            return float(v)
        except Exception:
            return None

    entry_f, sl0_f, tp1_f, tp2_f = num(entry), num(sl0), num(tp1_0), num(tp2_0)
    risk_price = None
    tp1_R = tp2_R = None
    if entry_f is not None and sl0_f is not None and entry_f != sl0_f:
        risk_price = abs(entry_f - sl0_f)
        sign = 1.0 if (side == "buy" or (side is None and tp1_f and tp1_f > entry_f)) else -1.0
        if side is None and tp1_f is not None and sl0_f is not None:
            sign = 1.0 if tp1_f > sl0_f else -1.0
        if tp1_f is not None:
            tp1_R = (tp1_f - entry_f) * sign / risk_price
        if tp2_f is not None:
            tp2_R = (tp2_f - entry_f) * sign / risk_price

    exit_rec = None
    if exits:
        exit_rec = exits[-1]          # 可能先有 AI close 的 auto_exit 再有券商平仓，取最后一条
    exit_t = exit_rec["t"] if exit_rec else None
    exit_price = exit_rec["price"] if exit_rec else None
    exit_bar = exit_rec["bar_index"] if exit_rec else None
    exit_outcome = exit_rec["outcome"] if exit_rec else ""

    half_closed = None
    realized_r = tp1_r_real = None
    tp1_time = tp1_settled = None
    sl_final = tp2_final = None
    initial_risk_pos = None
    if final_pos:
        half_closed = final_pos.get("half_closed")
        realized_r = num(final_pos.get("realized_R"))
        tp1_time = final_pos.get("tp1_t")
        tp1_settled = final_pos.get("tp1_settled_at")
        sl_final = final_pos.get("sl")
        tp2_final = final_pos.get("tp2")
        initial_risk_pos = num(final_pos.get("initial_risk"))

    fill_bar = None
    if fill is not None:
        fill_bar = fill.get("bar_index")
    try:
        held_bars = int(exit_bar) - int(fill_bar) if (exit_bar not in (None, "") and fill_bar not in (None, "")) else None
    except Exception:
        held_bars = None

    flat = {
        "episode_id": eid,
        "market_id": market_id,
        "status": status,
        "model": MODEL_LIVE,
        "model_source": "live_runtime_config",
        "symbol": sym,
        "interval": interval,
        "source": (meta.get("source") or "").replace("_live", "") or "mt5",
        "side": side or "",
        "order_kind": order_kind,
        "order_time": order["t"] if order else "",
        "order_time_utc": ts_str(order["t"]) if order else "",
        "order_time_bj": ts_bj(order["t"]) if order else "",
        "order_price": fmt(order["entry"]) if order else "",
        "entry_reason": order["reason"] if order else "",
        "fill_time": fill["t"] if fill else "",
        "fill_time_utc": ts_str(fill["t"]) if fill else "",
        "fill_time_bj": ts_bj(fill["t"]) if fill else "",
        "fill_price": fmt(fill["price"]) if fill else "",
        "fill_bar_index": fill_bar if fill_bar is not None else "",
        "sl_initial": fmt(sl0),
        "tp1_initial": fmt(tp1_0),
        "tp2_initial": fmt(tp2_0),
        "risk_price": fmt(risk_price, 6),
        "tp1_R": fmt(tp1_R, 3),
        "tp2_R": fmt(tp2_R, 3),
        "tp1_hit": ("" if half_closed is None else (1 if half_closed else 0)),
        "tp1_realized_R": fmt(realized_r, 4),
        "tp1_time_utc": ts_str(tp1_settled or tp1_time),
        "tp1_time_bj": ts_bj(tp1_settled or tp1_time),
        "sl_final": fmt(sl_final),
        "tp2_final": fmt(tp2_final),
        "exit_time": exit_t if exit_t is not None else "",
        "exit_time_utc": ts_str(exit_t),
        "exit_time_bj": ts_bj(exit_t),
        "exit_price": fmt(exit_price),
        "exit_bar_index": exit_bar if exit_bar is not None else "",
        "held_bars": held_bars if held_bars is not None else "",
        "exit_outcome": outcome,
        "exit_outcome_class": outcome_class(outcome, status),
        "exit_reason_ai": ai_close_reason,
        "result_R": fmt(result_r, 4),
        "gross_R": fmt(d.get("gross_R"), 4),
        "net_R": fmt(d.get("net_R"), 4),
        "cost_R": fmt(d.get("cost_R"), 4),
        "mfe_R": fmt(labels.get("mfe_R"), 3),
        "mae_R": fmt(labels.get("mae_R"), 3),
        "mfe_bar": "" if labels.get("mfe_bar") is None else labels.get("mfe_bar"),
        "hold_to_time_R": fmt(labels.get("hold_to_time_R"), 3),
        "tb_label": labels.get("tb_label") or "",
        "tb_bar": "" if labels.get("tb_bar") is None else labels.get("tb_bar"),
        "n_place_requests": n_place,
        "n_cancel_requests": n_cancel,
        "n_modify_requests": n_modify,
        "n_modify_applied": n_modify - n_mod_rej,
        "n_modify_rejected": n_mod_rej,
        "n_reject_events": n_reject,
        "n_skip_events": n_skip_events,
        "n_skip_bars": n_skip_bars,
        "ai_calls": meta.get("calls", ""),
        "prompt_tokens": meta.get("prompt_tokens", ""),
        "cache_hit": meta.get("cache_hit", ""),
        "cache_miss": meta.get("cache_miss", ""),
        "zone_plan_reason": d.get("zone_plan_reason", ""),
        "review": d.get("review", ""),
    }
    full = dict(flat)
    full["labels"] = labels
    full["cost_bps"] = d.get("cost_bps")
    full["start_index"] = d.get("start_index")
    full["real_time_start"] = d.get("real_time_start")
    full["real_time_start_utc"] = ts_str(d.get("real_time_start"))
    full["real_time_start_bj"] = ts_bj(d.get("real_time_start"))
    full["meta"] = {k: v for k, v in meta.items() if k not in ("chart",)}
    full["modifications"] = [
        {k: e.get(k) for k in ("bar_index", "t", "t_utc", "applied", "sl", "tp2", "reason")}
        for e in events if e.get("action") == "modify"
    ]
    full["exits"] = exits
    full["cards_used"] = sorted(cards)
    full["events"] = events
    return flat, full


def load_live():
    flats, fulls = [], []
    files = sorted(glob.glob(str(ROOT / "episodes_live" / "live_*.json")))
    for p in files:
        d = json.load(open(p, encoding="utf-8"))
        flat, full = extract_episode(d)
        flats.append(flat)
        fulls.append(full)
    # 检查点里活着的局（仅取当前经纪商有持仓对应的）
    active = []
    for p in sorted(glob.glob(str(ROOT / "episodes_live" / ".active_m*.json.gz"))):
        try:
            d = json.load(gzip.open(p, "rt", encoding="utf-8"))
        except Exception:
            continue
        st = d.get("state") or {}
        ep = d.get("ep")
        pos = st.get("position")
        if isinstance(pos, dict) and isinstance(ep, dict):
            ep2 = dict(ep)
            meta = dict(ep2.get("meta") or {})
            meta.update({
                "model": "ai", "source": "mt5_live", "symbol": (d.get("market") or ["", "", ""])[1],
                "interval": (d.get("market") or ["", "", ""])[2],
                "calls": (d.get("ai") or {}).get("usage", {}).get("calls", 0),
                "prompt_tokens": (d.get("ai") or {}).get("usage", {}).get("prompt", 0),
                "cache_hit": (d.get("ai") or {}).get("usage", {}).get("cache_hit", 0),
                "cache_miss": (d.get("ai") or {}).get("usage", {}).get("cache_miss", 0),
            })
            ep2["meta"] = meta
            ep2["symbol"] = meta["symbol"]
            active.append((Path(p).name, ep2, pos, st))
    return flats, fulls, active


def load_mt5():
    import MetaTrader5 as mt5
    mt5.initialize(r"E:\kvb\terminal64.exe")
    now = dt.datetime.now()
    deals = mt5.history_deals_get(dt.datetime(2026, 11, 1), dt.datetime(2027, 1, 1)) or []
    # 开仓 deal 的 magic 落在本程序区间 → 该 position_id 归本程序；
    # 平仓 deal 的 magic 可能为 0（例如在 MT5 终端里手工平仓），也要并进来，否则盈亏/平仓记录会漏。
    our_pids = {d.position_id for d in deals
                if 770100 <= int(d.magic or 0) <= 870099 and d.entry == 0}
    ours = [d for d in deals if d.position_id in our_pids]
    pos = collections.OrderedDict()
    for d in ours:
        pos.setdefault(d.position_id, []).append(d)
    positions = [p for p in (mt5.positions_get() or []) if 770100 <= int(p.magic or 0) <= 870099]
    orders = [o for o in (mt5.orders_get() or []) if 770100 <= int(o.magic or 0) <= 870099]
    info = mt5.account_info()
    return ours, pos, positions, orders, info


def _iv_from_comment(comment):
    c = f" {comment or ''} "
    for iv in ("1m", "5m", "15m", "30m", "1h", "4h"):
        if f" {iv} " in c:
            return iv
    return ""


def build_broker_records(ours, pos, positions):
    out = []
    open_ids = {int(p.ticket) for p in positions}
    for pid, ds in pos.items():
        ins = [d for d in ds if d.entry == 0]
        outs = [d for d in ds if d.entry != 0]
        if not ins:
            continue
        d0 = ins[0]
        iv = _iv_from_comment(d0.comment) or _iv_from_comment(next((x.comment for x in outs), ""))
        side = "buy" if d0.type == 0 else "sell"
        vol_in = sum(float(x.volume) for x in ins)
        vol_out = sum(float(x.volume) for x in outs)
        px_in = sum(float(x.price) * float(x.volume) for x in ins) / vol_in if vol_in else None
        px_out = sum(float(x.price) * float(x.volume) for x in outs) / vol_out if vol_out else None
        opent = min(int(x.time) for x in ins)
        closet = max(int(x.time) for x in outs) if outs else None
        profit = sum(float(x.profit) for x in ds)
        comm = sum(float(x.commission) for x in ds)
        swap = sum(float(x.swap) for x in ds)
        fee = sum(float(x.fee) for x in ds)
        rec = {
            "position_id": pid,
            "tickets": ",".join(str(x.ticket) for x in ds),
            "symbol": d0.symbol,
            "interval": iv,
            "direction": side,
            "magic": int(d0.magic),
            "volume_open": fmt(vol_in, 4),
            "volume_closed": fmt(vol_out, 4),
            "volume_still_open": fmt(max(0.0, vol_in - vol_out), 4),
            "open_time": opent,
            "open_time_utc": ts_str(opent),
            "open_time_bj": ts_bj(opent),
            "close_time": closet if closet is not None else "",
            "close_time_utc": ts_str(closet),
            "close_time_bj": ts_bj(closet),
            "open_price": fmt(px_in, 6),
            "close_price": fmt(px_out, 6),
            "profit": fmt(profit, 2),
            "commission": fmt(comm, 2),
            "swap": fmt(swap, 2),
            "fee": fmt(fee, 2),
            "net": fmt(round(profit + comm + swap + fee, 2), 2),
            "n_deals": len(ds),
            "open_comment": d0.comment,
            "close_comments": " | ".join(sorted({x.comment for x in outs if x.comment})),
            "close_reasons": " | ".join(sorted({str(x.reason) for x in outs})),
            "closed": int(pid) not in open_ids,
            "duration_sec": (closet - opent) if closet else "",
            "model": MODEL_LIVE,
            "model_source": "live_runtime_config",
            "_t": opent,
            "_px": px_in,
            "_ds": ds,
        }
        out.append(rec)
    # 当前浮动盈亏等
    pmap = {p.ticket: p for p in positions}
    for r in out:
        p = pmap.get(r["position_id"])
        if p is not None:
            r["floating_profit"] = fmt(p.profit, 2)
            r["current_sl"] = fmt(p.sl, 6)
            r["current_tp"] = fmt(p.tp, 6)
        else:
            r["floating_profit"] = ""
            r["current_sl"] = ""
            r["current_tp"] = ""
    return out


def match_episodes(flats, broker):
    """按 symbol + interval(magic) + 方向 + 时间/价格最近做一对一贪心匹配。"""
    pairs = []
    for ei, e in enumerate(flats):
        if e["fill_time"] in ("", None):
            continue
        try:
            eft = int(float(e["fill_time"]))
            epx = float(e["fill_price"])
        except Exception:
            continue
        for bi, b in enumerate(broker):
            if e["symbol"] != b["symbol"] or e["side"] != b["direction"]:
                continue
            if e["interval"] != b["interval"]:
                continue
            try:
                bt = int(b["_t"])
                bpx = float(b["_px"])
            except Exception:
                continue
            dts = abs(eft - bt)
            dp = abs(epx - bpx) / max(abs(bpx), 1e-9)
            if dts <= 1800 and dp <= 0.005:
                pairs.append((dts + dp * 20000, dts, dp, ei, bi))
    pairs.sort()
    emap, bmap = {}, {}
    for score, dts, dp, ei, bi in pairs:
        if ei in emap or bi in bmap:
            continue
        emap[ei] = (bi, dts, dp)
        bmap[bi] = (ei, dts, dp)
    return emap, bmap


def write_csv(path, rows, cols):
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in cols})


LIVE_COLS = [
    "episode_id", "market_id", "status", "model", "model_source", "symbol", "interval", "source",
    "side", "order_kind", "order_time_utc", "order_time_bj", "order_price", "entry_reason",
    "fill_time", "fill_time_utc", "fill_time_bj", "fill_price", "fill_bar_index",
    "sl_initial", "tp1_initial", "tp2_initial", "risk_price", "tp1_R", "tp2_R",
    "tp1_hit", "tp1_realized_R", "tp1_time_utc", "tp1_time_bj", "sl_final", "tp2_final",
    "exit_time", "exit_time_utc", "exit_time_bj", "exit_price", "exit_bar_index", "held_bars",
    "exit_outcome", "exit_outcome_class", "exit_reason_ai",
    "result_R", "gross_R", "net_R", "cost_R", "mfe_R", "mae_R", "mfe_bar", "hold_to_time_R",
    "tb_label", "tb_bar",
    "n_place_requests", "n_cancel_requests", "n_modify_requests", "n_modify_applied",
    "n_modify_rejected", "n_reject_events", "n_skip_events", "n_skip_bars",
    "ai_calls", "prompt_tokens", "cache_hit", "cache_miss", "zone_plan_reason", "review",
]

BROKER_COLS = [
    "position_id", "tickets", "symbol", "interval", "direction", "magic",
    "volume_open", "volume_closed", "volume_still_open",
    "open_time", "open_time_utc", "open_time_bj", "close_time", "close_time_utc", "close_time_bj",
    "open_price", "close_price", "profit", "commission", "swap", "fee", "net", "n_deals",
    "closed", "duration_sec", "floating_profit", "current_sl", "current_tp",
    "open_comment", "close_comments", "close_reasons",
    "matched_episode_id", "match_dt_sec", "match_price_dev_pct", "match_quality",
    "model", "model_source",
    "sim_result_R", "sim_outcome", "sim_side", "sim_entry", "sim_sl_initial", "sim_sl_final",
    "sim_tp1_initial", "sim_tp2_initial", "sim_tp1_hit", "sim_tp1_realized_R",
    "sim_mfe_R", "sim_mae_R", "sim_exit_price", "sim_exit_time_utc",
]

DEAL_COLS = [
    "ticket", "order", "position_id", "time", "time_utc", "time_bj", "symbol", "interval",
    "magic", "type", "entry", "volume", "price", "profit", "commission", "swap", "fee",
    "reason", "comment", "external_id", "matched_episode_id", "model",
]


def export_backtests():
    rows = []
    paths = [("episodes", "backtest_10_episodes", p) for p in sorted(glob.glob(str(ROOT / "episodes" / "ep_*.json")))]
    for p in sorted(glob.glob(str(ROOT / "experiments" / "results" / "**" / "ep_*.json"), recursive=True)):
        rel = Path(p).resolve().relative_to(ROOT / "experiments" / "results")
        run = rel.parts[0] if len(rel.parts) > 1 else "experiments"
        sub = "/".join(rel.parts[1:-1])
        rows.append(("experiments", run + ("/" + sub if sub else ""), p))
    rows = paths + rows
    out_rows, full = [], []
    for dataset, run, p in rows:
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        meta = d.get("meta") or {}
        flat, ff = extract_episode(d)   # 复用：没 symbol/interval 也没关系
        flat["dataset"] = dataset
        flat["run"] = run
        flat["model"] = meta.get("model") or ""
        flat["model_source"] = "episode_meta"
        flat["base"] = meta.get("base") or ""
        flat["real_time_readable"] = d.get("real_time_readable") or ""
        flat["cycle"] = d.get("cycle") or ""
        flat["completion_tokens"] = meta.get("completion_tokens", "")
        flat["min_tp1_atr"] = meta.get("min_tp1_atr", "")
        flat["entry_filter"] = meta.get("entry_filter", "")
        flat["cards_per_side"] = meta.get("cards_per_side", "")
        flat["train_only"] = meta.get("train_only", "")
        flat["seed"] = meta.get("seed", "")
        flat["source_file"] = str(Path(p).resolve().relative_to(ROOT)).replace("\\", "/")
        out_rows.append(flat)
        ff["dataset"] = dataset
        ff["run"] = run
        ff["model"] = flat["model"]
        ff["base"] = flat["base"]
        full.append(ff)
    return out_rows, full


BT_COLS = [
    "dataset", "run", "episode_id", "model", "model_source", "base", "source_file",
    "real_time_start", "real_time_start_utc", "real_time_readable", "cycle",
    "status", "side", "order_kind", "order_time_utc", "order_price", "entry_reason",
    "fill_time_utc", "fill_price", "sl_initial", "tp1_initial", "tp2_initial", "risk_price",
    "tp1_R", "tp2_R", "tp1_hit", "tp1_realized_R", "sl_final", "tp2_final",
    "exit_time_utc", "exit_price", "held_bars", "exit_outcome", "exit_outcome_class", "exit_reason_ai",
    "result_R", "gross_R", "net_R", "cost_R", "mfe_R", "mae_R", "mfe_bar", "hold_to_time_R",
    "tb_label", "tb_bar", "n_place_requests", "n_modify_applied", "n_modify_rejected",
    "ai_calls", "prompt_tokens", "completion_tokens", "cache_hit", "cache_miss",
    "min_tp1_atr", "entry_filter", "cards_per_side", "train_only", "seed", "zone_plan_reason",
]


def stats_r(rows):
    vals = [float(r["result_R"]) for r in rows if r.get("result_R") not in ("", None)]
    if not vals:
        return None
    wins = [v for v in vals if v > 0]
    losses = [v for v in vals if v < 0]
    flats = len(vals) - len(wins) - len(losses)
    gw = sum(wins)
    gl = sum(losses)
    return {
        "n": len(vals), "wins": len(wins), "losses": len(losses), "flat": flats,
        "win_rate": round(len(wins) / len(vals) * 100, 1) if vals else 0,
        "total_R": round(sum(vals), 3),
        "avg_R": round(sum(vals) / len(vals), 4),
        "avg_win": round(gw / len(wins), 3) if wins else None,
        "avg_loss": round(gl / len(losses), 3) if losses else None,
        "payoff": round((gw / len(wins)) / abs(gl / len(losses)), 3) if wins and losses else None,
        "profit_factor": round(gw / abs(gl), 3) if gl else None,
        "max_loss": round(min(vals), 3), "max_win": round(max(vals), 3),
    }


def fmt_stats(s):
    if not s:
        return "—"
    return (f"{s['n']} 笔 | 胜率 {s['win_rate']}% ({s['wins']}胜/{s['losses']}负/{s['flat']}平) | "
            f"总R {s['total_R']:+} | 均R {s['avg_R']:+} | 均盈 {s['avg_win']} / 均亏 {s['avg_loss']} | "
            f"盈亏比 {s['payoff']} | PF {s['profit_factor']} | 最差 {s['max_loss']} / 最好 {s['max_win']}")


def stats_money(rows):
    vals = [float(r["net"]) for r in rows if r.get("net") not in ("", None)]
    if not vals:
        return None
    wins = [v for v in vals if v > 0]
    losses = [v for v in vals if v < 0]
    gw = sum(wins); gl = sum(losses)
    return {
        "n": len(vals), "wins": len(wins), "losses": len(losses),
        "win_rate": round(len(wins) / len(vals) * 100, 1),
        "net": round(sum(vals), 2), "avg_win": round(gw / len(wins), 2) if wins else None,
        "avg_loss": round(gl / len(losses), 2) if losses else None,
        "payoff": round((gw / len(wins)) / abs(gl / len(losses)), 2) if wins and losses else None,
        "profit_factor": round(gw / abs(gl), 2) if gl else None,
        "best": round(max(vals), 2), "worst": round(min(vals), 2),
    }


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(BJ)
    flats, fulls, active = load_live()

    ours, pos, positions, orders, info = load_mt5()
    broker = build_broker_records(ours, pos, positions)

    # 活跃检查点对应的局：只保留能与经纪商当前持仓对上的（其余是旧实例遗留检查点）
    open_eps = []
    used_broker_open = set()
    for fname, ep2, pstate, st in active:
        sym = ep2.get("symbol"); iv = ep2["meta"].get("interval")
        pos_ = pstate
        side = pos_.get("side")
        entry = pos_.get("entry")
        cand = None
        for bi, b in enumerate(broker):
            if b["closed"] or bi in used_broker_open:
                continue
            if b["symbol"] == sym and b["interval"] == iv and b["direction"] == side:
                try:
                    if abs(float(b["_px"]) - float(entry)) / float(entry) < 0.005:
                        cand = bi; break
                except Exception:
                    continue
        if cand is not None:
            used_broker_open.add(cand)
            flat, full = extract_episode(ep2, checkpoint_state=pos_)
            flat["checkpoint_file"] = fname
            full["checkpoint_file"] = fname
            open_eps.append((flat, full, cand))
    # 如果经纪商有持仓但没找到对应活跃检查点，也保留检查点? 只记录有检查点的
    all_flats = flats + [x[0] for x in open_eps]
    all_fulls = fulls + [x[1] for x in open_eps]

    # 匹配：已结束局 + 活跃局（活跃局已经绑定 broker index，直接写入）
    emap, bmap = match_episodes(flats, broker)
    for flat, full, bi in open_eps:
        # 找它在 all 里的 index
        try:
            ei = all_flats.index(flat)
        except ValueError:
            continue
        bmap[bi] = (ei, 0, 0.0)

    for bi, b in enumerate(broker):
        if bi in bmap:
            ei, dts, dp = bmap[bi]
            e = all_flats[ei]
            b["matched_episode_id"] = e["episode_id"]
            b["match_dt_sec"] = dts
            b["match_price_dev_pct"] = round(dp * 100, 4)
            b["match_quality"] = "high" if (dts <= 120 and dp <= 0.002) else ("mid" if dts <= 600 else "low")
            for k_sim, k_src in (("sim_result_R", "result_R"), ("sim_outcome", "exit_outcome"),
                                 ("sim_side", "side"), ("sim_entry", "fill_price"),
                                 ("sim_sl_initial", "sl_initial"), ("sim_sl_final", "sl_final"),
                                 ("sim_tp1_initial", "tp1_initial"), ("sim_tp2_initial", "tp2_initial"),
                                 ("sim_tp1_hit", "tp1_hit"), ("sim_tp1_realized_R", "tp1_realized_R"),
                                 ("sim_mfe_R", "mfe_R"), ("sim_mae_R", "mae_R"),
                                 ("sim_exit_price", "exit_price"), ("sim_exit_time_utc", "exit_time_utc")):
                b[k_sim] = e.get(k_src, "")
        else:
            b["matched_episode_id"] = ""
            b["match_dt_sec"] = ""
            b["match_price_dev_pct"] = ""
            b["match_quality"] = "broker_only"
            for k in ("sim_result_R", "sim_outcome", "sim_side", "sim_entry", "sim_sl_initial",
                      "sim_sl_final", "sim_tp1_initial", "sim_tp2_initial", "sim_tp1_hit",
                      "sim_tp1_realized_R", "sim_mfe_R", "sim_mae_R", "sim_exit_price", "sim_exit_time_utc"):
                b[k] = ""

    # 反向：给 live rows 补 broker 信息
    for bi, b in enumerate(broker):
        if bi in bmap:
            ei = bmap[bi][0]
            all_flats[ei]["broker_position_id"] = b["position_id"]
            all_flats[ei]["broker_net"] = b["net"]
            all_flats[ei]["broker_open_price"] = b["open_price"]
            all_flats[ei]["broker_close_price"] = b["close_price"]
            all_fulls[ei]["broker_position_id"] = b["position_id"]
            all_fulls[ei]["broker_net"] = b["net"]
            all_fulls[ei]["broker_open_price"] = b["open_price"]
            all_fulls[ei]["broker_close_price"] = b["close_price"]
        else:
            pass
    for f in all_flats:
        f.setdefault("broker_position_id", "")
        f.setdefault("broker_net", "")
        f.setdefault("broker_open_price", "")
        f.setdefault("broker_close_price", "")

    # ---- 写文件 ----
    write_csv(OUT / "01_live_episodes_all.csv", all_flats, LIVE_COLS + ["broker_position_id", "broker_net", "broker_open_price", "broker_close_price", "checkpoint_file"])
    with open(OUT / "01_live_episodes_full.json", "w", encoding="utf-8") as f:
        json.dump(all_fulls, f, ensure_ascii=False, indent=1)

    write_csv(OUT / "02_mt5_positions.csv", broker, BROKER_COLS)
    # deals csv
    deal_rows = []
    b_by_pos = {b["position_id"]: b for b in broker}
    for d in sorted(ours, key=lambda x: (x.time, x.ticket)):
        b = b_by_pos.get(d.position_id)
        iv = b["interval"] if b else _iv_from_comment(d.comment)
        deal_rows.append({
            "ticket": d.ticket, "order": d.order, "position_id": d.position_id,
            "time": d.time, "time_utc": ts_str(d.time), "time_bj": ts_bj(d.time),
            "symbol": d.symbol, "interval": iv, "magic": d.magic,
            "type": "buy" if d.type == 0 else "sell",
            "entry": "in" if d.entry == 0 else "out",
            "volume": fmt(d.volume, 4), "price": fmt(d.price, 6),
            "profit": fmt(d.profit, 2), "commission": fmt(d.commission, 2),
            "swap": fmt(d.swap, 2), "fee": fmt(d.fee, 2), "reason": d.reason,
            "comment": d.comment, "external_id": getattr(d, "external_id", ""),
            "matched_episode_id": b["matched_episode_id"] if b else "", "model": MODEL_LIVE,
        })
    write_csv(OUT / "03_mt5_deals.csv", deal_rows, DEAL_COLS)

    # open & pending
    op_rows = []
    for p in positions:
        b = b_by_pos.get(p.ticket)
        op_rows.append({
            "kind": "position", "ticket": p.ticket, "symbol": p.symbol, "interval": b["interval"] if b else "",
            "direction": "buy" if p.type == 0 else "sell", "volume": fmt(p.volume, 4),
            "price_open": fmt(p.price_open, 6), "sl": fmt(p.sl, 6), "tp": fmt(p.tp, 6),
            "time": p.time, "time_utc": ts_str(p.time), "time_bj": ts_bj(p.time),
            "profit_floating": fmt(p.profit, 2), "comment": p.comment, "magic": p.magic,
            "matched_episode_id": b["matched_episode_id"] if b else "", "model": MODEL_LIVE,
            "model_source": "live_runtime_config",
        })
    for o in orders:
        op_rows.append({
            "kind": "pending_order", "ticket": o.ticket, "symbol": o.symbol,
            "interval": _iv_from_comment(o.comment), "direction": "buy" if o.type in (2, 4) else "sell",
            "volume": fmt(o.volume_current, 4), "price_open": fmt(o.price_open, 6),
            "sl": fmt(o.sl, 6), "tp": fmt(o.tp, 6), "time": o.time_setup,
            "time_utc": ts_str(o.time_setup), "time_bj": ts_bj(o.time_setup),
            "profit_floating": "", "comment": o.comment, "magic": o.magic,
            "matched_episode_id": "", "model": MODEL_LIVE, "model_source": "live_runtime_config",
        })
    write_csv(OUT / "04_mt5_open_and_pending.csv", op_rows, [
        "kind", "ticket", "symbol", "interval", "direction", "volume", "price_open", "sl", "tp",
        "time", "time_utc", "time_bj", "profit_floating", "comment", "magic",
        "matched_episode_id", "model", "model_source"])

    # account snapshot & config
    acct = {}
    if info is not None:
        for k in ("login", "server", "company", "currency", "balance", "equity", "margin", "margin_free",
                  "margin_level", "leverage", "profit", "trade_mode"):
            acct[k] = getattr(info, k, None)
    trade_cfg = {}
    try:
        trade_cfg = json.loads((ROOT / "web" / ".trade_cfg.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    model_cfg = {}
    try:
        mc = json.loads((ROOT / "web" / ".model_cfg.json").read_text(encoding="utf-8"))
        model_cfg = {"base": mc.get("base"), "model": mc.get("model"), "has_key": bool(mc.get("key"))}
    except Exception:
        pass
    snap = {
        "export_time_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "export_time_bj": now.strftime("%Y-%m-%d %H:%M:%S"),
        "account": acct, "trade_cfg": {k: v for k, v in (trade_cfg or {}).items() if k != "key"},
        "model_cfg": model_cfg,
        "model_attribution": MODEL_NOTE,
        "counts": {
            "live_episodes_ended_files": len(flats),
            "live_open_checkpoints": len(open_eps),
            "live_all": len(all_flats),
            "live_closed_settled": sum(1 for x in all_flats if x["status"] == "closed"),
            "live_void": sum(1 for x in all_flats if x["status"] == "void"),
            "live_not_filled": sum(1 for x in all_flats if x["status"] == "not_filled"),
            "live_open": sum(1 for x in all_flats if x["status"] == "open"),
            "mt5_positions_total": len(broker),
            "mt5_positions_closed": sum(1 for b in broker if b["closed"]),
            "mt5_positions_open": sum(1 for b in broker if not b["closed"]),
            "mt5_deals": len(ours),
            "mt5_pending_orders": len(orders),
            "matched_pairs": len(bmap),
            "broker_only": sum(1 for b in broker if b["matched_episode_id"] == ""),
        },
    }
    with open(OUT / "08_account_snapshot.json", "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, indent=2)

    # ---- 回测 ----
    bt_rows, bt_full = export_backtests()
    write_csv(OUT / "05_backtest_episodes.csv", bt_rows, BT_COLS)
    with open(OUT / "05_backtest_episodes_full.json", "w", encoding="utf-8") as f:
        json.dump(bt_full, f, ensure_ascii=False, indent=1)
    # summaries
    srows = []
    for sp in sorted(glob.glob(str(ROOT / "experiments" / "results" / "**" / "summary.json"), recursive=True)):
        try:
            j = json.load(open(sp, encoding="utf-8"))
        except Exception:
            continue
        rel = Path(sp).resolve().relative_to(ROOT / "experiments" / "results")
        m = j.get("metrics") or {}
        srows.append({
            "run": "/".join(rel.parts[:-1]), "scheme": j.get("scheme", ""), "title": j.get("title", ""),
            "desc": j.get("desc", ""), "seed": j.get("seed", ""), "n": j.get("n", m.get("episodes", "")),
            "episodes": m.get("episodes", ""), "resolved": m.get("resolved", ""), "wins": m.get("wins", ""),
            "losses": m.get("losses", ""), "win_rate": m.get("win_rate", ""), "total_R": m.get("total_R", ""),
            "mean_R": m.get("mean_R", ""), "avg_win": m.get("avg_win", ""), "avg_loss": m.get("avg_loss", ""),
            "payoff": m.get("payoff", ""), "profit_factor": m.get("profit_factor", ""),
            "best": m.get("best", ""), "worst": m.get("worst", ""),
            "avg_calls": m.get("avg_calls", ""),
            "outcomes": json.dumps(m.get("outcomes", {}), ensure_ascii=False),
        })
    write_csv(OUT / "06_backtest_run_summary.csv", srows, list(srows[0].keys()) if srows else [])

    # ---- 统计汇总 ----
    lines = []
    lines.append("# Self-Evolving_Trader 交易记录打包 — 汇总统计")
    lines.append("")
    lines.append(f"- 导出时间：{snap['export_time_bj']}（北京时间）/ {snap['export_time_utc']}（UTC）")
    lines.append(f"- 实盘模型：**{MODEL_LIVE}**（base: `{model_cfg.get('base', '')}`）")
    lines.append("- 说明：实盘归档 `meta.model` 只写 `ai`，不记录逐局模型名；模型标注来自运行中服务 `/api/config` 及 `web/.model_cfg.json`。回测局 `meta.model` 有逐局记录。")
    lines.append("")
    c = snap["counts"]
    lines.append("## 一、实盘模拟局（episodes_live + 活跃检查点）")
    lines.append("")
    lines.append(f"共 {c['live_all']} 局：已结算 {c['live_closed_settled']}，持仓中 {c['live_open']}，"
                 f"作废(券商无持仓/拒单) {c['live_void']}，未成交 {c['live_not_filled']}。")
    lines.append("")
    for label, sub in (
        ("全部已结算（按局账本 R）", [x for x in all_flats if x["status"] == "closed"]),
        ("已结算 · 按券商真实 net 可匹配的", None),
    ):
        if sub is not None:
            lines.append(f"- **{label}**：{fmt_stats(stats_r(sub))}")
    matched_closed = [x for x in all_flats if x["status"] == "closed" and x.get("broker_position_id")]
    lines.append(f"- **已结算且匹配到券商持仓的模拟局**：{fmt_stats(stats_r(matched_closed))}")
    # outcome breakdown
    oc = collections.Counter(x["exit_outcome"] for x in all_flats)
    lines.append("- 结果分类：" + "；".join(f"{k} {v}" for k, v in oc.most_common()))
    lines.append("")
    lines.append("按品种（已结算模拟局 R）：")
    lines.append("")
    for sym in sorted({x["symbol"] for x in all_flats if x["status"] == "closed"}):
        rows = [x for x in all_flats if x["status"] == "closed" and x["symbol"] == sym]
        lines.append(f"- {sym}：{fmt_stats(stats_r(rows))}")
    lines.append("")
    lines.append("按周期（已结算模拟局 R）：")
    lines.append("")
    for iv in ("5m", "15m", "30m", "1h"):
        rows = [x for x in all_flats if x["status"] == "closed" and x["interval"] == iv]
        if rows:
            lines.append(f"- {iv}：{fmt_stats(stats_r(rows))}")
    lines.append("")
    lines.append("按日期（北京时间，按成交日）：")
    lines.append("")
    byday = collections.defaultdict(list)
    for x in all_flats:
        if x["status"] == "closed" and x["fill_time_bj"]:
            byday[x["fill_time_bj"][:10]].append(x)
    for day in sorted(byday):
        lines.append(f"- {day}：{fmt_stats(stats_r(byday[day]))}")
    lines.append("")
    lines.append("## 二、MT5 真实账户成交（magic 770100~870099）")
    lines.append("")
    closed_b = [b for b in broker if b["closed"]]
    open_b = [b for b in broker if not b["closed"]]
    lines.append(f"共 {len(broker)} 个持仓（已平 {len(closed_b)}，持仓中 {len(open_b)}），逐笔成交 {len(ours)} 条 deal，挂单 {len(orders)} 张。")
    lines.append("")
    if acct:
        lines.append(f"- 账户：{acct.get('login')} / {acct.get('server')} / {acct.get('currency')}；"
                     f"余额 {acct.get('balance')}，净值 {acct.get('equity')}，浮盈 {acct.get('profit')}")
    sm = stats_money(closed_b)
    if sm:
        lines.append(f"- **已平仓净额口径**：{sm['n']} 笔 | 胜率 {sm['win_rate']}% ({sm['wins']}胜/{sm['losses']}负) | "
                     f"净 {sm['net']:+.2f} | 均盈 {sm['avg_win']} / 均亏 {sm['avg_loss']} | 盈亏比 {sm['payoff']} | "
                     f"PF {sm['profit_factor']} | 最好 {sm['best']} / 最差 {sm['worst']}")
    lines.append("")
    lines.append("按品种（真实净额，USC）：")
    lines.append("")
    for sym in sorted({b["symbol"] for b in closed_b}):
        rows = [b for b in closed_b if b["symbol"] == sym]
        s = stats_money(rows)
        lines.append(f"- {sym}：{s['n']} 笔，胜率 {s['win_rate']}%，净 {s['net']:+.2f}，盈亏比 {s['payoff']}")
    lines.append("")
    lines.append("按周期（真实净额，USC）：")
    lines.append("")
    for iv in ("5m", "15m", "30m", "1h", ""):
        rows = [b for b in closed_b if b["interval"] == iv]
        if rows:
            s = stats_money(rows)
            lines.append(f"- {iv or '未知'}：{s['n']} 笔，胜率 {s['win_rate']}%，净 {s['net']:+.2f}，盈亏比 {s['payoff']}")
    lines.append("")
    lines.append(f"- 模拟局与券商持仓一对一匹配：{c['matched_pairs']} 对；仅有券商成交、无对应归档模拟局：{c['broker_only']} 笔（多为早期重启/接管残留或未写入 episodes_live）。")
    lines.append("")
    lines.append("## 三、回测/实验局（episodes + experiments，meta 带模型名）")
    lines.append("")
    bymodel = collections.defaultdict(list)
    for r in bt_rows:
        bymodel[r["model"] or "未知"].append(r)
    for m, rows in bymodel.items():
        settled = [r for r in rows if r["status"] == "closed"]
        lines.append(f"- 模型 `{m}`：{len(rows)} 局（已结算 {len(settled)}）")
        lines.append(f"  - 已结算：{fmt_stats(stats_r(settled))}")
    lines.append("")
    lines.append("各实验 run 汇总见 `06_backtest_run_summary.csv`。")
    lines.append("")
    lines.append("## 四、文件清单")
    lines.append("")
    lines.append("| 文件 | 内容 |")
    lines.append("|---|---|")
    for fn, desc in (
        ("01_live_episodes_all.csv", "实盘模拟局全量扁平表（每局一行，含未成交/作废/持仓中）"),
        ("01_live_episodes_full.json", "同上，含完整入场/出场/移损理由、事件流、经验卡、labels"),
        ("02_mt5_positions.csv", "MT5 真实持仓表（按 position_id 归并，含匹配的模拟局与盈亏）"),
        ("03_mt5_deals.csv", "MT5 逐笔 deal 原始记录"),
        ("04_mt5_open_and_pending.csv", "当前持仓与挂单"),
        ("05_backtest_episodes.csv", "回测/实验局扁平表（含逐局模型名）"),
        ("05_backtest_episodes_full.json", "回测/实验局完整 JSON"),
        ("06_backtest_run_summary.csv", "各回测实验 summary.json 汇总"),
        ("08_account_snapshot.json", "导出时的账户/配置快照与计数"),
        ("README.md", "字段字典与口径说明"),
    ):
        lines.append(f"| {fn} | {desc} |")
    lines.append("")
    (OUT / "00_summary.md").write_text("\n".join(lines), encoding="utf-8")

    # zip
    zpath = ROOT / "exports" / "SelfEvolvingTrader_trade_package_20261225.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(OUT.iterdir()):
            if p.is_file():
                z.write(p, p.name)
    print("done", OUT, zpath)
    print(json.dumps(snap["counts"], ensure_ascii=False))


if __name__ == "__main__":
    main()
