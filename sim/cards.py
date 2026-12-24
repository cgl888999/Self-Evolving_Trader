"""经验卡：从完整记录抽卡、按周期存 jsonl、压缩、发卡。

设计（用户定）：
- 不复盘、无 lesson 字段：卡只记当时 AI 的想法(完整理由)、决策、程序算的结果。
- 不随机抽卡：在周期内按市场环境相似度排序，盈亏分别限额，无上下文保留原顺序。
- 压缩：各侧达到配置阈值时，让 AI 选择具有代表性的案例。
  被压掉的卡不删，移到 compressed_out/<周期>.jsonl 归档，供日后大复盘。
"""
from __future__ import annotations
import json
import math
import os
from copy import deepcopy
import threading
from pathlib import Path
import pandas as pd
from . import config as C
from . import market_setup, data as D, llm
from .card_features import features, similarity
from . import card_feedback
from .prompt import delta_cvd_series, fmt_price, fmt_price_signed, fmt_signed_vol, fmt_vol

_cards_lock = threading.RLock()


def _safe_cycle(cycle: str) -> str:
    """保险：周期名只允许五类之一，否则归到震荡区间。
    防止意外的路径分隔符建出嵌套目录。"""
    return cycle if cycle in C.CYCLES else "震荡区间"


def _card_file(cycle: str) -> Path:
    return C.CARDS_DIR / f"{_safe_cycle(cycle)}.jsonl"


def _archive_file(cycle: str) -> Path:
    return C.COMPRESSED_OUT_DIR / f"{_safe_cycle(cycle)}.jsonl"


def _bars_text(df: pd.DataFrame) -> str:
    """每根格式：开,高,低,收,ema20,量（有主动买量时附 净量,cvd，无未来函数）。"""
    out = []
    has_ema = "ema20" in df.columns
    has_vol = "tick_volume" in df.columns
    deltas, cvds = delta_cvd_series(df)
    has_flow = deltas is not None and cvds is not None
    for k, (_, r) in enumerate(df.iterrows()):
        row = (f"{fmt_price(r['open'])},{fmt_price(r['high'])},"
               f"{fmt_price(r['low'])},{fmt_price(r['close'])}")
        if has_ema:
            row += f",{fmt_price(r['ema20'])}" if pd.notna(r["ema20"]) else ",-"
        if has_vol:
            row += f",{fmt_vol(r['tick_volume'])}"
        if has_flow:
            row += f",{fmt_signed_vol(deltas[k])},{fmt_signed_vol(cvds[k])}"
        out.append(row)
    return ";".join(out)


# ---------- 关键结构（程序算，不用 AI，只用这段 K 线自己的数据，无未来函数）----------

def _pivots(h: list, l: list, thr: float, k: int = 3) -> list[tuple]:
    """摆动高低点。先找左右各 k 根内的极值，再按顺序去重：
    连续两个同类只留更极端的；和上一个摆动点相差不到 thr 的反向点丢掉。"""
    n = len(h)
    cand = []
    for i in range(k, n - k):
        if h[i] >= max(h[i - k:i + k + 1]):
            cand.append((i, "H", h[i]))
        if l[i] <= min(l[i - k:i + k + 1]):
            cand.append((i, "L", l[i]))
    kept: list[tuple] = []
    for i, t, p in cand:
        if not kept:
            kept.append((i, t, p))
            continue
        _, lt, lp = kept[-1]
        if t == lt:
            if (t == "H" and p > lp) or (t == "L" and p < lp):
                kept[-1] = (i, t, p)
        elif abs(p - lp) >= thr:
            kept.append((i, t, p))
    return kept


def structure_text(seg: pd.DataFrame, n_total: int) -> str:
    """把较早的一段 K 线压成几行"关键结构"。序号以整个窗口最新一根为 0（和提示词里一致）。
    n_total = 整个窗口的根数（原始 + 这段），用来算序号。"""
    if seg is None or len(seg) < 8:
        return ""
    lab = lambda t: t - (n_total - 1)           # 段内第 t 根 -> 相对序号（负数）
    h = seg["high"].astype(float).tolist()
    l = seg["low"].astype(float).tolist()
    c = seg["close"].astype(float).tolist()
    atr = 0.0
    if "atr" in seg.columns and seg["atr"].notna().any():
        atr = float(seg["atr"].dropna().iloc[-1])
    if not atr > 0:
        atr = sum(hh - ll for hh, ll in zip(h, l)) / len(h)
    if not atr > 0:
        return ""
    hi_i = max(range(len(h)), key=lambda i: h[i])
    lo_i = min(range(len(l)), key=lambda i: l[i])
    net = (c[-1] - c[0]) / atr
    line1 = (f"前{len(seg)}根: 高{fmt_price(h[hi_i])}({lab(hi_i)}) 低{fmt_price(l[lo_i])}({lab(lo_i)}) "
             f"净{'涨' if net >= 0 else '跌'}{abs(net):.1f}ATR")
    if "ema20" in seg.columns:
        e = seg["ema20"].astype(float)
        ok = e.notna()
        if ok.sum() >= 2:
            slope = (e[ok].iloc[-1] - e[ok].iloc[0]) / atr
            direction = "向上" if slope > 0.5 else "向下" if slope < -0.5 else "走平"
            above = int(((seg["close"].astype(float) > e) & ok).sum())
            line1 += f" ema20{direction} 收在均线上方{above}/{int(ok.sum())}根"
    lines = [line1]
    pv = _pivots(h, l, C.CARD_PIVOT_ATR * atr)[-C.CARD_PIVOT_MAX:]
    if pv:
        lines.append("摆动: " + " ".join(f"{lab(i)}{'高' if t == 'H' else '低'}{fmt_price(p)}" for i, t, p in pv))
    if "tick_volume" in seg.columns:
        v = seg["tick_volume"].astype(float).fillna(0).tolist()
        mean = sum(v) / len(v) if v else 0
        if mean > 0:
            spikes = sorted(((x / mean, i) for i, x in enumerate(v) if x / mean >= C.CARD_VOL_SPIKE),
                            reverse=True)[:C.CARD_VOL_MAX]
            spikes.sort(key=lambda z: z[1])
            txt = f"量: 均量{fmt_vol(mean)}"
            if spikes:
                txt += " 放量: " + " ".join(f"{lab(i)}({r:.1f}倍)" for r, i in spikes)
            lines.append(txt)
    return "\n".join(lines)


