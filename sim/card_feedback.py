"""经验卡使用反馈/自动进化：记录每局实际发出去的卡在该步带来的 ΔR，并回灌到发卡排序。

链路：AIDecider 记录 last_cards_used → engine 写入每步 extra.cards_used →
一局结束 record_episode 把「卡 id + 该步动作 ΔR/整局 R」写进 knowledge/cards/_feedback.jsonl →
card_bonus(card_id) 被 _card_rank 读取，让被用过且正向贡献的卡排在前面、负向的靠后。

只写独立的 _feedback.jsonl，不改原有卡片 JSON；失败不影响主流程。
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from pathlib import Path

from . import config as C

_lock = threading.RLock()
_cache: dict = {"mtime": None, "stats": {}}


def stats_file() -> Path:
    name = getattr(C, "CARD_FEEDBACK_FILE", "_feedback.jsonl")
    p = Path(name)
    return p if p.is_absolute() else C.CARDS_DIR / p


def _archive_dir() -> Path:
    return C.CARDS_DIR / "feedback_archive"


def record_episode(ep: dict) -> int:
    """记录一局里所有带 cards_used 的有效步骤，返回写入条数。"""
    steps = ep.get("steps") or []
    records = []
    ep_R = ep.get("result_R")
    for s in steps:
        if not isinstance(s, dict) or "event" in s:
            continue
        dec = s.get("decision") or {}
        ex = s.get("extra") or {}
        action = str(dec.get("action") or "")
        if action not in ("place_stop", "place_limit", "modify", "cancel"):
            continue
        if ex.get("applied") is False or ex.get("offline"):
            continue
        cards = ex.get("cards_used") or []
        if not isinstance(cards, (list, tuple)) or not cards:
            continue
        cf = ex.get("counterfactual") or {}
        delta = cf.get("delta_R")
        try:
            delta = float(delta) if delta is not None and math.isfinite(float(delta)) else None
        except (TypeError, ValueError):
            delta = None
        records.append({
            "episode": str(ep.get("episode_id") or ""),
            "bar_index": s.get("bar_index"),
            "action": action,
            "cards": [str(x) for x in cards],
            "delta_R": delta,
            "R": round(float(ep_R), 4) if ep_R is not None else None,
        })
    if not records:
        return 0
    path = stats_file()
    try:
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                for rec in records:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                fh.flush()
            _cache["mtime"] = None
    except OSError:
        return 0
    try:
        _rotate_if_needed()
    except Exception:
        pass
    return len(records)


def _load_stats() -> dict:
    path = stats_file()
    try:
        st = path.stat()
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    with _lock:
        if _cache.get("mtime") == key and _cache.get("stats") is not None:
            return _cache["stats"]
        stats: dict[str, dict] = {}
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return {}
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            cards = rec.get("cards")
            if isinstance(cards, str):       # 兼容早期误写成字符串的记录
                cards = [cards]
            if not isinstance(cards, (list, tuple)):
                continue
            delta = rec.get("delta_R")
            R = rec.get("R")
            for cid in cards:
                if not isinstance(cid, str) or not cid:
                    continue
                item = stats.setdefault(cid, {"used": 0, "delta_sum": 0.0, "delta_n": 0,
                                              "R_sum": 0.0, "R_n": 0})
                item["used"] += 1
                if isinstance(delta, (int, float)) and not isinstance(delta, bool) and math.isfinite(delta):
                    item["delta_sum"] += float(delta)
                    item["delta_n"] += 1
                if isinstance(R, (int, float)) and not isinstance(R, bool) and math.isfinite(R):
                    item["R_sum"] += float(R)
                    item["R_n"] += 1
        _cache["mtime"] = key
        _cache["stats"] = stats
        return stats


def _rotate_if_needed() -> None:
    """反馈文件过大时轮转归档（不删除），避免无限增长和读文件变慢。"""
    path = stats_file()
    try:
        size = path.stat().st_size
    except OSError:
        return
    limit = int(getattr(C, "CARD_FEEDBACK_MAX_BYTES", 0) or 0)
    if limit <= 0 or size <= limit:
        return
    keep_tail = int(getattr(C, "CARD_FEEDBACK_KEEP_TAIL", 2000) or 0)
    with _lock:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        if len(lines) <= keep_tail:
            return
        old_lines, tail = lines[:-keep_tail] if keep_tail > 0 else lines, (lines[-keep_tail:] if keep_tail > 0 else [])
        adir = _archive_dir()
        adir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
        target = adir / f"feedback_{stamp}_{int(time.time() * 1000) % 1000:03d}.jsonl"
        n = 1
        while target.exists():
            target = adir / f"feedback_{stamp}_{int(time.time() * 1000) % 1000:03d}_{n}.jsonl"
            n += 1
        with target.open("x", encoding="utf-8") as fh:
            fh.write("\n".join(old_lines) + "\n")
        tmp = path.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            if tail:
                fh.write("\n".join(tail) + "\n")
        os.replace(tmp, path)
        _cache["mtime"] = None


def recent_stats(window: int | None = None) -> dict[str, dict]:
    """按每张卡最近 window 条反馈聚合（平均 ΔR / 使用次数），用于自动淘汰判断。"""
    path = stats_file()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    raw_w = window if window is not None else getattr(C, "CARD_RETIRE_WINDOW", 12)
    try:
        n = int(raw_w)
    except (TypeError, ValueError):
        n = 12
    if n <= 0:
        return {}
    with _lock:
        per: dict[str, list] = {}
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            cards = rec.get("cards")
            if isinstance(cards, str):
                cards = [cards]
            if not isinstance(cards, (list, tuple)):
                continue
            delta = rec.get("delta_R")
            if not isinstance(delta, (int, float)) or isinstance(delta, bool) or not math.isfinite(delta):
                continue
            for cid in cards:
                if isinstance(cid, str) and cid:
                    per.setdefault(cid, []).append(float(delta))
    out = {}
    for cid, vals in per.items():
        tail = vals[-n:] if n > 0 else vals
        out[cid] = {"n": len(tail), "avg_delta_R": sum(tail) / len(tail) if tail else 0.0}
    return out


def retire_candidates() -> list[dict]:
    """低效卡候选：最近窗口平均 ΔR 明显为负且样本足够；只返回候选，由 cards.py 归档。"""
    if not bool(getattr(C, "CARD_EVOLVE_ENABLED", True)):
        return []
    try:
        min_n = int(getattr(C, "CARD_RETIRE_MIN_USES", 5))
    except (TypeError, ValueError):
        min_n = 5
    try:
        th = float(getattr(C, "CARD_RETIRE_AVG_DELTA_R", -0.3))
    except (TypeError, ValueError):
        th = -0.3
    if min_n <= 0:
        return []
    out = []
    for cid, st in recent_stats().items():
        if st["n"] >= min_n and st["avg_delta_R"] <= th:
            out.append({"card_id": cid, "n": st["n"], "avg_delta_R": round(st["avg_delta_R"], 4)})
    return out


def card_bonus(card_id: str) -> float:
    """基于历史被使用效果给卡打分：优先本步 ΔR 均值，其次整局 R 均值；未用过返回 0。"""
    try:
        stats = _load_stats()
    except Exception:
        return 0.0
    item = stats.get(str(card_id))
    if not item:
        return 0.0
    if item["delta_n"] > 0:
        avg = item["delta_sum"] / item["delta_n"]
    elif item["R_n"] > 0:
        avg = item["R_sum"] / item["R_n"]
    else:
        return 0.0
    # 样本少时向 0 收缩
    return round(avg * item["used"] / (item["used"] + 2.0), 6)


def summary() -> dict:
    """给页面/诊断用：发出去后正向 vs 负向卡数量。"""
    stats = _load_stats()
    pos = sum(1 for v in stats.values() if v["delta_n"] and v["delta_sum"] / v["delta_n"] > 0)
    neg = sum(1 for v in stats.values() if v["delta_n"] and v["delta_sum"] / v["delta_n"] < 0)
    return {"cards_tracked": len(stats), "positive": pos, "negative": neg}


def card_rows(limit: int = 50) -> list[dict]:
    """返回被使用过的卡的反馈明细（按使用次数/效果排序），用于页面展示。"""
    stats = _load_stats()
    rows = []
    for cid, v in stats.items():
        delta_n, R_n = int(v.get("delta_n") or 0), int(v.get("R_n") or 0)
        avg_delta = round(v["delta_sum"] / delta_n, 4) if delta_n else None
        avg_R = round(v["R_sum"] / R_n, 4) if R_n else None
        rows.append({
            "card_id": cid,
            "used": int(v.get("used") or 0),
            "delta_n": delta_n,
            "avg_delta_R": avg_delta,
            "avg_R": avg_R,
            "bonus": card_bonus(cid),
        })
    rows.sort(key=lambda r: (-(r["avg_delta_R"] if r["avg_delta_R"] is not None else -99),
                             -r["used"], r["card_id"]))
    return rows[:max(0, int(limit))]


def details(limit: int = 30) -> dict:
    """页面用：汇总 + 明细（附带卡片动作/周期/结果）。只查有反馈的卡，避免每次读全卡库。"""
    rows = card_rows(limit)
    if not rows:
        return {**summary(), "rows": []}
    want = {r["card_id"] for r in rows}
    meta = {}
    try:
        from . import cards as K
        for cycle in C.CYCLES:
            for c in K.load_cards(cycle):
                cid = str(c.get("card_id") or "")
                if cid in want and cid not in meta:
                    d = c.get("decision") or {}
                    res = c.get("result") or {}
                    meta[cid] = {"cycle": c.get("cycle", cycle),
                                 "action": d.get("action", ""), "side": d.get("side", ""),
                                 "outcome": res.get("outcome", ""), "R": res.get("R")}
    except Exception:
        meta = {}
    for r in rows:
        r.update(meta.get(r["card_id"], {}))
    return {**summary(), "rows": rows}


def reset_cache() -> None:
    with _lock:
        _cache["mtime"] = None
        _cache["stats"] = {}
