"""实盘战绩统计：只统计**本程序开的单**。

识别方式：MT5 成交记录的 `magic` 落在本程序的区间（`magic_for()` 生成范围），
用户手工单和其它 EA 的 magic 不会混进来。

两个坑：
1. `history_deals_get()` 的时间窗口要按**服务器时间**传。券商服务器时区和本机不同时，
   直接用本机 now 会把最近几小时的成交排除在窗口外（时间戳比 now 还"晚"）。
2. 一笔仓位会拆成多条 deal（开仓/平仓/部分平），必须按 `position_id` 归并，
   再把 profit + commission + swap + fee 加总才是这一笔的真实盈亏。
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import threading
import time

from . import mt5_feed

log = logging.getLogger(__name__)

MAGIC_MIN = 770100
MAGIC_MAX = 870099

_CACHE_TTL = 20.0
_cache: dict[tuple, tuple[float, dict]] = {}
_cache_lock = threading.Lock()
_INTERVAL_RE = re.compile(r"\b(\d+m|\d+h)\b")


def is_our_magic(magic) -> bool:
    try:
        return MAGIC_MIN <= int(magic) <= MAGIC_MAX
    except (TypeError, ValueError):
        return False


_PAD = dt.timedelta(hours=14)   # 任何券商时区都在 ±14h 内，窗口两头各放宽，避免"最近几笔查不到"


def _history_window(days: int):
    """history_deals_get 的时间窗口。

    它按**服务器时间**解释入参，而本机时钟可能是另一个时区；窗口两头各放宽 14 小时，
    就不用依赖"当前服务器时差"这种运行时状态（进程刚起时它还可能是 0）。
    """
    now = dt.datetime.now()
    return now - dt.timedelta(days=max(1, int(days))) - _PAD, now + _PAD


def _deal_fields(deal):
    """MT5 返回的是 namedtuple，统一按属性取，取不到给默认值。"""
    def g(name, default=None):
        try:
            return getattr(deal, name)
        except Exception:
            return default
    return g


def _collect(days: int) -> list[dict]:
    from . import mt5_trade
    mt5 = mt5_trade.terminal()
    start, end = _history_window(days)
    deals = mt5.history_deals_get(start, end) or []
    positions: dict[int, dict] = {}
    for d in deals:
        g = _deal_fields(d)
        magic = g("magic", 0) or 0
        if not is_our_magic(magic):
            continue
        pid = g("position_id", 0) or g("order", 0)
        if not pid:
            continue
        entry_kind = g("entry", -1)
        rec = positions.setdefault(pid, {
            "position_id": pid, "symbol": g("symbol", ""), "magic": int(magic),
            "open_time": None, "close_time": None, "volume": 0.0,
            "profit": 0.0, "cost": 0.0, "interval": "", "closed": False,
        })
        rec["profit"] += float(g("profit", 0.0) or 0.0)
        rec["cost"] += float(g("commission", 0.0) or 0.0) + float(g("swap", 0.0) or 0.0) \
            + float(g("fee", 0.0) or 0.0)
        t = int(g("time", 0) or 0)
        if entry_kind == 0:                      # DEAL_ENTRY_IN
            rec["open_time"] = t if rec["open_time"] is None else min(rec["open_time"], t)
            rec["volume"] += float(g("volume", 0.0) or 0.0)
            if not rec["interval"]:
                found = _INTERVAL_RE.search(str(g("comment", "") or ""))
                rec["interval"] = found.group(1) if found else ""
        else:                                    # 平仓 / 反向平仓
            rec["close_time"] = t if rec["close_time"] is None else max(rec["close_time"], t)
            rec["closed"] = True
    out = []
    for rec in positions.values():
        rec["net"] = round(rec["profit"] + rec["cost"], 2)
        if rec["open_time"] and rec["close_time"]:
            rec["duration"] = max(0, rec["close_time"] - rec["open_time"])
        else:
            rec["duration"] = None
        out.append(rec)
    return out


def _bucket(rows: list[dict], key: str) -> list[dict]:
    grouped: dict[str, dict] = {}
    for r in rows:
        name = r.get(key) or "未知"
        item = grouped.setdefault(name, {"name": name, "trades": 0, "wins": 0, "losses": 0, "net": 0.0})
        item["trades"] += 1
        item["net"] = round(item["net"] + r["net"], 2)
        if r["net"] > 0:
            item["wins"] += 1
        elif r["net"] < 0:
            item["losses"] += 1
    for item in grouped.values():
        item["win_rate"] = round(item["wins"] / item["trades"], 4) if item["trades"] else 0.0
    return sorted(grouped.values(), key=lambda x: (-x["trades"], x["name"]))


def summary(days: int = 90, *, force: bool = False) -> dict:
    """胜率 / 盈亏比 / 盈利因子等。只含已平仓的本程序交易。"""
    days = max(1, min(3650, int(days or 90)))
    now = time.time()
    with _cache_lock:
        cached = _cache.get(days)
        if cached and not force and now - cached[0] < _CACHE_TTL:
            return cached[1]
    try:
        rows = [r for r in _collect(days) if r["closed"]]
    except Exception as exc:                    # 终端没连上别让页面崩
        log.warning("读取成交历史失败：%s", exc)
        data = {"ok": False, "error": str(exc), "days": days, "trades": 0,
                "wins": 0, "losses": 0, "flat": 0, "win_rate": 0.0,
                "avg_win": 0.0, "avg_loss": 0.0, "payoff": 0.0, "profit_factor": 0.0,
                "net": 0.0, "best": 0.0, "worst": 0.0, "avg_duration": None,
                "by_symbol": [], "by_interval": [], "updated_at": int(now)}
        with _cache_lock:
            _cache[days] = (now, data)
        return data

    wins = [r for r in rows if r["net"] > 0]
    losses = [r for r in rows if r["net"] < 0]
    flat = len(rows) - len(wins) - len(losses)
    gross_win = sum(r["net"] for r in wins)
    gross_loss = sum(r["net"] for r in losses)
    avg_win = gross_win / len(wins) if wins else 0.0
    avg_loss = gross_loss / len(losses) if losses else 0.0      # 负数
    durations = [r["duration"] for r in rows if r["duration"]]
    data = {
        "ok": True,
        "days": days,
        "trades": len(rows),
        "wins": len(wins),
        "losses": len(losses),
        "flat": flat,
        "win_rate": round(len(wins) / len(rows), 4) if rows else 0.0,
        # 盈亏比：平均盈利 ÷ 平均亏损（绝对值）。没有亏损单时给 None，页面显示「—」
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "payoff": round(avg_win / abs(avg_loss), 2) if avg_loss else None,
        # 盈利因子：总盈利 ÷ 总亏损
        "profit_factor": round(gross_win / abs(gross_loss), 2) if gross_loss else None,
        "net": round(sum(r["net"] for r in rows), 2),
        "best": round(max((r["net"] for r in rows), default=0.0), 2),
        "worst": round(min((r["net"] for r in rows), default=0.0), 2),
        "avg_duration": int(sum(durations) / len(durations)) if durations else None,
        "by_symbol": _bucket(rows, "symbol"),
        "by_interval": _bucket(rows, "interval"),
        "updated_at": int(now),
    }
    with _cache_lock:
        _cache[days] = (now, data)
    return data
