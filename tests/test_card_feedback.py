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
