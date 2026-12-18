"""区间卡片上的周期/理由要跟着最新一次分析走（曾经只在开局设置一次，之后永远不变）。"""
from sim import engine as E


def _runner():
    class D:
        def plan(self, _): return E.ZonePlan('震荡区间', 110.0, 90.0)
        def decide(self, *a): return E.BarDecision('hold')

    return E.EpisodeRunner(D(), 'zone_test', use_ticks=False)


def test_cycle_and_reason_follow_latest_decision():
    runner = _runner()
    runner.plan = E.ZonePlan('震荡区间', 110.0, 90.0, '开局理由', 0)
    runner.atr = 1.0
    runner._update_zone(E.BarDecision('hold', cycle='下跌通道', reason='最新判断：跌破支撑',
                                      upper=115.0, lower=95.0), {'atr': 1.0})
    assert runner.plan.cycle == '下跌通道'
    assert runner.plan.reason == '最新判断：跌破支撑'
    assert (runner.plan.upper, runner.plan.lower) == (115.0, 95.0)


def test_cycle_updates_even_when_zone_too_narrow():
    """区间太窄不更新上下价，但周期判断照样要更新——否则标签会一直停在旧状态。"""
    runner = _runner()
    runner.plan = E.ZonePlan('震荡区间', 110.0, 90.0, '开局理由', 0)
    runner.atr = 1.0
    runner._update_zone(E.BarDecision('hold', cycle='上涨通道', reason='窄区间', upper=101.0, lower=100.0),
                        {'atr': 1.0})
    assert runner.plan.cycle == '上涨通道'
    assert (runner.plan.upper, runner.plan.lower) == (110.0, 90.0)   # 区间保持不动
