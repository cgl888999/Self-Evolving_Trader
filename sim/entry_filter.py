"""硬性入场过滤：趋势条件 + EMA20 斜率/距离 + 大周期确认 + 追单/限价/震荡区间保护。

阈值来自实盘 80 笔带标签交易的统计 + 黄金 15m 多方案回测（S4_loose_entry 综合第一）
以及按新规则对历史交易的复盘：
- 趋势条件本方不足 3/6：胜率明显偏低；
- EMA20 在交易方向上斜率不够（走平/反向）：TP1 命中率偏低；
- 收盘贴着 EMA20（顺势侧距离 <0.3 ATR）：缠绕区最容易被打；
- 突破单入场价距收盘不足 0.3 ATR：贴脸假突破；
- 大周期（主周期的上一级周期，动态取 C.HIGH_TF_LABEL）六条件本方不足 3/6：小周期假信号居多；
- 最近 3 根已沿交易方向走 >=2 ATR：追在急涨/急跌末端，禁止追单；
- 限价单在 |距 EMA20|>=2 ATR 时挂反向限价：急跌/急涨后接飞刀；
- 震荡区间内突破单距离收紧到 0.5 ATR，最近 10 根宽度 <1.2 ATR 的窄区间/铁丝网禁挂突破单。
数据不足（比如单元测试的小 DataFrame、经验卡只有 20 根 K 线、大周期尚未攒够）时不拦截。
"""
from __future__ import annotations

from . import config as C, symbol_rules


