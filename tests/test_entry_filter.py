"""入场过滤（趋势条件 + EMA20 斜率/距离）、主动平仓 close、客观快照与经验卡结构匹配。"""
from __future__ import annotations

import pandas as pd
import pytest

from sim import cards as K, config as C, engine as E, entry_filter, market_setup, prompt as P


def _trend_df(n=90, base=3300.0, up=True, step=0.05, accel=0.0008, wick=0.4):
    closes = []
    for i in range(n):
        move = step * i + accel * i * i
        closes.append(base + move if up else base + 5.0 - move)
    ema = pd.Series(closes).ewm(span=20, adjust=False).mean().tolist()
    rows = []
    for i, c in enumerate(closes):
        prev = closes[i - 1] if i else c
        rows.append({"time": 1_700_000_000 + i * 900, "open": prev,
                     "high": max(c, prev) + wick, "low": min(c, prev) - wick,
                     "close": c, "atr": 1.0, "ema20": ema[i], "tick_volume": 10.0})
    return pd.DataFrame(rows)


class _Decider:
    def plan(self, warmup):
        last = float(warmup["close"].iloc[-1])
        return E.ZonePlan("上涨通道", last + 50, last - 50)

    def decide(self, ctx, state):
        return E.BarDecision("hold")


def _runner(df, j):
    r = E.EpisodeRunner(_Decider(), "t", use_ticks=False)
    r.begin(df, j)
    r._make_ep(j, int(df["time"].iloc[j]), float(df["atr"].iloc[j]))
    return r


def _buy_decision(close):
    # 入场价比收盘高 0.8 ATR（>0.5 ATR 的突破确认距离），满足入场过滤
    return E.BarDecision("place_stop", "buy", close + 0.8, close - 2.0,
                         close + 3.8, close + 5.8, reason="突破")


def test_market_setup_trend_six_conditions():
    up = market_setup.evaluate(_trend_df(up=True))
    assert up["trend"] == "bull" and up["bull_count"] == 6
    assert up["ema_slope_atr"] > 0 and up["ema_dist_atr"] > 0
    down = market_setup.evaluate(_trend_df(up=False))
    assert down["trend"] == "bear" and down["bear_count"] == 6
    flat = market_setup.evaluate(_trend_df(step=0, accel=0))
    assert flat["trend"] == "none"
    text = market_setup.describe(up, down)
    assert "当前周期趋势条件" in text and "大周期趋势条件" in text
    assert "EMA20 最近5根斜率" in text and "20根区间位置" in text


def test_entry_filter_requires_trend_slope_and_distance(monkeypatch):
    # 这里验证严格阈值下的行为；默认配置为了增加笔数已放宽趋势/斜率门槛
    monkeypatch.setattr(C, "ENTRY_TREND_MIN_SCORE", 3)
    monkeypatch.setattr(C, "ENTRY_MIN_EMA_SLOPE_ATR", 0.3)
    monkeypatch.setattr(C, "ENTRY_MIN_EMA_DIST_ATR", 0.3)
    monkeypatch.setattr(C, "ENTRY_STOP_MIN_DIST_ATR", 0.3)
    good = market_setup.evaluate(_trend_df(up=True))
    assert entry_filter.check(good, "buy") == (True, "")
    ok, why = entry_filter.check(good, "sell")
    assert not ok and "趋势条件" in why
    # 均线走平/贴着均线都不允许
    assert not entry_filter.check({"bull_count": 5, "ema_slope_atr": 0.1, "ema_dist_atr": 1.0}, "buy")[0]
    assert not entry_filter.check({"bull_count": 5, "ema_slope_atr": 1.0, "ema_dist_atr": 0.2}, "buy")[0]
    # 空头镜像
    assert entry_filter.check({"bear_count": 5, "ema_slope_atr": -1.0, "ema_dist_atr": -1.0}, "sell") == (True, "")

    # 突破单贴脸假突破：入场价距现价不足 0.3 ATR 被拒，够远才通过
    atr = good["atr"]
    hi5 = good["prior5_high"]
    # 保持已突破前5根高点（突破过滤通过），专门验证距现价的距离过滤
    close = hi5 + 0.5 * atr
    ok, why = entry_filter.check(good, "buy", action="place_stop",
                                 entry=close + 0.2 * atr, close=close)
    assert not ok and "距现价" in why
    assert entry_filter.check(good, "buy", action="place_stop",
                              entry=close + 0.8 * atr, close=close) == (True, "")
    # 限价单不走这条突破距离过滤
    assert entry_filter.check(good, "buy", action="place_limit",
                              entry=close - 0.2 * atr, close=close) == (True, "")