def _zone_text(step: dict, ep: dict, atr: float) -> tuple[dict, str]:
    """这一步当时的支撑阻力：价位 + 离这根收盘价几个 ATR。"""
    z = (step.get("extra") or {}).get("zone") or {}
    up = z.get("upper") or ep.get("upper")
    lo = z.get("lower") or ep.get("lower")
    if not up or not lo:
        return {}, ""
    close = float(step["bar"][3]) if step.get("bar") else None
    rel = lambda p: ("" if close is None or atr <= 0 else
                     f"(收盘{'上方' if p >= close else '下方'}{abs(p - close) / atr:.1f}ATR)")
    return ({"upper": up, "lower": lo},
            f"阻力 {fmt_price(up)}{rel(up)} 支撑 {fmt_price(lo)}{rel(lo)}")


def _after_text(steps: list, idx: int, j: int, ep: dict) -> str:
    """这个决策之后，这一局又发生了什么（只列动作，不列 hold）。"""
    items = []
    for s in steps[idx + 1:]:
        if "event" in s:
            if s["event"] == "rezone" and s.get("bar_index") is not None:
                items.append(f"第{s['bar_index'] - j}根换区间")
            continue
        d = s.get("decision") or {}
        a = d.get("action")
        k = s.get("bar_index", j) - j
        ex = s.get("extra") or {}
        if ex.get('applied') is False:
            continue
        if a in ("place_stop", "place_limit"):
            if ex.get("reverse_exit"):
                items.append(f"第{k}根挂反向平仓({'突破' if a == 'place_stop' else '限价'})@{fmt_price(d.get('entry'))}")
            else:
                items.append(f"第{k}根挂{'多' if d.get('side') == 'buy' else '空'}"
                             f"{'突破' if a == 'place_stop' else '限价'}单@{fmt_price(d.get('entry'))}")
        elif a == "cancel":
            items.append(f"第{k}根撤单")
        elif a == "modify":
            parts = [f"{nm}{fmt_price(d[key])}" for nm, key in (("止损", "sl"), ("tp1=", "tp1"), ("tp2=", "tp2")) if d.get(key)]
            items.append(f"第{k}根改单({' '.join(parts)})")
        elif a == "filled":
            items.append(f"第{k}根成交@{fmt_price(ex.get('filled_at'))}")
        elif a == "auto_exit":
            half = "(tp1已平半仓)" if ex.get("half_closed") else ""
            items.append(f"第{k}根{ex.get('outcome', '出场')}@{fmt_price(ex.get('exit'))}{half}")
    if len(items) > C.CARD_AFTER_MAX:
        keep_head = C.CARD_AFTER_MAX // 2
        items = items[:keep_head] + ["…"] + items[-(C.CARD_AFTER_MAX - keep_head):]
    text = " → ".join(items) if items else "之后没有新动作"
    lab = ep.get("labels") or {}
    if lab.get("mfe_R") is not None:
        text += f"（成交后最大浮盈{lab['mfe_R']}R 最大浮亏{lab.get('mae_R')}R）"
    return text


# ---------- 抽卡 ----------

def action_credit(card):
    """动作收益增量。未知与零分开，旧卡不从整局结果推断动作贡献。"""
    cf = card.get('counterfactual') or {}
    value = cf.get('delta_R')
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return round(value, 8)
    return None


def selection_score(card):
    score = action_credit(card)
    if score is not None or card.get('fmt', 2) >= 3:
        return score
    # V2 仅按整局结果补足案例数量，提示词明确标为未归因。
    return (card.get('result') or {}).get('R')


def _credit_label(card):
    score = action_credit(card)
    if score is None:
        return f"旧例·整局{card['result']['R']}R，动作贡献未知"
    return f"动作{'改善' if score > 0 else '恶化' if score < 0 else '中性'} ΔR={score:+g}"

def _rich_setup(win: pd.DataFrame, h1: pd.DataFrame | None = None) -> dict:
    """经验卡匹配用的完整客观特征：当前周期 + 大周期（H1）趋势/分数/区间宽度。"""
    out = market_setup.snapshot_features(win)
    if h1 is not None and len(h1):
        h = market_setup.snapshot_features(h1)
        for key in ("trend", "bull_count", "bear_count"):
            if key in h:
                out[f"htf_{key}"] = h[key]
    try:
        out["htf_label"] = C.HIGH_TF_LABEL
    except Exception:
        pass
    return out


def _limit_episode_cards(cards: list[dict]) -> list[dict]:
    """同一局内按动作类型限流，避免同局重复卡占满卡库：入场最多2张（不同 setup），
    modify 最多2张、cancel 最多1张；动作贡献绝对值更大的优先保留。"""
    entry_cap = int(getattr(C, "CARD_ENTRY_MAX_PER_EPISODE", 2) or 0)
    modify_cap = int(getattr(C, "CARD_MODIFY_MAX_PER_EPISODE", 2) or 0)
    cancel_cap = int(getattr(C, "CARD_CANCEL_MAX_PER_EPISODE", 1) or 0)

    def score(c):
        v = action_credit(c)
        return abs(v) if isinstance(v, (int, float)) else -1.0

    def sig(c):
        st = c.get("setup") or {}
        return (st.get("ema_dist_atr"), st.get("ema_slope_atr"), st.get("pos20"),
                st.get("ret3_atr"), st.get("trend"))

    kept = []
    entries = [c for c in cards if c["decision"]["action"] in ("place_stop", "place_limit")]
    modifies = [c for c in cards if c["decision"]["action"] == "modify"]
    cancels = [c for c in cards if c["decision"]["action"] == "cancel"]
    seen_sig = set()
    for c in sorted(entries, key=score, reverse=True):
        if len([x for x in kept if x["decision"]["action"] in ("place_stop", "place_limit")]) >= entry_cap:
            break
        if entry_cap <= 0:
            break
        sg = sig(c)
        if sg in seen_sig:
            continue
        seen_sig.add(sg)
        kept.append(c)
    for group, cap in ((modifies, modify_cap), (cancels, cancel_cap)):
        if cap <= 0:
            continue
        kept.extend(sorted(group, key=score, reverse=True)[:cap])
    # 保持原始时间顺序便于阅读
    order = {id(c): i for i, c in enumerate(cards)}
    kept.sort(key=lambda c: order.get(id(c), 0))
    return kept