def check(setup: dict | None, side: str, *, action: str = "",
          entry: float | None = None, close: float | None = None,
          htf_setup: dict | None = None, htf_label: str = "",
          cycle: str = "", sl: float | None = None,
          symbol: str = "") -> tuple[bool, str]:
    """返回 (通过, 拒绝原因)。setup 来自 market_setup.evaluate()。

    action/entry/close 用于校验突破单的入场价不要贴着现价（贴脸假突破）。
    htf_setup 是同一套 market_setup.evaluate() 在更大周期上的结果（可为 None/数据不足）。
    cycle 是 AI 判断的当前周期，用于震荡区间的额外保护。
    sl 是经过盈亏比规则修正后的最终止损价；symbol 用于取该品种的止损/ATR 范围。
    """
    if not getattr(C, "ENTRY_FILTER_ENABLED", True):
        return True, ""
    act = str(action or "").strip().lower()
    if act == "place_limit" and not getattr(C, "ENTRY_ALLOW_LIMIT", True):
        return False, "当前规则只允许突破单 place_stop，限价单 place_limit 已禁用"
    side = str(side or "").strip().lower()
    if side not in ("buy", "sell") or not setup:
        return True, ""
    sgn = 1 if side == "buy" else -1
    cyc = str(cycle or "").strip()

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

    # 大周期确认：主周期对应的上一级周期（由 C.HIGH_TF_LABEL 决定，不写死 H1）。
    if getattr(C, "ENTRY_HTF_FILTER_ENABLED", True) and htf_setup:
        htf_score = htf_setup.get("bull_count") if side == "buy" else htf_setup.get("bear_count")
        if htf_score is not None:
            need_htf = int(getattr(C, "ENTRY_HTF_MIN_SCORE", 3) or 3)
            if int(htf_score) < need_htf:
                label = str(htf_label or "大周期")
                return False, (f"大周期 {label} 趋势条件本方 {int(htf_score)}/6，要求≥{need_htf}"
                               f"（大周期不确认，不做逆势/无趋势单）")

    # 品种止损/ATR 适配：最终止损距离必须落在该品种允许的 ATR 范围内。
    if (getattr(C, "SYMBOL_ATR_RULES_ENABLED", True) and sl is not None
            and entry is not None and symbol):
        atr = setup.get("atr")
        try:
            risk_atr = abs(float(entry) - float(sl)) / float(atr) if atr else None
        except (TypeError, ValueError, ZeroDivisionError):
            risk_atr = None
        if risk_atr is not None:
            rule = symbol_rules.rules_for(symbol)
            low = float(rule.get("stop_atr_min") or 0.0)
            high = float(rule.get("stop_atr_max") or 0.0)
            if low > 0 and risk_atr < low - 1e-9:
                return False, (f"初始止损距入场仅 {risk_atr:.2f} ATR < 该品种最小 {low:g} ATR"
                               f"（过窄，容易被正常波动扫掉；把止损放到结构位外侧）")
            if high > 0 and risk_atr > high + 1e-9:
                return False, (f"初始止损距入场 {risk_atr:.2f} ATR > 该品种最大 {high:g} ATR"
                               f"（过宽，风险/波动不匹配；收紧到结构位内侧）")

    # 追单限制：最近 3 根已经沿着交易方向走了 >= 阈值 ATR，不追。
    ret3 = setup.get("ret3_atr")
    max_chase = float(getattr(C, "ENTRY_MAX_CHASE_ATR", 2.0) or 0.0)
    if act in ("place_stop", "place_limit") and ret3 is not None and max_chase > 0:
        run = sgn * float(ret3)
        if run >= max_chase - 1e-9:
            return False, (f"最近3根已沿交易方向走 {run:+.2f} ATR ≥ {max_chase:g}"
                           f"（不追已走完的行情，等回踩/整理后再做）")

    # 限价单过度延伸保护：价格已离 EMA20 太远时禁止挂限价单（急涨急跌后的反向限价）。
    if act == "place_limit" and dist is not None:
        max_ext = float(getattr(C, "ENTRY_LIMIT_MAX_EXT_ATR", 2.0) or 0.0)
        if max_ext > 0 and abs(float(dist)) >= max_ext - 1e-9:
            return False, (f"距 EMA20 {float(dist):+.2f} ATR 已达极端（|x|≥{max_ext:g}），"
                           f"禁止限价单：急涨急跌后不挂反向限价接飞刀，等回踩/重新突破确认")

    # 回调限价单企稳要求：价格要已经止跌/止涨（决策K线收盘回到振幅顺势半边）才允许挂限价单。
    if act == "place_limit" and getattr(C, "ENTRY_LIMIT_REQUIRE_STABLE", True):
        pos = setup.get("last_close_pos")
        if pos is not None:
            need = float(getattr(C, "ENTRY_LIMIT_STABLE_CLOSE_POS", 0.5) or 0.5)
            if side == "buy" and float(pos) < need - 1e-9:
                return False, (f"回调限价单要求企稳：最新K线收盘在振幅下沿（位置 {float(pos):.2f}"
                               f"< {need:g}），还在下跌未止跌；等收出下影/阳线回到上半区再挂")
            if side == "sell" and float(pos) > 1.0 - need + 1e-9:
                return False, (f"回调限价单要求企稳：最新K线收盘在振幅上沿（位置 {float(pos):.2f}"
                               f"> {1.0 - need:g}），还在上涨未止涨；等收出上影/阴线回到下半区再挂")

    if act == "place_stop" and cyc == "震荡区间":
        width = setup.get("range10_width_atr")
        min_width = float(getattr(C, "ENTRY_RANGE_MIN_WIDTH_ATR", 1.2) or 0.0)
        if width is not None and min_width > 0 and float(width) < min_width - 1e-9:
            return False, (f"震荡区间近10根宽度仅 {float(width):.2f} ATR < {min_width:g}"
                           f"（窄区间/铁丝网不挂突破单，等区间扩张或回踩确认）")

    # 前 N 根触位拒绝：入场价之前被触及过、且触及后反向收回 -> 阻力/支撑已验证有效，避免在同一位置重复挂单。
    if (entry is not None and getattr(C, "ENTRY_PRIOR_TOUCH_FILTER_ENABLED", True)):
        atr = setup.get("atr")
        highs = setup.get("prior_highs") or []
        lows = setup.get("prior_lows") or []
        closes = setup.get("prior_closes") or []
        bars = int(getattr(C, "ENTRY_PRIOR_TOUCH_BARS", 30) or 0)
        touch_atr = float(getattr(C, "ENTRY_PRIOR_TOUCH_ATR", 0.1) or 0.0)
        reject_atr = float(getattr(C, "ENTRY_PRIOR_TOUCH_REJECT_ATR", 0.2) or 0.0)
        if atr and bars > 0 and touch_atr > 0 and len(highs) == len(lows) == len(closes) >= 1:
            import math as _math
            h = highs[-bars:]
            l = lows[-bars:]
            c = closes[-bars:]
            tol = touch_atr * float(atr)
            rej = reject_atr * float(atr)
            e = float(entry)
            hit = 0
            for hi, lo, cl in zip(h, l, c):
                if not all(_math.isfinite(float(x)) for x in (hi, lo, cl)):
                    continue
                if side == "buy":
                    if abs(float(hi) - e) <= tol and float(cl) <= e - rej:
                        hit += 1
                else:
                    if abs(float(lo) - e) <= tol and float(cl) >= e + rej:
                        hit += 1
            if hit:
                area = "阻力（冲高触及后回落收低）" if side == "buy" else "支撑（探底触及后反弹收高）"
                return False, (f"入场价在前 {min(bars, len(h))} 根 K 线内曾被触及 {hit} 次并反向收回，"
                               f"{area}已验证有效；避免在同一位置重复冲击，等真正突破/跌破或换入场位再挂")

    # 顺势突破必须真正突破前 5 根 K 线极值：做多突破前高、做空跌破前低，才算“回调结束后的突破”。
    if (act == "place_stop" and entry is not None
            and getattr(C, "ENTRY_BREAKOUT_FILTER_ENABLED", True)):
        atr = setup.get("atr")
        hi5, lo5 = setup.get("prior5_high"), setup.get("prior5_low")
        if atr and hi5 is not None and lo5 is not None:
            min_prior = float(getattr(C, "ENTRY_BREAKOUT_MIN_PRIOR_ATR", 0.5) or 0.0)
            if min_prior > 0:
                if side == "buy":
                    margin = (float(entry) - float(hi5)) / float(atr)
                    edge = "前5根高点"
                else:
                    margin = (float(lo5) - float(entry)) / float(atr)
                    edge = "前5根低点"
                if margin < min_prior - 1e-9:
                    return False, (f"突破单入场价距{edge}仅 {margin:+.2f} ATR < {min_prior:g}"
                                   f"（还没真正突破前面几根K线/回调未结束，等突破前高/前低再挂）")

    if act == "place_stop" and entry is not None and close is not None:
        atr = setup.get("atr")
        min_entry = float(getattr(C, "ENTRY_STOP_MIN_DIST_ATR", 0.3) or 0.0)
        if cyc == "震荡区间":
            min_entry = max(min_entry, float(getattr(C, "ENTRY_RANGE_STOP_MIN_DIST_ATR", 0.5) or 0.0))
        if atr and min_entry > 0:
            gap_atr = sgn * (float(entry) - float(close)) / float(atr)
            if gap_atr < min_entry - 1e-9:
                where = "震荡区间突破单" if cyc == "震荡区间" else "突破单"
                return False, (f"{where}入场价距现价仅 {gap_atr:+.2f} ATR < {min_entry:g}"
                               f"（贴脸假突破，等突破更远/回踩确认）")
    return True, ""