def test_place_limit_can_be_disabled(monkeypatch):
    good = market_setup.evaluate(_trend_df(up=True))
    assert entry_filter.check(good, "buy", action="place_limit", entry=3299.0, close=3300.0) == (True, "")
    monkeypatch.setattr(C, "ENTRY_ALLOW_LIMIT", False)
    ok, why = entry_filter.check(good, "buy", action="place_limit", entry=3299.0, close=3300.0)
    assert not ok and "限价单" in why
    assert entry_filter.check(good, "buy", action="place_stop",
                              entry=good["prior5_high"] + 0.8 * good["atr"],
                              close=good["prior5_high"] + 0.4 * good["atr"]) == (True, "")


def test_engine_blocks_entry_failing_filter():
    df = _trend_df(up=True)
    j = 80
    r = _runner(df, j)
    r.commit_decision(df, j, _buy_decision(float(df["close"].iloc[j])))
    assert r.state.pending is not None
    assert "入场过滤拦截" not in r.ep.steps[-1]["decision"]["reason"]
    assert r.ep.steps[-1]["extra"]["applied"]

    # 下跌趋势里逆势做多 → 被硬性拦截，不挂单，记录原因
    bad = _trend_df(up=False)
    r2 = _runner(bad, j)
    r2.commit_decision(bad, j, _buy_decision(float(bad["close"].iloc[j])))
    assert r2.state.pending is None
    step = r2.ep.steps[-1]
    assert step["extra"]["applied"] is False
    assert "入场过滤拦截" in step["decision"]["reason"]


def test_close_action_closes_position_at_bar_close():
    df = _trend_df(up=True)
    j = 80
    r = _runner(df, j)
    close = float(df["close"].iloc[j])
    # 空单小幅浮亏 -0.1R，且最近两根连续收阳（对空单是反向 K）-> 允许 close 防守
    r.state.position = E.Position("sell", close - 0.5, close + 4.5, close - 10.0, close - 20.0,
                                  initial_risk=5.0)
    r.state.risk = 5.0
    r.commit_decision(df, j, E.BarDecision("close", reason="结构破坏离场"))
    assert r.done and r.ep.outcome == "主动平仓"
    assert abs(r.ep.result_R - ((close - 0.5) - close) / 5.0) < 1e-9
    assert any((s.get("decision") or {}).get("action") == "close" and s["extra"]["applied"]
               for s in r.ep.steps)
    assert r.ep.steps[-1]["decision"]["action"] == "auto_exit"
    assert r.ep.steps[-1]["extra"]["outcome"] == "主动平仓"

    # 空仓时 close 不生效
    r2 = _runner(df, j)
    r2.commit_decision(df, j, E.BarDecision("close"))
    assert not r2.done and not r2.ep.steps[-1]["extra"]["applied"]


def test_prompt_includes_snapshot_and_close_action(monkeypatch):
    monkeypatch.setattr(P.D, "h1_closed_before", lambda *a, **k: pd.DataFrame())
    df = _trend_df(up=True)
    setup = market_setup.evaluate(df)
    snap = market_setup.describe(setup)
    system, user = P.build_decide_prompt(df.tail(60), "空仓", "上涨通道", "", snapshot_text=snap)
    assert "close" in system and "主动平仓" in system and "入场过滤" in system
    assert "【客观指标" in user and "趋势条件" in user
    delta, _, _ = P.build_decide_delta(df.tail(60), "空仓", since_time=None,
                                       snapshot_text=snap)
    assert "【客观指标" in delta


