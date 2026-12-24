"""生产级经验卡进化：低效卡自动归档、反馈轮转、开关控制。"""
from __future__ import annotations

import json

from sim import card_feedback as FB, cards as K, config as C


def _card(cid, cycle="震荡区间", trend="bull", r=1.0, delta=1.0):
    return {"card_id": cid, "cycle": cycle, "fmt": 4,
            "meta": {"episode": "e_" + cid, "real_time_start": 0, "end_time": 0},
            "result": {"R": r, "outcome": "止盈"}, "counterfactual": {"delta_R": delta},
            "decision": {"action": "place_stop", "side": "buy", "entry": 1, "sl": 0.5, "tp1": 2, "tp2": 3},
            "setup": {"trend": trend, "ema_dist_atr": 0.5}, "market_context": {},
            "reason": "r", "after": "", "bars": "", "h1_bars": ""}


def test_low_value_card_archived_not_deleted(monkeypatch, tmp_path):
    monkeypatch.setattr(C, "CARDS_DIR", tmp_path)
    monkeypatch.setattr(C, "COMPRESSED_OUT_DIR", tmp_path / "compressed_out")
    monkeypatch.setattr(C, "CARD_FEEDBACK_FILE", "_feedback.jsonl")
    monkeypatch.setattr(C, "CARD_EVOLVE_LOG", "_evolve_log.jsonl")
    monkeypatch.setattr(C, "CARD_EVOLVE_ENABLED", True)
    monkeypatch.setattr(C, "CARD_RETIRE_MIN_USES", 3)
    monkeypatch.setattr(C, "CARD_RETIRE_AVG_DELTA_R", -0.3)
    FB.reset_cache()
    good, bad = _card("good"), _card("bad")
    K._write(tmp_path / "震荡区间.jsonl", [good, bad])
    # bad 被用 4 次，平均 ΔR 明显负；good 1 次正
    for i in range(4):
        FB.record_episode({"episode_id": f"x{i}", "result_R": -0.5, "steps": [
            {"bar_index": 1, "decision": {"action": "place_stop"},
             "extra": {"applied": True, "cards_used": ["bad"], "counterfactual": {"delta_R": -0.8}}}]})
    FB.record_episode({"episode_id": "y", "result_R": 1.0, "steps": [
        {"bar_index": 1, "decision": {"action": "place_stop"},
         "extra": {"applied": True, "cards_used": ["good"], "counterfactual": {"delta_R": 0.9}}}]})
    FB.reset_cache()
    res = K.evolve_cards("震荡区间")
    assert res["retired"] == 1
    active = K.load_cards("震荡区间")
    assert [c["card_id"] for c in active] == ["good"]
    archive = K._load(tmp_path / "compressed_out" / "震荡区间.jsonl")
    assert [c["card_id"] for c in archive] == ["bad"]
    assert archive[0]["_retired"]["reason"] == "feedback_low_delta"
    log = (tmp_path / "_evolve_log.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(log[-1])["event"] == "retire"


def test_evolve_disabled_keeps_all_cards(monkeypatch, tmp_path):
    monkeypatch.setattr(C, "CARDS_DIR", tmp_path)
    monkeypatch.setattr(C, "COMPRESSED_OUT_DIR", tmp_path / "compressed_out")
    monkeypatch.setattr(C, "CARD_FEEDBACK_FILE", "_feedback.jsonl")
    monkeypatch.setattr(C, "CARD_EVOLVE_ENABLED", False)
    FB.reset_cache()
    K._write(tmp_path / "震荡区间.jsonl", [_card("bad")])
    for i in range(6):
        FB.record_episode({"episode_id": f"x{i}", "result_R": -1, "steps": [
            {"bar_index": 1, "decision": {"action": "place_stop"},
             "extra": {"applied": True, "cards_used": ["bad"], "counterfactual": {"delta_R": -1.2}}}]})
    FB.reset_cache()
    assert K.evolve_cards("震荡区间")["retired"] == 0
    assert [c["card_id"] for c in K.load_cards("震荡区间")] == ["bad"]


def test_feedback_file_rotates_when_too_big(monkeypatch, tmp_path):
    monkeypatch.setattr(C, "CARDS_DIR", tmp_path)
    monkeypatch.setattr(C, "CARD_FEEDBACK_FILE", "_feedback.jsonl")
    monkeypatch.setattr(C, "CARD_FEEDBACK_MAX_BYTES", 200)
    monkeypatch.setattr(C, "CARD_FEEDBACK_KEEP_TAIL", 3)
    FB.reset_cache()
    for i in range(10):
        FB.record_episode({"episode_id": f"x{i}", "result_R": 0.1, "steps": [
            {"bar_index": 1, "decision": {"action": "place_stop"},
             "extra": {"applied": True, "cards_used": ["c"], "counterfactual": {"delta_R": 0.1}}}]})
    files = list((tmp_path / "feedback_archive").glob("feedback_*.jsonl"))
    assert files, "应为超限反馈生成归档"
    remaining = (tmp_path / "_feedback.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(remaining) <= 3