def extract_cards_from_episode(ep_dict: dict, df: pd.DataFrame) -> list[dict]:
    """整局结果、决策后的行情和动作的反事实贡献分开保存。"""
    cards = []
    cycle = ep_dict.get("cycle", "震荡区间")
    result_R = ep_dict.get("result_R")
    outcome = ep_dict.get("outcome", "")
    steps = ep_dict["steps"]
    if not any((s.get('decision') or {}).get('action') in ('place_stop','place_limit','modify','cancel') for s in steps):
        return []
    end_index = max((s['bar_index'] for s in steps if s.get('bar_index') is not None), default=0)
    end_time = int(df.iloc[end_index]['time']) + C.BASE_TF_SEC
    end_time = max(end_time, max(((s.get('extra') or {}).get('reaction', {}).get('through', 0) for s in steps), default=0))
    result = {"outcome": outcome, "R": round(result_R, 4) if result_R is not None else None}
    for name in ('gross_R', 'cost_R', 'net_R'):
        if ep_dict.get(name) is not None:
            result[name] = round(ep_dict[name], 4)
    plan_reason = ep_dict.get("zone_plan_reason", "")
    zone_reason = plan_reason            # 随事件往后走：最近一次 开局/换区间 的理由
    raw_n, hist_n = C.CARD_RAW_BARS, C.CARD_HIST_BARS
    for idx, s in enumerate(steps):
        if "event" in s:
            if s["event"] in ("init_zone", "rezone") and s.get("reason"):
                zone_reason = s["reason"]
            continue
        if "decision" not in s:
            continue
        dec = s["decision"]
        act = dec["action"]
        if act not in ("place_stop", "place_limit", "modify", "cancel"):
            continue
        extra = s.get('extra') or {}
        if extra.get('applied') is False:
            continue
        credit = action_credit(extra)
        if credit is None and result_R is None:
            continue
        j = s["bar_index"]
        win = df.iloc[max(0, j - hist_n + 1):j + 1]
        # 周期强制归到五类之一；AI 自由发挥的名字退回这局的周期
        raw_cycle = dec.get("cycle") or ""
        step_cycle = raw_cycle if raw_cycle in C.CYCLES else cycle
        # 当时 AI 看到的 H1 大周期（只含已收盘的，无未来函数）
        m15_close = int(df.iloc[j]["time"]) + C.BASE_TF_SEC
        h1 = D.h1_closed_before(m15_close, hist_n)
        atr = float(df["atr"].iloc[j]) if "atr" in df.columns and pd.notna(df["atr"].iloc[j]) \
            else float(ep_dict.get("atr") or 0)
        zone, zone_txt = _zone_text(s, ep_dict, atr)
        card = {
            "card_id": f"{ep_dict['episode_id']}_b{j}",
            "cycle": step_cycle,
            "fmt": 4,
            "digits": C.PRICE_DIGITS,          # 原品种报价精度，发给别的品种时按它显示
            "reaction": deepcopy(extra.get('reaction')),
            "credit_R": credit,
            "market_context": deepcopy(dec.get('market_context') or {}),
            # 程序算的完整客观特征（趋势/EMA斜率/距均线/区间位置/区间宽度/大周期趋势），发卡时用于相似度匹配
            "setup": _rich_setup(win, h1),
            "flow_effect": dec.get('flow_effect') or '',
            "counterfactual": deepcopy(extra.get('counterfactual')),
            # 最近 raw_n 根原始数据 + 更早那几十根的"关键结构"（大小周期都一样）
            "bars": _bars_text(win.tail(raw_n)),
            "bars_struct": structure_text(win.iloc[:-raw_n], len(win)) if len(win) > raw_n else "",
            "h1_bars": _bars_text(h1.tail(raw_n)) if len(h1) else "",
            "h1_struct": structure_text(h1.iloc[:-raw_n], len(h1)) if len(h1) > raw_n else "",
            "zone": zone,                      # 当时的支撑阻力价位
            "zone_text": zone_txt,             # 带"离收盘几个ATR"的文字
            "zone_reason": zone_reason,        # 开局/换区间时 AI 判断支撑阻力的理由
            "reason": dec.get("reason", ""),   # 这一步决策的完整理由，不精简
            "decision": {"action": act, "side": dec.get("side", ""),
                         "entry": dec.get("entry", 0), "sl": dec.get("sl", 0),
                         "tp1": dec.get("tp1", 0), "tp2": dec.get("tp2", 0)},
            "after": _after_text(steps, idx, j, ep_dict),   # 这一局后面发生了什么
            "result": result.copy(),
            "meta": {"episode": ep_dict["episode_id"], "bar_index": j,
                     "decision_time": m15_close, "end_time": end_time,
                     "real_time_start": ep_dict.get("real_time_start", 0)},
        }
        if act == "modify":
            # modify 卡记下相对入场的变化，供 AI 判断这次调整是否合理
            card["decision"]["change"] = {
                "sl": dec.get("sl", 0), "tp1": dec.get("tp1", 0), "tp2": dec.get("tp2", 0),
            }
        cards.append(card)
    return _limit_episode_cards(cards)