def test_cards_rank_by_structure_setup(monkeypatch):
    monkeypatch.setattr(K.D, "is_train", lambda *_: True)
    monkeypatch.setattr(C, "CARDS_PER_SIDE", 1)
    good_setup = {"ema_dist_atr": 1.2, "ema_slope_atr": 0.9, "pos20": 0.7,
                  "ret3_atr": 0.3, "trend": "bull"}
    bad_setup = {"ema_dist_atr": -1.2, "ema_slope_atr": -0.9, "pos20": 0.2,
                 "ret3_atr": -0.3, "trend": "bear"}

    def card(cid, setup, r):
        return {"card_id": cid, "cycle": "上涨通道", "fmt": 4,
                "meta": {"real_time_start": 1000, "end_time": 2000},
                "market_context": {}, "setup": setup,
                "result": {"R": r, "outcome": "止盈"},
                "counterfactual": {"delta_R": r},
                "decision": {"action": "place_stop", "side": "buy", "entry": 100.0,
                             "sl": 98.0, "tp1": 103.0, "tp2": 106.0},
                "bars": "", "h1_bars": "", "bars_struct": "", "h1_struct": "",
                "reason": "r", "after": "a"}
    good, bad = card("good", good_setup, 2.0), card("bad", bad_setup, 2.0)
    monkeypatch.setattr(K, "load_cards", lambda _: [bad, good])
    picked = K.pick_cards("上涨通道", None, {"symbol": "XAUUSD", "setup": good_setup})
    assert picked == [good]

    # 旧卡没有 setup 字段时从最近 20 根 K 线反推结构特征参与匹配
    bars_up = ";".join(f"{100+i},{101.2+i},{99.4+i},{100.5+i},{99.8+i},10"
                       for i in range(20))
    legacy = {"card_id": "legacy", "cycle": "上涨通道", "fmt": 2,
              "meta": {"real_time_start": 1000, "end_time": 2000},
              "market_context": {}, "result": {"R": 2.0, "outcome": "止盈"},
              "decision": {"action": "place_stop", "side": "buy", "entry": 120.0,
                           "sl": 115.0, "tp1": 130.0, "tp2": 135.0},
              "bars": bars_up, "h1_bars": "", "bars_struct": "", "h1_struct": "",
              "reason": "r", "after": "a"}
    feat = market_setup.features_from_bars_text(bars_up)
    assert feat["ema_dist_atr"] > 0 and feat["ema_slope_atr"] > 0
    monkeypatch.setattr(K, "load_cards", lambda _: [legacy, good])
    picked2 = K.pick_cards("上涨通道", None, {"symbol": "XAUUSD", "setup": feat})
    assert legacy in picked2 or good in picked2


def test_close_action_can_be_disabled(monkeypatch):
    df = _trend_df(up=True)
    j = 80
    r = _runner(df, j)
    r.state.position = E.Position("buy", 100.0, 95.0, 110.0, 120.0, initial_risk=5.0)
    r.state.risk = 5.0
    monkeypatch.setattr(C, "AI_CLOSE_ENABLED", False)
    r.commit_decision(df, j, E.BarDecision("close", reason="结构破坏离场"))
    assert not r.done and r.state.position is not None
    step = r.ep.steps[-1]
    assert step["extra"]["applied"] is False and "已禁用主动平仓" in step["decision"]["reason"]


def test_default_config_enables_higher_timeframe_confirmation():
    """当前保守方案：默认开启大周期确认（≥3/6），提示词要同步告诉 AI 这条硬性规则。"""
    assert C.ENTRY_HTF_FILTER_ENABLED is True
    assert C.ENTRY_HTF_MIN_SCORE == 3
    text = P.decide_system()
    assert "大周期" in text and "至少 3/6" in text
    assert "不强制大周期趋势分门槛" not in text
