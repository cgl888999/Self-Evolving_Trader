"""纯规则决策器：不使用 AI 模型，按当前入场/移动止损规则机械产生订单。

用于无 AI 回测/参数快速验证：
- 大周期沿用同一套市场结构评估，顺势方向；
- 当前周期满足入场过滤（含大周期确认、追单、震荡、前 N 根触位拒绝、品种止损 ATR）；
- 以“突破前5根高/低点 + 0.25ATR”挂突破单（与当前 AI 常见入场方式一致）；
- 止损用品种 ATR 目标（XAUUSD 2.6 ATR），TP1 3 ATR、TP2 6 ATR；
- 持仓后按现有移动止损节奏（0.5R 起步、0.5R 缓冲、0.25R 步长）发 modify。
"""
from __future__ import annotations

import pandas as pd

from . import config as C, entry_filter, market_setup, prompt as P, rules, symbol_rules
from .engine import BarDecision, EpisodeState, ZonePlan


class RuleDecider:
    def __init__(self, symbol: str = "XAUUSD"):
        self.symbol = symbol
        self.last_cycle = "震荡区间"

    def plan(self, warmup: pd.DataFrame) -> ZonePlan:
        s = market_setup.evaluate(warmup) or {}
        trend = s.get("trend")
        cycle = "上涨通道" if trend == "bull" else "下跌通道" if trend == "bear" else "震荡区间"
        try:
            atr = float(warmup["atr"].iloc[-1])
            close = float(warmup["close"].iloc[-1])
        except Exception:
            atr, close = 0.0, 0.0
        if not atr or not close:
            hi = float(warmup["high"].tail(20).max())
            lo = float(warmup["low"].tail(20).min())
            upper, lower = hi, lo
        else:
            # 保证区间宽度 >= MIN_TP1_ATR 且下一根 K 线容易进入区间带，尽快激活本局
            upper = close + 1.5 * atr
            lower = close - 1.5 * atr
        self.last_cycle = cycle
        return ZonePlan(cycle, upper, lower, reason="纯规则：近期 ATR 区间")

    def decide(self, ctx: pd.DataFrame, state: EpisodeState) -> BarDecision:
        if state.position is not None:
            return self._manage(ctx, state)
        if state.pending is not None:
            return BarDecision("hold", reason="纯规则：已有挂单")
        return self._entry(ctx)

    def _manage(self, ctx: pd.DataFrame, state: EpisodeState) -> BarDecision:
        p = state.position
        risk = float(getattr(p, "initial_risk", 0) or state.risk or 0)
        if risk <= 0:
            return BarDecision("hold", reason="纯规则：持有")
        close = float(ctx["close"].iloc[-1])
        sgn = 1 if p.side == "buy" else -1
        profit_r = sgn * (close - p.entry) / risk
        start = float(getattr(C, "TRAIL_START_PROFIT_R", 0.5) or 0)
        buf = float(getattr(C, "TRAIL_BUFFER_R", 0.5) or 0)
        step = float(getattr(C, "TRAIL_MIN_STEP_R", 0.25) or 0)
        if profit_r >= start - 1e-9:
            locked_new = profit_r - buf
            locked_old = sgn * (p.sl - p.entry) / risk
            if locked_new - locked_old >= step - 1e-9:
                new_sl = p.entry + sgn * locked_new * risk
                if sgn * (new_sl - p.sl) > 1e-9 and sgn * (close - new_sl) > 0:
                    return BarDecision("modify", sl=new_sl, reason="纯规则：移动止损")
        return BarDecision("hold", reason="纯规则：持有")

    def _entry(self, ctx: pd.DataFrame) -> BarDecision:
        try:
            setup = market_setup.evaluate(ctx) or {}
            atr = float(setup.get("atr") or 0)
            close = float(ctx["close"].iloc[-1])
            if atr <= 0 or not setup:
                return BarDecision("hold", reason="纯规则：数据不足")
            hi5, lo5 = setup.get("prior5_high"), setup.get("prior5_low")
            trend = setup.get("trend")
            cycle = "上涨通道" if trend == "bull" else "下跌通道" if trend == "bear" else "震荡区间"
            htf = {}
            try:
                htf_df = P.h1_frame(int(ctx["time"].iloc[-1]) + C.BASE_TF_SEC)
                if htf_df is not None and len(htf_df):
                    htf = market_setup.evaluate(htf_df) or {}
            except Exception:
                htf = {}
        except Exception:
            return BarDecision("hold", reason="纯规则：数据异常")

        rule = symbol_rules.rules_for(self.symbol)
        stop_atr = float(rule.get("stop_atr_target") or 2.5)
        tp1_atr = max(float(C.MIN_TP1_ATR or 0), stop_atr * 1.05)
        tp2_atr = max(tp1_atr * 2.0, 6.0)
        gap_atr = float(C.ENTRY_RANGE_STOP_MIN_DIST_ATR if cycle == "震荡区间"
                        else C.ENTRY_STOP_MIN_DIST_ATR)
        candidates = []
        for side in ("buy", "sell"):
            if htf:
                hsc = htf.get("bull_count") if side == "buy" else htf.get("bear_count")
                if hsc is None or int(hsc) < int(C.ENTRY_HTF_MIN_SCORE):
                    continue
            if side == "buy":
                if hi5 is None:
                    continue
                entry = max(float(hi5) + 0.25 * atr, close + (gap_atr + 0.05) * atr)
                risk = stop_atr * atr
                sl = entry - risk
                tp1 = entry + tp1_atr * atr
                tp2 = entry + tp2_atr * atr
            else:
                if lo5 is None:
                    continue
                entry = min(float(lo5) - 0.25 * atr, close - (gap_atr + 0.05) * atr)
                risk = stop_atr * atr
                sl = entry + risk
                tp1 = entry - tp1_atr * atr
                tp2 = entry - tp2_atr * atr
            try:
                f_sl, f_tp1, f_tp2 = rules.enforce(side, entry, sl, tp1, tp2)
            except Exception:
                continue
            ok, _why = entry_filter.check(
                setup, side, action="place_stop", entry=entry, close=close,
                htf_setup=htf or None, htf_label=C.HIGH_TF_LABEL, cycle=cycle,
                sl=f_sl, symbol=self.symbol)
            if not ok:
                continue
            sc = 0
            if htf:
                sc += int(htf.get("bull_count" if side == "buy" else "bear_count") or 0) * 10
            sc += int(setup.get("bull_count" if side == "buy" else "bear_count") or 0)
            dec = BarDecision("place_stop", side=side, entry=entry, sl=f_sl,
                              tp1=f_tp1, tp2=f_tp2, cycle=cycle,
                              reason=f"纯规则：顺势突破 {side}（{cycle}）")
            candidates.append((sc, dec))
        if not candidates:
            return BarDecision("hold", reason="纯规则：无合格入场")
        candidates.sort(key=lambda x: x[0], reverse=True)
        self.last_cycle = candidates[0][1].cycle
        return candidates[0][1]
