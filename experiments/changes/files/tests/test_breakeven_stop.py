"""TP1 半仓止盈后，剩半仓的止损自动移到入场价（保本）的行为测试。"""
from __future__ import annotations

import pandas as pd

from sim import engine as E


class _Decider:
    def __init__(self):
        self.placed = False

    def plan(self, _):
        return E.ZonePlan("震荡区间", 100, 90)

    def decide(self, _, __):
        if self.placed:
            return E.BarDecision("hold")
        self.placed = True
        # buy stop @100, sl 95, tp1 105 (rr1=1.0), tp2 110
        return E.BarDecision("place_stop", "buy", 100, 95, 105, 110)


def run(bars):
    df = pd.DataFrame([(99, 100, 98, 99)] * 2 + list(bars),
                      columns=["open", "high", "low", "close"])
    df["time"] = df.index * 900
    df["atr"] = 1.0
    runner = E.EpisodeRunner(_Decider(), "be", use_ticks=False)
    runner.begin(df, 0)
    for j in range(1, len(df)):
        if runner.feed(df, j):
            break
    return runner


FILL = (98, 101, 97, 100)      # 突破单 100 成交；low 97 > 原止损 95，high 101 < TP1


def test_tp1_bar_low_below_entry_does_not_trigger_breakeven():
    """TP1 当根的极值可能出现在冲 TP1 之前：保本止损从下一根起生效，本根不误杀。"""
    runner = run([FILL, (101, 106, 97, 102)])
    pos = runner.state.position
    assert pos is not None and pos.half_closed
    assert pos.sl == 100.0                 # 止损已移到入场价
    assert pos.pre_be_sl == 95.0           # 原止损留作 TP1 当根判定
    assert pos.realized_R == 0.5           # 半仓按 rr1=1.0 落袋
    assert not runner.done                 # 当根 low 97 不触发保本


def test_breakeven_stop_hits_on_next_bar_at_entry():
    """下一根回落到入场价即保本出场：总盈亏 = 半仓 0.5R + 剩半仓 0R。"""
    runner = run([FILL, (101, 106, 97, 102), (102, 103, 99.5, 100)])
    assert runner.done
    assert runner.ep.outcome == "止损"
    assert runner.ep.result_R == 0.5
    assert runner.ep.steps[-1]["extra"]["exit"] == 100.0


def test_breakeven_stop_still_runs_to_tp2_when_price_holds():
    """保本生效后价格不回头，剩半仓照常走到 TP2 拿满 1.5R。"""
    runner = run([FILL, (101, 106, 97, 102), (102, 108, 101, 107), (107, 111, 101, 110)])
    assert runner.done
    assert runner.ep.outcome == "止盈"
    assert runner.ep.result_R == 1.5


def test_same_bar_original_stop_still_wins_before_tp1():
    """TP1 当根同时有更低低点：仍按原止损（95）判，不能算到保本头上。"""
    runner = run([FILL, (101, 106, 94, 96)])
    assert runner.done
    assert runner.ep.outcome == "止损"
    assert runner.ep.steps[-1]["extra"]["exit"] == 95.0
    assert not runner.ep.steps[-1]["extra"]["half_closed"]


def test_ai_moved_stop_survives_tp1_breakeven():
    """AI 已把止损移到入场价之上（锁利），TP1 保本不能把它倒退回入场价。"""

    class MovedStop(_Decider):
        def __init__(self):
            super().__init__()
            self.moved = False

        def decide(self, ctx, state):
            if not self.placed:
                return super().decide(ctx, state)
            if not self.moved and state.position is not None and not state.position.half_closed:
                self.moved = True
                return E.BarDecision("modify", sl=102, reason="止损上移锁利")
            return E.BarDecision("hold")

    df = pd.DataFrame([(99, 100, 98, 99)] * 2 + [
        FILL,                       # 成交 @100
        (100, 104.9, 99, 104.6),    # 收盘 104.6：浮盈 0.92R，AI 把止损移到 102（锁 0.4R≤上限 0.42R）
        (103, 106, 102.5, 105),     # 冲 TP1=105，低点 102.5 没碰 102
        (105, 105, 101, 101),       # 回落触发上移后的止损 102
    ], columns=["open", "high", "low", "close"])
    df["time"] = df.index * 900
    df["atr"] = 1.0
    runner = E.EpisodeRunner(MovedStop(), "move", use_ticks=False)
    runner.begin(df, 0)
    for j in range(1, len(df)):
        if runner.feed(df, j):
            break
    mods = [s for s in runner.ep.steps if (s.get("decision") or {}).get("action") == "modify"]
    assert mods and mods[0]["extra"]["applied"]
    assert mods[0]["position"]["sl"] == 102
    assert runner.done and runner.ep.outcome == "止损"
    assert runner.ep.steps[-1]["extra"]["exit"] == 102
    assert runner.ep.steps[-1]["extra"]["half_closed"]
    assert abs(runner.ep.result_R - 0.7) < 1e-9   # 半仓 0.5R + 剩半仓 (102-100)/5*0.5


def test_sell_side_breakeven_after_tp1():
    """做空方向同样：TP1 后止损移到入场价（上方），下一根反弹到入场价出场。"""
    class Sell(_Decider):
        def __init__(self):
            super().__init__()
            self.placed = False

        def decide(self, _, __):
            if self.placed:
                return E.BarDecision("hold")
            self.placed = True
            # sell stop @100, sl 105, tp1 95, tp2 90
            return E.BarDecision("place_stop", "sell", 100, 105, 95, 90)

    df = pd.DataFrame([(101, 102, 100, 101)] * 2 + [(102, 103, 99, 100),   # 成交
                                                    (99, 103, 94, 98),     # 触 TP1
                                                    (98, 100.5, 97, 100)], # 回入场价
                      columns=["open", "high", "low", "close"])
    df["time"] = df.index * 900
    df["atr"] = 1.0
    runner = E.EpisodeRunner(Sell(), "be-sell", use_ticks=False)
    runner.begin(df, 0)
    for j in range(1, len(df)):
        if runner.feed(df, j):
            break
    pos = runner.state.position
    assert pos is not None and pos.half_closed
    assert pos.sl == 100.0
    assert runner.done and runner.ep.outcome == "止损"
    assert runner.ep.result_R == 0.5
    assert runner.ep.steps[-1]["extra"]["exit"] == 100.0