def _load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def _write(path: Path, cards: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.jsonl.tmp')
    with tmp.open("w", encoding="utf-8") as fh:
        for c in cards:
            fh.write(json.dumps(c, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _append(path: Path, cards: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for c in cards:
            fh.write(json.dumps(c, ensure_ascii=False) + "\n")


def load_cards(cycle: str, *, directory: Path | None = None) -> list[dict]:
    path = _card_file(cycle) if directory is None else directory / f"{_safe_cycle(cycle)}.jsonl"
    return _load(path)


def save_cards(cards: list[dict]):
    """按周期追加写入，然后检查是否需要压缩。并发安全(加锁)。"""
    C.CARDS_DIR.mkdir(parents=True, exist_ok=True)
    by_cycle: dict[str, list] = {}
    for c in cards:
        by_cycle.setdefault(c["cycle"], []).append(c)
    with _cards_lock:
        for cycle, cs in by_cycle.items():
            # 崩溃可能发生在写卡之后、清理局存档之前。按动作 ID 幂等重试。
            existing = load_cards(cycle)
            seen = {c['card_id'] for c in existing}
            seen.update(c['card_id'] for c in _load(_archive_file(cycle)))
            added = []
            for card in cs:
                if card['card_id'] not in seen:
                    seen.add(card['card_id'])
                    added.append(card)
            if not added:
                continue
            _write(_card_file(cycle), existing + added)
            maybe_compress(cycle)
            try:
                evolve_cards(cycle)
            except Exception:
                pass




# ---------- 生产级自动进化：低效卡归档（不删除，可追溯/可回滚） ----------

def _evolve_log_file() -> Path:
    name = getattr(C, "CARD_EVOLVE_LOG", "_evolve_log.jsonl")
    p = Path(name)
    return p if p.is_absolute() else C.CARDS_DIR / p


def _log_evolve(rec: dict) -> None:
    path = _evolve_log_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def evolve_cards(cycle: str | None = None) -> dict:
    """按使用反馈自动归档低效卡：只归档到 compressed_out/<周期>.jsonl 和 evolve 日志，
    不物理删除；归档后的卡不参与发卡（load_cards 只读活动卡）。返回本轮归档统计。"""
    result = {"checked": 0, "retired": 0, "cycles": {}}
    if not bool(getattr(C, "CARD_EVOLVE_ENABLED", True)):
        return result
    try:
        cands = card_feedback.retire_candidates()
    except Exception:
        return result
    if not cands:
        return result
    by_id = {c["card_id"]: c for c in cands}
    cycles = [cycle] if cycle else list(C.CYCLES)
    with _cards_lock:
        for cyc in cycles:
            cards = load_cards(cyc)
            if not cards:
                continue
            doomed, kept = [], []
            for c in cards:
                cid = str(c.get("card_id") or "")
                info = by_id.get(cid)
                if info is None:
                    kept.append(c)
                else:
                    item = dict(c)
                    item["_retired"] = {"reason": "feedback_low_delta",
                                        "n": info["n"], "avg_delta_R": info["avg_delta_R"]}
                    doomed.append(item)
            if not doomed:
                continue
            _append(_archive_file(cyc), doomed)
            _write(_card_file(cyc), kept)
            _log_evolve({"event": "retire", "cycle": cyc,
                         "cards": [d["card_id"] for d in doomed],
                         "detail": [{k: d["_retired"][k] for k in ("n", "avg_delta_R")} for d in doomed]})
            result["cycles"][cyc] = len(doomed)
            result["retired"] += len(doomed)
            result["checked"] += len(cards)
    return result


# ---------- 压缩（思路 B：让 AI 选）----------

def _split_win_loss(cards: list[dict]):
    wins, losses, neutral = [], [], []
    for c in cards:
        score = selection_score(c)
        if score is not None and score > C.CARD_WIN_R:
            wins.append(c)
        elif score is not None and score < C.CARD_LOSS_R:
            losses.append(c)
        else:
            neutral.append(c)
    return wins, losses, neutral


def maybe_compress(cycle: str):
    """某侧(盈利/亏损)攒到 COMPRESS_TRIGGER 就压到 COMPRESS_KEEP。"""
    cards = load_cards(cycle)
    wins, losses, neutral = _split_win_loss(cards)
    changed = False
    if len(wins) >= C.COMPRESS_TRIGGER:
        wins = _compress_side(cycle, wins, "正向"); changed = True
    if len(losses) >= C.COMPRESS_TRIGGER:
        losses = _compress_side(cycle, losses, "负向"); changed = True
    keep_neutral = int(getattr(C, "NEUTRAL_CARD_KEEP", 120) or 0)
    if keep_neutral > 0 and len(neutral) > keep_neutral:
        # 中性卡不参与发卡，只保留最新的一部分，旧的归档（不删）
        neutral_sorted = sorted(neutral, key=lambda c: (c.get("meta") or {}).get("end_time", 0))
        old_neutral = neutral_sorted[:-keep_neutral]
        neutral = neutral_sorted[-keep_neutral:]
        _append(_archive_file(cycle), old_neutral)
        _log_evolve({"event": "neutral_archive", "cycle": cycle,
                     "count": len(old_neutral),
                     "cards": [c.get("card_id") for c in old_neutral]})
        changed = True
    if changed:
        _write(_card_file(cycle), wins + losses + neutral)


def _compress_side(cycle: str, side_cards: list[dict], side_name: str) -> list[dict]:
    """把一侧的卡压到 COMPRESS_KEEP 张。AI 选，失败则按 R 机械留。
    被压掉的卡归档到 compressed_out，并写压缩日志。"""
    keep_n = C.COMPRESS_KEEP
    keep_ids = _ask_ai_keep(side_cards, keep_n, side_name)
    if keep_ids is None:
        kept, dropped, how = _fallback_keep(side_cards, keep_n)
    else:
        kept = [c for c in side_cards if c["card_id"] in keep_ids]
        # 数量容错：不足则按 |R| 补齐，多了则截断，不再整单丢弃
        if len(kept) < keep_n:
            rest = sorted([c for c in side_cards if c["card_id"] not in keep_ids],
                          key=lambda c: abs(selection_score(c)), reverse=True)
            kept += rest[:keep_n - len(kept)]
            how = "ai+补齐"
        elif len(kept) > keep_n:
            kept = kept[:keep_n]
            how = "ai+截断"
        else:
            how = "ai"
        kept_ids = {c["card_id"] for c in kept}
        dropped = [c for c in side_cards if c["card_id"] not in kept_ids]
    # 归档被压掉的卡(不删)
    if dropped:
        _append(_archive_file(cycle), dropped)
    _log_compress(cycle, side_name, how, kept, dropped)
    return kept


def _ask_ai_keep(side_cards: list[dict], keep_n: int, side_name: str) -> list[str] | None:
    """让 AI 选 keep_n 张最有代表性、最不雷同的。返回 card_id 列表，失败返回 None。
    用序号(1..N)让 AI 选,输出短、不易被截断,再映射回 card_id。"""
    lines = []
    for n, c in enumerate(side_cards, 1):
        d = c["decision"]
        setup = c.get("setup") or {}
        env = ""
        if setup:
            env = ("  环境: " + " ".join(f"{k}={v}" for k, v in setup.items() if k in (
                "trend", "bull_count", "bear_count", "ema_dist_atr", "ema_slope_atr",
                "pos20", "ret3_atr", "htf_trend")) + "\n")
        lines.append(
            f"#{n} [{_action_bucket(c)}] {_credit_label(c)} 周期={c['cycle']}\n"
            f"{env}"
            f"  理由: {c['reason'][:120]}\n"
            f"  决策: {d['action']} {d['side']} 入场{fmt_price(d['entry'])} 止损{fmt_price(d['sl'])} "
            f"tp1={fmt_price(d['tp1'])} tp2={fmt_price(d['tp2'])}"
        )
    system = (f"下面是同一市场周期的 {len(side_cards)} 个{side_name}交易例子(编号 1 到 {len(side_cards)})。"
              f"请选出 {keep_n} 个最有代表性、互相最不雷同的保留："
              f"优先保留入场方式不同、行情环境(setup)不同、理由不同、结果大小不同的；"
              f"入场卡(entry)至少保留六成，不要全是 modify/cancel 或同一局的重复卡。\n"
              f'只输出 JSON: {{"keep": [选{keep_n}个编号数字], "reason": "为什么"}}')
    user = "\n\n".join(lines)
    try:
        txt, _ = llm.chat(system, user, max_tokens=4096, temperature=0.3)
        d = llm.extract_json(txt)
        nums = d.get("keep", [])
        ids = []
        for x in nums:
            try:
                idx = int(x) - 1
                if 0 <= idx < len(side_cards):
                    ids.append(side_cards[idx]["card_id"])
            except (TypeError, ValueError):
                pass
        ids = list(dict.fromkeys(ids))   # 去重保序
        return ids if ids else None
    except Exception:
        return None


def _fallback_keep(side_cards: list[dict], keep_n: int):
    """AI 失败时的兜底：按“动作类型多样性 + setup 覆盖度 + |ΔR|”综合保留。

    入场卡占大头（至少约 60% 名额，不同 setup 优先），modify/cancel 各留少量代表，
    避免压缩后全是同局重复的 modify 卡。"""
    if len(side_cards) <= keep_n:
        return list(side_cards), [], "fallback(全留)"

    def base_score(c):
        v = action_credit(c)
        val = abs(v) if isinstance(v, (int, float)) else abs(selection_score(c) or 0.0)
        return val

    def setup_sig(c):
        st = c.get("setup") or {}
        return (st.get("trend"), round(float(st.get("ema_dist_atr") or 0), 1),
                round(float(st.get("ema_slope_atr") or 0), 1))

    entries = sorted([c for c in side_cards if _action_bucket(c) == "entry"],
                     key=base_score, reverse=True)
    others = sorted([c for c in side_cards if _action_bucket(c) != "entry"],
                    key=base_score, reverse=True)
    entry_cap = max(0, int(round(keep_n * 0.6)))
    kept = []
    seen_sig = set()
    for c in entries:
        if len(kept) >= min(entry_cap, keep_n):
            break
        sg = setup_sig(c)
        # 同一 setup 最多 2 张，保证覆盖不同行情
        if sum(1 for x in kept if setup_sig(x) == sg) >= 2:
            continue
        seen_sig.add(sg)
        kept.append(c)
    field = 0
    for c in entries:
        if len(kept) >= keep_n or len(kept) >= entry_cap:
            break
        if c not in kept:
            kept.append(c)
            field += 1
    for c in others:
        if len(kept) >= keep_n:
            break
        kept.append(c)
    for c in entries:
        if len(kept) >= keep_n:
            break
        if c not in kept:
            kept.append(c)
    for c in side_cards:
        if len(kept) >= keep_n:
            break
        if c not in kept:
            kept.append(c)
    kept_ids = {id(c) for c in kept}
    dropped = [c for c in side_cards if id(c) not in kept_ids]
    return kept, dropped, "fallback(按动作/结构多样性)"


def _log_compress(cycle, side_name, how, kept, dropped):
    rec = {
        "cycle": cycle, "side": side_name, "how": how,
        "kept": [c["card_id"] for c in kept],
        "dropped": [c["card_id"] for c in dropped],
    }
    _append(C.COMPRESS_LOG, [rec])


# ---------- 发卡（不随机，发现有的）----------

_DAY = 86400


def _overlaps(card: dict, around_time: int | None) -> bool:
    if around_time is None or C.OVERLAP_EXCLUDE_DAYS <= 0:
        return False
    ct = card["meta"].get("real_time_start", 0)
    return abs(ct - around_time) <= C.OVERLAP_EXCLUDE_DAYS * _DAY


def _canon_symbol(sym) -> str:
    """品种名归一：BTCUSDT / BTCUSD / btcusd 视为同一个。"""
    text = str(sym or "").strip().upper().replace("_", "").replace("-", "")
    if not text:
        return ""
    return text.replace("USDT", "USD")


def card_symbol(c: dict) -> str:
    """这张卡属于哪个品种。

    早期回测卡没有 symbol 字段——那批卡全部产自 XAUUSD（价格 4000 一带）。
    以前这里不看 symbol，导致黄金的卡被发给 XAGUSD(42)、USDX(106) 这些市场，
    AI 拿着 4000 的价位当参照，算出来的挂单价直接错一个数量级。
    """
    past = c.get("market_context") or {}
    raw = past.get("symbol") or c.get("symbol") or ""
    return _canon_symbol(raw) or "XAUUSD"


def card_interval(c: dict) -> str:
    """这张卡属于哪个周期。

    早期回测卡的周期也是 15m（默认主周期），没有字段时按 15m 算，
    避免把 15m 时代的经验发到 5m/1h 会话里。
    """
    past = c.get("market_context") or {}
    return str(past.get("interval") or c.get("interval") or "15m")


def _action_bucket(card: dict) -> str:
    action = str((card.get("decision") or {}).get("action") or "")
    return "entry" if action in ("place_stop", "place_limit") else (
        "modify" if action == "modify" else "cancel")


def _trend_of(card: dict) -> str:
    st = card.get("setup") or {}
    return str(st.get("trend") or "unknown")


def _card_rank(card: dict, query: dict, prefer_action: str) -> tuple:
    """联合排序键：动作类型(有 prefer 时) -> 有归因(新卡) -> 相似度高 -> 模拟贡献 -> 历史使用效果。"""
    bucket = _action_bucket(card)
    action_rank = 0 if (prefer_action and bucket == prefer_action) else 1
    attributed = 0 if action_credit(card) is not None and card.get("fmt", 2) >= 3 else 1
    sim = similarity(query, features(_match_context(card))) if query else 0.0
    credit = action_credit(card)
    credit_abs = abs(credit) if isinstance(credit, (int, float)) else 0.0
    try:
        bonus = card_feedback.card_bonus(str(card.get("card_id") or "")) \
            if getattr(C, "CARD_EVOLVE_ENABLED", True) else 0.0
    except Exception:
        bonus = 0.0
    return (action_rank, attributed, -sim, -credit_abs, -bonus)


def _known_trend(card: dict) -> bool:
    return _trend_of(card) in ("bull", "bear")


def _choose_mix(side_cards: list[dict], limit: int, query: dict, prefer_action: str,
                episode_cap: int) -> list[dict]:
    """在一侧(赢/亏)里按动作类型配额均衡选卡：entry/modify/cancel 各有名额，
    同动作内按相似度+贡献排序，并尽量分散趋势方向(setup.trend)与来源局。"""
    if limit <= 0 or not side_cards:
        return []
    ranked = sorted(side_cards, key=lambda c: _card_rank(c, query, prefer_action))
    by_bucket = {
        "entry": [c for c in ranked if _action_bucket(c) == "entry"],
        "modify": [c for c in ranked if _action_bucket(c) == "modify"],
        "cancel": [c for c in ranked if _action_bucket(c) == "cancel"],
    }
    entry_ratio = float(getattr(C, "CARD_MIX_ENTRY_RATIO", 0.55) or 0.0)
    modify_ratio = float(getattr(C, "CARD_MIX_MODIFY_RATIO", 0.30) or 0.0)
    cancel_ratio = float(getattr(C, "CARD_MIX_CANCEL_RATIO", 0.15) or 0.0)
    if entry_ratio + modify_ratio + cancel_ratio <= 0:
        entry_ratio, modify_ratio, cancel_ratio = 0.55, 0.30, 0.15
    total = entry_ratio + modify_ratio + cancel_ratio
    entry_ratio, modify_ratio, cancel_ratio = entry_ratio / total, modify_ratio / total, cancel_ratio / total
    qu_entry = int(round(limit * entry_ratio))
    qu_modify = int(round(limit * modify_ratio))
    qu_cancel = max(0, limit - qu_entry - qu_modify)
    quota = {"entry": qu_entry, "modify": qu_modify, "cancel": qu_cancel}
    max_trend_share = float(getattr(C, "CARD_MAX_TREND_SHARE", 0.6) or 0.0)
    min_limit = int(getattr(C, "CARD_MIN_LIMIT_CARDS", 1) or 0)

    chosen: list[dict] = []
    used_ep: dict = {}
    trend_count: dict = {}

    def can_take(c: dict, bucket_total: int) -> bool:
        ep = (c.get('meta') or {}).get('episode') or c.get('card_id') or id(c)
        if episode_cap > 0 and used_ep.get(ep, 0) >= episode_cap:
            return False
        if max_trend_share > 0 and bucket_total >= 3 and _known_trend(c):
            tr = _trend_of(c)
            if trend_count.get(tr, 0) + 1 > max(1, int(bucket_total * max_trend_share)):
                return False
        return True

    def take(c: dict) -> None:
        chosen.append(c)
        ep = (c.get('meta') or {}).get('episode') or c.get('card_id') or id(c)
        used_ep[ep] = used_ep.get(ep, 0) + 1
        if _known_trend(c):
            tr = _trend_of(c)
            trend_count[tr] = trend_count.get(tr, 0) + 1

    got = {"entry": 0, "modify": 0, "cancel": 0}
    # 1) 入场配额：先保证 place_limit 至少 min_limit 张（若池里有），再按排名补 place_stop
    entry_pool = by_bucket["entry"]
    if quota["entry"] > 0 and min_limit > 0:
        limits = [c for c in entry_pool
                  if str((c.get("decision") or {}).get("action")) == "place_limit"]
        for c in limits:
            if got["entry"] >= min(quota["entry"], min_limit):
                break
            if c not in chosen and can_take(c, quota["entry"]):
                take(c)
                got["entry"] += 1
    for c in entry_pool:
        if got["entry"] >= quota["entry"]:
            break
        if c in chosen:
            continue
        if can_take(c, quota["entry"]):
            take(c)
            got["entry"] += 1

    # 2) modify / cancel 配额
    for bucket in ("modify", "cancel"):
        for c in by_bucket[bucket]:
            if got[bucket] >= quota[bucket]:
                break
            if c in chosen:
                continue
            if can_take(c, quota[bucket]):
                take(c)
                got[bucket] += 1

    # 3) 某动作池不足时，先按剩余配额从其它动作补（仍受配额约束），
    #    最后才不限动作按总排名补齐，尽量保持动作类型均衡。
    if len(chosen) < limit:
        for bucket in ("entry", "modify", "cancel"):
            for c in by_bucket[bucket]:
                if len(chosen) >= limit or got[bucket] >= quota[bucket]:
                    break
                if c in chosen:
                    continue
                ep = (c.get('meta') or {}).get('episode') or c.get('card_id') or id(c)
                if episode_cap > 0 and used_ep.get(ep, 0) >= episode_cap:
                    continue
                take(c)
                got[bucket] += 1
    if len(chosen) < limit:
        for c in ranked:
            if len(chosen) >= limit:
                break
            if c in chosen:
                continue
            ep = (c.get('meta') or {}).get('episode') or c.get('card_id') or id(c)
            if episode_cap > 0 and used_ep.get(ep, 0) >= episode_cap:
                continue
            take(c)
    out = chosen[:limit]
    # 输出顺序：当前状态对应的动作类型靠前（配额不变）；同动作里带明确趋势方向的新卡靠前
    out.sort(key=lambda c: (0 if _action_bucket(c) == (prefer_action or "") else 1,
                            0 if _known_trend(c) or _trend_of(c) == "none" else 1,
                            0 if action_credit(c) is not None and c.get("fmt", 2) >= 3 else 1))
    return out


def pick_cards(cycle: str, around_time: int | None = None, market_context: dict | None = None,
               *, prefer_action: str | None = None) -> list[dict]:
    """只用已结束的训练局。相似度不看结果；缺失字段不加分，旧卡可兜底。

    默认经验卡是“通用卡”：所有会话共用同一个卡池，选卡只看周期类别、环境
    相似度和动作归因/结果，不看品种、不看周期。会话自己的品种/周期只用于
    行情、持仓、挂单等实时上下文隔离。
    CARDS_CROSS_SYMBOL=False 时才退化成按品种+周期严格过滤。
    prefer_action 仅影响同配额内的排序，不改变各动作类型的配额（保持均衡）。
    """
    context = market_context or {}
    query = features(context)
    cross_symbol = bool(getattr(C, "CARDS_CROSS_SYMBOL", True))
    current_symbol = _canon_symbol(context.get('symbol'))
    pool = []
    with _cards_lock:
        cards = load_cards(cycle)
    for c in cards:
        meta = c.get('meta') or {}
        start = meta.get('real_time_start', 0)
        end = meta.get('end_time') or start
        if not D.is_train(start) or not D.is_train(end) or _overlaps(c, around_time):
            continue
        if around_time is not None and end >= around_time:
            continue
        if not cross_symbol:
            if context.get('interval') and card_interval(c) != context['interval']:
                continue
            if current_symbol and card_symbol(c) != current_symbol:
                continue
        pool.append(c)
    wins, losses, _ = _split_win_loss(pool)
    cap = int(getattr(C, "CARD_MAX_PER_EPISODE_IN_PROMPT", 2) or 0)
    side_n = int(C.CARDS_PER_SIDE)
    chosen = (_choose_mix(wins, side_n, query, prefer_action or "", cap)
              + _choose_mix(losses, side_n, query, prefer_action or "", cap))
    _picked_local.ids = [str(c.get("card_id", "")) for c in chosen]
    return chosen


# 线程内记录：多市场并行时每个 AI 线程各自 pick_cards / last_picked_ids，不能共用一个全局变量
_picked_local = threading.local()


def last_picked_ids() -> list[str]:
    """当前线程最近一次 pick_cards 发出去的卡片 id 列表（用于效果归因/自动进化）。"""
    return list(getattr(_picked_local, "ids", []) or [])


def _match_context(card: dict) -> dict:
    """经验卡用于相似度匹配的上下文：优先用保存的 setup，旧卡从最近 20 根 K 线反推。"""
    ctx = card.get('market_context')
    ctx = dict(ctx) if isinstance(ctx, dict) else {}
    if 'setup' not in ctx:
        setup = card.get('setup')
        if not isinstance(setup, dict) or not setup:
            setup = market_setup.features_from_bars_text(card.get('bars'))
        if setup:
            ctx['setup'] = setup
    return ctx


def _indent(s: str) -> str:
    return "\n".join("  " + x for x in s.splitlines())


def _card_ref_close(c: dict) -> float | None:
    """卡片最后一根 K 线的收盘价，用来判断它和当前品种是不是一个价位尺度。"""
    try:
        rows = (c.get("bars") or "").split(";")
        cols = rows[-1].split(",")
        value = float(cols[3])
        return value if value > 0 else None
    except (AttributeError, IndexError, ValueError):
        return None


def _clip_text(text, limit) -> str:
    text = str(text or "")
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        return text
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _tail_rows(raw: str, rows_n: int) -> str:
    """卡片里存的原始 K 线是分号分隔的，发卡时只保留最近 rows_n 根。"""
    rows = str(raw or "").split(";")
    if rows_n and rows_n > 0:
        rows = rows[-rows_n:]
    return ";".join(rows)


def _scale_note(chosen: list[dict], context: dict) -> str:
    """给通用经验卡加一句固定的价位尺度提示。

    通用卡默认来自不同品种/时期，绝对价位不能照搬。提示文本不依赖当前现价、
    不依赖当前品种精度，保证不同会话拿到的卡片块可以逐字相同、共用缓存前缀。
    """
    refs = [r for r in (_card_ref_close(c) for c in chosen) if r]
    if not refs:
        return ""
    if bool(getattr(C, "CARDS_CROSS_SYMBOL", True)):
        digits = chosen[0].get("digits")
        if not isinstance(digits, int):
            digits = 2
        sample = refs[0]
        return (f"[说明] 下面案例来自不同品种/时期，价位尺度可能不同"
                f"（案例价位约 {fmt_price(sample, digits)}，现价见当前 K 线）。\n"
                "请只看结构、形态和动作，**不要把案例里的具体价位当作当前品种的入场/止损/止盈**。")
    # 严格隔离模式保留原来的判断：同品种且价位接近时不提示。
    try:
        price = float(context.get("price") or 0)
    except (TypeError, ValueError):
        price = 0.0
    if price <= 0:
        return ""
    cur_sym = _canon_symbol(context.get("symbol"))
    cross_symbol = bool(cur_sym) and any(
        (symbol := card_symbol(c)) and symbol != cur_sym for c in chosen)
    scale_diff = not all(0.8 <= price / r <= 1.25 for r in refs)
    if not cross_symbol and not scale_diff:
        return ""
    sample = refs[0]
    return (f"[说明] 下面案例来自其它品种、价位尺度与当前不同"
            f"（案例价位约 {fmt_price(sample)}，现价见当前 K 线）。\n"
            "请只看结构、形态和动作，**不要把案例里的具体价位当作当前品种的入场/止损/止盈**。")


def pick_cards_text(cycle: str, around_time: int | None = None, market_context: dict | None = None,
                    *, prefer_action: str | None = None) -> str:
    chosen = pick_cards(cycle, around_time, market_context, prefer_action=prefer_action)
    if not chosen:
        return ""
    note = _scale_note(chosen, market_context or {})
    raw_h = "开,高,低,收,ema20,量"
    bars_n = int(getattr(C, "CARD_PROMPT_BARS", 0) or 0)
    h1_bars_n = int(getattr(C, "CARD_PROMPT_H1_BARS", 0) or 0)
    lines = []
    for i, c in enumerate(chosen, 1):
        d = c["decision"]
        res = c["result"]
        # 卡片可能来自别的周期，标签必须用卡片自己的周期，不能拿当前会话的周期套。
        card_base = card_interval(c)
        card_high = C.TF_PAIR.get(card_base, C.HIGH_TF_LABEL)
        digits = c.get("digits")
        if not isinstance(digits, int):
            digits = 2                    # 早期卡没有 digits：旧卡都是 XAUUSD 2 位
        parts = [f"[例{i} {_credit_label(c)} 周期={c['cycle']} 时框={card_base}]"]
        env = features(_match_context(c))
        if env:
            parts.append('当时环境: ' + ' '.join(f'{k}={round(v, 4) if isinstance(v, float) else v}' for k, v in env.items()))
        elif c.get('setup'):
            parts.append('当时结构: ' + ' '.join(f'{k}={v}' for k, v in c['setup'].items()))
        if c.get('flow_effect'):
            parts.append('订单流影响: ' + c['flow_effect'])
        cf = c.get('counterfactual') or {}
        if cf.get('delta_R') is not None:
            parts.append(f"动作相对不动的模拟净差={cf['delta_R']:.6g}R（之后均不干预，非整局收益）")
            if 'action_R' in cf and 'hold_R' in cf:
                parts.append(f"后续{cf.get('bars', '?')}根：执行{cf['action_R']:.5g}R，不动{cf['hold_R']:.5g}R")
            if 'timing_delta_R' in cf:
                parts.append(f"同价挂单推迟一根为{cf['delayed_R']:.5g}R，立即挂单相对延迟{cf['timing_delta_R']:+.5g}R")
            if cf.get('changes'):
                parts.append('本次调整（合计贡献）：' + '，'.join(
                    f'{k} {fmt_price(old, digits)}→{fmt_price(new, digits)}'
                    for k, (old, new) in cf['changes'].items()))
        reaction = c.get('reaction')
        if reaction:
            parts.append('下一根相对决策收盘价：' + '，'.join(
                f"{label}{fmt_price_signed(reaction.get(key), digits)}"
                for label, key in [('高','next_high_change'), ('低','next_low_change'), ('收','next_close_change')]
                if reaction.get(key) is not None))
        if c.get("zone_text"):
            parts.append(f"当时支撑阻力: {c['zone_text']}")
        if c.get("zone_reason"):
            parts.append(f"支撑阻力理由: {_clip_text(c['zone_reason'], C.CARD_PROMPT_REASON)}")
        for name, struct, raw, limit in (
                (f"{card_high}大周期", c.get("h1_struct", ""), c.get("h1_bars", ""), h1_bars_n or bars_n),
                (f"{card_base}", c.get("bars_struct", ""), c.get("bars", ""), bars_n)):
            if struct:
                parts.append(f"{name} 较早走势(只列关键结构):\n{_indent(struct)}")
            if raw:
                raw = _tail_rows(raw, limit)
                rows = raw.split(";")
                cols = len(rows[0].split(",")) if rows else 0
                hdr = "开,高,低,收,ema20,量,净量,cvd" if cols >= 8 else raw_h
                parts.append(f"{name} 最近{len(rows)}根({hdr}): {raw}")
        parts.append(f"当时的想法: {_clip_text(c['reason'], C.CARD_PROMPT_REASON)}")
        parts.append(f"当时决策: {d['action']} {d['side']} 入场{fmt_price(d['entry'], digits)} "
                     f"止损{fmt_price(d['sl'], digits)} "
                     f"tp1={fmt_price(d['tp1'], digits)} tp2={fmt_price(d['tp2'], digits)}")
        # "之后发生 + 浮盈浮亏" 是整局一个(三重障碍是局级标签)，同局多张卡会重复；
        # 只在开仓卡(place_stop/place_limit)上显示，modify/cancel 卡不重复。
        if c.get("after") and d.get("action") in ("place_stop", "place_limit"):
            parts.append(f"之后发生: {_clip_text(c['after'], C.CARD_PROMPT_AFTER)}")
        if d.get("action") == "modify" and d.get("change"):
            ch = d["change"]
            parts.append(f"本次调整目标: 止损{fmt_price(ch.get('sl', 0), digits)} "
                         f"tp1={fmt_price(ch.get('tp1', 0), digits)} tp2={fmt_price(ch.get('tp2', 0), digits)}")
        total = f"{res['R']}R" if res['R'] is not None else '无成交收益'
        parts.append(f"整局结果（不代表每步贡献）: {res['outcome']} {total}")
        lines.append("\n".join(parts))
    body = "\n\n".join(lines)
    return f"{note}\n\n{body}" if note else body


def make_provider():
    """兼容原有双参数调用，第三参数为当前市场环境（可带 prefer_action）。"""
    def provider(cycle, around_time=None, market_context=None, **kw):
        prefer = kw.get("prefer_action")
        if prefer is None and isinstance(market_context, dict):
            prefer = market_context.get("prefer_action")
        return pick_cards_text(cycle, around_time, market_context, prefer_action=prefer)
    return provider
