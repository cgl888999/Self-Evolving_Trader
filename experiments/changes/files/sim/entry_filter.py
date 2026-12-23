"""硬性入场过滤：趋势条件 + EMA20 斜率/距离，只放行顺势且已经拉开均线的入场。

阈值来自实盘 80 笔带标签交易的统计 + 黄金 15m 多方案回测（S4_loose_entry 综合第一）：
- 趋势条件本方不足 3/6：胜率明显偏低；
- EMA20 在交易方向上斜率不够（走平/反向）：TP1 命中率偏低；
- 收盘贴着 EMA20（顺势侧距离 <0.3 ATR）：缠绕区最容易被打；
- 突破单入场价距收盘不足 0.3 ATR：贴脸假突破。
数据不足（比如单元测试的小 DataFrame、经验卡只有 20 根 K 线）时不拦截。
"""
from __future__ import annotations

from . import config as C


def check(setup: dict | None, side: str, *, action: str = "",
          entry: float | None = None, close: float | None = None) -> tuple[bool, str]:
    """返回 (通过, 拒绝原因)。setup 来自 market_setup.evaluate()。

    action/entry/close 用于校验突破单的入场价不要贴着现价（贴脸假突破）。
    """
    if not getattr(C, "ENTRY_FILTER_ENABLED", True):
        return True, ""
    if str(action or "").strip().lower() == "place_limit" and not getattr(C, "ENTRY_ALLOW_LIMIT", True):
        return False, "当前规则只允许突破单 place_stop，限价单 place_limit 已禁用"
    side = str(side or "").strip().lower()
    if side not in ("buy", "sell") or not setup:
        return True, ""
    sgn = 1 if side == "buy" else -1

    score = setup.get("bull_count") if side == "buy" else setup.get("bear_count")
    if score is not None:
        need = int(getattr(C, "ENTRY_TREND_MIN_SCORE", 3) or 3)
        if int(score) < need:
            return False, f"趋势条件本方 {int(score)}/6，要求≥{need}"

    slope = setup.get("ema_slope_atr")
    min_slope = float(getattr(C, "ENTRY_MIN_EMA_SLOPE_ATR", 0.3) or 0.0)
    if slope is not None and min_slope > 0 and sgn * float(slope) < min_slope - 1e-9:
        return False, f"EMA20 顺势斜率 {sgn * float(slope):+.2f} ATR < {min_slope:g}"

    dist = setup.get("ema_dist_atr")
    min_dist = float(getattr(C, "ENTRY_MIN_EMA_DIST_ATR", 0.3) or 0.0)
    if dist is not None and min_dist > 0 and sgn * float(dist) < min_dist - 1e-9:
        return False, f"距 EMA20 {sgn * float(dist):+.2f} ATR < {min_dist:g}（贴着均线/另一侧）"

    if str(action or "").lower() == "place_stop" and entry is not None and close is not None:
        atr = setup.get("atr")
        min_entry = float(getattr(C, "ENTRY_STOP_MIN_DIST_ATR", 0.3) or 0.0)
        if atr and min_entry > 0:
            gap_atr = sgn * (float(entry) - float(close)) / float(atr)
            if gap_atr < min_entry - 1e-9:
                return False, (f"突破单入场价距现价仅 {gap_atr:+.2f} ATR < {min_entry:g}"
                               f"（贴脸假突破，等突破更远/回踩确认）")
    return True, ""
