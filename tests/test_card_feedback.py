"""经验卡使用反馈（自动进化）：record_episode 写 _feedback.jsonl，card_bonus 回灌排序。"""
from __future__ import annotations

import json
from pathlib import Path

from sim import card_feedback as FB, cards as K, config as C


def test_feedback_record_and_rank_bonus(monkeypatch, tmp_path):
    monkeypatch.setattr(C, "CARDS_DIR", tmp_path)
    FB.reset_cache()
    ep = {"episode_id": "e1", "result_R": 1.5, "steps": [
        {"bar_index": 1, "decision": {"action": "place_stop"}, "extra": {
            "applied": True, "cards_used": ["good", "bad"],
            "counterfactual": {"delta_R": 1.2}}},
        {"bar_index": 2, "decision": {"action": "cancel"}, "extra": {
            "applied": True, "cards_used": ["bad"],
            "counterfactual": {"delta_R": -2.4}}},
        {"bar_index": 3, "decision": {"action": "place_stop"}, "extra": {
            "applied": False, "cards_used": ["ignored"]}},
    ]}
    n = FB.record_episode(ep)
    assert n == 2
    lines = (tmp_path / "_feedback.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    FB.reset_cache()
    assert FB.card_bonus("good") > 0
    # bad 在两处被用到：+1.2 和 -2.4 -> 均值 -0.6，负向
    assert FB.card_bonus("bad") < 0
    assert FB.card_bonus("ignored") == 0.0


def test_feedback_bonus_orders_cards_in_pick(monkeypatch, tmp_path):
    monkeypatch.setattr(C, "CARDS_DIR", tmp_path)
    FB.reset_cache()
    FB.record_episode({"episode_id": "e1", "result_R": 1.0, "steps": [
        {"bar_index": 1, "decision": {"action": "place_stop"}, "extra": {
            "applied": True, "cards_used": ["good", "bad"], "counterfactual": {"delta_R": 0.4}}},
        {"bar_index": 2, "decision": {"action": "place_stop"}, "extra": {
            "applied": True, "cards_used": ["bad"], "counterfactual": {"delta_R": -0.8}}},
    ]})
    FB.reset_cache()
    assert FB.card_bonus("good") > FB.card_bonus("bad")


def test_feedback_used_ids_follow_frozen_cards(monkeypatch, tmp_path):
    """卡片冻结期间 last_cards_used 保持同一批 id，不被其它线程/其它选择覆盖。"""
    monkeypatch.setattr(C, "CARDS_DIR", tmp_path)
    FB.reset_cache()
    from sim import cards as K
    ctx = {"symbol": "XAUUSD", "interval": "15m", "setup": {"trend": "bull", "ema_dist_atr": 0.5}}
    calls = []

    def provider(cycle, around_time=None, market_context=None):
        c = {"card_id": f"c{len(calls)}", "cycle": cycle, "fmt": 4,
             "meta": {"episode": f"e{len(calls)}", "real_time_start": 0, "end_time": 0},
             "result": {"R": 1.0}, "counterfactual": {"delta_R": 1.0},
             "decision": {"action": "place_stop", "side": "buy", "entry": 1, "sl": 0.5, "tp1": 2, "tp2": 3},
             "setup": {"trend": "bull"}, "market_context": {}, "reason": "r", "after": ""}
        calls.append(c["card_id"])
        K._picked_local.ids = [c["card_id"]]
        return f"CARDS-{cycle}"
    from sim.ai_decider import AIDecider
    from sim.engine import EpisodeState
    from sim import ai_decider, prompt as P
    import pandas as pd
    monkeypatch.setattr(ai_decider.llm, "chat", lambda *a, **k: ('{"action":"hold","cycle":"震荡区间","upper":110,"lower":90,"reason":"x"}', {}))
    monkeypatch.setattr(P.D, "h1_closed_before", lambda *a, **k: pd.DataFrame())
    ai = AIDecider(card_provider=provider)
    ai.market_provider = lambda f: {}
    rows = [{"time": (i) * 900, "open": 100 + i, "high": 101 + i, "low": 99 + i, "close": 100 + i,
             "ema20": 100 + i, "atr": 1.0, "tick_volume": 100.0} for i in range(30)]
    ctx_df = pd.DataFrame(rows)
    ai.decide(ctx_df, EpisodeState())
    first = list(ai.last_cards_used)
    K._picked_local.ids = ["other-thread-card"]
    ai.decide(ctx_df.assign(time=ctx_df["time"] + 900), EpisodeState())
    assert ai.last_cards_used == first      # 冻结卡片期间仍是同一批 id
